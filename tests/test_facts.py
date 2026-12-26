from datetime import date
from decimal import Decimal

import pytest

from app.decision import limits
from app.decision.facts import compute_facts
from app.models.invoice import Invoice
from tests.helpers import REGISTERS, ROOT, TRUTHS, by_case, invoice_from

PROCESSING_DATE = date(2026, 12, 1)
# Only a reader can tell that these should not be approved.
NEEDS_READING = {"items_not_on_po", "supplier_name_mismatch", "advance_payment"}


@pytest.mark.parametrize("truth", TRUTHS, ids=lambda t: t["id"])
def test_problems_match_the_expected_decision(truth):
    facts = compute_facts(invoice_from(truth), REGISTERS, PROCESSING_DATE)
    allowed = {p.allows for p in facts.problems}
    if truth["case"] in NEEDS_READING or truth["decision"] == "approve":
        assert allowed == set()
    elif truth["decision"] == "reject":
        assert "reject" in allowed
        assert facts.uncertain_fields == []
    else:
        assert "human_review" in allowed
        assert "reject" not in allowed or facts.uncertain_fields


def test_future_date_depends_on_the_processing_date():
    invoice = invoice_from(by_case("future_date"))
    later = compute_facts(invoice, REGISTERS, date(2026, 12, 21))
    assert later.problems == []


def test_different_supplier_name_is_not_judged_by_code():
    for case in ("supplier_name_mismatch", "supplier_name_abbreviated"):
        facts = compute_facts(invoice_from(by_case(case)), REGISTERS, PROCESSING_DATE)
        assert not any("name" in s for s in facts.statements())


def test_limits_still_match_the_policy_text():
    text = {p.name[:5]: p.read_text() for p in (ROOT / "data/policies").glob("*.md")}
    assert f"ILS {limits.APPROVAL_LIMIT:,}" in text["ap-02"]
    assert f"ILS {limits.APPROVAL_LIMIT:,}" in text["ap-01"]
    assert f"ILS {limits.CFO_LIMIT:,}" in text["ap-02"]
    assert f"ILS {limits.SMALL_PURCHASE_LIMIT:,}" in text["ap-04"]
    assert f"{limits.PO_EXCESS_PERCENT} percent" in text["ap-04"]
    assert f"{limits.VAT_PERCENT} percent" in text["ap-05"]
    assert f"ILS {limits.AMOUNT_TOLERANCE}" in text["ap-05"]
    assert f"{limits.MAX_AGE_DAYS} days" in text["ap-06"]
    assert "USD, EUR or GBP" in text["ap-07"]
    assert limits.FOREIGN_CURRENCIES == ("USD", "EUR", "GBP")
    assert f"{limits.DUPLICATE_WINDOW_DAYS} days" in text["ap-08"]


def clean_invoice(**changes):
    """The clean sample with some values replaced; None takes the value off the invoice."""
    invoice = invoice_from(by_case("clean")).model_dump()
    for name, value in changes.items():
        status = "absent" if value is None else "read"
        invoice[name] = {"value": value, "status": status, "confidence": 1.0}
    return Invoice.model_validate(invoice)


def check(**changes):
    return compute_facts(clean_invoice(**changes), REGISTERS, PROCESSING_DATE)


@pytest.mark.parametrize(
    "write", [str, str.lower, lambda n: f" {n} ", lambda n: n[:3] + " " + n[3:]]
)
def test_a_duplicate_is_found_however_its_number_is_written(write):
    past = REGISTERS.invoice_history[0]
    facts = check(supplier_id=past.supplier_id, invoice_number=write(past.invoice_number))
    assert any(p.allows == "reject" and "already has an invoice" in p.text for p in facts.problems)


@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_value_is_not_a_value(blank):
    facts = check(invoice_number=blank)
    assert facts.uncertain_fields == ["invoice_number"]
    assert [p.allows for p in facts.problems] == ["human_review"]


@pytest.mark.parametrize("name", ["subtotal", "vat", "line_items"])
def test_amounts_that_cannot_be_checked_go_to_a_person(name):
    facts = check(**{name: None})
    assert [p.allows for p in facts.problems] == ["human_review"]
    assert name in facts.problems[0].text
    assert not any("add up" in text for text in facts.observations)


def test_an_unreadable_amount_is_not_said_to_add_up():
    invoice = clean_invoice()
    invoice.vat = invoice.vat.model_copy(update={"value": None, "status": "unreadable"})
    facts = compute_facts(invoice, REGISTERS, PROCESSING_DATE)
    assert not any("add up" in text for text in facts.observations)


def test_an_invoice_without_a_currency_goes_to_a_person():
    # Without a currency no limit applies, so the amounts were never looked at.
    facts = check(currency=None, vat=Decimal(1))
    assert [p.allows for p in facts.problems] == ["human_review"]
    assert "currency" in facts.problems[0].text


def test_codes_in_small_letters_are_recognised():
    invoice = clean_invoice()
    facts = check(currency="ils", po_number=invoice.po_number.value.lower())
    assert facts.problems == []
    assert facts.order.po_number == invoice.po_number.value
