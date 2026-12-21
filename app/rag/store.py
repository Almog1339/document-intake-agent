import hashlib
from dataclasses import dataclass
from datetime import date

import psycopg
from google import genai

from app.rag.embeddings import DIMENSIONS, MODEL, as_document, as_query, embed
from app.rag.policies import Section

TOP_K = 5
# Measured on the policies: unrelated text scored up to 0.57, deciding sections 0.69 and above.
MIN_SIMILARITY = 0.6

TABLE = f"""
CREATE TABLE IF NOT EXISTS policy_sections (
    section_id text PRIMARY KEY,
    title text NOT NULL,
    body text NOT NULL,
    effective_date date NOT NULL,
    content_hash text NOT NULL,
    embedding vector({DIMENSIONS}) NOT NULL
)
"""


@dataclass(frozen=True)
class Match:
    section_id: str
    title: str
    text: str
    similarity: float


def index_sections(conn: psycopg.Connection, client: genai.Client, sections: list[Section]) -> int:
    """Bring the table in line with the policies. Returns how many sections were embedded."""
    conn.execute(TABLE)
    hashes = {s.section_id: _hash(s) for s in sections}
    stored = dict(conn.execute("SELECT section_id, content_hash FROM policy_sections").fetchall())
    changed = [s for s in sections if stored.get(s.section_id) != hashes[s.section_id]]
    vectors = embed(client, [as_document(s.title, s.text) for s in changed]) if changed else []
    with conn.transaction():
        conn.execute("DELETE FROM policy_sections WHERE section_id <> ALL(%s)", [list(hashes)])
        for section, vector in zip(changed, vectors, strict=True):
            conn.execute(
                """
                INSERT INTO policy_sections VALUES (%s, %s, %s, %s, %s, %s::vector)
                ON CONFLICT (section_id) DO UPDATE SET
                    title = excluded.title, body = excluded.body,
                    effective_date = excluded.effective_date,
                    content_hash = excluded.content_hash, embedding = excluded.embedding
                """,
                [
                    section.section_id,
                    section.title,
                    section.text,
                    section.effective_date,
                    hashes[section.section_id],
                    str(vector),
                ],
            )
    return len(changed)


def search(
    conn: psycopg.Connection,
    vector: list[float],
    on: date,
    top_k: int = TOP_K,
    min_similarity: float = MIN_SIMILARITY,
) -> list[Match]:
    """The closest sections in force on a date, best first, leaving out weak matches."""
    # An exact scan: with a few dozen sections an approximate index would add nothing.
    rows = conn.execute(
        """
        SELECT section_id, title, body, 1 - (embedding <=> %(v)s::vector) AS similarity
        FROM policy_sections
        WHERE effective_date <= %(on)s AND 1 - (embedding <=> %(v)s::vector) >= %(min)s
        ORDER BY similarity DESC
        LIMIT %(k)s
        """,
        {"v": str(vector), "on": on, "min": min_similarity, "k": top_k},
    ).fetchall()
    return [Match(*row) for row in rows]


def merge(results: list[list[Match]], top_k: int = TOP_K) -> list[Match]:
    """Take the best match of every query first, then the second best, until top_k are found."""
    merged: dict[str, Match] = {}
    for rank in range(top_k):
        for matches in results:
            if rank < len(matches) and len(merged) < top_k:
                merged.setdefault(matches[rank].section_id, matches[rank])
    return list(merged.values())


def retrieve(
    conn: psycopg.Connection, client: genai.Client, queries: list[str], on: date
) -> list[Match]:
    vectors = embed(client, [as_query(query) for query in queries])
    return merge([search(conn, vector, on) for vector in vectors])


def _hash(section: Section) -> str:
    content = [MODEL, str(DIMENSIONS), section.title, section.text, str(section.effective_date)]
    return hashlib.sha256("\0".join(content).encode()).hexdigest()
