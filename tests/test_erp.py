import httpx2
import pytest
from fastapi.testclient import TestClient

from app.api.invoices import connect_erp
from app.integrations.erp import (
    MAX_ATTEMPTS,
    ErpBusinessError,
    ErpClient,
    ErpTechnicalError,
)
from app.integrations.mock_erp import create_app
from app.pipeline import erp_payload
from tests.helpers import by_case, invoice_from

INVOICE = erp_payload(invoice_from(by_case("clean")), "AP-01 §1.1")


@pytest.fixture
def erp():
    """The real client against the real mock ERP, in memory, recording waits instead of waiting."""
    http = TestClient(create_app())
    client = ErpClient(http, sleep=lambda seconds: client.waits.append(seconds))
    client.waits, client.http = [], http
    return client


def simulate(erp, **settings):
    erp.http.put("/simulation", json=settings).raise_for_status()


def test_invoice_gets_a_document_number(erp):
    posting = erp.post_invoice(INVOICE, "key-1")
    assert posting.document_number == "ERP-5100000001"
    assert (posting.attempts, erp.waits) == (1, [])


def test_technical_failure_is_retried_with_growing_waits(erp):
    simulate(erp, fail_next=["error_500", "error_500"])
    posting = erp.post_invoice(INVOICE, "key-1")
    assert posting.attempts == 3
    first, second = erp.waits
    assert 0.8 <= first <= 1.2
    assert 1.6 <= second <= 2.4


def test_technical_failure_gives_up_after_the_last_attempt(erp):
    simulate(erp, fail_next=["error_500"] * 10)
    with pytest.raises(ErpTechnicalError, match="HTTP 500"):
        erp.post_invoice(INVOICE, "key-1")
    assert len(erp.waits) == MAX_ATTEMPTS - 1  # No pointless wait after the last attempt.


def test_lost_reply_does_not_create_a_second_document(erp):
    simulate(erp, fail_next=["lost_reply"])
    posting = erp.post_invoice(INVOICE, "key-1")
    assert posting.attempts == 2
    assert erp.http.get("/invoices").json() == [
        {"document_number": posting.document_number, "invoice_number": INVOICE["invoice_number"]}
    ]


@pytest.mark.parametrize("problem", ["blocked", "duplicate"])
def test_business_error_is_not_retried(erp, problem):
    if problem == "blocked":
        simulate(erp, blocked_suppliers=[INVOICE["supplier_id"]])
        code = "SUPPLIER_BLOCKED"
    else:
        erp.post_invoice(INVOICE, "key-1")
        code = "DUPLICATE_INVOICE"
    with pytest.raises(ErpBusinessError, match=code):
        erp.post_invoice(INVOICE, "key-2")
    assert erp.waits == []


def test_reusing_a_key_for_another_invoice_is_refused(erp):
    erp.post_invoice(INVOICE, "key-1")
    with pytest.raises(ErpBusinessError, match="KEY_REUSED"):
        erp.post_invoice(INVOICE | {"invoice_number": "OTHER-1"}, "key-1")


@pytest.mark.parametrize("error", [httpx2.ReadTimeout, httpx2.ConnectError])
def test_network_failure_is_retried_with_the_same_key(error):
    keys = []

    def respond(request):
        keys.append(request.headers["idempotency-key"])
        if len(keys) < 3:
            raise error("down")
        return httpx2.Response(201, json={"document_number": "ERP-1"})

    http = httpx2.Client(base_url="http://erp", transport=httpx2.MockTransport(respond))
    assert ErpClient(http, sleep=lambda _: None).post_invoice(INVOICE, "key-1").attempts == 3
    assert keys == ["key-1"] * 3


def test_rejected_request_is_not_retried():
    calls = []

    def respond(request):
        calls.append(request)
        return httpx2.Response(401)

    http = httpx2.Client(base_url="http://erp", transport=httpx2.MockTransport(respond))
    with pytest.raises(ErpTechnicalError, match="401"):
        ErpClient(http, sleep=lambda _: None).post_invoice(INVOICE, "key-1")
    assert len(calls) == 1


def test_mock_can_forget_old_invoices():
    http = TestClient(create_app(keep_seconds=0))
    client = ErpClient(http, sleep=lambda _: None)
    first, second = (client.post_invoice(INVOICE, key) for key in ("key-1", "key-2"))
    assert first.document_number != second.document_number


def test_mock_erp_can_run_inside_the_api():
    client = ErpClient(connect_erp("mock"))
    first = client.post_invoice(INVOICE, "in-process")
    assert first.document_number.startswith("ERP-")
    assert client.post_invoice(INVOICE, "in-process") == first
    assert connect_erp("http://erp:8001").base_url.host == "erp"
