from __future__ import annotations

import re
import secrets
from datetime import date, datetime, time, timezone

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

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
