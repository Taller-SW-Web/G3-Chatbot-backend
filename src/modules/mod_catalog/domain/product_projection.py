"""Translate G6 commercial attributes into the internal product vocabulary."""
from typing import Any


def _attribute_value(value):
    """G6 value references carry a display name; legacy payloads use strings."""
    if isinstance(value, dict):
        value = value.get("nombre")
    return value.strip() or None if isinstance(value, str) else None


def _dict_rows(value: Any) -> list[dict]:
    """Contract arrays are lists of objects; anything else is ignored."""
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _attribute_rows(data: dict, *, include_identifying: bool) -> list[dict]:
    """`Atributo` rows: product attributes first, then the requested variant level.

    Identifying attributes name the variant (talla/color) and stay in the
    selector; they only contribute names when a product attribute carries a
    bare `valor_id` reference. Non-identifying attributes are characteristics.
    """
    rows = _dict_rows(data.get("attributes"))
    keys = (
        ("identifying_attributes", "non_identifying_attributes")
        if include_identifying
        else ("non_identifying_attributes",)
    )
    for variant in _dict_rows(data.get("variants")):
        for key in keys:
            rows.extend(_dict_rows(variant.get(key)))
    return rows


def _attribute_value_id(row: dict) -> str | None:
    value = row.get("valor")
    if isinstance(value, dict) and value.get("valor_id") is not None:
        return str(value["valor_id"])
    value_id = row.get("valor_id")
    return str(value_id) if value_id is not None else None


def _attribute_value_name(row: dict) -> str | None:
    value = row.get("valor")
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        name = value.get("nombre")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def detail_characteristics(data: dict) -> list[dict[str, str]]:
    """Resolved `{nombre, valor}` pairs for the product detail (SPEC-09).

    G6 sends `Atributo.valor` as a string, as `{"nombre": ...}` or as a bare
    `{"valor_id": ...}` reference. References are named from any attribute in
    the same payload (product attributes and variant identifying or
    non-identifying attributes). An unresolved or empty value is skipped: a
    characteristic without a name is never published.
    """
    names_by_value_id: dict[str, str] = {}
    for row in _attribute_rows(data, include_identifying=True):
        value_id = _attribute_value_id(row)
        name = _attribute_value_name(row)
        if value_id is not None and name is not None:
            names_by_value_id.setdefault(value_id, name)

    def resolved_value(row: dict) -> str | None:
        name = _attribute_value_name(row)
        if name is not None:
            return name
        value_id = _attribute_value_id(row)
        return names_by_value_id.get(value_id) if value_id is not None else None

    characteristics: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in _attribute_rows(data, include_identifying=False):
        name = row.get("nombre")
        value = resolved_value(row)
        if not isinstance(name, str) or not name.strip() or value is None:
            continue
        key = (name.strip().casefold(), value.casefold())
        if key in seen:
            continue
        seen.add(key)
        characteristics.append({"nombre": name.strip(), "valor": value})
    return characteristics


def normalize_detail(data):
    variants = []
    for variant in data.get("variants") or []:
        attributes = {
            row["nombre"].strip().casefold(): _attribute_value(row.get("valor"))
            for row in variant.get("identifying_attributes") or []
            if isinstance(row, dict) and isinstance(row.get("nombre"), str)
        }
        variants.append(
            {
                **variant,
                "talla": attributes.get("talla", _attribute_value(variant.get("talla"))),
                "color": attributes.get("color", _attribute_value(variant.get("color"))),
            }
        )
    brand = data.get("marca") or {}
    return {
        **data,
        "variants": variants,
        "brand_id": data.get("marca_id") or brand.get("marca_id") or data.get("brand_id"),
        "brand_name": brand.get("name") or data.get("brand_name"),
        "category_id": data.get("categoria_id") or data.get("category_id"),
    }


def sellable_skus(data: dict) -> list[str]:
    """Variant SKUs, or the real base SKU only for a product without variants."""
    variants = data.get("variants") or []
    if variants:
        return [str(row["sku"]) for row in variants if row.get("sku")]
    base = data.get("sku_base")
    if data.get("tiene_variantes") is not True and isinstance(base, str) and base.strip():
        return [base]
    return []
