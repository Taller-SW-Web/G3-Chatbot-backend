"""Verifica menciones monetarias del texto final contra datos de herramientas."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

_INTEGER = r"(?:[0-9]{1,3}(?:[., ][0-9]{3})+|[0-9]+)"
_NUMBER_BODY = rf"[-+]?{_INTEGER}(?:[.,][0-9]+)?(?!\d|[.,]\d)"
_NUMBER = rf"(?<![\d.,]){_NUMBER_BODY}"
_AMOUNT = re.compile(
    rf"(?:(?<!\w)(?P<moneda_antes>S/\s*\.?|PEN|US\$|\$)\s*"
    rf"(?:\*{{1,2}})?(?P<antes>{_NUMBER_BODY})(?:\*{{1,2}})?"
    rf"|(?P<despues>{_NUMBER})\s*(?P<moneda_despues>nuevos\s+soles|soles|PEN)\b)",
    re.IGNORECASE,
)
# The optional tail lets "100% de descuento" collapse into one neutral phrase.
_PERCENT = re.compile(
    rf"(?P<numero>{_NUMBER})\s*%(?P<cola>\s+(?:(?:de|del)\s+)?descuentos?\b)?",
    re.IGNORECASE,
)
_DISCOUNT_AFTER = re.compile(
    r"^\s*(?:(?:de|del)\s+)?(?:(?:hasta)\s+)?"
    r"(?:descuentos?|dcto\.?|ahorr\w*|rebajas?|off|menos)\b",
    re.IGNORECASE,
)
_DISCOUNT_BEFORE = re.compile(
    r"\b(?:descuentos?|dcto\.?|ahorr\w*|rebajas?|ofertas?|promoci[oó]n)"
    r"(?:\s+(?:de|del|es|hasta|ahora|solo|por)){0,3}\s*[:=]?\s*$",
    re.IGNORECASE,
)
# A customer's budget is not a product price: its echo is quotable only next to a
# filter phrase (RN-CNV-12, SPEC-05 Req. 7). Keep these regexes anchored to the amount.
_FILTER_BEFORE = re.compile(
    r"\b(?:por\s+debajo\s+de|debajo\s+de|por\s+menos\s+de|menos\s+de|no\s+m[aá]s\s+de|"
    r"m[aá]s\s+de|hasta|desde|como\s+m[aá]ximo|a\s+lo\s+sumo|"
    r"presupuesto(?:\s+(?:es|de|del|m[aá]ximo|m[aá]x\.?)){0,2}|tope(?:\s+de)?|"
    r"l[ií]mite(?:\s+de)?)"
    r"\s*[:=]?\s*(?:S/\s*\.?|PEN)?\s*$",
    re.IGNORECASE,
)
_FILTER_AFTER = re.compile(
    r"^\s*(?:(?:nuevos\s+)?soles\s+)?(?:como\s+m[aá]ximo|como\s+presupuesto|"
    r"de\s+presupuesto|de\s+tope|de\s+l[ií]mite)\b",
    re.IGNORECASE,
)

# Neutral wording: the customer never sees brackets or internal markers (RN-CNV-12, issue #326).
UNVERIFIED_AMOUNT = "ese importe"
UNVERIFIED_DISCOUNT = "ese descuento"
# Used when the discount word stays in the text ("descuento de 20%" -> "descuento de ese porcentaje").
UNVERIFIED_PERCENT = "ese porcentaje"


@dataclass(frozen=True, slots=True)
class ValidatedOutput:
    texto: str
    corregido: bool


def _decimal(texto: str) -> Decimal | None:
    """Parsea formatos PEN comunes y rechaza separadores malformados."""
    signo = ""
    if texto[:1] in {"+", "-"}:
        signo, texto = texto[0], texto[1:]

    decimal_sep: str | None = None
    separadores_decimales = [i for i, char in enumerate(texto) if char in ".,"]
    if separadores_decimales:
        ultimo = separadores_decimales[-1]
        cantidad_final = len(texto) - ultimo - 1
        if 1 <= cantidad_final <= 2:
            decimal_sep = texto[ultimo]
            parte_entera, parte_decimal = texto[:ultimo], texto[ultimo + 1:]
            if decimal_sep in parte_entera:
                return None
        else:
            parte_entera, parte_decimal = texto, ""
    else:
        parte_entera, parte_decimal = texto, ""

    separadores_grupo = {char for char in parte_entera if char in "., "}
    if separadores_grupo:
        if len(separadores_grupo) != 1:
            return None
        separador = next(iter(separadores_grupo))
        grupos = parte_entera.split(separador)
        if not (1 <= len(grupos[0]) <= 3 and grupos[0].isdigit()):
            return None
        if any(len(grupo) != 3 or not grupo.isdigit() for grupo in grupos[1:]):
            return None
        digitos = "".join(grupos)
    else:
        if not parte_entera.isdigit():
            return None
        digitos = parte_entera

    if parte_decimal and not (parte_decimal.isdigit() and len(parte_decimal) <= 2):
        return None
    normalizado = signo + digitos
    if decimal_sep is not None:
        normalizado += "." + parte_decimal
    return Decimal(normalizado)


def extract_pen_amounts(texto: str) -> set[Decimal]:
    """PEN amounts mentioned in server-authored text (e.g. a tool's `texto`)."""
    amounts: set[Decimal] = set()
    for match in _AMOUNT.finditer(texto):
        currency = (match["moneda_antes"] or match["moneda_despues"] or "").upper().strip()
        if currency in {"$", "US$"}:
            continue
        value = _decimal(match["antes"] or match["despues"])
        if value is not None:
            amounts.add(value)
    return amounts


def extract_numbers(texto: str) -> set[Decimal]:
    """Every number a customer wrote, with or without currency ("300", "300.00", "S/ 300").

    Customer evidence only: it proves the user said a number, never that a price is real.
    """
    numbers: set[Decimal] = set()
    for match in re.finditer(_NUMBER, texto):
        value = _decimal(match[0])
        if value is not None:
            numbers.add(abs(value))
    return numbers


def _is_filter_echo(match: re.Match[str]) -> bool:
    """True when the amount sits next to a budget/filter phrase ("menos de S/ 300")."""
    return bool(
        _FILTER_BEFORE.search(match.string[: match.start()])
        or _FILTER_AFTER.match(match.string[match.end():])
    )


class OutputValidator:
    def validar_recomendaciones(self, texto: str, *, productos: list[dict]) -> ValidatedOutput:
        """Replace model-authored factual reasons with a short server-derived intro.

        The carousel cards already show name, price and availability, so the
        text does not repeat them product by product (issue #387): it states how
        many options there are and the lowest price, both read from the rows.
        """
        if not productos:
            return ValidatedOutput(texto, False)
        safe = _recommendation_intro(productos)
        return ValidatedOutput(safe, safe != texto)

    def validar(
        self, texto: str, *, montos: Iterable[Decimal],
        porcentajes: Iterable[Decimal] = (),
        montos_filtro: Iterable[Decimal] = (),
    ) -> ValidatedOutput:
        """El caso de uso extrae valores autorizados de resultados de tools.

        No aceptar listas generadas por el LLM. La salida sustituye menciones
        no respaldadas; el orquestador la publica en fin. Los bloques conservan
        los datos comerciales verídicos. No prueba la asociación producto/precio.

        `montos_filtro` son presupuestos que el cliente dijo y una tool aplicó como
        filtro: solo se aceptan como eco de ese filtro ("menos de S/ 300"), nunca
        como precio de producto (RN-CNV-12, SPEC-05 Req. 7).
        """
        montos_validos, porcentajes_validos = set(montos), set(porcentajes)
        montos_filtro_validos = set(montos_filtro)
        corregido = False

        def importe(match: re.Match[str]) -> str:
            nonlocal corregido
            currency = (match["moneda_antes"] or match["moneda_despues"] or "").upper()
            valor = _decimal(match["antes"] or match["despues"])
            # Tool amounts are PEN. A matching number does not authorize an amount stated in USD.
            if currency.strip() in {"$", "US$"}:
                corregido = True
                return UNVERIFIED_AMOUNT
            if valor in montos_validos:
                return match[0]
            # The customer's budget may be echoed as a filter, never as a product price.
            if valor in montos_filtro_validos and _is_filter_echo(match):
                return match[0]
            corregido = True
            return UNVERIFIED_AMOUNT

        def porcentaje(match: re.Match[str]) -> str:
            nonlocal corregido
            if not (
                match["cola"]
                or _DISCOUNT_AFTER.match(match.string[match.end():])
                or _DISCOUNT_BEFORE.search(match.string[:match.start()])
            ):
                # Composición textil y otras características se verifican en
                # los bloques/prompt; no son porcentajes de descuento.
                return match[0]
            if _decimal(match["numero"]) in porcentajes_validos:
                return match[0]
            corregido = True
            # The tail already consumed "de descuento"; otherwise the discount word stays nearby.
            return UNVERIFIED_DISCOUNT if match["cola"] else UNVERIFIED_PERCENT

        texto = _AMOUNT.sub(importe, texto)
        texto = _PERCENT.sub(porcentaje, texto)
        return ValidatedOutput(texto, corregido)


def _recommendation_intro(productos: list[dict]) -> str:
    """"Te dejo 5 opciones, desde S/ 179.90." with the cheapest priced row."""
    priced = [
        row for row in productos
        if row.get("price") is not None and isinstance(row.get("price_text"), str)
    ]
    cheapest = min(priced, key=lambda row: Decimal(str(row["price"])), default=None)
    count = len(productos)
    if count == 1:
        price = f", a {cheapest['price_text']}" if cheapest else ""
        return f"Te dejo una opción para ti{price}. Tócala para ver tallas y detalles."
    price = f", desde {cheapest['price_text']}" if cheapest else ""
    return f"Te dejo {count} opciones para ti{price}. Toca una para ver tallas y detalles."
