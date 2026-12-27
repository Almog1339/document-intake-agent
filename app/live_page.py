"""Shows a run on the demo page while it happens.

The website keeps each run for an hour under a random code. It gives out the code, and accepts a
new state only with the key that it shares with this service.
"""

import logging
import os

import httpx2

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 5


class UnknownCode(Exception):
    """The website never gave out this code, or an hour has passed."""


def _send(method: str, body: dict | None = None, code: str | None = None) -> httpx2.Response:
    return httpx2.request(
        method,
        f"{os.environ['SITE_URL'].rstrip('/')}/api/intake/mail",
        headers={"X-Api-Key": os.environ.get("INTAKE_API_KEY", "")},
        json=body,
        params={"code": code} if code else None,
        timeout=TIMEOUT_SECONDS,
    )


def open_page() -> str | None:
    """A new code, or None when there is no website to show the run on."""
    if not os.environ.get("SITE_URL"):
        return None
    try:
        return _send("POST").raise_for_status().json()["code"]
    except (httpx2.HTTPError, ValueError, KeyError):
        # The decision matters more than the page, so the run goes on without it.
        logger.exception("live_page_failed")
        return None


def show(code: str, state: dict) -> bool:
    """Put the state on the page. False when the website did not take it."""
    if not os.environ.get("SITE_URL"):
        raise UnknownCode
    try:
        response = _send("PUT", {"code": code, "state": state})
        # A 400 to the first state means a malformed code. Later it means a refused report.
        malformed = response.status_code == 400 and state["state"] == "running"
        if response.status_code == 404 or malformed:
            raise UnknownCode
        response.raise_for_status()
    except httpx2.HTTPError:
        logger.exception("live_page_failed")
        return False
    return True


def read(code: str) -> dict:
    """What the website knows about a code: waiting, running, done with the run, or an error."""
    if not os.environ.get("SITE_URL"):
        raise UnknownCode
    response = _send("GET", code=code)
    if response.status_code == 404:
        raise UnknownCode
    return response.raise_for_status().json()


def address(code: str, language: str, action: str = "run") -> str:
    # After the #, so that the code stays out of server logs.
    path = "/he/document-intake" if language == "he" else "/document-intake"
    return f"{os.environ['SITE_URL'].rstrip('/')}{path}#{action}-{code}"
