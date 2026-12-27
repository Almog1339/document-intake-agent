"""Fetches a file that a person attached in ChatGPT.

ChatGPT gives a tool a temporary link and not the file. The link comes from whoever calls this
public server, so only OpenAI's own hosts are ever contacted, also after a redirect.
"""

from urllib.parse import urlsplit

import httpx2

HOSTS = ("oaiusercontent.com", "chatgpt.com", "openai.com")
MAX_REDIRECTS = 3
TIMEOUT_SECONDS = 15


class AttachmentError(Exception):
    """The file could not be used. The message is for the assistant."""


def fetch_pdf(url: str, max_bytes: int, transport: httpx2.BaseTransport | None = None) -> bytes:
    try:
        with httpx2.Client(timeout=TIMEOUT_SECONDS, transport=transport) as http:
            for _ in range(MAX_REDIRECTS + 1):
                _check(url)
                with http.stream("GET", url) as response:
                    if response.is_redirect:
                        url = str(response.url.join(response.headers["location"]))
                        continue
                    response.raise_for_status()
                    return _read(response, max_bytes)
    except (httpx2.HTTPError, httpx2.InvalidURL, KeyError):
        # Without the link: it opens the person's file to anyone who has it.
        raise AttachmentError("The attached file could not be downloaded.") from None
    raise AttachmentError("The attached file could not be downloaded.")


def _check(url: str) -> None:
    try:
        parts = urlsplit(url)
        allowed = parts.scheme == "https" and parts.port in (None, 443) and not parts.username
    except ValueError:
        allowed = False
    host = (parts.hostname or "") if allowed else ""
    if not any(host == name or host.endswith(f".{name}") for name in HOSTS):
        raise AttachmentError("This is not a file that was attached in ChatGPT.")


def _read(response: httpx2.Response, max_bytes: int) -> bytes:
    content = bytearray()
    for chunk in response.iter_bytes():
        content += chunk
        if len(content) > max_bytes:
            raise AttachmentError("The attached file is larger than 5 MB.")
    if not content.startswith(b"%PDF-"):
        raise AttachmentError("The attached file is not a PDF.")
    return bytes(content)
