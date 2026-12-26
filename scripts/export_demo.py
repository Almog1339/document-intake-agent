"""Export the saved measurements for the demo on the website.

Extraction, retrieval and decision come from the saved results. The ERP step runs here, with the
real client against the mock ERP. Nothing is written by hand.

Run: uv run python -m scripts.export_demo <website folder>
"""

import json
import math
import random
import shutil
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pypdfium2
from fastapi.testclient import TestClient

from app.api.invoices import describe
from app.decision.decide import Decision
from app.decision.facts import compute_facts
from app.decision.registers import Registers, load_registers
from app.integrations.erp import ErpClient
from app.integrations.mock_erp import create_app
from app.models.invoice import KEY_FIELDS, Invoice
from app.pipeline import Result, erp_payload
from app.rag.policies import load_sections
from app.rag.store import Match
from scripts.eval_decision import EXTRACTIONS, PROCESSING_DATE
from scripts.generate_samples import LAYOUTS, PAGE_H, PAGE_W, build, draw, scan, shuffled_cases

ROOT = Path(__file__).parent.parent
RESULTS = ROOT / "docs/results"
DECISIONS = RESULTS / "decision-gemini-3.5-flash-lite-medium.json"

# The part of a page that is shown, in pixels at twice the PDF's size.
CROP = (56, 60, 1135, 820)

# Failures the mock ERP simulates while these invoices are posted.
FAULTS = {"invoice-032": ["error_500", "lost_reply"]}


def main() -> None:
    website = Path(sys.argv[1])
    public, library = website / "public/document-intake", website / "src/lib/intake"
    public.mkdir(parents=True, exist_ok=True)
    extraction = json.loads(EXTRACTIONS.read_text())
    decision = json.loads(DECISIONS.read_text())
    retrieval = json.loads((RESULTS / "retrieval.json").read_text())
    registers = load_registers(ROOT / "data/registers")

    write(library / "runs.json", recorded_runs(extraction, decision, retrieval, registers))
    write(library / "evals.json", evaluation(extraction, decision, retrieval))
    write(library / "registers.json", registers.model_dump(mode="json"))
    # The website repeats the checks in the browser; its tests compare the two on these cases.
    write(website / "scripts/fixtures/intake-facts.json", random_facts(extraction, registers))
    write(library / "boxes.json", field_boxes())
    for result in extraction["results"]:
        export_document(result["id"], public)
    # One example page of the hard set: the total is torn.
    export_document("hard-17", public, ROOT / "data/hard/samples")


def recorded_runs(extraction, decision, retrieval, registers: Registers) -> dict:
    decisions = {r["id"]: r for r in decision["results"]}
    retrieved = {r["id"]: r["retrieved"] for r in retrieval["results"]}
    titles = {s.section_id: s.title for s in load_sections(ROOT / "data/policies")}
    http = TestClient(create_app())
    erp = ErpClient(http, sleep=lambda _: None)

    runs = {}
    for extracted in extraction["results"]:
        sample = extracted["id"]
        saved = decisions.get(sample)
        invoice = Invoice.model_validate(extracted["invoice"])
        result = Result(
            correlation_id=f"recorded-{sample}",
            invoice=invoice,
            facts=compute_facts(invoice, registers, PROCESSING_DATE),
            sections=[Match(i, titles[i], "", score) for i, score in retrieved[sample].items()],
        )
        faults = FAULTS.get(sample, [])
        if saved:
            assert saved["retrieved"] == list(retrieved[sample]), "The two measurements differ"
            result.reason = saved["reason"]
            result.status = "rejected" if saved["decision"] == "reject" else "human_review"
            result.decision = Decision(
                saved["decision"], saved["reason"], saved["section_id"], saved["quote"]
            )
            if saved["decision"] == "approve":
                http.put("/simulation", json={"fail_next": faults}).raise_for_status()
                payload = erp_payload(invoice, saved["section_id"])
                posting = erp.post_invoice(payload, result.correlation_id)
                result.status = "posted"
                result.document_number = posting.document_number
                result.erp_attempts = posting.attempts
        run = describe(result) | {"case": extracted["case"], "scanned": extracted["scanned"]}
        runs[sample] = run | ({"simulated_faults": faults} if faults else {})
    return runs


