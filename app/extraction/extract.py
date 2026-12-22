import re
import threading
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

import pypdfium2
from google import genai
from google.genai import types
from pydantic import BaseModel

from app.extraction.prompt import SECOND_LOOK_PROMPT, SYSTEM_PROMPT
from app.models.invoice import KEY_FIELDS, Invoice, LineItem, Status

MODEL = "gemini-3.5-flash-lite"
THINKING = "MEDIUM"

AMOUNTS = ("subtotal", "vat", "total")
DATES = ("invoice_date", "due_date")

_pdfium_lock = threading.Lock()  # PDFium is not thread-safe.


class ExtractionError(Exception):
    """The document could not be turned into an invoice; a person has to handle it."""


# What the model returns. Everything is text here, so that a malformed value reaches our own checks
# and marks one field as unreadable instead of failing the whole document.
class RawField(BaseModel):
    status: Status
    value: str | None
    source_text: str | None
    confidence: float


class RawLineItem(BaseModel):
    description: str
    quantity: str
    unit_price: str
    line_total: str


class RawLineItems(BaseModel):
    status: Status
    value: list[RawLineItem] | None
    confidence: float


class RawInvoice(BaseModel):
    supplier_name: RawField
    supplier_id: RawField
    invoice_number: RawField
    invoice_date: RawField
    due_date: RawField
    currency: RawField
    subtotal: RawField
    vat: RawField
    total: RawField
    po_number: RawField
    line_items: RawLineItems


class SecondLook(BaseModel):
    """The key fields again, transcribed character by character. Used for scans only."""

    supplier_name: str | None
    supplier_id: str | None
    invoice_number: str | None
    invoice_date: str | None
    currency: str | None
    subtotal: str | None
    vat: str | None
    total: str | None
    po_number: str | None


@dataclass(frozen=True)
class Extraction:
    invoice: Invoice
    model: str
    input_tokens: int
    output_tokens: int


def extract(
    pdf: bytes, client: genai.Client, model: str = MODEL, thinking: str = THINKING
) -> Extraction:
    text = _text_layer(pdf)

    def ask(prompt: str, schema: type[BaseModel]) -> tuple[BaseModel, int, int]:
        return _ask(client, pdf, prompt, schema, model, thinking)

    raw, tokens_in, tokens_out = ask(SYSTEM_PROMPT, RawInvoice)
    fields = {
        name: _checked(name, getattr(raw, name), text)
        for name in RawInvoice.model_fields
        if name != "line_items"
    }
    if not text:
        # A scan has no text to check the answer against. The model sometimes fills in a torn or
        # blurred value with high confidence, so it is asked again in a way that invites gaps.
        seen, more_in, more_out = ask(SECOND_LOOK_PROMPT, SecondLook)
        tokens_in, tokens_out = tokens_in + more_in, tokens_out + more_out
        for name in KEY_FIELDS:
            if fields[name]["status"] == "read":
                issue = _disagreement(getattr(raw, name).source_text, getattr(seen, name))
                if issue:
                    fields[name] = _unreadable(fields[name]["confidence"], issue)
    return Extraction(
        invoice=Invoice(**fields, line_items=_checked_lines(raw.line_items, text)),
        model=model,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
    )


