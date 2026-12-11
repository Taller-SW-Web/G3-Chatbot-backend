import pytest

from src.modules.mod_chat.domain.purchase_intent import is_generic_purchase_intent


@pytest.mark.parametrize("text", [
    "comprar",
    "  ¡QUIÉRO   COMPRAR! ",
    "quiero algo",
    "Quiero comprar algo, por favor.",
    "quiero comprar un producto",
    "quiero algo para mi hijo",
])
def test_detects_only_generic_purchase_intent(text):
    assert is_generic_purchase_intent(text)


@pytest.mark.parametrize("text", [
    "comprar zapatillas",
    "quiero algo para correr",
    "quiero las adidas duramo",
    "quiero comprar algo talla 38",
    "quiero comprar 38",
    "quiero comprar algo barato",
    "no quiero comprar",
    "mis pedidos",
    "",
])
def test_leaves_specific_or_unrelated_messages_for_the_model(text):
    assert not is_generic_purchase_intent(text)
