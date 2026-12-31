from __future__ import annotations

import re
from datetime import date

from selectolax.lexbor import LexborHTMLParser

from .models import Special, WEEKDAY_ORDER, SourceKind, Weekday

_DAY_MAP = {
    "mon": "mon",
    "monday": "mon",
    "tue": "tue",
    "tues": "tue",
    "tuesday": "tue",
    "wed": "wed",
    "weds": "wed",
    "wednesday": "wed",
    "thu": "thu",
    "thur": "thu",
    "thurs": "thu",
    "thursday": "thu",
    "fri": "fri",
    "friday": "fri",
    "sat": "sat",
    "saturday": "sat",
    "sun": "sun",
    "sunday": "sun",
}

_DAY_WORDS = (
    r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:s|nesday)?|"
    r"thu(?:r(?:s(?:day)?)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
)
_MONTHS = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|"
    r"nov(?:ember)?|dec(?:ember)?)"
)
_RANGE_SEPARATORS = {"-", "–", "—", "/", "to", "through", "thru"}
_ALL_DAYS = tuple(WEEKDAY_ORDER)

_GROUP_PATTERNS = (
    (
        re.compile(
            r"\b(?:daily|every\s+day|everyday|every\s+night|nightly|"
            r"7\s*days?(?:\s+a\s+week)?|7\s*nights?|7/7|all\s+week|all\s+nights)\b"
        ),
        _ALL_DAYS,
    ),
    (
        re.compile(r"\b(?:weekdays?|weeknights?|weekday\s+nights?)\b"),
        ("mon", "tue", "wed", "thu", "fri"),
    ),
    (re.compile(r"\bweekends?\b"), ("sat", "sun")),
)

_STEAK_TERMS = (
    "steak",
    "rump",
    "scotch fillet",
    "rib eye",
    "ribeye",
    "rib-eye",
    "rib fillet",
    "porterhouse",
    "t-bone",
    "t bone",
    "tbone",
    "eye fillet",
    "tenderloin",
    "sirloin",
    "new york strip",
    "strip loin",
    "striploin",
    "flank",
    "skirt",
    "hanger",
    "onglet",
    "bavette",
    "tri-tip",
    "flat iron",
    "blade",
    "chuck",
    "picanha",
    "minute steak",
    "cube steak",
    "topside",
    "silverside",
    "surf & turf",
    "surf 'n' turf",
)

_SPECIES_WORDS = {
    "lamb",
    "pork",
    "veal",
    "chicken",
    "turkey",
    "salmon",
    "tuna",
    "fish",
    "venison",
    "kangaroo",
    "cauliflower",
    "mushroom",
}

_NON_STEAK_FORMS = (
    "sandwich",
    "sandwiches",
    "burger",
    "burgers",
    "wrap",
    "wraps",
    "roll",
    "rolls",
    "panini",
    "paninis",
    "toastie",
    "toasties",
    "slider",
    "sliders",
    "pie",
    "pies",
    "sub",
    "subs",
    "cheesesteak",
    "cheese steak",
    "kebab",
    "kebabs",
    "skewer",
    "skewers",
    "satay",
    "taco",
    "tacos",
    "burrito",
    "burritos",
    "salad",
    "salads",
    "soup",
    "soups",
    "pasta",
    "pizza",
    "pizzas",
    "rissole",
    "rissoles",
    "meatball",
    "meatballs",
    "sausage",
    "sausages",
    "banger",
    "bangers",
    "spring roll",
    "spring rolls",
    "dumpling",
    "dumplings",
    "gyoza",
    "yiros",
    "gyro",
    "gyros",
)


def _phrase_pattern(phrase: str) -> str:
    escaped = re.escape(phrase).replace(r"\ ", r"[\s-]+")
    return rf"(?<![a-z]){escaped}(?![a-z])"


_STEAK_RE = re.compile(
    "|".join(
        _phrase_pattern(term) for term in sorted(_STEAK_TERMS, key=len, reverse=True)
    )
)
_NON_STEAK_FORM_RE = re.compile(
    "|".join(
        _phrase_pattern(term)
        for term in sorted(_NON_STEAK_FORMS, key=len, reverse=True)
    )
)
_DAY_TOKEN_RE = re.compile(r"([A-Za-z]+)\.?")
_PRICE_RE = re.compile(r"\$\s?(\d+(?:\.\d{1,2})?)")


def _day_for_word(word: str) -> str | None:
    lowered = word.lower()
    if lowered in _DAY_MAP:
        return _DAY_MAP[lowered]
    if lowered.endswith("s") and lowered[:-1] in _DAY_MAP:
        return _DAY_MAP[lowered[:-1]]
    return None


def parse_weekdays(text: str) -> list[Weekday]:
    """Parse weekday tokens, lists and ranges into canonical sorted weekdays."""
    lowered = text.lower()
    days: set[str] = set()
    for pattern, group_days in _GROUP_PATTERNS:
        if pattern.search(lowered):
            days.update(group_days)

    tokens: list[tuple[int, int, str]] = []
    for match in _DAY_TOKEN_RE.finditer(text):
        day = _day_for_word(match.group(1))
        if day is not None:
            tokens.append((match.start(), match.end(), day))
            days.add(day)

    # Ranges (e.g. tue-thu, tue to thu, fri/mon) expand inclusively and may wrap.
    for index in range(len(tokens) - 1):
        _, end_pos, start_day = tokens[index]
        next_start, _, next_day = tokens[index + 1]
        between = text[end_pos:next_start].strip().lower()
        if between in _RANGE_SEPARATORS:
            start_idx = WEEKDAY_ORDER.index(start_day)
            end_idx = WEEKDAY_ORDER.index(next_day)
            cursor = start_idx
            while True:
                days.add(WEEKDAY_ORDER[cursor])
                if cursor == end_idx:
                    break
                cursor = (cursor + 1) % 7

    return sorted(days, key=WEEKDAY_ORDER.index)  # type: ignore[arg-type]


