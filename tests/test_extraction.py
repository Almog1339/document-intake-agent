import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx2
import pytest
from google import genai

from app.extraction.extract import ExtractionError, _same_date, extract
from app.extraction.validation import amount_errors
from app.models.invoice import KEY_FIELDS
from scripts.eval_extraction import run, score, summarise
from scripts.generate_samples import LAYOUTS

SAMPLES = Path(__file__).parent.parent / "data/samples"


def load(sample_id):
    truth = json.loads((SAMPLES / f"{sample_id}.json").read_text())
    return (SAMPLES / f"{sample_id}.pdf").read_bytes(), truth


def perfect_answer(truth):
    """What a model that reads everything correctly would return."""
    answer = {}
    for name, field in truth["fields"].items():
        value = field["value"]
        answer[name] = {"value": value, "status": field["status"], "confidence": 0.99}
        if name != "line_items":
            source = value
            if value and name in ("subtotal", "vat", "total"):
                source = f"{Decimal(value):,.2f}"
            if value and name.endswith("_date"):
                layout = LAYOUTS[int(truth["id"][-3:]) % len(LAYOUTS)]
                source = date.fromisoformat(value).strftime(layout["date"])
            answer[name]["source_text"] = source
    return answer


def client_returning(answer, finish_reason="STOP", requests=None, status=200, second=None):
    """The real SDK with only the network replaced, so the request itself is exercised too.

    The second look at a scan is answered with `second`, or else confirms the first reading.
    """

    def respond(request):
        if "Transcribe the ink" in request.content.decode():
            echo = {k: v["source_text"] for k, v in answer.items() if k in KEY_FIELDS}
            return reply(echo | (second or {}))
        return reply(answer, request)

    def reply(answer, request=None):
        if requests is not None and request is not None:
            requests.append(json.loads(request.content))
        if status != 200:
            return httpx2.Response(status, json={"error": {"code": status, "message": "quota"}})
        text = answer if isinstance(answer, str) else json.dumps(answer)
        body = {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": text}]},
                    "finishReason": finish_reason,
                }
            ],
            "modelVersion": "gemini-3.8-flash",
            "usageMetadata": {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 200,
                "thoughtsTokenCount": 50,
            },
        }
        return httpx2.Response(200, json=body)

    http_client = httpx2.Client(transport=httpx2.MockTransport(respond))
    return genai.Client(api_key="test", http_options={"httpx_client": http_client})


@pytest.mark.parametrize("sample_id", [p.stem for p in sorted(SAMPLES.glob("*.pdf"))])
def test_correct_answer_is_kept_unchanged(sample_id):
    pdf, truth = load(sample_id)
    result = extract(pdf, client_returning(perfect_answer(truth)))
    assert score(truth, result.invoice)["wrong"] == []
    looks = 2 if truth["scanned"] else 1
    # Output includes thinking.
    assert (result.input_tokens, result.output_tokens) == (1000 * looks, 250 * looks)


@pytest.mark.parametrize("sample_id", ["invoice-004", "invoice-034", "invoice-037"])
def test_destroyed_fields_stay_null_and_uncertain(sample_id):
    pdf, truth = load(sample_id)
    invoice = extract(pdf, client_returning(perfect_answer(truth))).invoice
    destroyed = {k for k, f in truth["fields"].items() if f["status"] == "unreadable"}
    assert destroyed
    assert set(invoice.uncertain_key_fields()) == destroyed
    assert all(getattr(invoice, name).value is None for name in destroyed)


def test_value_that_is_not_in_the_document_is_discarded():
    pdf, truth = load("invoice-003")
    answer = perfect_answer(truth)
    answer["invoice_number"].update(value="INV-99999", source_text="INV-99999")

    field = extract(pdf, client_returning(answer)).invoice.invoice_number

    assert (field.value, field.status) == (None, "unreadable")
    assert "not found in the document" in field.issue


def test_value_that_contradicts_its_own_source_text_is_discarded():
    pdf, truth = load("invoice-003")
    answer = perfect_answer(truth)
    answer["total"]["value"] = "1.00"

    field = extract(pdf, client_returning(answer)).invoice.total

    assert (field.value, field.status) == (None, "unreadable")


