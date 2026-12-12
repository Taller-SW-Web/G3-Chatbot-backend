"""Peruvian synonyms resolve to real catalog categories (SPEC-06 Req. 2).

Two option sets: the simplified fake catalog used by `PRODUCTS_MODE=fake`
and the seeded G6 taxonomy. The dictionary prefers the G6 name and falls
back to the fake name, never inventing a category that is not present.
"""
import pytest

from src.modules.mod_catalog.domain.product_normalizer import (
    DEFAULT_SYNONYMS,
    ProductNormalizer,
)

FAKE_CATEGORIES = [
    {"category_id": "cat-zapatillas", "name": "Zapatillas"},
    {"category_id": "cat-polos", "name": "Polos"},
    {"category_id": "cat-mochilas", "name": "Mochilas y morrales"},
]

# Category tree seeded in G6 (scripts/seed/mcp/taxonomy de
# G6-Productos-Ofertas-backend), as `GET /categorias` returns it: roots
# Calzado, Ropa, Equipamiento y Accesorios; products live in the level-2
# leaves (Fútbol, Running, Entrenamiento, Medias deportivas, Balones).
G6_CATEGORIES = [
    {"category_id": "cat-calzado", "name": "Calzado", "parent_id": None},
    {"category_id": "cat-futbol", "name": "Fútbol", "parent_id": "cat-calzado"},
    {"category_id": "cat-running", "name": "Running", "parent_id": "cat-calzado"},
    {"category_id": "cat-ropa", "name": "Ropa", "parent_id": None},
    {"category_id": "cat-entrenamiento", "name": "Entrenamiento", "parent_id": "cat-ropa"},
    {"category_id": "cat-medias", "name": "Medias deportivas", "parent_id": "cat-ropa"},
    {"category_id": "cat-equipamiento", "name": "Equipamiento y Accesorios", "parent_id": None},
    {"category_id": "cat-balones", "name": "Balones", "parent_id": "cat-equipamiento"},
]

G6_BRANDS = [{"brand_id": "brand-adidas", "name": "Adidas"}]


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("chimpunes", "cat-zapatillas"),
        ("chimpun", "cat-zapatillas"),
        ("tabas", "cat-zapatillas"),
        ("tachos", "cat-zapatillas"),
        ("tacho", "cat-zapatillas"),
        ("fulbito", "cat-zapatillas"),
        ("zapatillas de fulbito", "cat-zapatillas"),
        # The G6 leaf is absent here, so the fake fallback still applies.
        ("zapatillas de futbol", "cat-zapatillas"),
        ("zapatos de fútbol", "cat-zapatillas"),
        ("buzo", "cat-polos"),
        ("buzos", "cat-polos"),
        ("polo", "cat-polos"),
        ("remera", "cat-polos"),
        ("camiseta", "cat-polos"),
        ("mochila", "cat-mochilas"),
        ("morral", "cat-mochilas"),
        ("canguro", "cat-mochilas"),
    ],
)
def test_alias_resolves_the_real_fake_category(alias, expected):
    normalizer = ProductNormalizer(categories=FAKE_CATEGORIES)

    assert normalizer.normalize_category(alias)["category_id"] == expected


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("zapatilla", "cat-running"),
        ("zapatillas", "cat-running"),
        ("zapas", "cat-running"),
        ("chimpun", "cat-futbol"),
        ("chimpunes", "cat-futbol"),
        ("tabas", "cat-futbol"),
        ("tacho", "cat-futbol"),
        ("tachos", "cat-futbol"),
        ("zapatillas de fulbito", "cat-futbol"),
        ("futbol", "cat-futbol"),
        ("fútbol", "cat-futbol"),
        ("zapatillas de futbol", "cat-futbol"),
        ("zapatillas de fútbol", "cat-futbol"),
        ("zapatos de futbol", "cat-futbol"),
        ("zapatos de fútbol", "cat-futbol"),
        ("buzo", "cat-entrenamiento"),
        ("polo", "cat-entrenamiento"),
        ("ropa", "cat-entrenamiento"),
        ("Ropa", "cat-entrenamiento"),
        ("ropa deportiva", "cat-entrenamiento"),
        ("camisetas", "cat-entrenamiento"),
        ("shorts", "cat-entrenamiento"),
        ("polera", "cat-entrenamiento"),
        ("medias", "cat-medias"),
        ("calcetines", "cat-medias"),
        ("Medias deportivas", "cat-medias"),
        ("balón", "cat-balones"),
        ("pelota", "cat-balones"),
        ("Entrenamiento", "cat-entrenamiento"),
        # No leaf holds backpacks in G6: the root stays as the only candidate.
        ("mochila", "cat-equipamiento"),
    ],
)
def test_alias_aligns_with_the_real_g6_category(alias, expected):
    normalizer = ProductNormalizer(categories=G6_CATEGORIES)

    assert normalizer.normalize_category(alias)["category_id"] == expected


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("zapatillas", "cat-running"),
        ("chimpunes", "cat-futbol"),
    ],
)
def test_normalize_filters_resolves_a_real_g6_leaf_category(query, expected):
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(q=query)

    assert filters.category_id == expected
    assert filters.q is None


