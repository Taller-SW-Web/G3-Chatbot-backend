"""Pure eligibility rules for a return request (SPEC-21 Req. 1, 2 and 4).

Ventas (F3) already answers `409 PEDIDO_NO_ENTREGADO`, `400 PLAZO_VENCIDO` and
`400 EVIDENCIA_REQUERIDA`, but the channel must not forward a request that is
provably not eligible: the customer would get a G5 error instead of the
channel's own 404/409/400, and a permissive/older G5 could register it.

No framework, network or environment here: only order shapes and dates.
"""
from datetime import datetime, timedelta, timezone
from typing import Any

# SPEC-21: 7 natural days counted from the delivery.
RETURN_WINDOW_DAYS = 7
# SPEC-21 Req. 2: the reasons that imply a defect require at least one evidence.
EVIDENCE_REQUIRED_REASONS = frozenset({"PRODUCTO_DEFECTUOSO"})
DELIVERED_STATE = "ENTREGADO"


def _parse_instant(value: Any) -> datetime | None:
    """ISO 8601 instant (`Z` or offset), or None when it is missing/unparseable."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def delivered_at(order: dict[str, Any]) -> datetime | None:
    """Delivery instant taken from the `ENTREGADO` milestone of the order history.

    G5 publishes the history as `historialEstados`; the fakes and some
    projections use the `historial` alias. None means "no usable timestamp":
    the caller must then defer to Ventas instead of blocking an eligible order.
    """
    for key in ("historialEstados", "historial"):
        history = order.get(key)
        if not isinstance(history, list):
            continue
        for row in history:
            if not isinstance(row, dict):
                continue
            if str(row.get("estado") or "").strip().upper() != DELIVERED_STATE:
                continue
            parsed = _parse_instant(row.get("fecha"))
            if parsed is not None:
                return parsed
    return None


def is_past_return_window(
    delivered: datetime | None, now: datetime, *, days: int = RETURN_WINDOW_DAYS
) -> bool:
    """True only when the delivery is provably older than the window."""
    return delivered is not None and now - delivered > timedelta(days=days)


def requires_evidence(motivo: str) -> bool:
    """SPEC-21 Req. 2: a defect reason needs at least one evidence file."""
    return str(motivo or "").strip().upper() in EVIDENCE_REQUIRED_REASONS
