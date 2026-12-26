"""An MCP server that lets an AI assistant ask about policies, invoices and past decisions.

An assistant can also submit an invoice. It cannot choose the outcome: there is deliberately no tool
to approve, reject or post, and a submitted invoice goes through the whole pipeline and its checks,
whatever a conversation asks for. Every other tool only reads.

Run (stdio): uv run --env-file .env python -m app.mcp_server
The API also serves it at /mcp, open to anyone. There it shows only decisions about the published
samples, and limits the searches, because each one uses the free Gemini quota.
"""

import hashlib
import hmac
import json
import os
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

import httpx2
import psycopg
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from starlette.applications import Starlette

from app import live_page
from app.api.invoices import MAX_PDF_BYTES, describe, get_pipeline
from app.attachments import AttachmentError, fetch_pdf
from app.decision.facts import compute_facts
from app.decision.registers import PastInvoice, PurchaseOrder, load_registers
from app.gemini import create_client
from app.models.invoice import Invoice, LineItem
from app.rag.store import retrieve
from app.today import SAMPLES_DATE, today

DATA = Path(__file__).parent.parent / "data"
REGISTERS = load_registers(DATA / "registers")
SAMPLES = {path.stem: json.loads(path.read_text()) for path in sorted(DATA.glob("samples/*.json"))}
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
SUBMITS = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)

SEARCHES_PER_VISITOR = 20  # A day.
SEARCHES_IN_TOTAL = 200
LARGEST_AMOUNT = 10**12
SCAN_WAIT_SECONDS = 40  # The host stops a request after 60.
SCAN_ERRORS = {
    "unreadable": "The agent could not read this document. Try another PDF.",
    "noPdf": "What arrived was not a PDF. Try another file.",
    "busy": "The AI service is busy, so nothing was decided. Try again later.",
}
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
        "An accounts payable agent: search its policies, look up suppliers and purchase orders, "
        "check or submit an invoice, and see what was decided and why. You can submit an invoice, "
        "but only the agent decides about it. Use synthetic invoices only. When "
        "the user has a PDF, use scan_document, so that the agent reads it itself. When a tool "
        "returns live_page or upload_page, show that link to the user. When an invoice is rejected "
        "as future-dated, tell the user which processing_date it was checked against. Quote policy "
        "text exactly and name its section."
    ),
    log_level="WARNING",
)


Text = Annotated[str, Field(max_length=120)]
Items = Annotated[list[LineItem], Field(max_length=20)]
LiveCode = Annotated[
    str | None,
    Field(
        description="A code the user copied from the demo page, to show the run on their open page"
    ),
]
Language = Annotated[
    Literal["en", "he"], Field(description="The language of the live page: the user's language")
]


ProcessingDate = Annotated[
    date,
    Field(
        description="The day that counted as today. The published samples have fixed dates, so "
        "they keep a fixed day; every other invoice is judged on the real day"
    ),
]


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
    processing_date: ProcessingDate
    note: str


class DecidedInvoice(BaseModel):
    correlation_id: str
    invoice_number: str | None
    status: Literal["posted", "rejected", "human_review"]
    reason: str
    section_id: str | None
    document_number: str | None


class Decided(BaseModel):
    outcome: Literal["posted", "rejected", "human_review"]
    reason: str
    section_id: str | None
    quote: str | None
    extracted: dict = Field(description="The invoice, as the agent read it or was given it")
    problems: list[str]
    in_order: list[str]
    document_number: str | None
    processing_date: ProcessingDate
    live_page: str | None = Field(description="Shows the whole run, for one hour")


class AttachedFile(BaseModel):
    """The shape in which ChatGPT hands over an attachment. It checks that these fields exist."""

    download_url: str
    file_id: str
    mime_type: str = ""
    file_name: str = ""


class ScanLink(BaseModel):
    upload_page: str = Field(description="Give this link to the user. It works for an hour")
    code: str = Field(description="For get_scan_result")


class ScanResult(BaseModel):
    state: Literal["waiting", "running", "done"]
    decision: Decided | None = None


class SampleInvoice(BaseModel):
    sample_id: str
    shows: str
    supplier_name: str | None
    invoice_number: str | None
    invoice_date: str | None
    po_number: str | None
    total: str | None
    currency: str | None
    scanned: bool


class SupplierRecord(BaseModel):
    supplier_id: str
    name: str
    status: Literal["active", "blocked"]
    purchase_orders: list[PurchaseOrder]
    past_invoices: list[PastInvoice]


