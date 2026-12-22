"""Write the measured numbers into docs/evaluation.md, from the files in docs/results.

Run: uv run python -m scripts.report
"""

import json
import re

from app.decision.decide import MODEL, THINKING
from app.models.invoice import KEY_FIELDS
from scripts.eval_decision import ROOT

RESULTS = ROOT / "docs/results"
REPORT = ROOT / "docs/evaluation.md"


def load(name: str) -> dict:
    return json.loads((RESULTS / f"{name}.json").read_text())


def of(count: int, total: int) -> str:
    return f"{count}/{total} ({count / total:.0%})"


def sentence(pair: str) -> str:
    count, total = map(int, pair.split("/"))
    return of(count, total)


def main_table() -> str:
    extraction = load(f"extraction-{MODEL}-{THINKING.lower()}")["summary"]
    retrieval = load("retrieval")["summary"]
    decision = load(f"decision-{MODEL}-{THINKING.lower()}")["summary"]
    scored = retrieval["invoices_with_a_deciding_section"]
    key_fields = of(extraction["key_fields_correct"], extraction["key_fields_total"])
    cost = extraction["mean_cost_usd"] + decision["mean_cost_usd"]
    rows = [
        ("Key fields correct", key_fields, "≥ 95%"),
        ("Invented values", extraction["invented_values"], "0"),
        ("Deciding rule in the top 5", of(retrieval["in_top_5"], scored), "≥ 90%"),
        ("Deciding rule ranked first", of(retrieval["ranked_first"], scored), ""),
        ("Correct decisions", sentence(decision["decision_correct"]), ""),
        ("Correct decisions, untuned", sentence(decision["decision_correct_held_out"]), ""),
        ("Wrong approvals", len(decision["wrong_approvals"]), ""),
        ("Valid citations", sentence(decision["citations_valid"]), "100%"),
        ("Sent to a person", sentence(decision["human_review"]), ""),
        ("Median extraction time", f"{extraction['median_seconds']} s", ""),
        ("Cost per invoice, paid prices", f"${cost:.4f}", ""),
    ]  # fmt: skip
    return table(("Measure", "Result", "Target"), rows)


def field_table() -> str:
    extraction = load(f"extraction-{MODEL}-{THINKING.lower()}")["summary"]
    total = extraction["documents"]
    rows = [
        (name + ("" if name in KEY_FIELDS else " (not a key field)"), f"{count}/{total}")
        for name, count in extraction["correct_by_field"].items()
    ]
    return table(("Field", "Correct"), rows)


def hard_table() -> str:
    runs = [
        load(f"hard-{name}{MODEL}-{THINKING.lower()}")["summary"]
        for name in ("before-", "repeat-", "")
    ]

    def row(label, pick):
        return (label, *(pick(run) for run in runs))

    rows = [
        row("Key fields correct, digital", lambda r: r["key_fields_digital"]["correct"]),
        row("Key fields correct, scans", lambda r: r["key_fields_scans"]["correct"]),
        row("Scan fields left empty although printed", lambda r: r["key_fields_scans"]["empty"]),
        row("Scan fields with a wrong value", lambda r: r["key_fields_scans"]["wrong"]),
        row("Invented values", lambda r: r["invented_values"]),
        row("Correct decisions", lambda r: f"{r['decisions']['correct']}/20"),
        row("Sent to a person needlessly", lambda r: r["decisions"]["cautious"]),
        row("Wrong approvals", lambda r: len(r["wrong_approvals"])),
    ]
    return table(("Measure", "First run", "Same code, again", "With the second look"), rows)


def second_look_table() -> str:
    s = load(f"second-look-{MODEL}")["summary"]
    rows = [
        ("Torn fields", s["torn_fields"]),
        ("Torn fields the first look gave a value for", s["guessed_by_first_look"]),
        ("Of these, still there after the second look", s["guess_got_through"]),
        ("Printed fields", s["printed_fields"]),
        ("Printed fields with a wrong value", s["printed_wrong"]),
        ("Printed fields left empty", s["printed_left_empty"]),
        ("Of these, values the first look had misread", s["misreadings_stopped"]),
        ("Legible pages sent to a person for it", s["legible_pages_sent_to_a_person"]),
    ]
    return table((f"Measure, over {s['runs']} runs", "Count"), rows)


def table(header: tuple, rows: list[tuple]) -> str:
    lines = [header, tuple("---" for _ in header), *rows]
    return "\n".join("| " + " | ".join(str(cell) for cell in line) + " |" for line in lines)


TABLES = {
    "main": main_table,
    "fields": field_table,
    "hard": hard_table,
    "second-look": second_look_table,
}


def render(text: str) -> str:
    for name, build in TABLES.items():
        pattern = rf"(<!-- {name} -->\n).*?(<!-- end -->)"
        text, count = re.subn(
            pattern, lambda m, b=build: f"{m[1]}{b()}\n{m[2]}", text, count=1, flags=re.S
        )
        assert count == 1, f"docs/evaluation.md has no place for the table {name}"
    return text


if __name__ == "__main__":
    REPORT.write_text(render(REPORT.read_text()))
    print(f"Updated {REPORT.relative_to(ROOT)}")
