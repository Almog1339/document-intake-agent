"""Measure whether the deciding policy section is retrieved for each invoice.

Run: uv run --env-file .env python -m scripts.eval_retrieval
"""

import json
import os
from datetime import date
from pathlib import Path

import psycopg

from app.decision.facts import compute_facts
from app.decision.registers import load_registers
from app.gemini import create_client
from app.models.invoice import Invoice
from app.rag.embeddings import as_query, embed
from app.rag.query import policy_queries
from app.rag.store import merge, search

ROOT = Path(__file__).parent.parent
PROCESSING_DATE = date(2026, 12, 1)
EXTRACTIONS = ROOT / "docs/results/extraction-gemini-3.5-flash-lite-medium.json"
OUTPUT = ROOT / "docs/results/retrieval.json"


def main() -> None:
    registers = load_registers(ROOT / "data/registers")
    # The model's own extractions, so errors made there would show up here too.
    cases = []
    for extraction in json.loads(EXTRACTIONS.read_text())["results"]:
        truth = json.loads((ROOT / f"data/samples/{extraction['id']}.json").read_text())
        invoice = Invoice.model_validate(extraction["invoice"])
        queries = policy_queries(invoice, compute_facts(invoice, registers, PROCESSING_DATE))
        cases.append((truth, queries))

    texts = [as_query(query) for _, queries in cases for query in queries]
    vectors = iter(embed(create_client(), texts))
    results = []
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        for truth, queries in cases:
            matches = merge([search(conn, next(vectors), PROCESSING_DATE) for _ in queries])
            ids = [match.section_id for match in matches]
            deciding = truth["primary_section"]
            results.append(
                {
                    "id": truth["id"],
                    "case": truth["case"],
                    "deciding_section": deciding,
                    "rank": ids.index(deciding) + 1 if deciding in ids else None,
                    "retrieved": {m.section_id: round(m.similarity, 3) for m in matches},
                }
            )

    scored = [r for r in results if r["deciding_section"]]
    summary = {
        "invoices_with_a_deciding_section": len(scored),
        "in_top_5": sum(r["rank"] is not None for r in scored),
        "ranked_first": sum(r["rank"] == 1 for r in scored),
    }
    OUTPUT.write_text(json.dumps({"summary": summary, "results": results}, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    for result in scored:
        if result["rank"] != 1:
            print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
