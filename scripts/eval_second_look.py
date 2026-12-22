"""Measure what the second look at scans adds, on 16 pages it was not tuned on, 3 times each.

Run: uv run --env-file .env python -m scripts.eval_second_look
"""

import json
import threading

from app.extraction import extract as extraction
from app.gemini import create_client
from app.models.invoice import KEY_FIELDS
from scripts import eval_extraction
from scripts.eval_decision import ROOT
from scripts.resumable import run_resumable

FOLDER = ROOT / "data/check/samples"
OUTPUT = ROOT / f"docs/results/second-look-{extraction.MODEL}.json"
REPEATS = 3
ISSUES = {
    "a second look did not find this value",
    "a second look found characters that cannot be read",
    "two readings of this value disagree",
}


def run_one(item: str, client, seen: threading.local) -> dict:
    sample = item.rsplit("#", 1)[0]
    truth = json.loads((FOLDER / f"{sample}.json").read_text())
    seen.pairs = []
    invoice = extraction.extract((FOLDER / truth["file"]).read_bytes(), client).invoice
    fields = {name: getattr(invoice, name) for name in KEY_FIELDS}
    torn = {name for name in KEY_FIELDS if truth["fields"][name]["status"] == "unreadable"}
    stopped = {name for name, field in fields.items() if field.issue in ISSUES}
    kept = {name for name, field in fields.items() if field.status == "read"}
    wrong = {w["field"] for w in eval_extraction.score(truth, invoice)["wrong"]}
    return {
        "id": item,
        "case": truth["case"],
        "torn_fields": sorted(torn),
        # A value for a torn field is a guess, whether or not the second look then stopped it.
        "guessed_by_first_look": sorted(torn & (stopped | kept)),
        "guess_got_through": sorted(torn & kept),
        "printed_fields": len(KEY_FIELDS) - len(torn),
        "printed_wrong": sorted((wrong & kept) - torn),
        "printed_left_empty": sorted(set(KEY_FIELDS) - kept - torn),
        "readings": seen.pairs,
    }


def misreadings_stopped(result: dict) -> int:
    """Printed values that the first look got wrong and the second look stopped."""
    truth = json.loads((FOLDER / f"{result['id'].rsplit('#', 1)[0]}.json").read_text())["fields"]
    normal = extraction._letters_and_digits
    right = {normal(truth[name]["value"]) for name in KEY_FIELDS if truth[name]["value"]}
    stopped = [first for first, _, issue in result["readings"] if issue and first]
    guesses = len(set(result["guessed_by_first_look"]) - set(result["guess_got_through"]))
    return sum(normal(first) not in right for first in stopped) - guesses


def summarise(results: list[dict]) -> dict:
    torn = sum(len(r["torn_fields"]) for r in results)
    printed = sum(r["printed_fields"] for r in results)
    legible = [r for r in results if r["case"] == "legible"]
    return {
        "runs": len(results),
        "torn_fields": torn,
        "guessed_by_first_look": sum(len(r["guessed_by_first_look"]) for r in results),
        "guess_got_through": sum(len(r["guess_got_through"]) for r in results),
        "printed_fields": printed,
        "printed_wrong": sum(len(r["printed_wrong"]) for r in results),
        "misreadings_stopped": sum(misreadings_stopped(r) for r in results),
        "printed_left_empty": sum(len(r["printed_left_empty"]) for r in results),
        "legible_pages_sent_to_a_person": f"{sum(bool(r['printed_left_empty']) for r in legible)}"
        f"/{len(legible)}",
    }


def main() -> None:
    client, seen = create_client(), threading.local()
    compare = extraction._disagreement

    def recorded(first, second):
        issue = compare(first, second)
        seen.pairs.append((first, second, issue))
        return issue

    extraction._disagreement = recorded
    ids = [f"{p.stem}#{n}" for p in sorted(FOLDER.glob("*.json")) for n in range(1, REPEATS + 1)]
    results = run_resumable(
        ids,
        lambda item: run_one(item, client, seen),
        summarise,
        OUTPUT,
        {"key": eval_extraction.fingerprint(extraction.MODEL, extraction.THINKING)},
    )
    print(json.dumps(summarise(results), indent=2))
    for r in results:
        problems = {k: r[k] for k in ("guess_got_through", "printed_wrong", "printed_left_empty")}
        if any(problems.values()):
            print(r["id"], r["case"], json.dumps({k: v for k, v in problems.items() if v}))
    if len(results) < len(ids):
        print(f"PARTIAL: {len(results)} of {len(ids)}")


if __name__ == "__main__":
    main()