@pytest.mark.parametrize(
    ("name", "value"), [("total", "about 900"), ("invoice_date", "soon"), ("total", "NaN")]
)
def test_malformed_value_is_unreadable_and_not_guessed(name, value):
    pdf, truth = load("invoice-020")  # A scan has no text layer, so only the format is checked.
    answer = perfect_answer(truth)
    answer[name].update(value=value, source_text=value)
    field = getattr(extract(pdf, client_returning(answer)).invoice, name)
    assert (field.value, field.status) == (None, "unreadable")


def test_a_blank_value_is_unreadable_and_not_missing():
    pdf, truth = load("invoice-003")
    answer = perfect_answer(truth)
    answer["invoice_number"].update(value=" ", source_text=" ")
    assert extract(pdf, client_returning(answer)).invoice.invoice_number.status == "unreadable"


def test_value_marked_absent_is_dropped():
    pdf, truth = load("invoice-003")
    answer = perfect_answer(truth)
    answer["due_date"]["status"] = "absent"
    assert extract(pdf, client_returning(answer)).invoice.due_date.value is None


def test_low_confidence_key_field_is_uncertain():
    pdf, truth = load("invoice-003")
    answer = perfect_answer(truth)
    answer["total"]["confidence"] = 0.84
    answer["vat"]["confidence"] = 0.85
    invoice = extract(pdf, client_returning(answer)).invoice
    assert invoice.uncertain_key_fields() == ["total"]


@pytest.mark.parametrize(
    ("answer", "finish_reason"),
    [
        ("I can't help with that.", "SAFETY"),
        ('{"supplier_name": {"va', "MAX_TOKENS"),
        ("not json", "STOP"),
    ],
)
def test_incomplete_answer_raises(answer, finish_reason):
    pdf, _ = load("invoice-003")
    with pytest.raises(ExtractionError):
        extract(pdf, client_returning(answer, finish_reason))


def test_file_that_is_not_a_pdf_is_rejected_before_any_request():
    requests = []
    with pytest.raises(ExtractionError):
        extract(b"not a pdf", client_returning({}, requests=requests))
    assert requests == []


def test_request_carries_the_document_and_no_ground_truth():
    pdf, truth = load("invoice-019")
    requests = []
    extract(pdf, client_returning(perfect_answer(truth), requests=requests))
    [request] = requests
    assert request["contents"][0]["parts"][0]["inlineData"]["mime_type"] == "application/pdf"
    assert request["generationConfig"]["responseSchema"]["required"]
    sent = json.dumps(request)
    assert truth["id"] not in sent
    assert truth["note"] not in sent
    assert truth["case"] not in sent


def test_amount_errors_do_not_touch_confidence():
    truths = [json.loads(p.read_text()) for p in sorted(SAMPLES.glob("*.json"))]
    truth = next(t for t in truths if t["case"] == "arithmetic_error")
    answer = perfect_answer(truth)
    pdf = (SAMPLES / truth["file"]).read_bytes()
    invoice = extract(pdf, client_returning(answer)).invoice
    assert amount_errors(invoice) == ["subtotal plus VAT differs from the total by 270.00"]
    assert "total" not in invoice.uncertain_key_fields()


def test_score_counts_invented_values_separately():
    pdf, truth = load("invoice-037")
    answer = perfect_answer(truth)
    # The tempting mistake: computing a destroyed total from subtotal and VAT.
    answer["total"] = {
        "value": "5664.00",
        "source_text": "5,664.00",
        "status": "read",
        "confidence": 0.9,
    }
    scored = score(truth, extract(pdf, client_returning(answer)).invoice)
    assert scored["invented"] == ["total"]
    assert [w["field"] for w in scored["wrong"]] == ["total"]


def test_failed_document_counts_as_wrong_in_the_summary():
    good = {
        "wrong": [],
        "invented": [],
        "false_alarms": [],
        "missed_alarms": [],
        "seconds": 1,
        "cost_usd": 0.01,
    }
    summary = summarise([good, {"error": "ExtractionError: refused"}])
    assert summary["failed_documents"] == 1
    assert (summary["key_fields_correct"], summary["key_fields_total"]) == (9, 18)


