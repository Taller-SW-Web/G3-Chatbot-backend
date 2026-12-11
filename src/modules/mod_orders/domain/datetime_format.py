"""Customer-facing dates of `mod_orders` in Lima time (RN-SGT-06).

Peru has no daylight saving time, so a fixed UTC-05:00 offset is exact and does
not depend on the tz database being installed (same rule as the chat blocks).
"""
from datetime import datetime, timedelta, timezone
from typing import Any

LIMA = timezone(timedelta(hours=-5), "America/Lima")


def format_lima_datetime(value: Any) -> str | None:
    """`dd/mm/aaaa HH:MM` in Lima time for an ISO-8601 timestamp, None when it cannot be read.

    Accepts the `Z` suffix and microseconds that Ventas sends
    (`2026-12-09T22:49:15.039464Z`); a timestamp without offset is taken as UTC.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(LIMA).strftime("%d/%m/%Y %H:%M")
