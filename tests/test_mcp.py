import os
from datetime import date

import anyio
import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from app import live_page, mcp_server
from app.api.invoices import describe
from app.decision.decide import Decision
from app.mcp_server import SEARCHES, public_app, server
from app.pipeline import TABLE, Result
from app.rag.store import TABLE as POLICY_TABLE
from app.rag.store import Match
from app.today import SAMPLES_DATE
from tests.helpers import by_case, invoice_from


def call(name, **arguments):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(run)


def invoice_arguments(case):
    fields = by_case(case)["fields"]
    return {name: field["value"] for name, field in fields.items() if field["value"] is not None}


SUBMITTING = {"submit_invoice", "submit_sample_invoice", "scan_document", "open_upload_page"}


def test_only_submitting_is_not_read_only_and_no_tool_decides():
    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    tools = anyio.run(run)
    assert {t.name for t in tools} == {
        "search_policies",
        "get_policy_section",
        "check_invoice",
        "list_decisions",
        "explain_decision",
        "summarize_decisions",
        "find_supplier",
        "get_purchase_order",
        "list_sample_invoices",
        "get_scan_result",
    } | SUBMITTING
    assert {t.name for t in tools if not t.annotations.read_only_hint} == SUBMITTING


@pytest.mark.parametrize(
    ("case", "problem"),
    [
        ("clean", None),
        ("wrong_vat", "is not 18 percent"),
        ("missing_po", "does not show a purchase order number"),
        ("duplicate", "already has an invoice"),
    ],
)
def test_check_invoice_reports_the_facts(case, problem, monkeypatch):
    monkeypatch.setattr(mcp_server, "today", lambda: SAMPLES_DATE)
    result = call("check_invoice", **invoice_arguments(case)).structured_content
    assert bool(result["problems"]) == (problem is not None)
    if problem:
        assert problem in result["problems"][0]
    assert "Not checked here" in result["note"]


@pytest.mark.integration
def test_search_returns_sections_with_their_text(monkeypatch):
    monkeypatch.setattr(mcp_server, "create_client", lambda **_: None)
    monkeypatch.setattr(mcp_server, "_connect", lambda: psycopg.connect(os.environ["DATABASE_URL"]))
    found = [Match("AP-04 §4.1", "Missing order", "The rule.", 0.81234)]
    monkeypatch.setattr(mcp_server, "retrieve", lambda *_: found)
    result = call("search_policies", question="No purchase order?").structured_content["result"]
    assert result == [
        {
            "section_id": "AP-04 §4.1",
            "title": "Missing order",
            "text": "The rule.",
            "similarity": 0.812,
        }
    ]


@pytest.mark.integration
def test_unknown_section_is_an_error_and_not_an_empty_answer():
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(POLICY_TABLE)
    result = call("get_policy_section", section_id="AP-99 §1")
    assert result.is_error
    assert "no policy section AP-99 §1" in result.content[0].text


@pytest.mark.integration
def test_queue_is_listed_with_reasons():
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(TABLE)
        conn.execute(
            "INSERT INTO processed_invoices (correlation_id, status, reason, processed_at) "
            "VALUES ('mcp-test', 'human_review', 'Needs a person.', now() + interval '1 day')"
        )
    try:
        rows = call("list_decisions", limit=1).structured_content["result"]
        assert (rows[0]["correlation_id"], rows[0]["reason"]) == ("mcp-test", "Needs a person.")
        assert call("list_decisions", status="anything").is_error
    finally:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("DELETE FROM processed_invoices WHERE correlation_id = 'mcp-test'")


@pytest.mark.integration
def test_the_connection_cannot_write():
    with mcp_server._connect() as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute("DELETE FROM processed_invoices")


@pytest.fixture
def ask():
    """The public server, asked over HTTP the way an assistant on another computer would."""
    with TestClient(public_app(), base_url="https://demo.example") as http:

        def send(name, address="198.51.100.7", **arguments):
            response = http.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "MCP-Protocol-Version": "2025-06-18",
                    "x-real-ip": address,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert response.status_code == 200, response.text
            return response.json()["result"]

        yield send


def test_public_server_checks_an_invoice_without_a_key(ask, monkeypatch):
    monkeypatch.setattr(mcp_server, "today", lambda: SAMPLES_DATE)
    result = ask("check_invoice", **invoice_arguments("wrong_vat"))
    assert "is not 18 percent" in result["structuredContent"]["problems"][0]


