from app.decision.limits import AMOUNT_TOLERANCE
from app.models.invoice import Invoice


def amount_errors(invoice: Invoice) -> list[str]:
    """Sums on the invoice that do not add up.

    These are the supplier's errors, not reading errors, so they never lower field confidence.
    A sum with an unread part is skipped.
    """
    subtotal, vat, total = invoice.subtotal.value, invoice.vat.value, invoice.total.value
    lines = invoice.line_items.value
    errors = []
    if None not in (subtotal, vat, total):
        difference = abs(subtotal + vat - total)
        if difference > AMOUNT_TOLERANCE:
            errors.append(f"subtotal plus VAT differs from the total by {difference:.2f}")
    if subtotal is not None and lines is not None:
        difference = abs(sum(line.line_total for line in lines) - subtotal)
        if difference > AMOUNT_TOLERANCE:
            errors.append(f"line items differ from the subtotal by {difference:.2f}")
    return errors