class PurchaseOrderRecord(PurchaseOrder):
    supplier_name: str | None


class ExplainedDecision(DecidedInvoice):
    quote: str | None
    problems: list[str]
    in_order: list[str]
    invoice: dict | None
    note: str


class RuleCount(BaseModel):
    section_id: str
    runs: int


class DecisionSummary(BaseModel):
    runs: int
    different_invoices: int
    posted: int
    rejected: int
    human_review: int
    by_rule: list[RuleCount]
    note: str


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


def _as_invoice(values: dict) -> Invoice:
    """An invoice as the assistant gave it. What it left out counts as missing on the document."""
    blank = [name for name, value in values.items() if isinstance(value, str) and not value.strip()]
    values = values | dict.fromkeys(blank)
    amounts = [values["subtotal"], values["vat"], values["total"]]
    for item in values["line_items"]:
        amounts += [item.quantity, item.unit_price, item.line_total]
    # Printing a number like 1E+9999999 in full would take all the memory.
    if not all(-LARGEST_AMOUNT <= amount <= LARGEST_AMOUNT for amount in amounts):
        raise ToolError("An amount is too large.")
    return Invoice(
        **{
            name: {
                "value": value,
                "status": "absent" if value is None else "read",
                "confidence": 1.0,
            }
            for name, value in values.items()
        }
    )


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
        matches = retrieve(conn, create_client(attempts=3), [question], today())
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
    invoice = _as_invoice({k: v for k, v in locals().items() if k in Invoice.model_fields})
    facts = compute_facts(invoice, REGISTERS, today())
    return InvoiceCheck(
        problems=[p.text for p in facts.problems],
        in_order=facts.observations,
        registered_supplier_name=facts.supplier.name if facts.supplier else None,
        purchase_order_covers=facts.order.description if facts.order else None,
        processing_date=today(),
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


@server.tool(annotations=READ_ONLY)
def explain_decision(correlation_id: str, ctx: Context) -> ExplainedDecision:
    """Everything behind one decision: the invoice, the checks, the rule and the quote.

    Take the correlation_id from list_decisions.
    """
    names = list(DecidedInvoice.model_fields)
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT correlation_id, invoice #>> '{invoice_number,value}', status, reason,
                   section_id, document_number, quote, invoice, is_sample
            FROM processed_invoices WHERE correlation_id = %s AND (is_sample OR %s)
            """,
            [correlation_id, _visitor(ctx) is None],
        ).fetchone()
    if row is None:
        raise ToolError(f"There is no decision {correlation_id}.")
    *decided, quote, invoice, is_sample = row
    day = SAMPLES_DATE if is_sample else today()
    facts = compute_facts(Invoice.model_validate(invoice), REGISTERS, day) if invoice else None
    return ExplainedDecision(
        **dict(zip(names, decided, strict=True)),
        quote=quote,
        problems=[p.text for p in facts.problems] if facts else [],
        in_order=facts.observations if facts else [],
        invoice={name: field["value"] for name, field in invoice.items()} if invoice else None,
        note=(
            "The problems and in_order lists were checked again now, against today's registers. "
            "A missing quote was not kept: get_policy_section reads the rule."
        ),
    )


@server.tool(annotations=READ_ONLY)
def summarize_decisions(ctx: Context) -> DecisionSummary:
    """Count the decisions by outcome and by the policy section behind them."""
    everything = _visitor(ctx) is None
    with _connect() as conn:
        outcomes = conn.execute(
            """
            SELECT count(*), count(DISTINCT invoice #>> '{invoice_number,value}'),
                   count(*) FILTER (WHERE status = 'posted'),
                   count(*) FILTER (WHERE status = 'rejected'),
                   count(*) FILTER (WHERE status = 'human_review')
            FROM processed_invoices WHERE is_sample OR %s
            """,
            [everything],
        ).fetchone()
        rules = conn.execute(
            """
            SELECT section_id, count(*) FROM processed_invoices
            WHERE section_id IS NOT NULL AND (is_sample OR %s)
            GROUP BY section_id ORDER BY count(*) DESC, section_id
            """,
            [everything],
        ).fetchall()
    names = ["runs", "different_invoices", "posted", "rejected", "human_review"]
    return DecisionSummary(
        **dict(zip(names, outcomes, strict=True)),
        by_rule=[RuleCount(section_id=section, runs=count) for section, count in rules],
        note="These count runs. An invoice that was run several times is counted each time.",
    )


@server.tool(annotations=READ_ONLY)
def find_supplier(
    query: Annotated[str, Field(min_length=2, max_length=120, description="A name or an ID")],
) -> list[SupplierRecord]:
    """Look up suppliers by name or ID, with their purchase orders and past invoices."""
    text = query.strip().casefold()
    found = [s for s in REGISTERS.suppliers if text in s.name.casefold() or text == s.supplier_id]
    if not text or not found:
        raise ToolError(f"No supplier in the register matches {query!r}.")
    return [
        SupplierRecord(
            **supplier.model_dump(),
            purchase_orders=[
                o for o in REGISTERS.purchase_orders if o.supplier_id == supplier.supplier_id
            ],
            past_invoices=[
                i for i in REGISTERS.invoice_history if i.supplier_id == supplier.supplier_id
            ],
        )
        for supplier in found
    ]


@server.tool(annotations=READ_ONLY)
def get_purchase_order(
    po_number: Annotated[str, Field(max_length=120, description="For example: PO-70113")],
) -> PurchaseOrderRecord:
    """Read one purchase order: what it covers, its supplier, and how much is left on it."""
    wanted = po_number.strip().upper()
    order = next((o for o in REGISTERS.purchase_orders if o.po_number == wanted), None)
    if order is None:
        raise ToolError(f"There is no purchase order {po_number}.")
    supplier = next((s for s in REGISTERS.suppliers if s.supplier_id == order.supplier_id), None)
    return PurchaseOrderRecord(
        **order.model_dump(), supplier_name=supplier.name if supplier else None
    )


@server.tool(annotations=READ_ONLY)
def list_sample_invoices(
    search: Annotated[
        str, Field(max_length=120, description="Part of a case or supplier, such as vat")
    ] = "",
) -> list[SampleInvoice]:
    """List the synthetic invoices that submit_sample_invoice can run, and what each one shows."""
    text = search.strip().casefold().replace(" ", "_")
    rows = []
    for sample_id, sample in SAMPLES.items():
        values = {name: field["value"] for name, field in sample["fields"].items()}
        supplier = (values["supplier_name"] or "").casefold().replace(" ", "_")
        if text in sample["case"] or text in supplier:
            shown = {name: values[name] for name in SampleInvoice.model_fields if name in values}
            rows.append(
                SampleInvoice(
                    sample_id=sample_id,
                    shows=sample["case"].replace("_", " "),
                    scanned=sample["scanned"],
                    **shown,
                )
            )
    return rows


@server.tool(annotations=SUBMITS)
def submit_sample_invoice(
    sample_id: Annotated[str, Field(description="For example: invoice-008")],
    live_code: LiveCode = None,
    language: Language = "en",
) -> Decided:
    """Send one of the synthetic sample PDFs through the whole agent, live. Takes up to a minute.

    The agent reads the PDF, finds the policy, decides, and posts to a mock ERP if it approves.
    Show the user the link in live_page.
    """
    if sample_id not in SAMPLES:
        raise ToolError(f"There is no sample {sample_id}. list_sample_invoices shows them all.")
    pdf = (DATA / "samples" / f"{sample_id}.pdf").read_bytes()
    return _submit(pdf, sample_id, live_code, language, SAMPLES_DATE)


@server.tool(annotations=SUBMITS)
def submit_invoice(
    supplier_name: Text,
    line_items: Items,
    subtotal: Decimal,
    vat: Decimal,
    total: Decimal,
    supplier_id: Text | None = None,
    invoice_number: Text | None = None,
    invoice_date: date | None = None,
    due_date: date | None = None,
    po_number: Text | None = None,
    currency: Text = "ILS",
    live_code: LiveCode = None,
    language: Language = "en",
) -> Decided:
    """Send an invoice through the agent as values, live. Takes up to a minute.

    Synthetic invoices only, never a real one: the demo runs on a free AI tier. The agent sees only
    the values; to have it read a PDF, use scan_document. If you copy the values from a file, copy
    them exactly. Leave out what the invoice does not show, and never guess or correct a value.
    The agent finds the policy, decides, and posts to a mock ERP if it approves. Show the user the
    link in live_page.
    """
    invoice = _as_invoice({k: v for k, v in locals().items() if k in Invoice.model_fields})
    return _submit(invoice, "fields", live_code, language, today())


@server.tool(annotations=SUBMITS, meta={"openai/fileParams": ["file"]})
def scan_document(
    file: AttachedFile, live_code: LiveCode = None, language: Language = "en"
) -> Decided:
    """Send an invoice PDF that the user attached to this chat, digital or scanned, to the agent.

    The agent reads the document itself, then checks and decides. Takes up to a minute. Made-up
    invoices only, never a real one. This works in ChatGPT, which fills in the file by itself. When
    you cannot hand over the attachment, never invent a file: call open_upload_page.
    """
    try:
        pdf = fetch_pdf(file.download_url, MAX_PDF_BYTES)
    except AttachmentError as error:
        raise ToolError(f"{error} open_upload_page gives the user another way.") from None
    return _submit(pdf, "document", live_code, language, today())


@server.tool(annotations=SUBMITS)
def open_upload_page(language: Language = "en") -> ScanLink:
    """A personal page where the user drops an invoice PDF, for a chat that cannot hand over files.

    Use it when scan_document cannot take the attachment, as in Claude. Give the user the link in
    upload_page and tell them to use a made-up invoice, never a real one. When they say that they
    uploaded it, call get_scan_result with the code.
    """
    code = live_page.open_page()
    if code is None:
        raise ToolError("The upload page is not available now. Try again later.")
    return ScanLink(upload_page=live_page.address(code, language, "upload"), code=code)


@server.tool(annotations=READ_ONLY)
def get_scan_result(
    code: Annotated[str, Field(max_length=20, description="The code from open_upload_page")],
    language: Language = "en",
) -> ScanResult:
    """What the agent read in the PDF the user uploaded, and what it decided.

    Waits for a run that is under way. The state waiting means that no PDF has arrived yet.
    """
    code = code.strip().lower()
    deadline = time.monotonic() + SCAN_WAIT_SECONDS
    try:
        seen = live_page.read(code)
        while seen["state"] == "running" and time.monotonic() < deadline:
            time.sleep(3)
            seen = live_page.read(code)
    except live_page.UnknownCode:
        raise ToolError(
            "This code is unknown or has expired. Start again with open_upload_page."
        ) from None
    except httpx2.HTTPError:
        raise ToolError("The result cannot be read right now. Try again in a moment.") from None
    if seen["state"] == "error":
        raise ToolError(SCAN_ERRORS.get(seen["reason"], SCAN_ERRORS["busy"]))
    if seen["state"] != "done":
        return ScanResult(state=seen["state"])
    return ScanResult(
        state="done",
        decision=_decided(seen["run"], today(), live_page.address(code, language)),
    )


def _submit(
    source: bytes | Invoice, origin: str, live_code: str | None, language: str, day: date
) -> Decided:
    code = live_code.strip().lower() if live_code else live_page.open_page()
    try:
        on_page = code is not None and live_page.show(code, {"state": "running"})
        # Nothing is kept here: strangers can read the list of decisions.
        run = describe(get_pipeline().process(source, "nothing", day))
        if run["decision"] is None:
            # The pipeline hands an invoice to a person when the AI is unavailable. Right in a
            # company, but here it would look like a decision about this invoice.
            unreadable = run["reason"].startswith("The document could not be read")
            problem = "unreadable" if unreadable else "busy"
            if on_page:
                live_page.show(code, {"state": "error", "reason": problem})
            raise ToolError(SCAN_ERRORS[problem])
        if on_page:
            on_page = live_page.show(code, {"state": "done", "run": run, "origin": origin})
    except live_page.UnknownCode:
        raise ToolError(
            "This live code is unknown or has expired. Ask the user for a new one from the demo "
            "page, or submit without a code."
        ) from None
    return _decided(run, day, live_page.address(code, language) if on_page else None)


def _decided(run: dict, day: date, link: str | None) -> Decided:
    problems = run["problem_count"]
    return Decided(
        outcome=run["status"],
        reason=run["reason"],
        section_id=run["decision"]["section_id"],
        quote=run["decision"]["quote"],
        extracted={
            name: field["value"] if field["status"] == "read" else f"({field['status']})"
            for name, field in run["invoice"].items()
        },
        problems=run["checked_facts"][:problems],
        in_order=run["checked_facts"][problems:],
        document_number=run["document_number"],
        processing_date=day,
        live_page=link,
    )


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
    os.environ.setdefault("ERP_URL", "mock")
    server.run()
