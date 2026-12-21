import os

import anyio
import psycopg
import pytest
from mcp import Client

from app import mcp_server
from app.mcp_server import server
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
