from datetime import date

import pytest

from app.decision.decide import decide
from app.decision.facts import compute_facts
from app.rag.policies import load_sections
from app.rag.query import policy_queries
from app.rag.store import Match, merge
from tests.helpers import REGISTERS, ROOT, TRUTHS, by_case, invoice_from
from tests.test_extraction import client_returning

PROCESSING_DATE = date(2026, 12, 1)
SECTIONS = {
    s.section_id: Match(s.section_id, s.title, s.text, 0.8)
    for s in load_sections(ROOT / "data/policies")
}


def answer(decision, section_id, quote=None):
    quote = quote or (SECTIONS[section_id].text if section_id else None)
    return {"reason": "Because.", "section_id": section_id, "quote": quote, "decision": decision}


def run(case, answer, retrieved=None, **options):
    invoice = invoice_from(by_case(case))
    facts = compute_facts(invoice, REGISTERS, PROCESSING_DATE)
    sections = list(SECTIONS.values()) if retrieved is None else retrieved
    client = client_returning(answer, **options)
    return decide(client, invoice, facts, sections, PROCESSING_DATE)


def test_every_section_except_the_precedence_rule_is_a_chunk():
    assert len(SECTIONS) == 25
    assert "AP-01 §1.2" not in SECTIONS
    assert SECTIONS["AP-04 §4.1"].text.startswith("An invoice in ILS with a total above")
    assert "\n" not in SECTIONS["AP-04 §4.1"].text


@pytest.mark.parametrize("truth", TRUTHS, ids=lambda t: t["id"])
def test_the_expected_answer_passes_verification(truth):
    result = run(truth["case"], answer(truth["decision"], truth["primary_section"]))
    assert (result.decision, result.section_id) == (truth["decision"], truth["primary_section"])
    assert result.override is None


@pytest.mark.parametrize(
    "case",
    ["over_limit", "duplicate", "unknown_supplier", "wrong_vat", "scan_field_lost", "old_invoice"],
)
def test_wrong_approval_is_stopped(case):
    result = run(case, answer("approve", "AP-01 §1.1"))
    assert (result.decision, result.section_id) == ("human_review", None)
    assert result.override
    assert result.answer.decision == "approve"  # The LLM's mistake stays visible.


@pytest.mark.parametrize("case", ["clean", "scan_field_lost_wrong_vat"])
def test_unsupported_rejection_goes_to_a_person(case):
    result = run(case, answer("reject", "AP-05 §5.1"))
    assert result.decision == "human_review"
    assert result.override


def test_approval_must_cite_a_section_that_allows_it():
    assert run("clean", answer("approve", "AP-04 §4.2")).decision == "human_review"
    assert run("small_purchase_no_po", answer("approve", "AP-01 §1.1")).decision == "human_review"


@pytest.mark.parametrize(
    "quote",
    [
        "An invoice for delivered goods is always approved automatically without conditions.",
        "is approved",
        SECTIONS["AP-02 §2.1"].text,
    ],
)
def test_quote_must_be_in_the_cited_section(quote):
    result = run("clean", answer("approve", "AP-01 §1.1", quote))
    assert result.decision == "human_review"
    assert "quote" in result.override


def test_quote_may_differ_in_whitespace_only():
    quote = SECTIONS["AP-01 §1.1"].text.replace(" ", "\n ", 3)
    assert run("clean", answer("approve", "AP-01 §1.1", quote)).decision == "approve"


def test_section_must_have_been_retrieved():
    result = run("clean", answer("approve", "AP-01 §1.1"), retrieved=[SECTIONS["AP-02 §2.1"]])
    assert result.decision == "human_review"


def test_human_review_without_a_covering_section_is_a_valid_answer():
    result = run("advance_payment", answer("human_review", None))
    assert (result.decision, result.section_id, result.override) == ("human_review", None, None)


def test_approval_without_a_section_is_stopped():
    assert run("clean", answer("approve", None)).decision == "human_review"


def test_no_relevant_section_goes_to_a_person_without_asking_the_model():
    requests = []
    result = run("clean", answer("approve", "AP-01 §1.1"), retrieved=[], requests=requests)
    assert result.decision == "human_review"
    assert requests == []


def test_incomplete_model_answer_goes_to_a_person():
    result = run("clean", '{"reason": "Bec', finish_reason="MAX_TOKENS")
    assert result.decision == "human_review"


def test_request_does_not_reveal_the_answer():
    truth = by_case("items_not_on_po")
    requests = []
    run("items_not_on_po", answer("human_review", "AP-04 §4.5"), requests=requests)
    sent = str(requests)
    assert truth["note"] not in sent
    assert truth["case"] not in sent
    assert '"allows"' not in sent and "'allows'" not in sent


def test_each_problem_gets_its_own_query():
    invoice = invoice_from(by_case("missing_po_over_limit"))
    queries = policy_queries(invoice, compute_facts(invoice, REGISTERS, PROCESSING_DATE))
    assert len(queries) == 2


def test_merge_gives_every_query_its_best_match_first():
    a, b, c = (Match(name, "", "", 0.9) for name in "abc")
    assert [m.section_id for m in merge([[a, b], [c, a]], top_k=2)] == ["a", "c"]
    assert [m.section_id for m in merge([[a, b], [a, c]])] == ["a", "b", "c"]
    assert merge([[], []]) == []
