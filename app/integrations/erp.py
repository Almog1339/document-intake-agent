import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx2

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 4
FIRST_DELAY_SECONDS = 1.0
TIMEOUT_SECONDS = 5.0
BUSINESS_STATUSES = (409, 422)


class ErpError(Exception):
    """The invoice was not posted, as far as we know. A person has to handle it."""


class ErpBusinessError(ErpError):
    """The ERP understood the invoice and refused it. Sending it again cannot help."""


class ErpTechnicalError(ErpError):
    """The ERP could not be reached or failed, also after every retry."""


@dataclass(frozen=True)
class Posting:
    document_number: str
    attempts: int


class ErpClient:
    def __init__(self, http: httpx2.Client, sleep: Callable[[float], None] = time.sleep) -> None:
        self._http = http
        self._sleep = sleep

    def post_invoice(self, invoice: dict, idempotency_key: str) -> Posting:
        """Post one invoice. Only technical failures are retried.

        The same key goes with every attempt. When a reply is lost after the ERP saved the
        invoice, the retry then returns the existing document and does not create a second one.
        """
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                response = self._http.post(
                    "/invoices", json=invoice, headers={"Idempotency-Key": idempotency_key}
                )
            except httpx2.TransportError as error:  # Timeouts, refused and dropped connections.
                failure = type(error).__name__
            else:
                if response.is_success:
                    return Posting(response.json()["document_number"], attempt)
                if response.status_code in BUSINESS_STATUSES:
                    body = response.json()
                    raise ErpBusinessError(f"{body['code']}: {body['message']}")
                failure = f"HTTP {response.status_code}"
                if response.status_code < 500 and response.status_code != 429:
                    # Our request or configuration is wrong; the same request will fail again.
                    raise ErpTechnicalError(f"The ERP did not accept the request: {failure}")

            if attempt < MAX_ATTEMPTS:
                delay = FIRST_DELAY_SECONDS * 2 ** (attempt - 1)
                delay *= random.uniform(0.8, 1.2)  # So that parallel workers do not retry at once.
                logger.warning(
                    "erp_retry",
                    extra={
                        "attempt": attempt,
                        "failure": failure,
                        "delay_seconds": round(delay, 2),
                    },
                )
                self._sleep(delay)
        raise ErpTechnicalError(
            f"The ERP was unavailable after {MAX_ATTEMPTS} attempts, last failure: {failure}. "
            "Check in the ERP whether the invoice was saved before posting it by hand."
        )
