from datetime import date, datetime
from zoneinfo import ZoneInfo

# The published samples are printed with fixed dates, so they are always judged on this day. Every
# other invoice is judged on the real day.
SAMPLES_DATE = date(2026, 12, 1)


def today() -> date:
    """The day in Israel. In UTC, an invoice of today would be future-dated just after midnight."""
    return datetime.now(ZoneInfo("Asia/Jerusalem")).date()