def test_an_amount_that_would_fill_the_memory_is_refused(ask):
    arguments = invoice_arguments("clean") | {"total": "1E+9999999"}
    result = ask("check_invoice", **arguments)
    assert result["isError"] and "too large" in result["content"][0]["text"]


@pytest.mark.integration
def test_strangers_see_only_decisions_about_samples(ask):
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(TABLE)
        conn.execute(
            "INSERT INTO processed_invoices "
            "(correlation_id, status, reason, processed_at, is_sample) VALUES "
            "('mcp-private', 'rejected', 'Private.', now() + interval '2 days', false), "
            "('mcp-sample', 'rejected', 'Sample.', now() + interval '1 day', true)"
        )
    try:
        shown = ask("list_decisions", status="rejected", limit=20)["structuredContent"]["result"]
        assert shown[0]["correlation_id"] == "mcp-sample"
        assert "mcp-private" not in {row["correlation_id"] for row in shown}
        local = call("list_decisions", status="rejected", limit=1).structured_content["result"]
        assert local[0]["correlation_id"] == "mcp-private"

        assert ask("explain_decision", correlation_id="mcp-private")["isError"]
        assert not ask("explain_decision", correlation_id="mcp-sample")["isError"]
        everyone = ask("summarize_decisions")["structuredContent"]["runs"]
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            samples = conn.execute(
                "SELECT count(*) FROM processed_invoices WHERE is_sample"
            ).fetchone()[0]
        assert everyone == samples
        assert call("summarize_decisions").structured_content["runs"] > everyone
    finally:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("DELETE FROM processed_invoices WHERE correlation_id LIKE 'mcp-%'")


@pytest.mark.integration
def test_public_searches_are_limited_per_visitor_and_in_total(ask, monkeypatch):
    monkeypatch.setattr(mcp_server, "create_client", lambda **_: None)
    monkeypatch.setattr(mcp_server, "retrieve", lambda *_: [])
    monkeypatch.setattr(mcp_server, "SEARCHES_PER_VISITOR", 2)
    monkeypatch.setattr(mcp_server, "SEARCHES_IN_TOTAL", 3)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(SEARCHES)
        conn.execute("DELETE FROM mcp_searches")

    def refused(address):
        return ask("search_policies", address=address, question="No order?")["isError"]

    try:
        assert [refused("198.51.100.1") for _ in range(4)] == [False, False, True, True]
        # The refused attempts did not use up the total: one search is left for somebody else.
        assert [refused("198.51.100.2") for _ in range(2)] == [False, True]
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            stored = conn.execute("SELECT string_agg(visitor, ' ') FROM mcp_searches").fetchone()[0]
        assert "198.51" not in stored
    finally:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("DELETE FROM mcp_searches")


@pytest.mark.integration
def test_a_decision_is_explained_with_its_checks_and_quote():
    truth = by_case("wrong_vat")
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute(TABLE)
        conn.execute(
            "INSERT INTO processed_invoices (correlation_id, status, reason, quote, invoice) "
            "VALUES ('mcp-explain', 'rejected', 'VAT.', 'The exact rule.', %s)",
            [invoice_from(truth).model_dump_json()],
        )
    try:
        shown = call("explain_decision", correlation_id="mcp-explain").structured_content
        assert shown["quote"] == "The exact rule."
        assert any("is not 18 percent" in problem for problem in shown["problems"])
        assert shown["invoice"]["total"] == truth["fields"]["total"]["value"]
    finally:
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            conn.execute("DELETE FROM processed_invoices WHERE correlation_id = 'mcp-explain'")


def test_suppliers_and_orders_are_looked_up():
    by_name = call("find_supplier", query="quillbark").structured_content["result"]
    assert by_name == call("find_supplier", query="990100017").structured_content["result"]
    number = by_name[0]["purchase_orders"][0]["po_number"]
    order = call("get_purchase_order", po_number=number.lower()).structured_content
    assert order["supplier_name"] == by_name[0]["name"]
    assert call("find_supplier", query="  ").is_error
    assert call("find_supplier", query="nobody").is_error
    assert call("get_purchase_order", po_number="PO-1").is_error


