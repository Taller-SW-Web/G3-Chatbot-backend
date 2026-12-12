"""Enrutamiento recomendar/buscar/outfit y ropa fuera del rubro deportivo en el prompt del sistema."""
from __future__ import annotations

import pytest

from src.modules.mod_chat.application.prompts.system_prompt import (
    SYSTEM_PROMPT_VERSION,
    build_system_prompt,
)


@pytest.fixture(scope="module")
def prompt() -> str:
    return build_system_prompt("SportBot", first_reply=False)


def test_prompt_version_is_bumped():
    assert SYSTEM_PROMPT_VERSION == "v7"


def test_recommendation_with_named_type_sends_tipo_producto(prompt: str):
    assert "usa recomendar_productos con `actividad` y `tipoProducto`" in prompt
    assert '"recomienda zapatillas para el gym"' in prompt
    assert "entre 3 y 5 productos" in prompt


def test_search_wording_routes_to_buscar_productos_up_to_ten(prompt: str):
    assert '"busco", "quiero ver" o "muéstrame"' in prompt
    assert "usa buscar_productos, que muestra hasta 10 productos" in prompt


def test_any_outfit_request_goes_through_recomendar_productos(prompt: str):
    assert '"outfit" o "conjunto completo"' in prompt
    assert '`uso: "outfit"`' in prompt
    assert "¿Para quién es el outfit?" in prompt
    assert "nunca respondas un outfit con buscar_productos" in prompt


def test_non_sports_clothing_gets_a_kind_refusal_without_product_tools(prompt: str):
    assert '"ropa para salir"' in prompt
    assert '"terno"' in prompt
    assert '"vestido de gala"' in prompt
    assert "la tienda solo vende ropa deportiva y calzado deportivo" in prompt
    assert "no uses herramientas de productos" in prompt


def test_existing_guardrails_remain(prompt: str):
    assert "Una intención genérica de compra" in prompt
    assert "llama directamente a agregar_al_carrito" in prompt
    assert "usa consultar_seguimiento directamente" in prompt
