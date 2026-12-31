from __future__ import annotations

import math
import re
import secrets
import unicodedata
from collections.abc import Iterable
from datetime import date, datetime, time, timezone
from difflib import SequenceMatcher

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_EARTH_RADIUS_M = 6_371_000.0
DUPLICATE_DISTANCE_M = 30.0
RELINK_DISTANCE_M = 50.0
DUPLICATE_NAME_SIMILARITY = 0.9

PhoneInput = str | Iterable[str] | None

AU_STATES = {"NSW", "VIC", "QLD", "SA", "WA", "TAS", "ACT", "NT"}

_STATE_NAMES = {
    "NEW SOUTH WALES": "NSW",
    "VICTORIA": "VIC",
    "QUEENSLAND": "QLD",
    "SOUTH AUSTRALIA": "SA",
    "WESTERN AUSTRALIA": "WA",
    "TASMANIA": "TAS",
    "AUSTRALIAN CAPITAL TERRITORY": "ACT",
    "NORTHERN TERRITORY": "NT",
}


def _encode_base32(value: int, length: int) -> str:
    chars: list[str] = []
    for _ in range(length):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def generate_ulid(as_of: date | None = None) -> str:
    """Generate a 26-character Crockford ULID, with a reproducible clock source."""
    if as_of is None:
        timestamp_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    else:
        moment = datetime.combine(as_of, time.min, tzinfo=timezone.utc)
        timestamp_ms = int(moment.timestamp() * 1000)
    randomness = int.from_bytes(secrets.token_bytes(10), "big")
    return _encode_base32(timestamp_ms, 10) + _encode_base32(randomness, 16)


def slugify(value: str) -> str:
    text = value.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-")


def make_fingerprint(name: str, suburb: str | None, postcode: str | None) -> str:
    """Normalised identity key used for re-linking (§8.4, GLOSSARY)."""
    parts = [slugify(name)]
    if suburb:
        parts.append(slugify(suburb))
    if postcode:
        parts.append(str(postcode))
    return "|".join(parts)


def normalise_name(value: str) -> str:
    """Fold a venue name for similarity comparisons."""
    decomposed = unicodedata.normalize("NFKD", value)
    ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
    text = ascii_text.casefold().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def name_similarity(left: str, right: str) -> float:
    a = normalise_name(left)
    b = normalise_name(right)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def normalise_phone(value: str | None) -> str | None:
    """Reduce an Australian phone number to a canonical digit string."""
    if value is None:
        return None
    digits = re.sub(r"\D", "", value)
    if not digits:
        return None
    if digits.startswith("0061"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) >= 10:
        digits = "61" + digits[1:]
    if digits.startswith("61"):
        national = digits[2:].lstrip("0")
        if national:
            digits = "61" + national
    return digits


def normalised_phones(values: PhoneInput) -> set[str]:
    if values is None:
        return set()
    candidates = [values] if isinstance(values, str) else list(values)
    return {
        normalised
        for value in candidates
        if (normalised := normalise_phone(value)) is not None
    }


def phones_match(left: PhoneInput, right: PhoneInput) -> bool:
    """True when any normalised phone number appears on both sides."""
    return bool(normalised_phones(left) & normalised_phones(right))


def distance_meters(
    lat_a: float, lon_a: float, lat_b: float, lon_b: float
) -> float:
    """Great-circle distance between two WGS84 points."""
    lat1 = math.radians(lat_a)
    lat2 = math.radians(lat_b)
    delta_lat = math.radians(lat_b - lat_a)
    delta_lon = math.radians(lon_b - lon_a)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * _EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(haversine)))


def has_usable_coordinates(lat: float | None, lon: float | None) -> bool:
    return (
        lat is not None
        and lon is not None
        and math.isfinite(lat)
        and math.isfinite(lon)
    )


def is_duplicate_row(
    *,
    name_a: str,
    name_b: str,
    phone_a: PhoneInput = None,
    phone_b: PhoneInput = None,
    lat_a: float | None = None,
    lon_a: float | None = None,
    lat_b: float | None = None,
    lon_b: float | None = None,
) -> bool:
    """SPEC §5.3 merge rule shared by discovery dedupe and its tests."""
    if phones_match(phone_a, phone_b):
        return True
    if name_similarity(name_a, name_b) < DUPLICATE_NAME_SIMILARITY:
        return False
    if not (
        has_usable_coordinates(lat_a, lon_a)
        and has_usable_coordinates(lat_b, lon_b)
    ):
        return False
    assert lat_a is not None and lon_a is not None
    assert lat_b is not None and lon_b is not None
    return distance_meters(lat_a, lon_a, lat_b, lon_b) <= DUPLICATE_DISTANCE_M


def is_fingerprint_relink(
    *,
    fingerprint_a: str,
    fingerprint_b: str,
    lat_a: float | None,
    lon_a: float | None,
    lat_b: float | None,
    lon_b: float | None,
) -> bool:
    """SPEC §8.4 re-link rule: same fingerprint and within 50 m."""
    if not fingerprint_a or fingerprint_a != fingerprint_b:
        return False
    if not (
        has_usable_coordinates(lat_a, lon_a)
        and has_usable_coordinates(lat_b, lon_b)
    ):
        return False
    assert lat_a is not None and lon_a is not None
    assert lat_b is not None and lon_b is not None
    return distance_meters(lat_a, lon_a, lat_b, lon_b) <= RELINK_DISTANCE_M


def normalise_state_code(region: str | None) -> str:
    if not region:
        return "UNKNOWN"
    value = region.strip().upper()
    if value.startswith("AU-"):
        value = value[3:]
    if value in AU_STATES:
        return value
    if value in _STATE_NAMES:
        return _STATE_NAMES[value]
    return "UNKNOWN"


def state_shard_name(state: str) -> str:
    return state if state in AU_STATES else "_unknown"
