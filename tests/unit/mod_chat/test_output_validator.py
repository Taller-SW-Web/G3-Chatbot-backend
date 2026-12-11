"""SPEC-05 Req. 7: precios respaldados y corrección en el texto para fin."""

from decimal import Decimal

import pytest

from src.modules.mod_chat.domain.output_validator import OutputValidator


@pytest.mark.parametrize("texto,monto", [
    ("Precio S/ 289.90", "289.90"), ("Total PEN 99,90", "99.90"),
    ("Cuesta 299 soles", "299"), ("S/ 1,299.90", "1299.90"),
    ("S/ 1.299,90", "1299.90"), ("Total S/ 1,299", "1299"),
    ("S/. 0.10", "0.10"),
    ("S/ 1 299.90", "1299.90"), ("Descuento S/ -10.00", "-10.00"),
])
def test_precio_coincide_con_herramienta(texto, monto):
    result = OutputValidator().validar(texto, montos=[Decimal(monto)])
    assert result.texto == texto and result.corregido is False


def test_precio_inventado_se_corrige_sin_inventar_reemplazo():
    result = OutputValidator().validar("Cuesta S/ 199.90 y el total es S/ 299.90", montos=[Decimal("299.90")])
    assert result.texto == "Cuesta ese importe y el total es S/ 299.90"
    assert result.corregido


@pytest.mark.parametrize("texto", [
    "No hay nada por menos de S/ 300",
    "No hay nada por debajo de S/ 300",
    "No hay nada hasta S/ 300",
    "Con un presupuesto de S/ 300 no hay nada",
    "El presupuesto es de S/ 300",
    "Tu presupuesto: S/ 300",
    "S/ 300 de presupuesto no alcanza",
    "S/ 300 como presupuesto no alcanza",
])
def test_budget_echo_in_a_filter_phrase_is_not_corrected(texto):
    result = OutputValidator().validar(texto, montos=[], montos_filtro=[Decimal("300")])
    assert result.texto == texto and not result.corregido


def test_budget_echo_is_not_a_product_price():
    """RN-CNV-12: the customer's number is not tool evidence for a product price."""
    result = OutputValidator().validar(
        "Sí, hay una a S/ 300", montos=[], montos_filtro=[Decimal("300")],
    )
    assert result.texto == "Sí, hay una a ese importe"
    assert result.corregido


def test_budget_echo_is_kept_only_in_its_filter_clause():
    result = OutputValidator().validar(
        "Por menos de S/ 300 hay una a S/ 300", montos=[], montos_filtro=[Decimal("300")],
    )
    assert result.texto == "Por menos de S/ 300 hay una a ese importe"
    assert result.corregido


def test_tool_amount_still_wins_over_the_budget():
    result = OutputValidator().validar(
        "Hay una a S/ 300", montos=[Decimal("300")], montos_filtro=[Decimal("300")],
    )
    assert result.texto == "Hay una a S/ 300"
    assert not result.corregido


def test_sin_resultados_no_acepta_precio_ni_descuento():
    result = OutputValidator().validar("Cuesta 10 soles con 100% de descuento", montos=[])
    assert result.texto == "Cuesta ese importe con ese descuento"
    assert result.corregido


def test_porcentaje_respaldado_y_numero_de_talla_sin_moneda():
    text = "Talla 42 con 10% de descuento"
    result = OutputValidator().validar(text, montos=[], porcentajes=[Decimal("10")])
    assert result.texto == text and not result.corregido


def test_precio_negativo_y_miles_con_espacio_no_evaden_validacion():
    result = OutputValidator().validar("S/ -100.00 y S/ 100 000.00", montos=[Decimal("100")])
    assert result.texto == "ese importe y ese importe"
    assert result.corregido


def test_importes_malformados_no_se_aceptan_por_coincidencia_parcial():
    result = OutputValidator().validar(
        "S/ 1234.567; S/ 1.234,567.", montos=[Decimal("1234")],
    )
    assert result.texto == "ese importe; ese importe."
    assert result.corregido


def test_monto_valido_se_valida_aunque_cierre_la_oracion():
    text = "El precio es S/ 1.234,90."
    result = OutputValidator().validar(text, montos=[Decimal("1234.90")])
    assert result.texto == text and not result.corregido