def evaluation(extraction, decision, retrieval) -> dict:
    decisions = {r["id"]: r for r in decision["results"]}
    ranks = {r["id"]: r for r in retrieval["results"]}
    rows = []
    for extracted in extraction["results"]:
        sample = extracted["id"]
        decided = decisions.get(sample)
        truth = json.loads((ROOT / f"data/samples/{sample}.json").read_text())
        rows.append(
            {
                "id": sample,
                "case": extracted["case"],
                "scanned": extracted["scanned"],
                "wrong_fields": [w["field"] for w in extracted["wrong"]],
                "invented": len(extracted["invented"]),
                "section": truth["primary_section"],
                "rank": ranks[sample]["rank"],
                "expected": truth["decision"],
                "actual": decided and decided["decision"],
                "section_correct": decided and decided["section_correct"],
                "overridden": bool(decided and decided["override"]),
                "cost_usd": round(
                    extracted["cost_usd"]
                    + ((decided["input_tokens"] * 0.30 + decided["output_tokens"] * 2.50) / 1e6)
                    if decided
                    else extracted["cost_usd"],
                    5,
                ),
            }
        )
    return {
        "model": decision["model"],
        "key_fields_per_invoice": len(KEY_FIELDS),
        "fields_per_invoice": len(Invoice.model_fields),
        "median_extraction_seconds": extraction["summary"]["median_seconds"],
        "rows": rows,
        "hard": hard_set(),
    }


def hard_set() -> dict:
    """The harder pages: before the second look at scans, the same code again, and with it."""

    def run(name):
        return json.loads((RESULTS / f"{name}.json").read_text())

    suffix = "gemini-3.5-flash-lite-medium"
    names = (f"hard-before-{suffix}", f"hard-repeat-{suffix}", f"hard-{suffix}")
    latest = run(names[-1])["results"]
    return {
        "runs": [
            {
                "correct": s["decisions"]["correct"],
                "cautious": s["decisions"]["cautious"],
                "wrong": s["decisions"]["wrong"],
                "wrong_approvals": len(s["wrong_approvals"]),
                "invented": s["invented_values"],
            }
            for s in (run(name)["summary"] for name in names)
        ],
        "rows": [
            {key: r[key] for key in ("id", "case", "scanned", "expected", "decision", "verdict")}
            for r in latest
        ],
        "second_look": run("second-look-gemini-3.5-flash-lite")["summary"],
    }