def test_run_stops_at_the_quota_and_resumes_without_repeating_work(tmp_path):
    paths = sorted(SAMPLES.glob("*.json"))[:3]
    output = tmp_path / "results.json"
    _, truth = load(paths[0].stem)

    run(paths[:1], client_returning(perfect_answer(truth)), "gemini-3.8-flash", "LOW", output)
    exhausted = client_returning({}, status=429)
    partial = run(paths, exhausted, "gemini-3.8-flash", "LOW", output)

    assert [r["id"] for r in partial] == [paths[0].stem]
    requests = []
    run(paths[:1], client_returning({}, requests=requests), "gemini-3.8-flash", "LOW", output)
    assert requests == []


def test_results_from_a_different_prompt_or_setting_are_not_reused(tmp_path):
    paths = sorted(SAMPLES.glob("*.json"))[:1]
    output = tmp_path / "results.json"
    _, truth = load(paths[0].stem)
    requests = []
    for effort in ("LOW", "HIGH"):
        client = client_returning(perfect_answer(truth), requests=requests)
        run(paths, client, "gemini-3.8-flash", effort, output)
    assert len(requests) == 2


@pytest.mark.parametrize(
    ("printed", "expected"), [("5,340.00", Decimal("5340.00")), ("5,34", None), ("5.340,00", None)]
)
def test_thousands_separators_are_accepted_only_when_well_formed(printed, expected):
    pdf, truth = load("invoice-020")
    answer = perfect_answer(truth)
    answer["line_items"]["value"][1]["line_total"] = printed
    lines = extract(pdf, client_returning(answer)).invoice.line_items
    assert (lines.value[1].line_total if lines.value else None) == expected


@pytest.mark.parametrize(
    ("second", "reason"),
    [
        ("5,6?", "cannot be read"),
        ("5,663.00", "disagree"),
        (None, "did not find"),
    ],
)
def test_scanned_value_needs_a_second_reading_that_agrees(second, reason):
    pdf, truth = load("invoice-037")
    answer = perfect_answer(truth)
    # The model fills in the covered total, as it sometimes does, and is sure of it.
    answer["total"] = {
        "value": "5664.00",
        "source_text": "5,664.00",
        "status": "read",
        "confidence": 0.99,
    }
    client = client_returning(answer, second={"total": second})
    invoice = extract(pdf, client).invoice
    assert (invoice.total.value, invoice.total.status) == (None, "unreadable")
    assert reason in invoice.total.issue
    assert invoice.vat.status == "read"


def test_second_look_ignores_punctuation_and_case():
    pdf, truth = load("invoice-020")
    client = client_returning(
        perfect_answer(truth), second={"total": "21.523,20", "currency": "ils"}
    )
    assert extract(pdf, client).invoice.uncertain_key_fields() == []


def test_supplier_id_must_have_nine_digits():
    """A number torn to 9901 was read the same way twice in the second-look measurement."""
    pdf, truth = load("invoice-020")
    answer = perfect_answer(truth)
    answer["supplier_id"].update(value="9901", source_text="9901")
    field = extract(pdf, client_returning(answer)).invoice.supplier_id
    assert (field.value, field.status, field.issue) == (
        None,
        "unreadable",
        "a supplier ID has 9 digits",
    )


@pytest.mark.parametrize(
    ("printed", "value", "same"),
    [
        ("23.11.26", "2026-11-23", True),
        ("23.11.26", "2023-11-26", False),  # returned by the model in the last hard run
        ("03/04/2025", "2025-04-03", True),
        ("03/04/2025", "2025-05-03", False),
        ("03/04/2025", "2025-03-04", False),
        ("2026-11-23", "2026-11-23", True),
        ("2026-11-23", "2026-11-22", False),
        ("23 Nov 2026", "2026-11-23", True),
    ],
)
def test_numeric_date_must_match_its_source_text(printed, value, same):
    assert _same_date(date.fromisoformat(value), printed) is same
