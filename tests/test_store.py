"""Index and search against a real Postgres, in a temporary schema that is rolled back."""

import os
from dataclasses import replace
from datetime import date

import psycopg
import pytest

from app.gemini import create_client
from app.rag import store
from app.rag.embeddings import DIMENSIONS
from app.rag.policies import Section, load_sections
from app.rag.store import index_sections, retrieve, search
from tests.helpers import ROOT

TODAY = date(2026, 12, 1)
A = Section("AP-90 §90.1", "First", "First rule.", date(2026, 1, 1))
B = Section("AP-90 §90.2", "Second", "Second rule.", date(2026, 1, 1))


def axis(position, lean=0.0):
    vector = [0.0] * DIMENSIONS
    vector[position], vector[position + 1] = 1.0 - lean, lean
    return vector


@pytest.fixture
def conn():
    with psycopg.connect(os.environ["DATABASE_URL"]) as connection:
        connection.execute("CREATE SCHEMA test_index")
        connection.execute("SET LOCAL search_path TO test_index, public")
        yield connection
        connection.rollback()


@pytest.fixture
def embedded(monkeypatch):
    """Replace the embedding call and record what was embedded."""
    calls = []

    def fake(_client, texts):
        calls.append(texts)
        return [axis(0) if "First" in text else axis(2) for text in texts]

    monkeypatch.setattr(store, "embed", fake)
    return calls


@pytest.mark.integration
def test_only_changed_sections_are_embedded_and_removed_ones_disappear(conn, embedded):
    assert index_sections(conn, None, [A, B]) == 2
    assert index_sections(conn, None, [A, B]) == 0
    assert index_sections(conn, None, [replace(A, text="First rule, changed.")]) == 1
    assert len(embedded) == 2
    rows = conn.execute("SELECT section_id, body FROM policy_sections").fetchall()
    assert rows == [("AP-90 §90.1", "First rule, changed.")]


@pytest.mark.integration
def test_search_orders_by_similarity_and_drops_weak_matches(conn, embedded):
    index_sections(conn, None, [A, B])
    assert [m.section_id for m in search(conn, axis(0), TODAY)] == ["AP-90 §90.1"]
    everything = search(conn, axis(0, lean=0.1), TODAY, min_similarity=-1)
    assert [m.section_id for m in everything] == ["AP-90 §90.1", "AP-90 §90.2"]
    assert search(conn, axis(5), TODAY) == []


@pytest.mark.integration
def test_section_not_yet_in_force_is_not_returned(conn, embedded):
    index_sections(conn, None, [replace(A, effective_date=date(2026, 12, 2))])
    assert search(conn, axis(0), TODAY) == []
    assert len(search(conn, axis(0), date(2026, 12, 2))) == 1


@pytest.mark.live
def test_real_embeddings_find_the_right_rule_and_nothing_for_unrelated_text(conn):
    client = create_client()
    index_sections(conn, client, load_sections(ROOT / "data/policies"))
    over_limit = "The total including VAT is ILS 62,000.00, above ILS 50,000.00."
    assert retrieve(conn, client, [over_limit], TODAY)[0].section_id == "AP-02 §2.1"
    assert retrieve(conn, client, ["How do I bake sourdough bread?"], TODAY) == []
