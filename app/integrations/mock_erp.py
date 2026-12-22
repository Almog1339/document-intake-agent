"""A stand-in for the ERP's invoice API, with failures that can be switched on.

Run: uvicorn app.integrations.mock_erp:app --port 8001
Or set ERP_URL=mock to run it inside the API's own process, as the public demo does.
"""

import itertools
import os
import time
from decimal import Decimal
from threading import Lock
from typing import Annotated, Literal

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel

SLOW_REPLY_SECONDS = 30

# error_500: fails before saving. timeout: too slow to answer, nothing saved.
# lost_reply: saves the invoice and then fails, so the caller cannot know that it worked.
Fault = Literal["error_500", "timeout", "lost_reply"]


class ErpInvoice(BaseModel):
    supplier_id: str
    invoice_number: str
    invoice_date: str
    due_date: str | None
    currency: str
    subtotal: Decimal
    vat: Decimal
    total: Decimal
    po_number: str | None
    approved_under: str


class Simulation(BaseModel):
    fail_next: list[Fault] = []
    blocked_suppliers: list[str] = []


def create_app(keep_seconds: float | None = None) -> FastAPI:
    """With keep_seconds, old invoices are forgotten, so a public demo can post a sample again."""
    app = FastAPI(title="Mock ERP")
    lock = Lock()
    simulation = Simulation()
    # shortcut: kept in memory and lost on restart, fine for a mock with one process.
    posted: dict[str, tuple[ErpInvoice, str]] = {}  # Idempotency key -> invoice, document number.
    posted_at: dict[str, float] = {}
    numbers = itertools.count(5100000001)

    @app.put("/simulation")
    def simulate(new: Simulation) -> Simulation:
        """Choose how the next requests fail and which suppliers the ERP has blocked."""
        nonlocal simulation
        simulation = new
        return simulation

    @app.post("/invoices", status_code=201)
    def post_invoice(invoice: ErpInvoice, idempotency_key: Annotated[str, Header()]):
        with lock:
            fault = simulation.fail_next.pop(0) if simulation.fail_next else None
        if fault == "error_500":
            return _error(500, "INTERNAL_ERROR", "The ERP failed to process the request.")
        if fault == "timeout":
            time.sleep(SLOW_REPLY_SECONDS)
            return _error(503, "UNAVAILABLE", "The ERP took too long.")

        with lock:
            if keep_seconds is not None:
                for key in [k for k, t in posted_at.items() if time.time() - t > keep_seconds]:
                    del posted[key], posted_at[key]
            if idempotency_key in posted:
                earlier, document_number = posted[idempotency_key]
                if earlier != invoice:
                    return _error(
                        422, "KEY_REUSED", "This idempotency key belongs to another invoice."
                    )
            elif invoice.supplier_id in simulation.blocked_suppliers:
                return _error(
                    422, "SUPPLIER_BLOCKED", f"Supplier {invoice.supplier_id} is blocked."
                )
            elif any(
                (p.supplier_id, p.invoice_number) == (invoice.supplier_id, invoice.invoice_number)
                for p, _ in posted.values()
            ):
                return _error(
                    409, "DUPLICATE_INVOICE", f"Invoice {invoice.invoice_number} already exists."
                )
            else:
                document_number = f"ERP-{next(numbers)}"
                posted[idempotency_key] = (invoice, document_number)
                posted_at[idempotency_key] = time.time()
        if fault == "lost_reply":
            return _error(503, "UNAVAILABLE", "The connection to the ERP was lost.")
        return {"document_number": document_number}

    @app.get("/invoices")
    def list_invoices() -> list[dict]:
        with lock:
            return [
                {"document_number": number, "invoice_number": invoice.invoice_number}
                for invoice, number in posted.values()
            ]

    return app


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status)


_keep = os.environ.get("MOCK_ERP_KEEP_SECONDS")
app = create_app(float(_keep) if _keep else None)
