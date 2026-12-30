from __future__ import annotations

import re

from .models import AppCategory

_IRRELEVANT_CATEGORY_RE = re.compile(
    r"(?<![a-z])("
    r"sushi|dessert|ice[\s_-]?cream|coffee|juice|bak(?:ery|eries|er)|"
    r"sandwich|pizza|burger|hamburger|fast[\s_-]?food|kebab|vegan"
    r")"
)

_STEAK_NAME_SIGNAL_RE = re.compile(
    r"(?<![a-z])("
    r"steaks?|steakhouse|steak[\s-]?house|grills?|grilled|chargrill|"
    r"char[\s-]?grill|chophouse|chop[\s-]?house|pub|tavern|hotel|bistro|"
    r"brasserie|bbq|barbecue|smokehouse|ribs?|butcher|meat"
    r")(?![a-z])"
)


def category_path_tokens(category_path: object) -> list[str]:
    if category_path is None:
        return []
    if isinstance(category_path, str):
        raw = [part for part in re.split(r"[/>,|]", category_path)]
    elif isinstance(category_path, (list, tuple)):
        raw = [str(part) for part in category_path]
    else:
        return []
    return [token.strip().lower() for token in raw if token and token.strip()]


_path_tokens = category_path_tokens


def _contains(tokens: list[str], needle: str) -> bool:
    return any(needle in token for token in tokens)


def _normalise_signal_text(*values: object) -> str:
    parts: list[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            parts.extend(str(item) for item in value if item is not None)
        else:
            parts.append(str(value))
    text = " ".join(parts).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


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


def is_irrelevant_category(
    basic_category: str | None,
    category_primary: str | None,
    category_path: object,
) -> bool:
    """True for clearly non-steak categories excluded before crawling."""
    tokens = _path_tokens(category_path)
    text = _normalise_signal_text(basic_category, category_primary, *tokens)
    return bool(_IRRELEVANT_CATEGORY_RE.search(text))


def has_steak_name_signal(name: str) -> bool:
    """Cheap name-level plausibility check for ambiguous categories (§5.4)."""
    text = _normalise_signal_text(name)
    return bool(_STEAK_NAME_SIGNAL_RE.search(text))
