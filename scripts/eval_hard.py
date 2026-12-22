"""Run the whole agent on the 20 hard invoices, from the PDF to the decision.

Run: uv run --env-file .env python -m scripts.eval_hard
"""

import json
import os
import time

import psycopg

from app.decision.decide import MODEL, THINKING, decide
from app.decision.facts import compute_facts
from app.decision.registers import load_registers
from app.extraction.extract import ExtractionError, extract
from app.gemini import create_client
from app.models.invoice import KEY_FIELDS
from app.rag.query import policy_queries
from app.rag.store import retrieve
from scripts import eval_extraction
from scripts.eval_decision import LLM_ONLY_CASES, PROCESSING_DATE, ROOT, fingerprint
from scripts.resumable import run_resumable

FOLDER = ROOT / "data/hard"
OUTPUT = ROOT / f"docs/results/hard-{MODEL}-{THINKING.lower()}.json"


def judge(expected: str, actual: str) -> str:
    """Sending an invoice to a person needlessly costs time; the other mistakes cost money."""
    if actual == expected:
        return "correct"
    return "cautious" if actual == "human_review" else "wrong"


def run_one(item: str, client, registers) -> dict:
    truth = json.loads((FOLDER / f"samples/{item}.json").read_text())
    result = {
        "id": item,
        "case": truth["case"],
        "scanned": truth["scanned"],
        "note": truth["note"],
        "expected": truth["decision"],
        "expected_section": truth["primary_section"],
    }
    started = time.perf_counter()
    try:
        extraction = extract((FOLDER / f"samples/{truth['file']}").read_bytes(), client)
    except ExtractionError as error:
        # The pipeline sends such a document to a person.
        verdict = judge(truth["decision"], "human_review")
        return result | {"error": str(error), "decision": "human_review", "verdict": verdict}
    invoice = extraction.invoice
    scored = eval_extraction.score(truth, invoice)
    facts = compute_facts(invoice, registers, PROCESSING_DATE)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        sections = retrieve(conn, client, policy_queries(invoice, facts), PROCESSING_DATE)
    decision = decide(client, invoice, facts, sections, PROCESSING_DATE)
    input_price, output_price = eval_extraction.PRICES[MODEL]
    tokens_in = extraction.input_tokens + decision.input_tokens
    tokens_out = extraction.output_tokens + decision.output_tokens
    return result | {
        "seconds": round(time.perf_counter() - started, 2),
        "cost_usd": (tokens_in * input_price + tokens_out * output_price) / 1_000_000,
        "decision": decision.decision,
        "verdict": judge(truth["decision"], decision.decision),
        "llm_answer": decision.answer.decision if decision.answer else None,
        "override": decision.override,
        "section_id": decision.section_id,
        "reason": decision.reason,
        "rule_retrieved": truth["primary_section"] in [None, *(s.section_id for s in sections)],
        **scored,
        "invoice": invoice.model_dump(mode="json"),
    }


def summarise(results: list[dict]) -> dict:
    def fields(rows, kind):
        """Key fields that are correct, left empty although printed, or given a wrong value."""
        count = 0
        for row in rows:
            wrong = {w["field"]: w for w in row.get("wrong", []) if w["field"] in KEY_FIELDS}
            if "error" in row:
                count += len(KEY_FIELDS) if kind == "empty" else 0
            elif kind == "correct":
                count += len(KEY_FIELDS) - len(wrong)
            else:
                empty = [w for w in wrong.values() if not w["actual"].startswith("read")]
                count += len(empty) if kind == "empty" else len(wrong) - len(empty)
        return f"{count}/{len(rows) * len(KEY_FIELDS)}"

    digital = [r for r in results if not r["scanned"]]
    scans = [r for r in results if r["scanned"]]
    confidence = [
        w["confidence"]
        for r in results
        for w in r.get("wrong", [])
        if w["field"] in KEY_FIELDS and w["actual"].startswith("read")
    ]
    done = [r for r in results if "error" not in r]
    return {
        "key_fields_digital": {k: fields(digital, k) for k in ("correct", "empty", "wrong")},
        "key_fields_scans": {k: fields(scans, k) for k in ("correct", "empty", "wrong")},
        "invented_values": sum(len(r.get("invented", [])) for r in results),
        "confidence_of_wrong_key_values": sorted(confidence),
        "decisions": {
            v: sum(r["verdict"] == v for r in results) for v in ("correct", "cautious", "wrong")
        },
        "wrong_approvals": [
            r["id"] for r in results if r["decision"] == "approve" != r["expected"]
        ],
        "stopped_by_code": sum(bool(r.get("override")) for r in results),
        "llm_only_cases_correct": sum(
            r["verdict"] == "correct" for r in results if r["case"] in LLM_ONLY_CASES
        ),
        "llm_only_cases": sum(r["case"] in LLM_ONLY_CASES for r in results),
        "rule_retrieved": f"{sum(r['rule_retrieved'] for r in done)}/{len(done)}",
        "mean_cost_usd": round(sum(r["cost_usd"] for r in done) / len(done), 5) if done else None,
    }


def main() -> None:
    client, registers = create_client(), load_registers(FOLDER / "registers")
    ids = sorted(p.stem for p in (FOLDER / "samples").glob("*.json"))
    key = f"{fingerprint()}-{eval_extraction.fingerprint(MODEL, THINKING)}"
    results = run_resumable(
        ids,
        lambda item: run_one(item, client, registers),
        summarise,
        OUTPUT,
        {"key": key, "model": MODEL, "thinking": THINKING},
    )
    print(json.dumps(summarise(results), indent=2))
    for r in results:
        if r["verdict"] != "correct" or r.get("wrong"):
            shown = {k: r.get(k) for k in ("id", "case", "expected", "decision", "llm_answer")}
            shown |= {"reason": r.get("reason") or r.get("error"), "override": r.get("override")}
            print(json.dumps(shown, ensure_ascii=False))
            for wrong in r.get("wrong", []):
                print("    ", json.dumps(wrong, ensure_ascii=False))
    if len(results) < len(ids):
        print(f"PARTIAL: {len(results)} of {len(ids)}")


if __name__ == "__main__":
    main()
