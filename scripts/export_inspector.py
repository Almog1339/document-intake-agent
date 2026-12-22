"""Export what the vector database holds and what the MCP server answers, for the website's demo.

It fills a temporary database with the policies and the measured decisions, reads the vectors from
it, and calls the MCP server as a separate process, the way an assistant would.

Run: uv run --env-file .env python -m scripts.export_inspector <website folder>
"""

import json
import os
import sys
from pathlib import Path

import anyio
import numpy as np
import psycopg
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from psycopg import sql

from app.decision.decide import Decision
from app.decision.facts import compute_facts
from app.decision.registers import load_registers
from app.gemini import create_client
from app.models.invoice import Invoice
from app.pipeline import Pipeline, Result
from app.rag.embeddings import DIMENSIONS, MODEL, as_query, embed
from app.rag.policies import load_sections
from app.rag.query import policy_queries
from app.rag.store import MIN_SIMILARITY, TOP_K, index_sections, merge, search
from scripts.eval_decision import PROCESSING_DATE
from scripts.export_demo import DECISIONS, EXTRACTIONS, ROOT, recorded_runs, write

DATABASE = "intake_export"
WRONG_VAT = "invoice-002"


def main() -> None:
    library = Path(sys.argv[1]) / "src/lib/intake"
    admin_url = os.environ["DATABASE_URL"]
    url = psycopg.conninfo.make_conninfo(admin_url, dbname=DATABASE)
    with psycopg.connect(admin_url, autocommit=True) as admin:
        name = sql.Identifier(DATABASE)
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(name))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(name))
        try:
            fill(url)
            write(library / "vectors.json", vectors(url))
            write(library / "mcp.json", anyio.run(conversation, url))
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))


def fill(url: str) -> None:
    with psycopg.connect(url) as conn:
        conn.execute((ROOT / "db/init.sql").read_text())
        index_sections(conn, create_client(), load_sections(ROOT / "data/policies"))
    registers = load_registers(ROOT / "data/registers")
    results = [
        json.loads(path.read_text())
        for path in (EXTRACTIONS, DECISIONS, ROOT / "docs/results/retrieval.json")
    ]
    pipeline = Pipeline(None, None, registers, url, PROCESSING_DATE)
    for sample, run in recorded_runs(*results, registers).items():
        if run["decision"]:
            decision = Decision(
                run["decision"]["decision"],
                "",
                run["decision"]["section_id"],
                run["decision"]["quote"],
            )
            pipeline._save(
                Result(
                    sample,
                    run["status"],
                    run["reason"],
                    Invoice.model_validate(run["invoice"]),
                    decision=decision,
                    document_number=run["document_number"],
                )
            )


def vectors(url: str) -> dict:
    registers = load_registers(ROOT / "data/registers")
    questions: dict[str, list[str]] = {}
    for extraction in json.loads(EXTRACTIONS.read_text())["results"]:
        invoice = Invoice.model_validate(extraction["invoice"])
        facts = compute_facts(invoice, registers, PROCESSING_DATE)
        questions[extraction["id"]] = policy_queries(invoice, facts)
    texts = list(dict.fromkeys(q for queries in questions.values() for q in queries))
    embedded = []
    for start in range(0, len(texts), 50):
        embedded += embed(create_client(), [as_query(t) for t in texts[start : start + 50]])

    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT section_id, title, body, effective_date, content_hash, embedding::text "
            "FROM policy_sections ORDER BY section_id"
        ).fetchall()
        size = conn.execute(
            "SELECT pg_size_pretty(pg_total_relation_size('policy_sections'))"
        ).fetchone()[0]
        found = [search(conn, vector, PROCESSING_DATE) for vector in embedded]
        everything = [
            {
                m.section_id: round(m.similarity, 3)
                for m in search(conn, vector, PROCESSING_DATE, len(rows), -1)
            }
            for vector in embedded
        ]
    stored = np.array([json.loads(row[5]) for row in rows])
    # The two directions in which the policies differ most; questions are placed on the same map.
    centre = stored.mean(axis=0)
    _, strength, directions = np.linalg.svd(stored - centre, full_matrices=False)
    on_map = [(np.array(v) - centre) @ directions[:2].T for v in (*stored, *embedded)]
    points = [[round(float(x), 4), round(float(y), 4)] for x, y in on_map]

    position = {text: index for index, text in enumerate(texts)}
    return {
        "model": MODEL,
        "dimensions": DIMENSIONS,
        "top_k": TOP_K,
        "min_similarity": MIN_SIMILARITY,
        "table_size": size,
        "map_share": round(float((strength[:2] ** 2).sum() / (strength**2).sum()), 3),
        "sections": [
            {
                "section_id": row[0],
                "title": row[1],
                "body": row[2],
                "effective_date": row[3].isoformat(),
                "content_hash": row[4][:12],
                "embedding": [round(float(value), 4) for value in vector[:6]],
                "point": points[index],
            }
            for index, (row, vector) in enumerate(zip(rows, stored, strict=True))
        ],
        "questions": [
            {"text": text, "point": points[len(rows) + index], "similarity": everything[index]}
            for index, text in enumerate(texts)
        ],
        "invoices": {
            sample: {
                "questions": [position[q] for q in queries],
                "retrieved": [m.section_id for m in merge([found[position[q]] for q in queries])],
            }
            for sample, queries in questions.items()
        },
    }


async def conversation(url: str) -> dict:
    """Real calls to the server, started as its own process and spoken to over stdio."""
    truth = json.loads((ROOT / "data/samples/invoice-008.json").read_text())["fields"]
    invoice = {name: field["value"] for name, field in truth.items() if field["value"] is not None}
    calls = [
        ("submit_sample_invoice", {"sample_id": WRONG_VAT}),
        ("explain_decision", {"correlation_id": "invoice-008"}),
        ("get_purchase_order", {"po_number": "PO-70904"}),
        ("summarize_decisions", {}),
        ("search_policies", {"question": "Can we pay an invoice before the goods are delivered?"}),
        ("search_policies", {"question": "What happens when there is no purchase order number?"}),
        ("get_policy_section", {"section_id": "AP-04 §4.5"}),
        ("check_invoice", invoice),
        ("check_invoice", invoice | {"vat": "1048.05", "total": "7213.05"}),
        ("list_decisions", {"status": "human_review", "limit": 3}),
        ("get_policy_section", {"section_id": "AP-99 §1.1"}),
    ]
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "app.mcp_server"],
        cwd=str(ROOT),
        env={**os.environ, "DATABASE_URL": url, "PROCESSING_DATE": PROCESSING_DATE.isoformat()},
    )
    async with Client(parameters) as client:
        tools = (await client.list_tools()).tools
        recorded = []
        for name, arguments in calls:
            result = await client.call_tool(name, arguments)
            content = result.structured_content
            recorded.append(
                {
                    "tool": name,
                    "arguments": arguments,
                    "error": bool(result.is_error),
                    "result": content if content is not None else result.content[0].text,
                }
            )
        return {
            "server": client.server_info.name,
            "protocol": client.protocol_version,
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "read_only": tool.annotations.read_only_hint,
                    "parameters": list(tool.input_schema.get("properties", {})),
                    "required": tool.input_schema.get("required", []),
                }
                for tool in tools
            ],
            "calls": recorded,
        }


if __name__ == "__main__":
    main()
