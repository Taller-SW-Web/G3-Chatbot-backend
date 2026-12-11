"""Conservative match for generic purchase intent (RN-CNV-05)."""

import unicodedata

_GENERIC_PURCHASE_PHRASES = frozenset({
    "comprar",
    "comprar algo",
    "quiero comprar",
    "quiero comprar algo",
    "quiero comprar un producto",
    "quisiera comprar",
    "quisiera comprar algo",
    "me gustaria comprar",
    "me gustaria comprar algo",
    "quiero algo",
    "quisiera algo",
    "quiero algo para mi hijo",
})


def is_generic_purchase_intent(text: str) -> bool:
    """Match whole phrases so an unrecognized product or qualifier reaches the model."""
    normalized = "".join(
        " " if category.startswith("P") else char
        for char in unicodedata.normalize("NFD", text.casefold())
        if (category := unicodedata.category(char)) != "Mn"
    )
    phrase = " ".join(normalized.split()).removeprefix("por favor ").removesuffix(" por favor")
    return phrase in _GENERIC_PURCHASE_PHRASES
