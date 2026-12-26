import httpx2
import pytest

from app.attachments import AttachmentError, fetch_pdf

LINK = "https://files.oaiusercontent.com/a"


def fetch(url, respond, max_bytes=100):
    asked = []

    def handler(request):
        asked.append(str(request.url))
        return respond(request)

    try:
        return fetch_pdf(url, max_bytes, httpx2.MockTransport(handler)), asked
    except AttachmentError as error:
        return str(error), asked


def pdf(_):
    return httpx2.Response(200, content=b"%PDF-1.4")


def redirect_to(url):
    return lambda _: httpx2.Response(302, headers={"location": url})


def test_a_pdf_is_fetched_also_after_a_redirect_between_allowed_hosts():
    assert fetch(LINK, pdf)[0] == b"%PDF-1.4"

    def respond(request):
        return redirect_to(LINK)(request) if request.url.host == "chatgpt.com" else pdf(request)

    assert fetch("https://chatgpt.com/f", respond)[0] == b"%PDF-1.4"


@pytest.mark.parametrize(
    "url",
    [
        "http://files.oaiusercontent.com/a",
        "https://evil.example/a",
        "https://oaiusercontent.com.evil.example/a",
        "https://eviloaiusercontent.com/a",
        "https://files.oaiusercontent.com@evil.example/a",
        "https://files.oaiusercontent.com:8443/a",
        "https://169.254.169.254/latest",
        "https://evil.example\\@files.oaiusercontent.com/a",
        "file:///etc/passwd",
        "https://[broken",
        "",
    ],
)
def test_no_other_address_is_contacted(url):
    message, asked = fetch(url, pdf)
    assert "not a file that was attached" in message
    assert asked == []


def test_a_redirect_to_another_host_is_not_followed():
    message, asked = fetch(LINK, redirect_to("http://127.0.0.1/"))
    assert "not a file that was attached" in message
    assert asked == [LINK]


@pytest.mark.parametrize(
    ("respond", "text"),
    [
        (lambda _: httpx2.Response(200, content=b"%PDF-" + b"x" * 200), "larger than 5 MB"),
        (lambda _: httpx2.Response(200, content=b"<html>"), "not a PDF"),
        (lambda _: httpx2.Response(403), "could not be downloaded"),
        (redirect_to(LINK), "could not be downloaded"),
    ],
)
def test_anything_but_a_small_pdf_is_refused_without_the_link(respond, text):
    message, _ = fetch(LINK, respond)
    assert text in message and "oaiusercontent" not in message
