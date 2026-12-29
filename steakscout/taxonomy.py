from __future__ import annotations

import re

from .models import AppCategory


def _path_tokens(category_path: object) -> list[str]:
    if category_path is None:
        return []
    if isinstance(category_path, str):
        raw = [part for part in re.split(r"[/>,|]", category_path)]
    elif isinstance(category_path, (list, tuple)):
        raw = [str(part) for part in category_path]
    else:
        return []
    return [token.strip().lower() for token in raw if token and token.strip()]


def _contains(tokens: list[str], needle: str) -> bool:
    return any(needle in token for token in tokens)


def map_category(
    basic_category: str | None,
    category_primary: str | None,
    category_path: object,
) -> AppCategory:
    """Map Overture taxonomy to the closed app category set (SPEC §4.4)."""
    tokens = _path_tokens(category_path)
    primary = (category_primary or "").strip().lower()
    basic = (basic_category or "").strip().lower()

    if primary == "steakhouse" or _contains(tokens, "steakhouse"):
        return AppCategory.STEAKHOUSE
    if _contains(tokens, "pub"):
        return AppCategory.PUB
    if _contains(tokens, "club"):
        return AppCategory.CLUB
    if _contains(tokens, "winery"):
        return AppCategory.WINERY
    if _contains(tokens, "bistro"):
        return AppCategory.BISTRO
    if _contains(tokens, "hotel"):
        return AppCategory.HOTEL
    if basic == "bar":
        return AppCategory.BAR
    if basic == "restaurant":
        return AppCategory.RESTAURANT
    if basic == "cafe":
        return AppCategory.CAFE
    return AppCategory.OTHER
