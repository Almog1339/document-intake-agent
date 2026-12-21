import os

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health_reports_unavailable_database(monkeypatch):
    # Port 1 is never a Postgres server, so the connection is refused at once.
    monkeypatch.setenv("DATABASE_URL", "postgresql://nobody:secret-pw@127.0.0.1:1/none")

    response = client.get("/health")

    assert response.status_code == 503
    assert response.json() == {"status": "unavailable", "database": "unavailable"}
    assert "secret-pw" not in response.text


@pytest.mark.integration
def test_health_ok_with_database():
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "database": "ok"}


@pytest.mark.integration
def test_pgvector_is_installed():
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        distance = conn.execute("SELECT '[1,0]'::vector <=> '[0,1]'::vector").fetchone()[0]

    assert distance == pytest.approx(1.0)
