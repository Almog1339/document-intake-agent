"""Measure extraction against the ground truth. Calls the Gemini API with the key in GEMINI_API_KEY.

Run: uv run --env-file .env python -m scripts.eval_extraction [--ids invoice-001 ...]
"""

import argparse
import hashlib
import json
import time
from decimal import Decimal
from pathlib import Path
from statistics import median

from google import genai

from app.extraction.extract import MODEL, THINKING, ExtractionError, extract
from app.gemini import create_client
from app.models.invoice import KEY_FIELDS, Invoice
from scripts.resumable import run_resumable

ROOT = Path(__file__).parent.parent
SAMPLES = ROOT / "data/samples"

# Paid-tier USD per million tokens (input, output) from 1 January 2027. The free tier costs nothing;
# these show what the same work would cost an organisation, which could not use the free tier.
PRICES = {
    "gemini-3.8-flash": (1.50, 7.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
}


def score(truth: dict, invoice: Invoice) -> dict:
    """Compare one invoice. A field is correct when both its value and its status are."""
    wrong, invented = [], []
    for name, expected in truth["fields"].items():
        actual = getattr(invoice, name)
        if name == "line_items":
            expected_value = [_comparable_line(line) for line in expected["value"]]
            actual_value = [_comparable_line(line.model_dump()) for line in actual.value or []]
        elif name in ("subtotal", "vat", "total") and expected["value"] is not None:
            expected_value, actual_value = Decimal(expected["value"]), actual.value
        else:
            expected_value = expected["value"]
            actual_value = None if actual.value is None else str(actual.value)
        if expected["status"] != "read" and actual.value is not None:
            invented.append(name)
        if (expected_value, expected["status"]) != (actual_value, actual.status):
            wrong.append(
                {
                    "field": name,
                    "expected": f"{expected['status']}: {expected['value']}",
                    "actual": f"{actual.status}: {actual.model_dump(mode='json')['value']}",
                    "confidence": actual.confidence,
                    "issue": actual.issue,
                }
            )
    return {"wrong": wrong, "invented": invented}


def _comparable_line(line: dict) -> tuple:
    numbers = (Decimal(line[k]) for k in ("quantity", "unit_price", "line_total"))
    return line["description"], *numbers


def fingerprint(model: str, thinking: str) -> str:
    """Identifies a configuration, so results of different prompts or settings never mix."""
    parts = [model, thinking]
    parts += [(ROOT / "app/extraction" / f).read_text() for f in ("prompt.py", "extract.py")]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def run_one(path: Path, client: genai.Client, model: str, thinking: str) -> dict:
    truth = json.loads(path.read_text())
    result = {"id": truth["id"], "case": truth["case"], "scanned": truth["scanned"]}
    started = time.perf_counter()
    try:
        extraction = extract((SAMPLES / truth["file"]).read_bytes(), client, model, thinking)
    except ExtractionError as error:
        return result | {"error": str(error)}
    input_price, output_price = PRICES[model]
    invoice = extraction.invoice
    unreadable = {k for k in KEY_FIELDS if truth["fields"][k]["status"] == "unreadable"}
    uncertain = set(invoice.uncertain_key_fields())
    return result | {
        "seconds": round(time.perf_counter() - started, 2),
        "input_tokens": extraction.input_tokens,
        "output_tokens": extraction.output_tokens,
        "cost_usd": (
            extraction.input_tokens * input_price + extraction.output_tokens * output_price
        )
        / 1_000_000,
        "false_alarms": sorted(uncertain - unreadable),
        "missed_alarms": sorted(unreadable - uncertain),
        **score(truth, invoice),
        "invoice": invoice.model_dump(mode="json"),
    }


def run(
    paths: list[Path], client: genai.Client, model: str, thinking: str, output: Path
) -> list[dict]:
    by_id = {path.stem: path for path in paths}
    return run_resumable(
        list(by_id),
        lambda item: run_one(by_id[item], client, model, thinking),
        summarise,
        output,
        {"key": fingerprint(model, thinking), "model": model, "thinking": thinking},
    )


def summarise(results: list[dict]) -> dict:
    """A failed document counts as wrong in every field, so failures cannot raise accuracy."""
    done = [r for r in results if "error" not in r]
    fields = list(Invoice.model_fields)
    correct = {
        name: sum(name not in {w["field"] for w in r["wrong"]} for r in done) for name in fields
    }
    key_correct, key_total = sum(correct[k] for k in KEY_FIELDS), len(KEY_FIELDS) * len(results)
    return {
        "documents": len(results),
        "failed_documents": len(results) - len(done),
        "key_fields_correct": key_correct,
        "key_fields_total": key_total,
        "key_field_accuracy": round(key_correct / key_total, 4),
        "correct_by_field": correct,
        "invented_values": sum(len(r["invented"]) for r in done),
        "documents_with_false_alarms": sum(bool(r["false_alarms"]) for r in done),
        "missed_alarms": sum(len(r["missed_alarms"]) for r in done),
        "mean_seconds": round(sum(r["seconds"] for r in done) / len(done), 2) if done else None,
        "median_seconds": round(median(r["seconds"] for r in done), 2) if done else None,
        "mean_cost_usd": round(sum(r["cost_usd"] for r in done) / len(done), 5) if done else None,
        "total_cost_usd": round(sum(r["cost_usd"] for r in done), 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL, choices=PRICES)
    parser.add_argument("--thinking", default=THINKING, choices=["LOW", "MEDIUM", "HIGH"])
    parser.add_argument("--ids", nargs="+", help="run only these invoices")
    args = parser.parse_args()

    everything = sorted(SAMPLES.glob("*.json"))
    paths = [SAMPLES / f"{i}.json" for i in args.ids] if args.ids else everything
    output = ROOT / f"docs/results/extraction-{args.model}-{args.thinking.lower()}.json"
    results = run(paths, create_client(), args.model, args.thinking, output)
    if not results:
        raise SystemExit("No results.")

    print(json.dumps(summarise(results), indent=2))
    for result in results:
        if "error" in result:
            print(result["id"], result["case"], "failed:", result["error"])
        for item in result.get("wrong", []):
            print(result["id"], result["case"], json.dumps(item))
    if len(results) < len(paths):
        print(f"PARTIAL: {len(results)} of {len(paths)}. Run again when the quota resets.")


if __name__ == "__main__":
    main()
