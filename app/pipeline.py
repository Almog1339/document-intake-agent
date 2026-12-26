import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

import psycopg
from google import genai
from psycopg.types.json import Jsonb

from app.decision.decide import Decision, decide
from app.decision.facts import Facts, compute_facts
from app.decision.registers import Registers
from app.extraction.extract import ExtractionError, extract
from app.integrations.erp import ErpClient, ErpError
from app.logs import correlation_id
from app.models.invoice import KEY_FIELDS, Invoice
from app.rag.query import policy_queries
from app.rag.store import Match, retrieve

logger = logging.getLogger(__name__)

TABLE = """
CREATE TABLE IF NOT EXISTS processed_invoices (
    correlation_id text PRIMARY KEY,
    processed_at timestamptz NOT NULL DEFAULT now(),
    status text NOT NULL,
    reason text NOT NULL,
    section_id text,
    document_number text,
    invoice jsonb
);
-- Only the published synthetic samples may be shown to strangers, by the public MCP server.
ALTER TABLE processed_invoices ADD COLUMN IF NOT EXISTS is_sample boolean NOT NULL DEFAULT false;
ALTER TABLE processed_invoices ADD COLUMN IF NOT EXISTS quote text;
"""

# What to keep of an invoice: a row for the queue, a row that anyone may see, or nothing at all.
Keep = Literal["private", "sample", "nothing"]

Status = Literal["posted", "rejected", "human_review"]


@dataclass
class Result:
    correlation_id: str
    status: Status = "human_review"
    reason: str = ""
    invoice: Invoice | None = None
    facts: Facts | None = None
    sections: list[Match] = field(default_factory=list)
    decision: Decision | None = None
    document_number: str | None = None
    erp_attempts: int | None = None


@dataclass(frozen=True)
class Pipeline:
    """Takes one invoice from PDF to a posted document, a rejection or the human queue."""

    gemini: genai.Client
    erp: ErpClient
    registers: Registers
    database_url: str
    processing_date: date | None  # None means the day on which each invoice is processed.

    def process(self, source: bytes | Invoice, keep: Keep = "private") -> Result:
        """Process a PDF, or an invoice whose fields are already known."""
        result = Result(correlation_id=str(uuid.uuid4()))
        token = correlation_id.set(result.correlation_id)
        try:
            size = len(source) if isinstance(source, bytes) else None
            logger.info("invoice_received", extra={"size_bytes": size})
            try:
                self._run(source, result)
            except ExtractionError as error:
                result.reason = f"The document could not be read: {error}."
            except ErpError as error:
                result.reason = f"Approved, but not posted. {error}"
            except Exception:
                # The last line of defence: whatever breaks, the invoice must reach a person.
                logger.exception("unexpected_failure")
                result.reason = "A technical failure stopped the processing."
            try:
                if keep != "nothing":
                    self._save(result, is_sample=keep == "sample")
            except psycopg.Error:
                # The invoice may already be in the ERP, so the caller must still get the result.
                logger.exception("save_failed")
            logger.info(
                "invoice_finished",
                extra={"status": result.status, "document_number": result.document_number},
            )
            return result
        finally:
            correlation_id.reset(token)

    def _run(self, source: bytes | Invoice, result: Result) -> None:
        today = self.processing_date or date.today()
        # Logs carry statuses, rule IDs and counts, not the invoice's contents. An error message
        # from the ERP can name the supplier ID or the invoice number.
        if isinstance(source, Invoice):
            result.invoice = source
        else:
            with _stage("extraction") as log:
                extraction = extract(source, self.gemini)
                result.invoice = extraction.invoice
                log["uncertain_fields"] = extraction.invoice.uncertain_key_fields()
                log["fields_read"] = sum(
                    getattr(extraction.invoice, name).status == "read" for name in KEY_FIELDS
                )
                log["tokens"] = extraction.input_tokens + extraction.output_tokens

        with _stage("retrieval") as log:
            result.facts = compute_facts(result.invoice, self.registers, today)
            queries = policy_queries(result.invoice, result.facts)
            with psycopg.connect(self.database_url, connect_timeout=3) as conn:
                result.sections = retrieve(conn, self.gemini, queries, today)
            log["problems_found"] = len(result.facts.problems)
            log["sections"] = [s.section_id for s in result.sections]

        with _stage("decision") as log:
            decision = decide(self.gemini, result.invoice, result.facts, result.sections, today)
            result.decision, result.reason = decision, decision.reason
            log["decision"] = decision.decision
            log["section_id"] = decision.section_id
            log["model_answer"] = decision.answer.decision if decision.answer else None
            log["override"] = decision.override
            log["tokens"] = decision.input_tokens + decision.output_tokens

        if decision.decision == "reject":
            result.status = "rejected"
        if decision.decision != "approve":
            return

        with _stage("integration") as log:
            posting = self.erp.post_invoice(
                erp_payload(result.invoice, decision.section_id), result.correlation_id
            )
            result.status = "posted"
            result.document_number = posting.document_number
            result.erp_attempts = posting.attempts
            log["document_number"] = posting.document_number
            log["attempts"] = posting.attempts

    def _save(self, result: Result, is_sample: bool = False) -> None:
        """Record the outcome. Rows with status human_review are the queue for a person."""
        with psycopg.connect(self.database_url, connect_timeout=3) as conn:
            conn.execute(TABLE)
            conn.execute(
                """
                INSERT INTO processed_invoices
                    (correlation_id, status, reason, section_id, document_number, invoice,
                     is_sample, quote)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    result.correlation_id,
                    result.status,
                    result.reason,
                    result.decision.section_id if result.decision else None,
                    result.document_number,
                    Jsonb(result.invoice.model_dump(mode="json")) if result.invoice else None,
                    is_sample,
                    result.decision.quote if result.decision else None,
                ],
            )


def erp_payload(invoice: Invoice, section_id: str) -> dict:
    values = invoice.model_dump(mode="json")
    names = "supplier_id invoice_number invoice_date due_date currency subtotal vat total po_number"
    return {name: values[name]["value"] for name in names.split()} | {"approved_under": section_id}


@contextmanager
def _stage(name: str) -> Iterator[dict]:
    """Log one line per stage, with its duration, whether it worked or not."""
    details: dict = {}
    started = time.perf_counter()
    try:
        yield details
    except Exception as error:
        details["error"] = f"{type(error).__name__}: {error}"
        logger.error(f"{name}_failed", extra=details | _seconds(started))
        raise
    logger.info(f"{name}_finished", extra=details | _seconds(started))


def _seconds(started: float) -> dict:
    return {"seconds": round(time.perf_counter() - started, 3)}
