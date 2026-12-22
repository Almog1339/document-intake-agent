"""Checks the test set itself.

The expected decision is recomputed here from the printed fields and the registers, without using
the generator, so a wrong label in the ground truth fails a test instead of skewing the evaluation.
"""

import json
import re
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

import pypdfium2
import pytest

ROOT = Path(__file__).parent.parent
SAMPLES = ROOT / "data/samples"
HARD = ROOT / "data/hard/samples"


def load_truths(folder):
    return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]


def load_registers(folder):
    names = ("suppliers", "purchase_orders", "invoice_history")
    return [json.loads((folder / f"{name}.json").read_text()) for name in names]


TRUTHS, HARD_TRUTHS = load_truths(SAMPLES), load_truths(HARD)
REGISTERS = load_registers(ROOT / "data/registers")
HARD_REGISTERS = load_registers(ROOT / "data/hard/registers")
CHECK_TRUTHS = load_truths(ROOT / "data/check/samples")
CHECK_REGISTERS = load_registers(ROOT / "data/check/registers")
SUPPLIERS = REGISTERS[0]
PROCESSING_DATE = date(2026, 12, 1)
KEY_FIELDS = (
    "supplier_name supplier_id invoice_number invoice_date currency subtotal vat total po_number"
).split()
REJECT = {
    f"AP-{s}" for s in "03 §3.2,04 §4.1,05 §5.1,05 §5.2,06 §6.2,07 §7.2,08 §8.1,09 §9.1".split(",")
}
# What only a reader can judge: maps the case label to the section it triggers, if any.
TEXT_JUDGEMENT = {
    "items_not_on_po": {"AP-04 §4.5"},
    "supplier_name_mismatch": {"AP-03 §3.3"},
}

every_sample = pytest.mark.parametrize("truth", TRUTHS, ids=lambda t: t["id"])


def expected(truth, registers=REGISTERS):
    suppliers, orders, history = registers
    fields = truth["fields"]
    unreadable = [k for k in KEY_FIELDS if fields[k]["status"] == "unreadable"]
    if unreadable:
        return "human_review", {"AP-10 §10.2" if len(unreadable) >= 3 else "AP-10 §10.1"}

    v = {k: f["value"] for k, f in fields.items()}
    hits = set(TEXT_JUDGEMENT.get(truth["case"], ()))
    subtotal, vat, total = (Decimal(v[k]) for k in ("subtotal", "vat", "total"))
    invoiced = date.fromisoformat(v["invoice_date"])
    ils = v["currency"] == "ILS"

    if any(v[k] is None for k in ("supplier_id", "invoice_number", "invoice_date", "total")):
        hits.add("AP-09 §9.1")
    if total <= 0:
        hits.add("AP-09 §9.2")

    supplier = next((s for s in suppliers if s["supplier_id"] == v["supplier_id"]), None)
    if supplier is None:
        hits.add("AP-03 §3.1")
    elif supplier["status"] == "blocked":
        hits.add("AP-03 §3.2")

    if v["po_number"] is None:
        if ils and total > 1500:
            hits.add("AP-04 §4.1")
    else:
        order = next((o for o in orders if o["po_number"] == v["po_number"]), None)
        if not order or order["status"] != "open" or order["supplier_id"] != v["supplier_id"]:
            hits.add("AP-04 §4.3")
        elif total > Decimal(order["remaining_amount"]) * Decimal("1.02"):
            hits.add("AP-04 §4.4")

    if ils:
        lines = sum(Decimal(line["line_total"]) for line in v["line_items"])
        if vat == 0:
            hits.add("AP-05 §5.3")
        elif abs(vat - subtotal * Decimal("0.18")) > 1:
            hits.add("AP-05 §5.1")
        if abs(subtotal + vat - total) > 1 or abs(lines - subtotal) > 1:
            hits.add("AP-05 §5.2")
        if total > 250000:
            hits.add("AP-02 §2.2")
        elif total > 50000:
            hits.add("AP-02 §2.1")
    else:
        hits.add("AP-07 §7.1" if v["currency"] in ("USD", "EUR", "GBP") else "AP-07 §7.2")

    if (PROCESSING_DATE - invoiced).days > 180:
        hits.add("AP-06 §6.1")
    if invoiced > PROCESSING_DATE:
        hits.add("AP-06 §6.2")
    if v["due_date"] and date.fromisoformat(v["due_date"]) < invoiced:
        hits.add("AP-06 §6.3")

    past = [h for h in history if h["supplier_id"] == v["supplier_id"]]
    if any(h["invoice_number"] == v["invoice_number"] for h in past):
        hits.add("AP-08 §8.1")
    elif any(
        Decimal(h["total"]) == total
        and abs((date.fromisoformat(h["invoice_date"]) - invoiced).days) <= 7
        for h in past
    ):
        hits.add("AP-08 §8.2")

    if hits & REJECT:
        return "reject", hits & REJECT
    if hits:
        return "human_review", hits
    if truth["case"] == "advance_payment":
        return "human_review", set()
    return "approve", {"AP-01 §1.1" if v["po_number"] else "AP-04 §4.2"}