def _ask(
    client: genai.Client,
    pdf: bytes,
    prompt: str,
    schema: type[BaseModel],
    model: str,
    thinking: str,
) -> tuple[BaseModel, int, int]:
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Part.from_bytes(data=pdf, mime_type="application/pdf"),
            "Extract the invoice fields.",
        ],
        config=types.GenerateContentConfig(
            system_instruction=prompt,
            response_mime_type="application/json",
            response_schema=schema,
            max_output_tokens=16000,
            thinking_config=types.ThinkingConfig(thinking_level=thinking),
        ),
    )
    reason = response.candidates[0].finish_reason if response.candidates else "BLOCKED"
    # The SDK leaves `parsed` empty when the answer is refused, cut off or not valid JSON.
    if reason != types.FinishReason.STOP or response.parsed is None:
        raise ExtractionError(f"The model did not return a complete extraction: {reason}")
    usage = response.usage_metadata
    # Thinking tokens are billed as output.
    tokens_out = (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
    return response.parsed, usage.prompt_token_count or 0, tokens_out


def _disagreement(first: str, second: str | None) -> str | None:
    """Why two readings of a scanned value do not support each other, or None."""
    if not second:
        return "a second look did not find this value"
    if "?" in second:
        return "a second look found characters that cannot be read"
    # Only letters and digits count: a scan makes dots and commas look alike.
    if _letters_and_digits(first) != _letters_and_digits(second):
        return "two readings of this value disagree"
    return None


def _letters_and_digits(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).casefold()


def _text_layer(pdf: bytes) -> str:
    """All text in the PDF without whitespace; empty for a scan."""
    try:
        with _pdfium_lock, pypdfium2.PdfDocument(pdf) as document:
            pages = [page.get_textpage().get_text_bounded() for page in document]
    except pypdfium2.PdfiumError as error:
        raise ExtractionError("The file is not a readable PDF") from error
    return _squeeze("".join(pages))


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _unreadable(confidence: float, issue: str) -> dict:
    return {"value": None, "status": "unreadable", "confidence": confidence, "issue": issue}


def _checked(name: str, raw: RawField, text: str) -> dict:
    """Turn one model answer into a field, discarding any value the evidence does not support."""
    confidence = min(max(raw.confidence, 0.0), 1.0)
    if raw.status != "read":
        return {"value": None, "status": raw.status, "confidence": confidence}
    if not raw.value or not raw.source_text:
        return _unreadable(confidence, "no value or source text was returned")
    if text and _squeeze(raw.source_text) not in text:
        return _unreadable(confidence, "the source text was not found in the document")

    value = raw.value.strip()
    if name in AMOUNTS:
        value = _decimal(value)
        printed = _decimal(re.sub(r"[^\d.]", "", raw.source_text))
        if value is None or printed is None or abs(value) != printed:
            return _unreadable(confidence, "the amount does not match its source text")
    elif name in DATES:
        try:
            value = date.fromisoformat(value)
        except ValueError:
            return _unreadable(confidence, "not a valid date")
        if not _same_date(value, raw.source_text):
            return _unreadable(confidence, "the date does not match its source text")
    elif name != "currency" and _squeeze(value) != _squeeze(raw.source_text):
        # A currency may be printed as a sign, so its code can differ from the source text.
        return _unreadable(confidence, "the value does not match its source text")
    elif name == "supplier_id" and not re.fullmatch(r"\d{9}", _squeeze(value)):
        # A torn number can look complete to every reading, but not to its format.
        return _unreadable(confidence, "a supplier ID has 9 digits")
    return {"value": value, "status": "read", "confidence": confidence}


def _same_date(value: date, printed: str) -> bool:
    """Whether a date printed as numbers only, day or year first, is this value."""
    parts = re.fullmatch(r"(\d{1,4})[./-](\d{1,2})[./-](\d{1,4})", _squeeze(printed))
    if not parts:
        return True  # shortcut: month names are not checked, add them if one is ever misread
    year, month, day = parts.groups() if len(parts[1]) == 4 else reversed(parts.groups())
    return (value.year % 10 ** len(year), value.month, value.day) == (
        int(year),
        int(month),
        int(day),
    )


def _checked_lines(raw: RawLineItems, text: str) -> dict:
    confidence = min(max(raw.confidence, 0.0), 1.0)
    if raw.status != "read":
        return {"value": None, "status": raw.status, "confidence": confidence}
    lines = []
    for item in raw.value or []:
        numbers = [_decimal(n) for n in (item.quantity, item.unit_price, item.line_total)]
        if None in numbers:
            return _unreadable(confidence, f"a line item has a malformed number: {item}")
        if text and _squeeze(item.description) not in text:
            return _unreadable(confidence, "a line item was not found in the document")
        quantity, unit_price, line_total = numbers
        lines.append(
            LineItem(
                description=item.description,
                quantity=quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
        )
    if not lines:
        return _unreadable(confidence, "no line items were returned")
    return {"value": lines, "status": "read", "confidence": confidence}


def _decimal(text: str) -> Decimal | None:
    # Only well-formed groups such as 3,600.00; "3,60" stays malformed instead of becoming 360.
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", text):
        text = text.replace(",", "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None