def test_samples_are_listed_and_searched():
    assert len(call("list_sample_invoices").structured_content["result"]) == 50
    found = call("list_sample_invoices", search="wrong vat").structured_content["result"]
    assert found and all("wrong vat" in row["shows"] for row in found)


@pytest.fixture
def page(monkeypatch):
    """The website and the pipeline, replaced. Holds what each one was given."""
    seen = {
        "reason": "VAT.",
        "states": [],
        "sources": [],
        "days": [],
        "decision": Decision("reject", "VAT.", "AP-05 §1", "Q"),
    }

    class Pipeline:
        def process(self, source, keep, on):
            assert keep == "nothing"
            seen["days"].append(on)
            seen["sources"].append(source)
            invoice = invoice_from(by_case("wrong_vat"))
            return Result("id", "rejected", seen["reason"], invoice, decision=seen["decision"])

    def show(code, state):
        if code not in ("newcode234", "opencode23"):
            raise live_page.UnknownCode
        seen["states"].append((code, state["state"], state.get("origin")))
        return True

    monkeypatch.setenv("SITE_URL", "https://site.example")
    monkeypatch.setattr(mcp_server, "get_pipeline", Pipeline)
    monkeypatch.setattr(live_page, "open_page", lambda: "newcode234")
    monkeypatch.setattr(live_page, "show", show)
    return seen


def test_a_submitted_invoice_is_decided_and_shown_live(page):
    arguments = invoice_arguments("wrong_vat")
    result = call("submit_invoice", **arguments, language="he").structured_content
    assert (result["outcome"], result["section_id"]) == ("rejected", "AP-05 §1")
    assert result["live_page"] == "https://site.example/he/document-intake#run-newcode234"
    assert page["states"] == [("newcode234", "running", None), ("newcode234", "done", "fields")]
    assert page["sources"][0] == invoice_from(by_case("wrong_vat"))


def test_a_blank_number_is_missing_and_a_rewritten_duplicate_is_found(monkeypatch):
    monkeypatch.setattr(mcp_server, "today", lambda: SAMPLES_DATE)
    blank = invoice_arguments("clean") | {"invoice_number": " "}
    problems = call("check_invoice", **blank).structured_content["problems"]
    assert problems == ["The invoice does not show these mandatory details: invoice_number."]
    duplicate = invoice_arguments("duplicate")
    duplicate["invoice_number"] = duplicate["invoice_number"].lower()
    problems = call("check_invoice", **duplicate).structured_content["problems"]
    assert any("already has an invoice" in problem for problem in problems)


def test_only_samples_are_judged_on_a_fixed_day(page, monkeypatch):
    monkeypatch.setattr(mcp_server, "today", lambda: date(2031, 5, 6))
    typed = call("submit_invoice", **invoice_arguments("clean")).structured_content
    sample = call("submit_sample_invoice", sample_id="invoice-008").structured_content
    assert (typed["processing_date"], sample["processing_date"]) == ("2031-05-06", "2026-12-01")
    assert page["days"] == [date(2031, 5, 6), SAMPLES_DATE]
    checked = call("check_invoice", **invoice_arguments("clean")).structured_content
    assert checked["processing_date"] == "2031-05-06"


ATTACHED = {"download_url": "https://files.oaiusercontent.com/x?sig=secret", "file_id": "file_1"}


def test_an_attached_pdf_is_read_by_the_agent(page, monkeypatch):
    monkeypatch.setattr(mcp_server, "fetch_pdf", lambda url, _: b"%PDF-" + url[-6:].encode())
    result = call("scan_document", file=ATTACHED).structured_content
    assert page["sources"] == [b"%PDF-secret"]
    assert result["outcome"] == "rejected"
    assert result["extracted"]["total"] == by_case("wrong_vat")["fields"]["total"]["value"]
    assert page["states"][-1] == ("newcode234", "done", "document")
    page["decision"], page["reason"] = None, "The document could not be read: blurred."
    failed = call("scan_document", file=ATTACHED)
    assert failed.is_error and "could not read" in failed.content[0].text


def test_a_file_from_elsewhere_is_refused_with_another_way(page):
    result = call("scan_document", file=ATTACHED | {"download_url": "https://evil.example/a.pdf"})
    assert result.is_error and "open_upload_page" in result.content[0].text
    assert page["sources"] == []