def test_brand_filter_still_resolves_with_the_g6_leaf_category():
    normalizer = ProductNormalizer(categories=G6_CATEGORIES, brands=G6_BRANDS)

    filters = normalizer.normalize_filters(q="zapatillas", marca="adidas")

    assert filters.category_id == "cat-running"
    assert filters.brand_id == "brand-adidas"
    assert filters.q is None


def test_unknown_category_stays_unresolved_for_clarification():
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(
        categoria="Inexistente"
    )

    assert filters.category_id is None
    assert filters.unresolved_category == "Inexistente"


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("CHIMPUNES", "cat-zapatillas"),
        ("Tachos", "cat-zapatillas"),
        ("ZAPATILLAS DE FULBITO", "cat-zapatillas"),
        ("Zapatillas de Fúlbito", "cat-zapatillas"),
        ("BÚZO", "cat-polos"),
        ("MÓCHILA", "cat-mochilas"),
    ],
)
def test_alias_is_case_and_accent_insensitive(alias, expected):
    normalizer = ProductNormalizer(categories=FAKE_CATEGORIES)

    assert normalizer.normalize_category(alias)["category_id"] == expected


@pytest.mark.parametrize(
    ("query", "expected_q", "expected_category"),
    [
        ("zapatillas de fulbito", None, "cat-zapatillas"),
        ("zapatillas de fulbito negras", "negras", "cat-zapatillas"),
        ("buzo adidas", "adidas", "cat-polos"),
        ("mochilas y morrales", None, "cat-mochilas"),
    ],
)
def test_multi_word_alias_is_tested_before_its_tokens(
    query, expected_q, expected_category
):
    normalizer = ProductNormalizer(categories=FAKE_CATEGORIES)

    filters = normalizer.normalize_filters(q=query)

    assert filters.category_id == expected_category
    assert filters.q == expected_q


def test_multi_word_alias_wins_over_generic_footwear():
    normalizer = ProductNormalizer(categories=G6_CATEGORIES)

    filters = normalizer.normalize_filters(q="zapatillas de fulbito negras")

    assert filters.category_id == "cat-futbol"
    assert filters.q == "negras"


@pytest.mark.parametrize(
    ("query", "expected_q"),
    [
        ("zapatillas de fútbol", None),
        ("zapatillas de futbol", None),
        ("zapatos de futbol", None),
        ("fútbol", None),
        ("zapatos de fútbol negros", "negros"),
    ],
)
def test_football_footwear_phrase_wins_over_generic_footwear(query, expected_q):
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(q=query)

    assert filters.category_id == "cat-futbol"
    assert filters.q == expected_q


def test_generic_footwear_alias_still_resolves_running():
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(
        q="zapatillas"
    )

    assert filters.category_id == "cat-running"
    assert filters.q is None


