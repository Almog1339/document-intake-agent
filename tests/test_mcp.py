import os

import anyio
import psycopg
import pytest
from fastapi.testclient import TestClient
from mcp import Client

from app import mcp_server
from app.mcp_server import SEARCHES, public_app, server
from app.pipeline import TABLE
from app.rag.store import TABLE as POLICY_TABLE
from app.rag.store import Match
from tests.helpers import by_case


def call(name, **arguments):
    async def run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments)

    return anyio.run(run)


def invoice_arguments(case):
    fields = by_case(case)["fields"]
    return {name: field["value"] for name, field in fields.items() if field["value"] is not None}


def test_every_tool_is_marked_read_only_and_none_can_act():
    async def run():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    tools = anyio.run(run)
    assert {t.name for t in tools} == {
        "search_policies",
        "get_policy_section",
        "check_invoice",
        "list_decisions",
    }
    assert all(t.annotations.read_only_hint for t in tools)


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
    monkeypatch.setenv("PROCESSING_DATE", "2026-12-01")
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
    monkeypatch.setenv("PROCESSING_DATE", "2026-12-01")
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
