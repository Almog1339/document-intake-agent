import asyncio
import json
from typing import get_args

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.guide import MAX_CALLS, TARGETS, TOOLS, Target, get_client
from app.main import app
from tests.test_extraction import client_returning
from tests.test_mcp import SUBMITTING

TEXT = 'Rejected: the מע"מ is wrong, AP-05 §5.1.'
ANSWER = {"text": TEXT, "point_at": "create"}
ASKED = {"question": "Why?", "window": "process", "screen": "Rejected"}


@pytest.fixture
def ask():
    def run(client, headers=None, **asked):
        app.dependency_overrides[get_client] = lambda: client
        return TestClient(app).post("/guide", json=ASKED | asked, headers=headers)

    yield run
    app.dependency_overrides.clear()


def calling(name, arguments, requests, times=1, text=f"{TEXT}\nPOINT: create"):
    """A model that asks for a tool first, and then answers."""
    client = client_returning(ANSWER)

    def respond(request):
        requests.append(json.loads(request.content))
        part = {"text": text}
        if len(requests) <= times:
            part = {"functionCall": {"name": name, "args": arguments}}
        content = {"role": "model", "parts": [part]}
        return httpx2.Response(
            200, json={"candidates": [{"content": content, "finishReason": "STOP"}]}
        )

    http = client._api_client
    http._async_httpx_client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    return client


def test_the_answer_and_what_to_point_at(ask):
    requests = []
    response = ask(calling("", {}, requests, times=0), language="he", names={"create": "יצירה"})
    assert response.json() == ANSWER
    sent = json.dumps(requests[0], ensure_ascii=False)
    assert (
        "יצירה" in sent
        and "Only in Hebrew" in sent
        and "AP-10 §10.1" in sent
        and "Rejected" in sent
    )


def test_a_tool_of_the_mcp_server_is_used(ask):
    requests = []
    assert ask(calling("get_purchase_order", {"po_number": "PO-70113"}, requests)).json() == ANSWER
    assert "Saltmarsh IT Services Ltd." in json.dumps(requests[1])


@pytest.mark.parametrize("name", ["submit_sample_invoice", "list_decisions"])
def test_other_tools_are_neither_offered_nor_run(ask, name, monkeypatch):
    monkeypatch.setattr("app.guide.Client.call_tool", None)
    requests = []
    assert ask(calling(name, {}, requests)).status_code == 200
    assert "There is no tool" in json.dumps(requests[1])
    offered = requests[0]["tools"][0]["functionDeclarations"]
    assert {tool["name"] for tool in offered} == TOOLS
    assert not TOOLS & SUBMITTING


def test_one_question_never_costs_more_than_the_limit(ask):
    requests = []
    client = calling("find_supplier", {"query": "saltmarsh"}, requests, times=99)
    assert ask(client).status_code == 503
    assert len(requests) == MAX_CALLS
    assert requests[-1]["toolConfig"]["functionCallingConfig"]["mode"] == "NONE"


def test_a_number_from_nowhere_is_never_shown(ask):
    requests = []
    made_up = "There is 4,200.00 left on PO-70113.\nPOINT: none"
    client = calling("", {}, requests, times=0, text=made_up)
    assert ask(client, question="What is left on PO-70113?").status_code == 503
    assert len(requests) == MAX_CALLS  # It got the chance to look it up.
    assert "A number in this answer" in json.dumps(requests[1])


def test_a_number_from_a_tool_is_shown_however_it_is_written(ask):
    text = "There is 48,568.8 left.\nPOINT: none"
    client = calling("get_purchase_order", {"po_number": "PO-70113"}, [], text=text)
    assert ask(client).json()["text"] == "There is 48,568.8 left."


def test_a_failure_of_the_model_is_a_clean_503(ask):
    client = calling("", {}, [], times=0)
    client._api_client._async_httpx_client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _: httpx2.Response(429, json={"error": {}}))
    )
    assert ask(client).status_code == 503


def test_it_needs_the_key_and_refuses_long_input(ask, monkeypatch):
    client = calling("", {}, [], times=0)
    assert ask(client, question="x" * 301).status_code == 422
    assert ask(client, screen="x" * 5001).status_code == 422
    monkeypatch.setenv("INTAKE_API_KEY", "secret")
    assert ask(client).status_code == 401
    assert ask(client, headers={"X-Api-Key": "secret"}).status_code == 200


def test_every_target_is_explained():
    assert set(TARGETS) == set(get_args(Target))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Hello.\n\n**POINT: evals**", {"text": "Hello.", "point_at": "evals"}),
        ("Hello.\nPOINT: [Make one]", {"text": "Hello.", "point_at": "create"}),
        ("Hello.\nPOINT: none", {"text": "Hello.", "point_at": None}),
        ("Hello.\nPOINT: approve", {"text": "Hello.", "point_at": None}),
        ("Hello.", {"text": "Hello.", "point_at": None}),
    ],
)
def test_the_last_line_is_not_shown(ask, text, expected):
    assert (
        ask(calling("", {}, [], times=0, text=text), names={"create": "Make one"}).json()
        == expected
    )


def test_a_pointer_without_an_answer_is_refused(ask):
    assert ask(calling("", {}, [], times=0, text="POINT: run")).status_code == 503


def test_a_slow_model_is_given_up_on(ask, monkeypatch):
    async def slow(*_):
        await asyncio.sleep(5)

    monkeypatch.setattr("app.api.guide.SECONDS", 0.05)
    monkeypatch.setattr("app.api.guide.answer", slow)
    assert ask(calling("", {}, [], times=0)).status_code == 503