@pytest.mark.parametrize(
    ("query", "expected_q", "expected_category"),
    [
        ("ver todas las zapatillas", None, "cat-running"),
        ("algo para correr 10K", None, "cat-running"),
        ("quiero algo para correr", None, "cat-running"),
        ("necesito unas zapatillas por favor", None, "cat-running"),
        ("muéstrame todas las zapatillas puma", "puma", "cat-running"),
        ("busco zapatillas adidas", "adidas", "cat-running"),
        ("tienes zapatillas más baratas?", "mas baratas?", "cat-running"),
        ("necesito unos chimpunes", None, "cat-futbol"),
    ],
)
def test_conversational_fillers_never_reach_the_literal_query(
    query, expected_q, expected_category
):
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(q=query)

    assert filters.category_id == expected_category
    assert filters.q == expected_q


@pytest.mark.parametrize(
    "query",
    [
        "zapatillas adidas duramo sl",
        "zapatillas nike air zoom",
        "zapatillas puma velocity nitro 3",
    ],
)
def test_cleanup_keeps_brand_and_model_tokens(query):
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(q=query)

    assert filters.q == query.split(" ", 1)[1]


def test_distance_fillers_are_dropped_without_a_matched_category():
    # The fake taxonomy has no Running leaf, so the alias survives; the race
    # distance still cannot match product text and must not empty the search.
    filters = ProductNormalizer(categories=FAKE_CATEGORIES).normalize_filters(
        q="algo para correr 10K"
    )

    assert filters.category_id is None
    assert filters.q == "running"


@pytest.mark.parametrize(
    "alias", ["muéstrame", "MUÉSTRAME", "muestrame"]
)
def test_accented_filler_is_case_and_accent_insensitive(alias):
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(
        q=f"{alias} zapatillas"
    )

    assert filters.q is None
    assert filters.category_id == "cat-running"


def test_synonyms_never_invent_a_category_absent_from_the_catalog():
    normalizer = ProductNormalizer(
        categories=[{"category_id": "cat-polos", "name": "Polos"}]
    )

    assert normalizer.normalize_category("chimpunes") is None
    assert normalizer.normalize_category("buzo")["category_id"] == "cat-polos"


def test_default_synonyms_include_the_issue_terms():
    assert {
        "tacho",
        "tachos",
        "buzo",
        "buzos",
        "fulbito",
        "zapatillas de fulbito",
        "futbol",
        "fútbol",
        "zapatillas de futbol",
        "zapatillas de fútbol",
        "zapatos de futbol",
        "zapatos de fútbol",
    } <= set(DEFAULT_SYNONYMS)


@pytest.mark.parametrize(
    ("query", "expected_q", "expected_category"),
    [
        ("ropa", None, "cat-entrenamiento"),
        ("ropa para correr", "running", "cat-entrenamiento"),
        ("shorts adidas", "adidas", "cat-entrenamiento"),
        ("medias", None, "cat-medias"),
    ],
)
def test_clothing_search_uses_the_leaf_that_holds_the_garments(
    query, expected_q, expected_category
):
    """"ropa" used to filter by the root Ropa, which Productos never matches (#383)."""
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(q=query)

    assert filters.category_id == expected_category
    assert filters.q == expected_q


def test_a_parent_without_alias_still_resolves_to_itself():
    """Calzado has no single leaf alias: the root is kept (no invented category)."""
    filters = ProductNormalizer(categories=G6_CATEGORIES).normalize_filters(
        categoria="Calzado"
    )

    assert filters.category_id == "cat-calzado"


@pytest.mark.parametrize(("alias", "expected"), [("ropa", "cat-polos"), ("shorts", "cat-polos"),
                                                 ("polo", "cat-polos")])
def test_clothing_aliases_fall_back_to_the_fake_catalog(alias, expected):
    normalizer = ProductNormalizer(categories=FAKE_CATEGORIES)

    assert normalizer.normalize_category(alias)["category_id"] == expected