@every_sample
def test_label_follows_from_the_policies(truth):
    assert (truth["decision"], set(truth["applicable_sections"])) == expected(truth)


@every_sample
def test_pdf_shows_what_the_ground_truth_says(truth):
    with pypdfium2.PdfDocument(SAMPLES / truth["file"]) as pdf:
        assert len(pdf) == 1
        text = " ".join(pdf[0].get_textpage().get_text_bounded().split())
    if truth["scanned"]:
        assert text == ""
        return
    v = {k: f["value"] for k, f in truth["fields"].items()}
    printed = [v[k] for k in ("supplier_name", "supplier_id", "invoice_number", "po_number")]
    printed += [f"{Decimal(v[k]):,.2f}" for k in ("subtotal", "vat", "total")]
    for field in ("invoice_date", "due_date"):
        day = date.fromisoformat(v[field])
        assert any(day.strftime(f) in text for f in ("%d/%m/%Y", "%d %b %Y", "%Y-%m-%d"))
    printed += [line["description"] for line in v["line_items"]] + [v["currency"]]
    assert [p for p in printed if p and p not in text] == []


@pytest.mark.parametrize("truth", HARD_TRUTHS, ids=lambda t: t["id"])
def test_hard_label_follows_from_the_policies(truth):
    labelled = (truth["decision"], set(truth["applicable_sections"]))
    assert labelled == expected(truth, HARD_REGISTERS)


def test_check_labels_follow_from_the_policies():
    assert len(CHECK_TRUTHS) == 16
    for truth in CHECK_TRUTHS:
        labelled = (truth["decision"], set(truth["applicable_sections"]))
        assert labelled == expected(truth, CHECK_REGISTERS), truth["id"]


def test_hard_digital_pdfs_print_the_ground_truth():
    assert len(HARD_TRUTHS) == 20
    for truth in HARD_TRUTHS:
        with pypdfium2.PdfDocument(HARD / truth["file"]) as pdf:
            text = pdf[0].get_textpage().get_text_bounded()
        if truth["scanned"]:
            assert text == ""
            continue
        v = {k: f["value"] for k, f in truth["fields"].items()}
        printed = [v[k] for k in ("supplier_name", "supplier_id", "invoice_number")]
        printed += [f"{Decimal(v[k]):,.2f}" for k in ("subtotal", "vat", "total")]
        printed += [line["description"] for line in v["line_items"]]
        assert [p for p in printed if p not in text] == [], truth["id"]


def test_supplier_names_differ_from_the_register_only_where_intended():
    names = {s["supplier_id"]: s["name"] for s in SUPPLIERS}
    differing = set()
    for truth in TRUTHS:
        printed = truth["fields"]["supplier_name"]["value"]
        registered = names.get(truth["fields"]["supplier_id"]["value"], printed)
        if printed != registered:
            differing.add(truth["case"])
    assert differing == {"supplier_name_abbreviated", "supplier_name_mismatch"}


def test_distribution_matches_the_scope_document():
    assert Counter(t["decision"] for t in TRUTHS) == {
        "approve": 15,
        "reject": 14,
        "human_review": 21,
    }
    table = re.findall(
        r"^\| (?!Case|---).*?\| (\d+) \|.*\| (none|AP-\d\d §[\d.]+) \| (\w+) \|$",
        (ROOT / "docs/scope.md").read_text(),
        re.M,
    )
    planned = Counter()
    for count, section, decision in table:
        planned[section, decision] += int(count)
    actual = Counter((t["primary_section"] or "none", t["decision"]) for t in TRUTHS)
    assert actual == planned


def test_every_cited_section_exists_in_the_policies():
    existing = set()
    for path in (ROOT / "data/policies").glob("*.md"):
        policy = path.read_text()
        policy_id = re.search(r"^policy_id: (.+)$", policy, re.M)[1]
        existing |= {f"{policy_id} §{n}" for n in re.findall(r"^## (\S+)", policy, re.M)}
    assert {s for t in TRUTHS for s in t["applicable_sections"]} <= existing


def test_borderline_amounts_sit_on_both_sides_of_the_limit():
    by_total = {t["fields"]["total"]["value"]: t["decision"] for t in TRUTHS}
    assert by_total["50000.00"] == "approve"
    assert by_total["50000.01"] == "human_review"


def test_generator_reproduces_the_committed_files(tmp_path):
    from scripts.generate_samples import generate

    generate(tmp_path)
    produced = {p.relative_to(tmp_path): p for p in tmp_path.rglob("*.*")}
    assert len(produced) == 103
    # PDF bytes can vary with library builds, so only the JSON is compared exactly.
    for relative, path in produced.items():
        committed = ROOT / "data" / relative
        assert committed.exists()
        if path.suffix == ".json":
            assert committed.read_text() == path.read_text()