def test_chatgpt_accepts_the_shape_of_the_file():
    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    tool = next(t for t in anyio.run(run) if t.name == "scan_document")
    assert tool.meta["openai/fileParams"] == ["file"]
    assert "file" in tool.input_schema["required"]
    shape = tool.input_schema["$defs"]["AttachedFile"]
    assert set(shape["properties"]) == {"download_url", "file_id", "mime_type", "file_name"}
    assert set(shape["required"]) == {"download_url", "file_id"}


def test_a_document_is_sent_by_link_and_its_result_comes_back(page, monkeypatch):
    link = call("open_upload_page", language="he").structured_content
    assert link["upload_page"] == "https://site.example/he/document-intake#upload-newcode234"
    result = Result("id", "rejected", "VAT.", decision=page["decision"])
    result.invoice = invoice_from(by_case("scan_field_lost"))
    states = [
        {"state": "waiting"},
        {"state": "running"},
        {"state": "done", "run": describe(result)},
        {"state": "error", "reason": "unreadable"},
    ]
    monkeypatch.setattr(live_page, "read", lambda code: states.pop(0))
    monkeypatch.setattr(mcp_server.time, "sleep", lambda _: None)
    waiting = call("get_scan_result", code=link["code"]).structured_content
    assert (waiting["state"], waiting["decision"]) == ("waiting", None)
    done = call("get_scan_result", code=" NEWCODE234 ").structured_content
    assert done["decision"]["extracted"]["total"] == "(unreadable)"
    assert done["decision"]["extracted"]["supplier_name"] == result.invoice.supplier_name.value
    assert (done["decision"]["outcome"], done["decision"]["section_id"]) == ("rejected", "AP-05 §1")
    assert done["decision"]["live_page"].endswith("#run-newcode234")
    failed = call("get_scan_result", code=link["code"])
    assert failed.is_error and "could not read" in failed.content[0].text


@pytest.mark.parametrize(("status", "text"), [(404, "expired"), (503, "cannot be read right now")])
def test_a_scan_result_that_cannot_be_fetched_is_an_error(status, text, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://site.example")
    answer = httpx2.Response(status, request=httpx2.Request("GET", "https://site.example"))
    monkeypatch.setattr(live_page, "_send", lambda *_, **__: answer)
    result = call("get_scan_result", code="abc")
    assert result.is_error and text in result.content[0].text


def test_a_sample_goes_to_the_page_that_is_open(page):
    result = call("submit_sample_invoice", sample_id="invoice-008", live_code=" OPENCODE23 ")
    assert result.structured_content["live_page"].endswith("#run-opencode23")
    assert page["states"][-1] == ("opencode23", "done", "invoice-008")
    assert page["sources"][0].startswith(b"%PDF-")


def test_nothing_runs_for_an_unknown_code_or_sample(page):
    assert call("submit_sample_invoice", sample_id="invoice-008", live_code="wrong").is_error
    assert call("submit_sample_invoice", sample_id="../registers/suppliers").is_error
    assert page["sources"] == []


@pytest.mark.parametrize(
    ("status", "state", "unknown"),
    [
        (404, "running", True),
        (400, "running", True),  # The website's answer to a code of the wrong shape.
        (400, "done", False),  # The report was refused, but the decision must still arrive.
        (503, "running", False),
    ],
)
def test_a_wrong_code_is_told_apart_from_a_website_problem(status, state, unknown, monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://site.example")
    answer = httpx2.Response(status, request=httpx2.Request("PUT", "https://site.example"))
    monkeypatch.setattr(live_page, "_send", lambda *_: answer)
    if unknown:
        with pytest.raises(live_page.UnknownCode):
            live_page.show("abc", {"state": state})
    else:
        assert live_page.show("abc", {"state": state}) is False


def test_a_busy_ai_is_an_error_and_not_a_decision(page):
    page["decision"] = None
    result = call("submit_sample_invoice", sample_id="invoice-008")
    assert result.is_error and "nothing was decided" in result.content[0].text
    assert page["states"][-1][1] == "error"


def test_without_a_website_the_decision_still_arrives(page, monkeypatch):
    monkeypatch.setattr(live_page, "open_page", lambda: None)
    result = call("submit_sample_invoice", sample_id="invoice-008").structured_content
    assert (result["outcome"], result["live_page"]) == ("rejected", None)
