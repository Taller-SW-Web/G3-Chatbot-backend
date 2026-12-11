"""`format_lima_datetime`: customer-facing dates in Lima time (RN-SGT-06, backend#336)."""
import pytest

from src.modules.mod_orders.domain.datetime_format import format_lima_datetime


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-09T22:49:15.039464Z", "09/12/2026 17:49"),
        ("2026-12-09T22:49:15Z", "09/12/2026 17:49"),
        ("2026-12-09T22:49:15+00:00", "09/12/2026 17:49"),
        ("2026-12-09T17:49:00-05:00", "09/12/2026 17:49"),
        # A timestamp without offset is UTC, as Ventas stores it.
        ("2026-12-09T22:49:15", "09/12/2026 17:49"),
        # Crossing midnight in UTC goes back one day in Lima.
        ("2026-12-10T03:30:00Z", "09/12/2026 22:30"),
        ("  2026-11-05T19:05:00Z  ", "05/11/2026 14:05"),
    ],
)
def test_formats_iso_timestamps_in_lima_time(value, expected):
    assert format_lima_datetime(value) == expected


@pytest.mark.parametrize("value", [None, "", "   ", "ayer", "2026-13-40T99:00:00Z", 1733784555])
def test_returns_none_when_the_value_cannot_be_read(value):
    assert format_lima_datetime(value) is None
