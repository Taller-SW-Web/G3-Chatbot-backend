"""`OrderDetailResponse` projects the Ventas payment breakdown (backend#361)."""
from src.shared.application.dto.commerce_contracts_dto import OrderDetailResponse


def _detail(**payment) -> dict:
    return {
        "pedidoId": "PED-2026-00981",
        "canal": "CHATBOT",
        "estado": "PAGADO",
        "estadoEtiqueta": "Pago confirmado",
        "total": 292.40,
        "moneda": "PEN",
        "fechaCreacion": "2026-11-05T19:00:00Z",
        "pago": {
            "subtotal": 299.90,
            "descuentoCupon": 20.00,
            "costoEnvio": 12.50,
            "total": 292.40,
            "moneda": "PEN",
            "metodoPago": "TARJETA_CREDITO",
            "estado": "CONFIRMADO",
            "codigoCupon": "VERANO",
            **payment,
        },
    }


def test_order_detail_response_projects_payment_breakdown():
    detail = OrderDetailResponse.model_validate(_detail())

    assert detail.pago is not None
    assert detail.pago.subtotal == 299.90
    assert detail.pago.descuentoCupon == 20.00
    assert detail.pago.costoEnvio == 12.50
    assert detail.pago.total == 292.40
    assert detail.pago.codigoCupon == "VERANO"


def test_order_detail_response_keeps_pago_null_when_absent():
    payload = _detail()
    del payload["pago"]

    assert OrderDetailResponse.model_validate(payload).pago is None
