"""Create the tables, embed the policy sections and store them. Unchanged sections are skipped.

Run: uv run --env-file .env python -m app.index_policies
"""

import os
from pathlib import Path

import psycopg

from app.gemini import create_client
from app.mcp_server import SEARCHES
from app.pipeline import TABLE
from app.rag.policies import load_sections
from app.rag.store import index_sections

POLICIES = Path(__file__).parent.parent / "data/policies"


def main() -> None:
    sections = load_sections(POLICIES)
    client = create_client()
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute(TABLE)
        conn.execute(SEARCHES)
        embedded = index_sections(conn, client, sections)
    print(f"{len(sections)} sections in the index, {embedded} embedded now")


if __name__ == "__main__":
    main()
