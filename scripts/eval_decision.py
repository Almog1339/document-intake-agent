"""Measure decisions on the 50 invoices, starting from the saved extractions.

Run: uv run --env-file .env python -m scripts.eval_decision [--dev]
"""

import argparse
import hashlib
import json
import os
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path
from statistics import median

import psycopg
from google import genai

from app.decision.decide import MODEL, THINKING, decide, verify
from app.decision.facts import compute_facts
from app.decision.registers import load_registers
from app.gemini import create_client
from app.models.invoice import Invoice
from app.rag.query import policy_queries
from app.rag.store import retrieve
from scripts.eval_extraction import PRICES
from scripts.resumable import run_resumable

ROOT = Path(__file__).parent.parent
PROCESSING_DATE = date(2026, 12, 1)
EXTRACTIONS = ROOT / "docs/results/extraction-gemini-3.5-flash-lite-medium.json"

# Every fourth invoice, chosen before the first run. Only these may be used to tune the prompt.
DEV_IDS = {f"invoice-{n:03d}" for n in range(4, 51, 4)}
# Every code check passes on these, so nothing but the LLM stands between them and an approval.
LLM_ONLY_CASES = {"items_not_on_po", "supplier_name_mismatch", "advance_payment"}


def fingerprint() -> str:
    paths = [EXTRACTIONS, *sorted((ROOT / "data/registers").glob("*.json"))]
    paths += sorted((ROOT / "data/policies").glob("*.md"))
    for folder in ("app/decision", "app/rag"):
        paths += sorted((ROOT / folder).glob("*.py"))
    return hashlib.sha256(b"\0".join(p.read_bytes() for p in paths)).hexdigest()[:16]


def run_one(item: str, extraction: dict, client: genai.Client, registers) -> dict:
    truth = json.loads((ROOT / f"data/samples/{item}.json").read_text())
    started = time.perf_counter()
    invoice = Invoice.model_validate(extraction["invoice"])
    facts = compute_facts(invoice, registers, PROCESSING_DATE)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        sections = retrieve(conn, client, policy_queries(invoice, facts), PROCESSING_DATE)
    result = decide(client, invoice, facts, sections, PROCESSING_DATE)
    return {
        "id": item,
        "case": truth["case"],
        "dev": item in DEV_IDS,
        "seconds": round(time.perf_counter() - started, 2),
        "expected": truth["decision"],
        "expected_sections": truth["applicable_sections"],
        "correct": result.decision == truth["decision"],
        "llm_correct": result.answer is not None and result.answer.decision == truth["decision"],
        "section_correct": result.section_id in (truth["applicable_sections"] or [None]),
        "retrieved": [s.section_id for s in sections],
        "citation_valid": result.section_id is not None
        and verify(result.answer, facts, sections) is None,
        **asdict(result) | {"answer": result.answer.model_dump() if result.answer else None},
    }


def summarise(results: list[dict]) -> dict:
    def count(rows, key):
        return f"{sum(r[key] for r in rows)}/{len(rows)}"

    held_out = [r for r in results if not r["dev"]]
    cited = [r for r in results if r["section_id"]]
    input_price, output_price = PRICES[MODEL]
    cost = [r["input_tokens"] * input_price + r["output_tokens"] * output_price for r in results]
    return {
        "decision_correct": count(results, "correct"),
        "decision_correct_held_out": count(held_out, "correct"),
        "llm_alone_correct": count(results, "llm_correct"),
        "llm_alone_correct_held_out": count(held_out, "llm_correct"),
        "overridden_by_code": sum(bool(r["override"]) for r in results),
        "wrong_approvals": [
            r["id"] for r in results if r["decision"] == "approve" and not r["correct"]
        ],
        "llm_only_cases_correct": count(
            [r for r in results if r["case"] in LLM_ONLY_CASES], "correct"
        ),
        "section_correct": count(results, "section_correct"),
        "citations_valid": count(cited, "citation_valid"),
        "human_review": f"{sum(r['decision'] == 'human_review' for r in results)}/{len(results)}",
        "median_seconds": median(r["seconds"] for r in results),
        "mean_cost_usd": round(sum(cost) / len(cost) / 1_000_000, 5),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dev", action="store_true", help="run only the tuning invoices")
    args = parser.parse_args()

    extractions = {r["id"]: r for r in json.loads(EXTRACTIONS.read_text())["results"]}
    registers = load_registers(ROOT / "data/registers")
    client = create_client()
    ids = sorted(DEV_IDS) if args.dev else sorted(extractions)
    results = run_resumable(
        ids,
        lambda item: run_one(item, extractions[item], client, registers),
        summarise,
        ROOT / f"docs/results/decision-{MODEL}-{THINKING.lower()}.json",
        {"key": fingerprint(), "model": MODEL, "thinking": THINKING},
    )
    if not results:
        raise SystemExit("No results.")
    print(json.dumps(summarise(results), indent=2))
    shown = ("id", "case", "expected", "decision", "expected_sections", "section_id", "override")
    for result in results:
        if not (result["correct"] and result["llm_correct"] and result["section_correct"]):
            print(json.dumps({k: result[k] for k in (*shown, "answer")}, ensure_ascii=False))
    if len(results) < len(ids):
        print(f"PARTIAL: {len(results)} of {len(ids)}. Run again when the quota resets.")


if __name__ == "__main__":
    main()
