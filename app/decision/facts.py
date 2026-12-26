"""Facts about an invoice that code can establish with certainty.

Two questions are left to the LLM, because they need language understanding: whether the billed
items are what the purchase order covers, and whether two different supplier names mean the same
company. Both texts are passed on without a verdict.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from app.decision import limits
from app.decision.registers import PurchaseOrder, Registers, Supplier
from app.extraction.validation import amount_errors
from app.models.invoice import Invoice

MANDATORY = ("supplier_id", "invoice_number", "invoice_date", "total")


@dataclass(frozen=True)
class Problem:
    text: str
    # Used only to verify the LLM's answer. It is never shown to the LLM.
    allows: Literal["reject", "human_review"]


@dataclass
class Facts:
    uncertain_fields: list[str]
    supplier: Supplier | None = None
    order: PurchaseOrder | None = None
    problems: list[Problem] = field(default_factory=list)
    observations: list[str] = field(default_factory=list)
    small_purchase_without_po: bool = False

    def reject(self, text: str) -> None:
        self.problems.append(Problem(text, "reject"))

    def review(self, text: str) -> None:
        self.problems.append(Problem(text, "human_review"))

    def statements(self) -> list[str]:
        return [p.text for p in self.problems] + self.observations


def compute_facts(invoice: Invoice, registers: Registers, processing_date: date) -> Facts:
    facts = Facts(uncertain_fields=invoice.uncertain_key_fields())
    if facts.uncertain_fields:
        names = ", ".join(facts.uncertain_fields)
        facts.review(
            f"{len(facts.uncertain_fields)} key field(s) are unreadable or were extracted with "
            f"low confidence: {names}."
        )
    missing = [name for name in MANDATORY if getattr(invoice, name).status == "absent"]
    if missing:
        facts.reject(f"The invoice does not show these mandatory details: {', '.join(missing)}.")

    _check_supplier(facts, invoice, registers)
    _check_order(facts, invoice, registers)
    _check_amounts(facts, invoice)
    _check_dates(facts, invoice, processing_date)
    _check_history(facts, invoice, registers)
    return facts


def _check_supplier(facts: Facts, invoice: Invoice, registers: Registers) -> None:
    supplier_id = invoice.supplier_id.value
    if supplier_id is None:
        return
    facts.supplier = next((s for s in registers.suppliers if s.supplier_id == supplier_id), None)
    if facts.supplier is None:
        facts.review("The supplier ID is not in the supplier register.")
    elif facts.supplier.status == "blocked":
        facts.reject("The supplier's status in the supplier register is blocked.")
    else:
        facts.observations.append("The supplier is active in the supplier register.")


def _check_order(facts: Facts, invoice: Invoice, registers: Registers) -> None:
    number, total = invoice.po_number.value, invoice.total.value
    if invoice.po_number.status == "absent":
        if total is None or invoice.currency.value != "ILS":
            facts.observations.append("The invoice does not show a purchase order number.")
        elif total > limits.SMALL_PURCHASE_LIMIT:
            facts.reject(
                "The invoice does not show a purchase order number, and its total is above "
                f"ILS {limits.SMALL_PURCHASE_LIMIT:,}."
            )
        else:
            facts.small_purchase_without_po = True
            facts.observations.append(
                "The invoice does not show a purchase order number, and its total is "
                f"ILS {limits.SMALL_PURCHASE_LIMIT:,} or less."
            )
    if number is None:
        return

    order = next((o for o in registers.purchase_orders if o.po_number == number), None)
    facts.order = order
    if order is None:
        facts.review("The purchase order number is not in the purchase order register.")
        return
    if order.status != "open":
        facts.review("The purchase order is closed.")
    if invoice.supplier_id.value and order.supplier_id != invoice.supplier_id.value:
        facts.review("The purchase order was issued to a different supplier.")
    if total is None or total <= 0:
        return
    excess = (total / order.remaining_amount - 1) * 100 if order.remaining_amount > 0 else None
    if excess is None or excess > limits.PO_EXCESS_PERCENT:
        facts.review(
            "The invoice total is more than "
            f"{limits.PO_EXCESS_PERCENT} percent above the remaining amount on the purchase order."
        )
    elif order.status == "open":
        facts.observations.append(
            "The purchase order is open and its remaining amount covers the invoice, within the "
            f"{limits.PO_EXCESS_PERCENT} percent tolerance."
        )


def _check_amounts(facts: Facts, invoice: Invoice) -> None:
    currency, total = invoice.currency.value, invoice.total.value
    subtotal, vat = invoice.subtotal.value, invoice.vat.value
    if total is not None and total <= 0:
        facts.review("The total is zero or negative.")
    if currency is None:
        if invoice.currency.status == "absent":
            facts.review("The invoice does not show a currency, so its amounts were not checked.")
        return
    if currency in limits.FOREIGN_CURRENCIES:
        facts.review(f"The invoice is in a foreign currency, {currency}.")
        return
    if currency != "ILS":
        accepted = ", ".join(("ILS", *limits.FOREIGN_CURRENCIES))
        facts.reject(f"The invoice currency is {currency}, which is not one of {accepted}.")
        return

    errors = amount_errors(invoice)
    for error in errors:
        facts.reject(f"The amounts do not add up: {error}.")
    # Not here: a missing total and an unreadable key field are already problems of their own.
    missing = [name for name in ("subtotal", "vat") if getattr(invoice, name).status == "absent"]
    if invoice.line_items.value is None:
        missing.append("line_items")
    if missing:
        facts.review(
            f"The invoice has no readable {', '.join(missing)}, so not all amounts were checked."
        )
    all_read = None not in (subtotal, vat, total, invoice.line_items.value)
    if not errors and all_read:
        facts.observations.append("The line items, subtotal, VAT and total add up.")
    if vat is not None and subtotal is not None:
        expected = subtotal * limits.VAT_PERCENT / 100
        if vat == 0:
            facts.review("The invoice is in ILS and its VAT amount is zero.")
        elif abs(vat - expected) > limits.AMOUNT_TOLERANCE:
            facts.reject(
                f"The VAT amount {vat:,.2f} is not {limits.VAT_PERCENT} percent of the subtotal; "
                f"it should be {expected:,.2f}."
            )
        else:
            facts.observations.append(f"The VAT is {limits.VAT_PERCENT} percent of the subtotal.")
    if total is not None:
        if total > limits.CFO_LIMIT:
            facts.review(f"The total including VAT is above ILS {limits.CFO_LIMIT:,}.")
        elif total > limits.APPROVAL_LIMIT:
            facts.review(
                f"The total including VAT is above ILS {limits.APPROVAL_LIMIT:,} and not above "
                f"ILS {limits.CFO_LIMIT:,}."
            )
        else:
            facts.observations.append(
                f"The total including VAT is ILS {limits.APPROVAL_LIMIT:,} or less."
            )


def _check_dates(facts: Facts, invoice: Invoice, processing_date: date) -> None:
    issued, due = invoice.invoice_date.value, invoice.due_date.value
    if issued is None:
        return
    if issued > processing_date:
        facts.reject("The invoice date is later than the processing date.")
    elif (processing_date - issued).days > limits.MAX_AGE_DAYS:
        facts.review(
            f"The invoice is dated more than {limits.MAX_AGE_DAYS} days before the processing date."
        )
    if due and due < issued:
        facts.review("The due date is earlier than the invoice date.")
    elif due and due < processing_date:
        facts.observations.append("The due date has already passed.")


def _check_history(facts: Facts, invoice: Invoice, registers: Registers) -> None:
    supplier_id, number = invoice.supplier_id.value, invoice.invoice_number.value
    issued, total = invoice.invoice_date.value, invoice.total.value
    if supplier_id is None or number is None:
        return
    past = [p for p in registers.invoice_history if p.supplier_id == supplier_id]
    if any(_plain(p.invoice_number) == _plain(number) for p in past):
        facts.reject(
            "The invoice history already has an invoice with the same supplier ID and the same "
            "invoice number."
        )
    elif issued and any(
        p.total == total and abs((p.invoice_date - issued).days) <= limits.DUPLICATE_WINDOW_DAYS
        for p in past
    ):
        facts.review(
            "The invoice history has an invoice from the same supplier with a different number, "
            f"the same total and a date no more than {limits.DUPLICATE_WINDOW_DAYS} days apart."
        )


def _plain(number: str) -> str:
    """An invoice number without the differences that only come from how it was typed."""
    return "".join(number.split()).casefold()
