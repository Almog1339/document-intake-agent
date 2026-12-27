"""The whole pipeline with real code and a real database; only Gemini's answers are replaced."""

import json
import logging
import os
from datetime import date

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import pipeline as pipeline_module
from app.api.invoices import MAX_PDF_BYTES, get_pipeline
from app.integrations.erp import ErpClient
from app.integrations.mock_erp import create_app
from app.logs import JsonFormatter
from app.main import app
from app.pipeline import Pipeline
from app.today import SAMPLES_DATE
from tests.helpers import REGISTERS, ROOT, by_case, invoice_from
from tests.test_decision import SECTIONS, answer
from tests.test_extraction import client_returning, perfect_answer

pytestmark = pytest.mark.integration


class ScriptedGemini:
    """Answers the extraction request first and the decision request second."""

    def __init__(self, *answers):
        self._clients = [client_returning(a) for a in answers]

    @property
    def models(self):
        return self._clients.pop(0).models


class Run:
    def __init__(self, monkeypatch):
        self.erp_http = TestClient(create_app())
        self.lines = []
        self.ids = []
        monkeypatch.setattr(
            pipeline_module, "retrieve", lambda *_args, **_kwargs: list(SECTIONS.values())
        )

    def __call__(self, case, decision=None, gemini=None, pdf=None):
        truth = by_case(case)
        if gemini is None:
            gemini = ScriptedGemini(
                perfect_answer(truth),
                decision or answer(truth["decision"], truth["primary_section"]),
            )
        self.pipeline = Pipeline(
            gemini=gemini,
            erp=ErpClient(self.erp_http, sleep=lambda _: None),
            registers=REGISTERS,
            database_url=os.environ["DATABASE_URL"],
        )
        result = self.pipeline.process(pdf or (ROOT / f"data/samples/{truth['file']}").read_bytes())
        self.ids.append(result.correlation_id)
        return result

    def saved(self, result):
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            return conn.execute(
                "SELECT status, section_id, document_number, reason FROM processed_invoices "
                "WHERE correlation_id = %s",
                [result.correlation_id],
            ).fetchone()

    def in_erp(self):
        return len(self.erp_http.get("/invoices").json())


@pytest.fixture
def run(monkeypatch):
    runner = Run(monkeypatch)
    monkeypatch.setattr(pipeline_module, "today", lambda: SAMPLES_DATE)
    handler = logging.Handler()
    handler.setFormatter(JsonFormatter())
    handler.emit = lambda record: runner.lines.append(json.loads(handler.format(record)))
    logger = logging.getLogger("app")
    logger.addHandler(handler)
    yield runner
    logger.removeHandler(handler)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("DELETE FROM processed_invoices WHERE correlation_id = ANY(%s)", [runner.ids])


def test_approved_invoice_is_posted_and_recorded(run):
    result = run("clean")
    assert result.status == "posted"
    assert result.document_number == "ERP-5100000001"
    assert run.saved(result)[:3] == ("posted", "AP-01 §1.1", "ERP-5100000001")


@pytest.mark.parametrize(
    ("case", "status"), [("duplicate", "rejected"), ("over_limit", "human_review")]
)
def test_invoice_that_is_not_approved_never_reaches_the_erp(run, case, status):
    result = run(case)
    assert run.saved(result)[0] == status
    assert run.in_erp() == 0


def test_business_error_goes_to_a_person_with_the_erp_explanation(run):
    supplier = by_case("clean")["fields"]["supplier_id"]["value"]
    run.erp_http.put("/simulation", json={"blocked_suppliers": [supplier]})
    result = run("clean")
    status, _, number, reason = run.saved(result)
    assert (status, number) == ("human_review", None)
    assert "Approved, but not posted" in reason
    assert "SUPPLIER_BLOCKED" in reason
    assert not [line for line in run.lines if line["event"] == "erp_retry"]


def test_technical_error_is_retried_and_then_posted(run):
    run.erp_http.put("/simulation", json={"fail_next": ["error_500", "lost_reply"]})
    result = run("clean")
    assert (result.status, result.erp_attempts, run.in_erp()) == ("posted", 3, 1)
    assert len([line for line in run.lines if line["event"] == "erp_retry"]) == 2


def test_erp_that_stays_down_sends_the_invoice_to_a_person(run):
    run.erp_http.put("/simulation", json={"fail_next": ["error_500"] * 10})
    result = run("clean")
    assert run.saved(result)[0] == "human_review"
    assert "Check in the ERP" in result.reason


def test_every_log_line_has_the_same_correlation_id(run):
    result = run("clean")
    assert [line["event"] for line in run.lines] == [
        "invoice_received",
        "extraction_finished",
        "retrieval_finished",
        "decision_finished",
        "integration_finished",
        "invoice_finished",
    ]
    assert {line["correlation_id"] for line in run.lines} == {result.correlation_id}


def test_logs_do_not_contain_invoice_contents(run):
    run("clean")
    fields = by_case("clean")["fields"]
    text = json.dumps(run.lines, ensure_ascii=False)
    for name in ("supplier_name", "supplier_id", "invoice_number", "total"):
        assert fields[name]["value"] not in text


def test_two_invoices_get_different_ids(run):
    assert run("clean").correlation_id != run("duplicate").correlation_id