@pytest.mark.parametrize("texto,monto", [
    ("S/.150", "150"),
    ("S/.150.00", "150.00"),
    ("S/ **150**", "150"),
    ("150 nuevos soles", "150"),
])
def test_reconoce_formatos_comunes_de_precios_pen(texto, monto):
    result = OutputValidator().validar(texto, montos=[Decimal(monto)])
    assert result.texto == texto and not result.corregido
    unverified = OutputValidator().validar(texto, montos=[])
    assert unverified.texto == "ese importe" and unverified.corregido


def test_moneda_dolar_se_detecta_pero_no_se_autoriza_con_un_monto_pen():
    result = OutputValidator().validar("$ 50", montos=[Decimal("50")])
    assert result.texto == "ese importe"
    assert result.corregido


def test_importe_no_absorbe_cantidad_adyacente():
    text = "S/ 199.90 2 unidades"
    result = OutputValidator().validar(text, montos=[Decimal("199.90")])
    assert result.texto == text and not result.corregido


@pytest.mark.parametrize("texto", [
    "Polo 100% algodón", "Es 100% original", "100% algodón con 10% de descuento",
])
def test_porcentaje_textil_no_se_confunde_con_descuento(texto):
    result = OutputValidator().validar(texto, montos=[], porcentajes=[Decimal("10")])
    assert result.texto == texto and not result.corregido


@pytest.mark.parametrize("texto", ["Descuento de 100%", "Ofertas: 100%", "100% de descuento", "20% off"])
def test_descuentos_sin_respaldo_se_corrigen(texto):
    result = OutputValidator().validar(texto, montos=[])
    assert result.corregido and "%" not in result.texto


@pytest.mark.parametrize(("texto", "esperado"), [
    ("descuento de hasta 50%", "descuento de hasta ese porcentaje"),
    ("ahorras 30%", "ahorras ese porcentaje"),
    ("un 15% menos", "un ese porcentaje menos"),
    ("15% de dcto", "ese porcentaje de dcto"),
    ("20% de descuento", "ese descuento"),
])
def test_detecta_formas_naturales_de_anunciar_descuento(texto, esperado):
    result = OutputValidator().validar(texto, montos=[], porcentajes=[])
    assert result.texto == esperado
    assert result.corregido


def test_extract_pen_amounts_reads_soles_and_ignores_usd():
    from src.modules.mod_chat.domain.output_validator import extract_pen_amounts

    assert extract_pen_amounts("Cuesta S/ 279.90, antes 329,90 soles o US$ 80") == {
        Decimal("279.90"), Decimal("329.90"),
    }


def test_neutral_wording_keeps_common_phrases_grammatical():
    validator = OutputValidator()
    assert validator.validar("No hay nada por menos de S/ 300", montos=[]).texto == (
        "No hay nada por menos de ese importe"
    )
    assert validator.validar("Tiene 20% de descuento", montos=[]).texto == "Tiene ese descuento"


@pytest.mark.parametrize("texto", [
    "Cuesta S/ 199.90", "Total $ 50", "S/ -100.00 y S/ 100 000.00", "S/ 1234.567",
    "100% de descuento", "descuento de hasta 50%", "ahorras 30%", "15% de dcto",
])
def test_corrected_output_never_contains_brackets_or_markers(texto):
    result = OutputValidator().validar(texto, montos=[], porcentajes=[])
    assert result.corregido
    assert "[" not in result.texto and "]" not in result.texto
    assert "no verificado" not in result.texto


def test_extract_numbers_reads_bare_and_currency_numbers():
    from src.modules.mod_chat.domain.output_validator import extract_numbers

    assert extract_numbers("por debajo de 300") == {Decimal("300")}
    assert extract_numbers("hasta S/ 300.00 o 250 soles") == {Decimal("300"), Decimal("250")}
    assert extract_numbers("sin números") == set()


def test_discount_word_is_not_repeated():
    result = OutputValidator().validar("Tiene un descuento de 20%", montos=[], porcentajes=[])
    assert result.texto == "Tiene un descuento de ese porcentaje"
    assert "descuento de ese descuento" not in result.texto
