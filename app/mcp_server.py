"""An MCP server that lets an AI assistant ask about policies, invoices and past decisions.

Every tool only reads. There is deliberately no tool to approve, reject or post an invoice: those
stay behind the pipeline and its checks, whatever a conversation asks for.

Run (stdio): uv run --env-file .env python -m app.mcp_server
The API also serves it at /mcp, open to anyone. There it shows only decisions about the published
samples, and limits the searches, because each one uses the free Gemini quota.
"""

import hashlib
import hmac
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette

from app.decision.facts import compute_facts
from app.decision.registers import load_registers
from app.gemini import create_client
from app.models.invoice import Invoice, LineItem
from app.rag.store import retrieve

REGISTERS = load_registers(Path(__file__).parent.parent / "data/registers")
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

SEARCHES_PER_VISITOR = 20  # A day.
SEARCHES_IN_TOTAL = 200
LARGEST_AMOUNT = 10**12
SEARCHES = """
CREATE TABLE IF NOT EXISTS mcp_searches (
    day date NOT NULL,
    visitor text NOT NULL,
    count integer NOT NULL,
    PRIMARY KEY (day, visitor)
)
"""

server = MCPServer(
    name="document-intake",
    instructions=(
        "Read-only access to an accounts payable agent: search its policies, check the facts of an "
        "invoice, and look up what was decided and why. It cannot approve, reject or post an "
        "invoice. Quote policy text exactly and name its section."
    ),
    log_level="WARNING",
)


class PolicySection(BaseModel):
    section_id: str
    title: str
    text: str
    similarity: float | None = None


class InvoiceCheck(BaseModel):
    problems: list[str]
    in_order: list[str]
    registered_supplier_name: str | None
    purchase_order_covers: str | None
    note: str


class DecidedInvoice(BaseModel):
    correlation_id: str
    invoice_number: str | None
    status: Literal["posted", "rejected", "human_review"]
    reason: str
    section_id: str | None
    document_number: str | None


def _connect() -> psycopg.Connection:
    # Read-only at the database too, not only by the choice of tools.
    return psycopg.connect(
        os.environ["DATABASE_URL"],
        connect_timeout=3,
        options="-c default_transaction_read_only=on",
    )


def _visitor(ctx: Context) -> str | None:
    """Who is asking over HTTP, as a keyed hash of the address; None for a local assistant."""
    request = ctx.request_context.request
    if request is None:
        return None
    # Vercel sets x-real-ip itself, so a visitor cannot choose it.
    address = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    key = os.environ.get("INTAKE_API_KEY", "").encode()
    return hmac.new(key, address.encode(), hashlib.sha256).hexdigest()[:16]


def _count_search(visitor: str) -> None:
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=3) as conn:
        conn.execute("DELETE FROM mcp_searches WHERE day < current_date")
        own = conn.execute(
            """
            INSERT INTO mcp_searches VALUES (current_date, %s, 1)
            ON CONFLICT (day, visitor) DO UPDATE SET count = mcp_searches.count + 1
            RETURNING count
            """,
            [visitor],
        ).fetchone()[0]
        # Refused attempts do not count towards the total, so one visitor cannot use it all up.
        total = conn.execute(
            "SELECT sum(least(count, %s)) FROM mcp_searches", [SEARCHES_PER_VISITOR]
        ).fetchone()[0]
    if own > SEARCHES_PER_VISITOR or total > SEARCHES_IN_TOTAL:
        raise ToolError(
            "Today's searches on this public demo are used up. The other tools still work, and "
            "get_policy_section reads any section by its ID."
        )


def _today() -> date:
    fixed = os.environ.get("PROCESSING_DATE")
    return date.fromisoformat(fixed) if fixed else date.today()


@server.tool(annotations=READ_ONLY)
def search_policies(
    question: Annotated[str, Field(min_length=3, max_length=500)],
    ctx: Context,
) -> list[PolicySection]:
    """Find the accounts payable policy sections closest in meaning to a question.

    Returns up to 5 sections, best first. The search always looks for the nearest text, so a
    result can be about something else. Read each section and say so when none answers the
    question.
    """
    if visitor := _visitor(ctx):
        _count_search(visitor)
    with _connect() as conn:
        matches = retrieve(conn, create_client(attempts=3), [question], _today())
    return [
        PolicySection(
            section_id=m.section_id, title=m.title, text=m.text, similarity=round(m.similarity, 3)
        )
        for m in matches
    ]


@server.tool(annotations=READ_ONLY)
def get_policy_section(
    section_id: Annotated[str, Field(description="For example: AP-04 §4.1")],
) -> PolicySection:
    """Read one policy section in full."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT section_id, title, body FROM policy_sections WHERE section_id = %s",
            [section_id],
        ).fetchone()
    if row is None:
        raise ToolError(f"There is no policy section {section_id}.")
    return PolicySection(section_id=row[0], title=row[1], text=row[2])


@server.tool(annotations=READ_ONLY)
def check_invoice(
    supplier_name: str,
    line_items: list[LineItem],
    subtotal: Decimal,
    vat: Decimal,
    total: Decimal,
    supplier_id: str | None = None,
    invoice_number: str | None = None,
    invoice_date: date | None = None,
    due_date: date | None = None,
    po_number: str | None = None,
    currency: str = "ILS",
) -> InvoiceCheck:
    """Check an invoice against the supplier, purchase order and history registers.

    Leave out what the invoice does not show. This reports facts and does not decide.
    """
    values = {k: v for k, v in locals().items() if k in Invoice.model_fields}
    amounts = [subtotal, vat, total]
    amounts += [n for item in line_items for n in (item.quantity, item.unit_price, item.line_total)]
    # Printing a number like 1E+9999999 in full would take all the memory.
    if not all(-LARGEST_AMOUNT <= amount <= LARGEST_AMOUNT for amount in amounts):
        raise ToolError("An amount is too large.")
    invoice = Invoice(
        **{
            name: {
                "value": value,
                "status": "absent" if value is None else "read",
                "confidence": 1.0,
            }
            for name, value in values.items()
        }
    )
    facts = compute_facts(invoice, REGISTERS, _today())
    return InvoiceCheck(
        problems=[p.text for p in facts.problems],
        in_order=facts.observations,
        registered_supplier_name=facts.supplier.name if facts.supplier else None,
        purchase_order_covers=facts.order.description if facts.order else None,
        note=(
            "Not checked here: whether the billed items are what the order covers, and whether two "
            "different supplier names mean the same company."
        ),
    )


@server.tool(annotations=READ_ONLY)
def list_decisions(
    ctx: Context,
    status: Literal["posted", "rejected", "human_review"] = "human_review",
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
) -> list[DecidedInvoice]:
    """List processed invoices, newest first, with the reason for each decision.

    The status human_review is the queue that waits for a person.
    """
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT correlation_id, invoice #>> '{invoice_number,value}', status, reason,
                   section_id, document_number
            FROM processed_invoices WHERE status = %s AND (is_sample OR %s)
            ORDER BY processed_at DESC, correlation_id LIMIT %s
            """,
            [status, _visitor(ctx) is None, limit],
        ).fetchall()
    names = list(DecidedInvoice.model_fields)
    return [DecidedInvoice(**dict(zip(names, row, strict=True))) for row in rows]


def public_app() -> Starlette:
    """The server over HTTP at /mcp, without sessions, so that any instance can answer."""
    return server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=16 * 1024,
        # The check guards private servers on a developer's machine. This one is public on purpose.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )


if __name__ == "__main__":
    server.run()
