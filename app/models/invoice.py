from datetime import date
from decimal import Decimal
from typing import Any, Literal, Self

from pydantic import BaseModel, field_validator, model_validator
from pydantic import Field as Constraint

KEY_FIELDS = (
    "supplier_name",
    "supplier_id",
    "invoice_number",
    "invoice_date",
    "currency",
    "subtotal",
    "vat",
    "total",
    "po_number",
)
CONFIDENCE_THRESHOLD = 0.85

Status = Literal["read", "absent", "unreadable"]


class Field[T](BaseModel):
    value: T | None
    status: Status
    confidence: float = Constraint(ge=0, le=1)
    issue: str | None = None  # Why a check rejected the extracted value.

    @model_validator(mode="before")
    @classmethod
    def blank_is_not_a_value(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("value"), str):
            return data
        data = data | {"value": data["value"].strip()}
        if data["value"] or data.get("status") != "read":
            return data
        return data | {"value": None, "status": "unreadable", "issue": "the value is blank"}

    @model_validator(mode="after")
    def value_only_when_read(self) -> Self:
        if (self.status == "read") != (self.value is not None):
            raise ValueError("a field has a value exactly when its status is 'read'")
        return self


class LineItem(BaseModel):
    description: str
    quantity: Decimal
    unit_price: Decimal
    line_total: Decimal


class Invoice(BaseModel):
    supplier_name: Field[str]
    supplier_id: Field[str]
    invoice_number: Field[str]
    invoice_date: Field[date]
    due_date: Field[date]
    currency: Field[str]
    subtotal: Field[Decimal]
    vat: Field[Decimal]
    total: Field[Decimal]
    po_number: Field[str]
    line_items: Field[list[LineItem]]

    @field_validator("currency", "po_number")
    @classmethod
    def codes_in_capitals(cls, field: Field[str]) -> Field[str]:
        return field.model_copy(update={"value": field.value.upper()}) if field.value else field

    def uncertain_key_fields(self) -> list[str]:
        """Key fields a person has to look at (policy AP-10)."""
        return [
            name
            for name in KEY_FIELDS
            if (field := getattr(self, name)).status == "unreadable"
            or field.confidence < CONFIDENCE_THRESHOLD
        ]
