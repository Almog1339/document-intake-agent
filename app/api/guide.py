import asyncio
import logging
from typing import Annotated

import httpx2
from fastapi import APIRouter, Depends, HTTPException
from google import genai
from google.genai import errors

from app.api.invoices import check_api_key
from app.guide import NoReply, Question, Reply, answer, get_client

log = logging.getLogger(__name__)
router = APIRouter()

SECONDS = 25  # Some answers took a minute. By then the visitor has given up.


@router.post("/guide", dependencies=[Depends(check_api_key)])
async def ask_guide(asked: Question, client: Annotated[genai.Client, Depends(get_client)]) -> Reply:
    """A question about the demo page. The website holds the key and limits the visitors."""
    try:
        async with asyncio.timeout(SECONDS):
            return await answer(client, asked)
    except (errors.APIError, httpx2.HTTPError, TimeoutError, NoReply) as error:
        # Never the question itself: it is the visitor's.
        log.warning("guide_failed", extra={"error": type(error).__name__})
        raise HTTPException(503, "The guide is busy.") from None