def test_unreadable_file_goes_to_a_person(run):
    result = run("clean", pdf=b"not a pdf")
    assert run.saved(result)[0] == "human_review"
    assert "could not be read" in result.reason


def test_unexpected_failure_still_reaches_a_person(run):
    class Broken:
        @property
        def models(self):
            raise RuntimeError("boom")

    result = run("clean", gemini=Broken())
    assert run.saved(result)[0] == "human_review"
    assert "boom" not in result.reason  # Details belong in the log.
    assert any("boom" in line.get("exception", "") for line in run.lines)


def test_result_survives_a_failure_to_save(run, monkeypatch):
    def fail(*_args, **_kwargs):
        raise psycopg.OperationalError("database down")

    monkeypatch.setattr(Pipeline, "_save", fail)
    result = run("clean")
    assert (result.status, result.document_number) == ("posted", "ERP-5100000001")
    assert any(line["event"] == "save_failed" for line in run.lines)


def test_what_a_visitor_sent_is_not_kept(run):
    run("clean")
    pdf = (ROOT / f"data/samples/{by_case('clean')['file']}").read_bytes()
    assert run.saved(run.pipeline.process(pdf, "nothing")) is None
    run.ids.append((kept := run.pipeline.process(pdf, "sample")).correlation_id)
    assert run.saved(kept)


def test_endpoint_returns_every_stage(run):
    run("clean")
    truth = by_case("clean")
    gemini = ScriptedGemini(perfect_answer(truth), answer("approve", "AP-01 §1.1"))
    run.erp_http = TestClient(create_app())
    pipeline = Pipeline(
        gemini,
        ErpClient(run.erp_http),
        REGISTERS,
        os.environ["DATABASE_URL"],
    )
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    try:
        client = TestClient(app)
        headers = {"Content-Type": "application/pdf"}
        pdf = (ROOT / f"data/samples/{truth['file']}").read_bytes()
        body = client.post("/invoices", content=pdf, headers=headers).json()
        run.ids.append(body["correlation_id"])
        too_large = client.post("/invoices", content=b"x" * (MAX_PDF_BYTES + 1), headers=headers)
    finally:
        app.dependency_overrides.clear()
    assert body["status"] == "posted"
    assert body["decision"]["section_id"] == "AP-01 §1.1"
    assert body["invoice"]["total"]["value"] == truth["fields"]["total"]["value"]
    assert body["checked_facts"]
    assert too_large.status_code == 413


def test_endpoint_requires_the_key_when_one_is_set(monkeypatch):
    monkeypatch.setenv("INTAKE_API_KEY", "expected-key")
    app.dependency_overrides[get_pipeline] = lambda: None
    try:
        client = TestClient(app)
        big = b"x" * (MAX_PDF_BYTES + 1)  # Refused by size, so no pipeline is needed.
        for headers, status in (({}, 401), ({"X-Api-Key": "no"}, 401)):
            assert client.post("/invoices", content=big, headers=headers).status_code == status
        allowed = client.post("/invoices", content=big, headers={"X-Api-Key": "expected-key"})
        assert allowed.status_code == 413
    finally:
        app.dependency_overrides.clear()


def test_invoice_given_as_fields_skips_extraction(run):
    truth = by_case("clean")
    gemini = ScriptedGemini(answer("approve", "AP-01 §1.1"))
    pipeline = Pipeline(
        gemini,
        ErpClient(run.erp_http),
        REGISTERS,
        os.environ["DATABASE_URL"],
    )
    app.dependency_overrides[get_pipeline] = lambda: pipeline
    try:
        fields = invoice_from(truth).model_dump(mode="json")
        body = TestClient(app).post("/invoices/fields", json=fields).json()
        run.ids.append(body["correlation_id"])
    finally:
        app.dependency_overrides.clear()
    assert (body["status"], body["problem_count"]) == ("posted", 0)
    assert not [line for line in run.lines if line["event"].startswith("extraction")]


def test_every_invoice_is_judged_on_its_own_day_and_a_sample_on_its_fixed_one(run, monkeypatch):
    invoice = invoice_from(by_case("future_date"))
    gemini = ScriptedGemini(*[answer("human_review", None)] * 3)
    pipeline = Pipeline(gemini, None, REGISTERS, os.environ["DATABASE_URL"])

    def is_future(on=None):
        problems = pipeline.process(invoice, "nothing", on).facts.problems
        return any("later than the processing date" in p.text for p in problems)

    assert is_future()
    # The service keeps one pipeline for as long as it runs, so the day must not be kept with it.
    monkeypatch.setattr(pipeline_module, "today", lambda: date(2026, 12, 21))
    assert not is_future()
    assert is_future(SAMPLES_DATE)


@pytest.mark.parametrize(("keep", "day"), [("sample", SAMPLES_DATE), ("nothing", None)])
def test_the_endpoint_fixes_the_day_only_for_a_sample(keep, day):
    asked = []

    class Pipeline:
        def process(self, _pdf, _keep, on):
            asked.append(on)
            return pipeline_module.Result("id")

    app.dependency_overrides[get_pipeline] = Pipeline
    try:
        headers = {"Content-Type": "application/pdf"}
        TestClient(app).post(f"/invoices?keep={keep}", content=b"%PDF-", headers=headers)
    finally:
        app.dependency_overrides.clear()
    assert asked == [day]
