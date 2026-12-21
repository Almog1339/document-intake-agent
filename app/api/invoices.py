import os
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Annotated

import httpx2
from fastapi import APIRouter, Body, Depends, HTTPException

from app.decision.registers import load_registers
from app.gemini import create_client
from app.integrations.erp import TIMEOUT_SECONDS, ErpClient
from app.pipeline import Pipeline

MAX_PDF_BYTES = 5 * 1024 * 1024
REGISTERS = Path(__file__).parent.parent.parent / "data/registers"

router = APIRouter()


@lru_cache
def get_pipeline() -> Pipeline:
    fixed_date = os.environ.get("PROCESSING_DATE")
    return Pipeline(
        # Someone is waiting: about 15 seconds of retries, where a batch run can afford minutes.
        gemini=create_client(attempts=3),
        erp=ErpClient(httpx2.Client(base_url=os.environ["ERP_URL"], timeout=TIMEOUT_SECONDS)),
        registers=load_registers(REGISTERS),
        database_url=os.environ["DATABASE_URL"],
        # The synthetic registers belong to a fixed date; real use would leave this unset.
        processing_date=date.fromisoformat(fixed_date) if fixed_date else date.today(),
    )


@router.post("/invoices")
def process_invoice(
    pdf: Annotated[bytes, Body(media_type="application/pdf")],
    pipeline: Annotated[Pipeline, Depends(get_pipeline)],
) -> dict:
    if len(pdf) > MAX_PDF_BYTES:
        raise HTTPException(413, "The file is larger than 5 MB.")
    result = pipeline.process(pdf)
    decision = result.decision
    return {
        "correlation_id": result.correlation_id,
        "status": result.status,
        "reason": result.reason,
        "document_number": result.document_number,
        "invoice": result.invoice.model_dump(mode="json") if result.invoice else None,
        "checked_facts": result.facts.statements() if result.facts else [],
        "retrieved_sections": [
            {"section_id": s.section_id, "title": s.title, "similarity": round(s.similarity, 3)}
            for s in result.sections
        ],
        "decision": decision
        and {
            "decision": decision.decision,
            "section_id": decision.section_id,
            "quote": decision.quote,
        },
    }
