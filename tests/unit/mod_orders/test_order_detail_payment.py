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


def test_order_detail_response_keeps_variant_attributes_of_each_line():
    payload = _detail()
    payload["items"] = [
        {
            "productoId": "prod-001",
            "sku": "ADI-IE7261-NEG-42",
            "descripcion": "Adidas Duramo SL",
            "cantidad": 2,
            "precioUnitario": 179.90,
            "talla": "42",
            "color": "Negro",
            "variante": "42 / Negro",
        },
        {
            "productoId": "prod-001",
            "sku": "ADI-IE7261-NEG-40",
            "descripcion": "Adidas Duramo SL",
            "cantidad": 1,
            "precioUnitario": 179.90,
            "talla": "40",
            "color": "Negro",
        },
    ]

    detail = OrderDetailResponse.model_validate(payload)

    assert [(item.talla, item.color, item.variante) for item in detail.items] == [
        ("42", "Negro", "42 / Negro"),
        ("40", "Negro", None),
    ]


def test_order_detail_response_keeps_items_without_variant_attributes():
    payload = _detail()
    payload["items"] = [
        {
            "productoId": "prod-002",
            "sku": "BAL-01",
            "descripcion": "Balón",
            "cantidad": 1,
            "precioUnitario": 49.90,
        }
    ]

    detail = OrderDetailResponse.model_validate(payload)

    assert detail.items[0].talla is None
    assert detail.items[0].color is None
    assert detail.items[0].variante is None
