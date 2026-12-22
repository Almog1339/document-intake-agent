import os
import secrets
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Annotated

import httpx2
from fastapi import APIRouter, Body, Depends, Header, HTTPException
from fastapi.testclient import TestClient

from app.decision.registers import load_registers
from app.gemini import create_client
from app.integrations.erp import TIMEOUT_SECONDS, ErpClient
from app.integrations.mock_erp import app as mock_erp
from app.models.invoice import Invoice
from app.pipeline import Keep, Pipeline, Result

MAX_PDF_BYTES = 5 * 1024 * 1024
REGISTERS = Path(__file__).parent.parent.parent / "data/registers"

router = APIRouter()


def connect_erp(url: str) -> httpx2.Client:
    """ERP_URL=mock runs the mock ERP in this process, for hosts that run a single app."""
    if url == "mock":
        # TestClient is the synchronous in-process client; nothing goes over the network.
        # shortcut: each instance has its own mock, so a duplicate can be missed between two of
        # them. Fine for a demo that forgets invoices after a minute.
        return TestClient(mock_erp, raise_server_exceptions=False)
    return httpx2.Client(base_url=url, timeout=TIMEOUT_SECONDS)


@lru_cache
def get_pipeline() -> Pipeline:
    fixed_date = os.environ.get("PROCESSING_DATE")
    return Pipeline(
        # Someone is waiting: about 15 seconds of retries, where a batch run can afford minutes.
        gemini=create_client(attempts=3),
        erp=ErpClient(connect_erp(os.environ["ERP_URL"])),
        registers=load_registers(REGISTERS),
        database_url=os.environ["DATABASE_URL"],
        # The synthetic registers belong to a fixed date; real use would leave this unset.
        processing_date=date.fromisoformat(fixed_date) if fixed_date else date.today(),
    )


def check_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    """Required whenever INTAKE_API_KEY is set, as it must be anywhere but on localhost."""
    expected = os.environ.get("INTAKE_API_KEY")
    if expected and not secrets.compare_digest((x_api_key or "").encode(), expected.encode()):
        raise HTTPException(401, "A valid X-Api-Key header is required.")


@router.post("/invoices", dependencies=[Depends(check_api_key)])
def process_invoice(
    pdf: Annotated[bytes, Body(media_type="application/pdf")],
    pipeline: Annotated[Pipeline, Depends(get_pipeline)],
    keep: Keep = "private",
) -> dict:
    if len(pdf) > MAX_PDF_BYTES:
        raise HTTPException(413, "The file is larger than 5 MB.")
    return describe(pipeline.process(pdf, keep))


@router.post("/invoices/fields", dependencies=[Depends(check_api_key)])
def process_fields(
    invoice: Invoice,
    pipeline: Annotated[Pipeline, Depends(get_pipeline)],
    keep: Keep = "private",
) -> dict:
    """Decide on an invoice given as fields, without a PDF. Used to try out edited samples."""
    return describe(pipeline.process(invoice, keep))


def describe(result: Result) -> dict:
    decision = result.decision
    return {
        "correlation_id": result.correlation_id,
        "status": result.status,
        "reason": result.reason,
        "document_number": result.document_number,
        "erp_attempts": result.erp_attempts,
        "invoice": result.invoice.model_dump(mode="json") if result.invoice else None,
        "checked_facts": result.facts.statements() if result.facts else [],
        # The first of the checked facts are the problems; the rest are in order.
        "problem_count": len(result.facts.problems) if result.facts else 0,
        "retrieved_sections": [
            {"section_id": s.section_id, "title": s.title, "similarity": round(s.similarity, 3)}
            for s in result.sections
        ],
        "decision": decision
        and {
            "decision": decision.decision,
            "section_id": decision.section_id,
            "quote": decision.quote,
            "override": decision.override,
        },
    }
