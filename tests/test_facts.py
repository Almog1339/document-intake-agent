from datetime import date

import pytest

from app.decision import limits
from app.decision.facts import compute_facts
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
