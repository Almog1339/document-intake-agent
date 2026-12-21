from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, TypeAdapter


class Supplier(BaseModel):
    supplier_id: str
    name: str
    status: Literal["active", "blocked"]


class PurchaseOrder(BaseModel):
    po_number: str
    supplier_id: str
    description: str
    currency: str
    remaining_amount: Decimal
    status: Literal["open", "closed"]


class PastInvoice(BaseModel):
    supplier_id: str
    invoice_number: str
    invoice_date: date
    total: Decimal


class Registers(BaseModel):
    suppliers: list[Supplier]
    purchase_orders: list[PurchaseOrder]
    invoice_history: list[PastInvoice]


def load_registers(directory: Path) -> Registers:
    return TypeAdapter(Registers).validate_python(
        {
            name: TypeAdapter(list[dict]).validate_json((directory / f"{name}.json").read_bytes())
            for name in Registers.model_fields
        }
    )