def random_facts(extraction, registers: Registers, count: int = 150) -> list[dict]:
    rng = random.Random(7)
    base = [r["invoice"] for r in extraction["results"]]
    suppliers = [s.supplier_id for s in registers.suppliers] + ["990199999"]
    orders = [o.po_number for o in registers.purchase_orders] + ["PO-1"]
    cases = []
    for _ in range(count):
        fields = json.loads(json.dumps(rng.choice(base)))

        def put(name, value, fields=fields):
            fields[name] = {"value": value, "status": "read", "confidence": 1.0, "issue": None}

        if rng.random() < 0.3:
            put("supplier_id", rng.choice(suppliers))
        if rng.random() < 0.3:
            put("po_number", rng.choice(orders))
        if rng.random() < 0.3:
            put("currency", rng.choice(["ILS", "USD", "GBP", "CHF"]))
        if rng.random() < 0.5 and fields["line_items"]["value"]:
            subtotal = Decimal(
                rng.choice([127119, 4237288, 4237289, 21186441, rng.randrange(9**7)])
            )
            subtotal = (subtotal / 100).quantize(Decimal("0.01"))
            rate = rng.choice(["0.18", "0.18", "0.17", "0"])
            vat = (subtotal * Decimal(rate)).quantize(Decimal("0.01"))
            total = subtotal + vat + rng.choice([0, 0, 0, 1, 2, 100])
            put("subtotal", str(subtotal))
            put("vat", str(vat))
            put("total", str(total))
            fields["line_items"]["value"] = [
                {
                    "description": "Item",
                    "quantity": "1",
                    "unit_price": str(subtotal),
                    "line_total": str(subtotal),
                }
            ]
        if rng.random() < 0.3:
            issued = date(2026, 12, 1) - timedelta(days=rng.choice([-1, 0, 180, 181, 40]))
            put("invoice_date", issued.isoformat())
            put("due_date", (issued + timedelta(days=rng.choice([-1, 0, 30]))).isoformat())
        if rng.random() < 0.2:
            name = rng.choice(KEY_FIELDS)
            status = rng.choice(["absent", "unreadable"])
            fields[name] = {"value": None, "status": status, "confidence": 0.9, "issue": None}
        # The slips that once got past the checks.
        if rng.random() < 0.15:
            past = rng.choice(registers.invoice_history)
            put("supplier_id", past.supplier_id)
            put("invoice_number", rng.choice([past.invoice_number.lower(), "", " "]))
        if rng.random() < 0.1 and fields["po_number"]["value"]:
            put("po_number", fields["po_number"]["value"].lower())
        if rng.random() < 0.05:
            fields["line_items"] = {"value": None, "status": "absent", "confidence": 1.0}
        facts = compute_facts(Invoice.model_validate(fields), registers, PROCESSING_DATE)
        cases.append(
            {
                "invoice": fields,
                "problems": [p.text for p in facts.problems],
                "observations": facts.observations,
            }
        )
    return cases


def field_boxes() -> dict:
    """Where each value is printed, as [left, top, width, height] in percent of the exported image.

    This comes from the test set generator. The agent itself checks that a value's text is in the
    document, and does not report a position.
    """
    boxes = {}
    for index, case in enumerate(shuffled_cases(), start=1):
        pdf, drawn = draw(build(index, case), LAYOUTS[index % len(LAYOUTS)])
        angle = 0.0
        if case.get("scan"):
            _, angle = scan(pdf, drawn, case.get("destroyed", []), random.Random(index))
        turn = math.radians(-angle)
        placed: dict = {"line_items": []}
        for name, (left, bottom, right, top) in drawn.items():
            corners = []
            for x, y in ((left, bottom), (left, top), (right, bottom), (right, top)):
                # Turned around the middle of the page, with y pointing down.
                dx, dy = x - PAGE_W / 2, (PAGE_H - y) - PAGE_H / 2
                corners.append(
                    (
                        PAGE_W / 2 + dx * math.cos(turn) - dy * math.sin(turn),
                        PAGE_H / 2 + dx * math.sin(turn) + dy * math.cos(turn),
                    )
                )
            xs = [(x * 2 - CROP[0]) / (CROP[2] - CROP[0]) * 100 for x, _ in corners]
            ys = [(y * 2 - CROP[1]) / (CROP[3] - CROP[1]) * 100 for _, y in corners]
            box = [min(xs) - 0.6, min(ys) - 0.4, max(xs) - min(xs) + 1.2, max(ys) - min(ys) + 0.8]
            box = [round(value, 2) for value in box]
            if name.startswith("line_"):
                placed["line_items"].append(box)
            else:
                placed[name] = box
        boxes[f"invoice-{index:03d}"] = placed
    return boxes


def export_document(sample: str, public: Path, folder: Path = ROOT / "data/samples") -> None:
    shutil.copy(folder / f"{sample}.pdf", public)
    with pypdfium2.PdfDocument(folder / f"{sample}.pdf") as pdf:
        page = pdf[0].render(scale=2).to_pil().convert("RGB")
    # Without the margins and the empty lower half, the text stays legible at a small size.
    crop = page.crop(CROP)
    crop.save(public / f"{sample}.webp", quality=72)


def write(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content, ensure_ascii=False, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
