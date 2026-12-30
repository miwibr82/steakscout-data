from __future__ import annotations

import pytest

from steakscout.models import AppCategory
from steakscout.taxonomy import (
    has_steak_name_signal,
    is_irrelevant_category,
    map_category,
)


@pytest.mark.parametrize(
    ("basic", "primary", "path", "expected"),
    [
        (
            "bar",
            "steakhouse",
            ["food_and_drink", "bar", "pub", "steakhouse"],
            AppCategory.STEAKHOUSE,
        ),
        (
            "bar",
            "steakhouse",
            None,
            AppCategory.STEAKHOUSE,
        ),
        (
            "bar",
            "pub",
            ["food_and_drink", "bar", "pub"],
            AppCategory.PUB,
        ),
        (
            "bar",
            "irish_pub",
            ["food_and_drink", "bar", "irish_pub"],
            AppCategory.PUB,
        ),
        (
            "bar",
            "gastropub",
            ["food_and_drink", "bar", "gastropub"],
            AppCategory.PUB,
        ),
        (
            "hotel",
            "hotel",
            ["accommodation", "hotel", "pub"],
            AppCategory.PUB,
        ),
        (
            "bar",
            "rsl_club",
            ["food_and_drink", "bar", "rsl_club"],
            AppCategory.CLUB,
        ),
        (
            "bar",
            "social_club",
            ["food_and_drink", "bar", "social_club"],
            AppCategory.CLUB,
        ),
        (
            "bar",
            "winery",
            ["food_and_drink", "bar", "winery"],
            AppCategory.WINERY,
        ),
        (
            "restaurant",
            "bistro",
            ["food_and_drink", "restaurant", "bistro"],
            AppCategory.BISTRO,
        ),
        (
            "hotel",
            "hotel",
            ["accommodation", "hotel"],
            AppCategory.HOTEL,
        ),
        (
            "bar",
            "cocktail_bar",
            ["food_and_drink", "bar", "cocktail_bar"],
            AppCategory.BAR,
        ),
        (
            "restaurant",
            "italian_restaurant",
            ["food_and_drink", "restaurant", "italian_restaurant"],
            AppCategory.RESTAURANT,
        ),
        (
            "cafe",
            "coffee_shop",
            ["food_and_drink", "cafe", "coffee_shop"],
            AppCategory.CAFE,
        ),
        (
            "landmark",
            "monument",
            ["places", "landmark", "monument"],
            AppCategory.OTHER,
        ),
    ],
)
def test_map_category_uses_first_match_wins_rules(
    basic: str | None,
    primary: str | None,
    path: object,
    expected: AppCategory,
) -> None:
    assert map_category(basic, primary, path) == expected


@pytest.mark.parametrize(
    ("basic", "primary", "path"),
    [
        ("restaurant", "sushi_restaurant", ["food_and_drink", "restaurant"]),
        ("restaurant", "pizza_restaurant", ["food_and_drink", "restaurant"]),
        ("restaurant", "burger_restaurant", ["food_and_drink", "restaurant"]),
        ("restaurant", "fast_food_restaurant", ["food_and_drink", "restaurant"]),
        ("cafe", "coffee_shop", ["food_and_drink", "cafe"]),
        ("cafe", "ice_cream_shop", ["food_and_drink", "cafe"]),
        ("restaurant", "bakery", ["food_and_drink", "restaurant"]),
        ("restaurant", "vegan_restaurant", ["food_and_drink", "restaurant"]),
    ],
)
def test_irrelevant_categories_are_detected(
    basic: str | None, primary: str | None, path: object
) -> None:
    assert is_irrelevant_category(basic, primary, path)


@pytest.mark.parametrize(
    ("basic", "primary", "path"),
    [
        ("bar", "pub", ["food_and_drink", "bar", "pub"]),
        ("restaurant", "steakhouse", ["food_and_drink", "restaurant"]),
        ("bar", "bar", ["food_and_drink", "bar"]),
        ("restaurant", "italian_restaurant", ["food_and_drink", "restaurant"]),
    ],
)
def test_relevant_categories_are_not_irrelevant(
    basic: str | None, primary: str | None, path: object
) -> None:
    assert not is_irrelevant_category(basic, primary, path)


@pytest.mark.parametrize(
    "name",
    ["The Steak Grill", "Taylors Lakes Hotel", "The Local Pub", "Char Grill House"],
)
def test_names_with_steak_signals_are_plausible(name: str) -> None:
    assert has_steak_name_signal(name)


@pytest.mark.parametrize("name", ["Corner Kitchen", "Sakura", "The Rooftop"])
def test_names_without_steak_signals_are_not_plausible(name: str) -> None:
    assert not has_steak_name_signal(name)