def is_recurring_offer(text: str, days: list[Weekday]) -> bool:
    if not days:
        return False
    lowered = text.lower()
    if re.search(rf"\b(?:this|next)\s+{_DAY_WORDS}\b", lowered):
        return False
    if re.search(r"\b(?:tonight|today)\s+only\b", lowered):
        return False
    if re.search(rf"\b(?:first|last)\s+{_DAY_WORDS}\s+of\s+(?:the\s+)?month\b", lowered):
        return False
    if re.search(rf"\b{_DAY_WORDS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?\b", lowered):
        return False
    if re.search(rf"\b{_DAY_WORDS}\.?\s+{_MONTHS}\b", lowered):
        return False
    return True


def has_steak_subject(text: str) -> bool:
    lowered = text.lower()
    if _NON_STEAK_FORM_RE.search(lowered):
        return False
    for match in _STEAK_RE.finditer(lowered):
        prefix = lowered[max(0, match.start() - 40) : match.start()]
        preceding_words = re.findall(r"[a-z]+", prefix)[-2:]
        if any(word in _SPECIES_WORDS for word in preceding_words):
            continue
        return True
    return False


def parse_price(text: str) -> tuple[str | None, float | None]:
    match = _PRICE_RE.search(text)
    if not match:
        return None, None
    return match.group(0), float(match.group(1))


def parse_session(text: str) -> str | None:
    lowered = text.lower()
    if re.search(r"\ball[\s-]+day\b", lowered):
        return "all_day"
    lunch = bool(re.search(r"\b(?:lunch|luncheon|midday)\b", lowered))
    dinner = bool(
        re.search(r"\b(?:night|nights|nightly|evening|evenings|dinner)\b", lowered)
    )
    if lunch and dinner:
        return "all_day"
    if lunch:
        return "lunch"
    if dinner:
        return "dinner"
    return None


def parse_members_only(text: str) -> bool:
    lowered = text.lower()
    return bool(
        re.search(
            r"\bmembers?\s+only\b|\bfor\s+members\b|\bmembers?\s+(?:price|deal|special)\b",
            lowered,
        )
    )


def _html_lines(html: str) -> list[str]:
    tree = LexborHTMLParser(html)
    node = tree.body or tree.root
    if node is None:
        return []
    text = node.text(separator="\n", strip=True) or ""
    return [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]


def _sentences(lines: list[str]) -> list[str]:
    sentences: list[str] = []
    for line in lines:
        for sentence in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9$])", line):
            cleaned = sentence.strip()
            if cleaned:
                sentences.append(cleaned)
    return sentences


def normalise_deal(deal: str) -> str:
    lowered = re.sub(r"[^a-z0-9]+", " ", deal.lower()).strip()
    return lowered[:140]


def special_identity_key(special: Special) -> tuple:
    return (
        tuple(special.days),
        normalise_deal(special.deal),
        special.members_only,
        special.session,
        special.price_aud,
    )


def _text_lines(text: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", line).strip()
        for line in text.splitlines()
        if line.strip()
    ]


def _extract_specials_from_lines(
    lines: list[str],
    *,
    source_url: str,
    source_label: str,
    source_kind: SourceKind,
    verified_at: date,
    page_number: int | None = None,
) -> list[Special]:
    specials: list[Special] = []
    seen: set[tuple] = set()
    for sentence in _sentences(lines):
        days = parse_weekdays(sentence)
        if not days:
            continue
        if not is_recurring_offer(sentence, days):
            continue
        if not has_steak_subject(sentence):
            continue
        price_text, price_aud = parse_price(sentence)
        deal = re.sub(r"[.!]+$", "", sentence).strip()
        if not deal:
            continue
        label = source_label.strip()[:40] or "Specials"
        special = Special(
            days=days,
            session=parse_session(sentence),  # type: ignore[arg-type]
            members_only=parse_members_only(sentence),
            price_text=price_text,
            price_aud=price_aud,
            deal=deal[:200],
            source_url=source_url,
            source_label=label,
            page_number=page_number,
            source_kind=source_kind,
            evidence=sentence[:200],
            last_verified_at=verified_at,
        )
        key = special_identity_key(special)
        if key in seen:
            continue
        seen.add(key)
        specials.append(special)
    return specials


def extract_specials_from_html(
    html: str,
    *,
    source_url: str,
    source_label: str,
    source_kind: SourceKind,
    verified_at: date,
) -> list[Special]:
    return _extract_specials_from_lines(
        _html_lines(html),
        source_url=source_url,
        source_label=source_label,
        source_kind=source_kind,
        verified_at=verified_at,
    )


def extract_specials_from_text(
    text: str,
    *,
    source_url: str,
    source_label: str,
    source_kind: SourceKind,
    verified_at: date,
    page_number: int | None = None,
) -> list[Special]:
    return _extract_specials_from_lines(
        _text_lines(text),
        source_url=source_url,
        source_label=source_label,
        source_kind=source_kind,
        verified_at=verified_at,
        page_number=page_number,
    )
