from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Literal

import yaml  # type: ignore[import-untyped]

from .config import Config
from .errors import SteakScoutError
from .models import MatchedRule, Venue
from .taxonomy import category_path_tokens, map_category

if TYPE_CHECKING:
    from .overture import OvertureRow

BrandDecision = Literal["deny", "allow", "per_venue_hotel"]
BrandOutcome = Literal[
    "denied", "allowed", "per_venue", "category_allowed", "not_denied"
]

DEFAULT_BRANDS_PATH = Path(__file__).with_name("brands.yaml")

_APOSTROPHE_RE = re.compile(r"['’`ʼ]")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TRAILING_SUFFIXES: tuple[tuple[str, ...], ...] = (
    ("pty", "ltd"),
    ("pty", "limited"),
    ("pty",),
    ("ltd",),
    ("limited",),
    ("australia",),
)


def normalise_brand_name(value: object) -> str:
    """Normalise a brand, alias or venue name for deterministic matching (SPEC §5.1.1)."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold()
    text = _APOSTROPHE_RE.sub("", text)
    text = _NON_ALNUM_RE.sub(" ", text)
    tokens = text.split()

    while tokens and tokens[0] == "the":
        tokens.pop(0)

    changed = True
    while changed and tokens:
        changed = False
        for suffix in _TRAILING_SUFFIXES:
            if len(tokens) >= len(suffix) and tuple(tokens[-len(suffix) :]) == suffix:
                del tokens[-len(suffix) :]
                changed = True
                break

    return " ".join(tokens)


@dataclass(frozen=True)
class BrandEntry:
    brand: str
    aliases: tuple[str, ...] = ()
    wikidata: str | None = None

    @classmethod
    def from_mapping(cls, value: Any) -> "BrandEntry":
        if isinstance(value, str):
            return cls(brand=value)
        if not isinstance(value, dict):
            raise ValueError("brand entries must be strings or mappings")
        brand = value.get("brand", value.get("name"))
        if not isinstance(brand, str) or not brand.strip():
            raise ValueError("brand entry is missing a non-empty 'brand'")
        raw_aliases = value.get("aliases") or []
        if isinstance(raw_aliases, str):
            raw_aliases = [raw_aliases]
        if not isinstance(raw_aliases, (list, tuple)) or not all(
            isinstance(alias, str) for alias in raw_aliases
        ):
            raise ValueError(f"aliases for {brand!r} must be a list of strings")
        wikidata = value.get("wikidata")
        if wikidata is not None and not isinstance(wikidata, str):
            raise ValueError(f"wikidata for {brand!r} must be a string")
        return cls(
            brand=brand.strip(),
            aliases=tuple(alias.strip() for alias in raw_aliases if alias.strip()),
            wikidata=(
                wikidata.strip()
                if isinstance(wikidata, str) and wikidata.strip()
                else None
            ),
        )

    def canonical(self) -> dict[str, Any]:
        return {
            "brand": self.brand,
            "aliases": sorted(self.aliases),
            "wikidata": self.wikidata,
        }

    def patterns(self) -> tuple[tuple[str, tuple[str, ...], bool], ...]:
        """Return (normalised phrase, tokens, is_alias) for canonical name and aliases."""
        patterns: list[tuple[str, tuple[str, ...], bool]] = []
        canonical = normalise_brand_name(self.brand)
        if canonical:
            patterns.append((canonical, tuple(canonical.split()), False))
        for alias in self.aliases:
            normalised = normalise_brand_name(alias)
            if normalised:
                patterns.append((normalised, tuple(normalised.split()), True))
        return tuple(patterns)


@dataclass(frozen=True)
class BrandRules:
    version: int
    content_hash: str
    deny: tuple[BrandEntry, ...]
    allow: tuple[BrandEntry, ...]
    per_venue_hotels: tuple[BrandEntry, ...]
    never_deny_categories: tuple[str, ...]

    @classmethod
    def from_dict(cls, data: Any) -> "BrandRules":
        if not isinstance(data, dict):
            raise ValueError("brands config must be a mapping")
        version = data.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError("'version' must be a positive integer")

        def entries(key: str) -> tuple[BrandEntry, ...]:
            raw = data.get(key) or []
            if not isinstance(raw, list):
                raise ValueError(f"'{key}' must be a list")
            return tuple(BrandEntry.from_mapping(item) for item in raw)

        deny = entries("deny")
        allow = entries("allow")
        per_venue = entries("per_venue_hotels")

        raw_categories = data.get("never_deny_categories") or []
        if not isinstance(raw_categories, list) or not all(
            isinstance(item, str) for item in raw_categories
        ):
            raise ValueError("'never_deny_categories' must be a list of strings")
        categories = tuple(
            item.strip().lower() for item in raw_categories if item.strip()
        )

        canonical = {
            "version": version,
            "deny": [entry.canonical() for entry in deny],
            "allow": [entry.canonical() for entry in allow],
            "per_venue_hotels": [entry.canonical() for entry in per_venue],
            "never_deny_categories": list(categories),
        }
        digest = hashlib.sha256(
            json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return cls(
            version=version,
            content_hash=digest,
            deny=deny,
            allow=allow,
            per_venue_hotels=per_venue,
            never_deny_categories=categories,
        )

    def category_never_deny(
        self,
        *,
        category: str | None = None,
        category_raw: str | None = None,
        extra_categories: Iterable[str] = (),
    ) -> bool:
        """True when a venue's category is on the curated never-deny list.

        Explicit Group A brand denials still apply regardless of category (SPEC
        §5.1.1); this labels category-protected brands in discovery reports.
        """
        allowed_phrases = [
            tuple(normalise_brand_name(item).split())
            for item in self.never_deny_categories
        ]
        allowed_phrases = [phrase for phrase in allowed_phrases if phrase]
        if not allowed_phrases:
            return False

        values: list[str] = [v for v in (category, category_raw) if v is not None]
        values.extend(str(value) for value in extra_categories if value is not None)

        for value in values:
            tokens = tuple(normalise_brand_name(value).split())
            if not tokens:
                continue
            for phrase in allowed_phrases:
                width = len(phrase)
                for index in range(0, len(tokens) - width + 1):
                    if tokens[index : index + width] == phrase:
                        return True
        return False


@dataclass(frozen=True)
class BrandMatch:
    brand: str
    matched_rule: MatchedRule
    decision: BrandDecision
    matched_pattern: str = ""
    wikidata: str | None = None

    @property
    def denied(self) -> bool:
        return self.decision == "deny"


def resolve_brands_path(source: Config | str | Path | None = None) -> Path:
    if source is None:
        return DEFAULT_BRANDS_PATH
    if isinstance(source, Config):
        return source.brands_config_path
    path = Path(source)
    if path.is_dir():
        return path / "brands.yaml"
    return path


def load_brand_rules(source: Config | str | Path | None = None) -> BrandRules:
    path = resolve_brands_path(source)
    if not path.exists():
        raise SteakScoutError(f"Brands config not found at {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return BrandRules.from_dict(data)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        raise SteakScoutError(f"Invalid brands config at {path}: {exc}") from exc


_Match = tuple[MatchedRule, int, BrandEntry, str, BrandDecision]


def _best_match(matches: list[_Match]) -> BrandMatch:
    # Earliest matching step wins; within a step prefer longer patterns (token count
    # then string length), then deterministic brand order.
    matches.sort(
        key=lambda item: (
            item[1],
            -len(item[3].split()),
            -len(item[3]),
            item[2].brand,
        )
    )
    rule, _order, entry, pattern, decision = matches[0]
    return BrandMatch(
        brand=entry.brand,
        matched_rule=rule,
        decision=decision,
        matched_pattern=pattern,
        wikidata=entry.wikidata,
    )


def _all_patterns(
    rules: BrandRules,
) -> Iterable[tuple[BrandDecision, BrandEntry, str, tuple[str, ...], bool]]:
    rule_sets: tuple[tuple[BrandDecision, tuple[BrandEntry, ...]], ...] = (
        ("allow", rules.allow),
        ("per_venue_hotel", rules.per_venue_hotels),
        ("deny", rules.deny),
    )
    for decision, entries in rule_sets:
        for entry in entries:
            for phrase, tokens, is_alias in entry.patterns():
                yield decision, entry, phrase, tokens, is_alias


def match_brand(
    rules: BrandRules,
    *,
    name: str,
    brand_name: str | None = None,
) -> BrandMatch | None:
    """Match a Candidate/Venue against curated brand rules in SPEC §5.1.1 order."""
    brand_norm = normalise_brand_name(brand_name)
    name_norm = normalise_brand_name(name)
    name_tokens = tuple(name_norm.split())

    matches: list[_Match] = []
    for decision, entry, phrase, tokens, is_alias in _all_patterns(rules):
        # Step 1: Overture brand.names.primary against canonical brand names.
        if brand_norm and not is_alias and phrase == brand_norm:
            matches.append(("overture_brand", 0, entry, phrase, decision))
        # Step 2: alias list (Overture brand name or exact venue-name alias).
        if brand_norm and is_alias and phrase == brand_norm:
            matches.append(("alias", 1, entry, phrase, decision))
        if name_norm and is_alias and phrase == name_norm:
            matches.append(("alias", 1, entry, phrase, decision))
        # Step 3: venue name token-prefix (for chains Overture does not brand-tag).
        if (
            name_tokens
            and tokens
            and len(tokens) <= len(name_tokens)
            and name_tokens[: len(tokens)] == tokens
        ):
            matches.append(("name_prefix", 2, entry, phrase, decision))

    if not matches:
        return None

    # The allow list (and per-venue hotel protection) wins over the deny list.
    non_deny = [match for match in matches if match[4] != "deny"]
    if non_deny:
        allows = [match for match in non_deny if match[4] == "allow"]
        return _best_match(allows or non_deny)
    return _best_match(matches)


@dataclass(frozen=True)
class BrandReportRow:
    brand: str
    count: int
    excluded: int
    wikidata: tuple[str, ...]
    status: BrandOutcome
    examples: tuple[str, ...]


_OUTCOME_PRIORITY: dict[BrandOutcome, int] = {
    "denied": 0,
    "allowed": 1,
    "per_venue": 2,
    "category_allowed": 3,
    "not_denied": 4,
}


def build_brands_report(
    rules: BrandRules,
    rows: Iterable[OvertureRow],
    *,
    excluded_overture_ids: set[str] | None = None,
    limit: int = 200,
) -> list[BrandReportRow]:
    """Aggregate Overture candidates by brand for discover --brands-report."""
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        brand_name = row.brand_name.strip() if isinstance(row.brand_name, str) else None
        category = map_category(
            row.basic_category, row.category_primary, row.category_path
        )
        match = match_brand(rules, name=row.name, brand_name=brand_name)
        if match is not None:
            key = match.brand
            if match.decision == "deny":
                status: BrandOutcome = "denied"
            elif match.decision == "allow":
                status = "allowed"
            else:
                status = "per_venue"
        elif brand_name:
            key = brand_name
            status = (
                "category_allowed"
                if rules.category_never_deny(
                    category=category.value,
                    category_raw=row.category_primary,
                    extra_categories=category_path_tokens(row.category_path),
                )
                else "not_denied"
            )
        else:
            continue

        group = groups.setdefault(
            key,
            {
                "brand": key,
                "count": 0,
                "excluded": 0,
                "wikidata": set(),
                "statuses": set(),
                "examples": set(),
            },
        )
        group["count"] += 1
        if excluded_overture_ids is not None:
            is_excluded = row.overture_id in excluded_overture_ids
        else:
            is_excluded = match is not None and match.denied
        if is_excluded:
            group["excluded"] += 1
        group["statuses"].add(status)
        if row.name:
            group["examples"].add(row.name)
        if row.brand_wikidata and row.brand_wikidata.strip():
            group["wikidata"].add(row.brand_wikidata.strip())
        if match is not None and match.wikidata:
            group["wikidata"].add(match.wikidata)

    report: list[BrandReportRow] = []
    for group in groups.values():
        status = min(
            group["statuses"],
            key=lambda item: (_OUTCOME_PRIORITY[item], item),
        )
        report.append(
            BrandReportRow(
                brand=group["brand"],
                count=group["count"],
                excluded=group["excluded"],
                wikidata=tuple(sorted(group["wikidata"])),
                status=status,
                examples=tuple(sorted(group["examples"])[:3]),
            )
        )
    report.sort(key=lambda entry: (-entry.count, entry.brand.lower(), entry.brand))
    if limit is not None:
        report = report[:limit]
    return report


def render_brands_report(
    rules: BrandRules,
    rows: Iterable[OvertureRow],
    *,
    excluded_overture_ids: set[str] | None = None,
    limit: int = 200,
) -> str:
    entries = build_brands_report(
        rules, rows, excluded_overture_ids=excluded_overture_ids, limit=limit
    )
    lines = [f"brands report: {len(entries)} brand(s) (rules version {rules.version})"]
    if not entries:
        lines.append("none")
        return "\n".join(lines)
    for entry in entries:
        wikidata = ",".join(entry.wikidata) if entry.wikidata else "-"
        examples = "; ".join(entry.examples) if entry.examples else "-"
        lines.append(
            f"{entry.brand} | count={entry.count} | excluded={entry.excluded}"
            f" | wikidata={wikidata} | status={entry.status} | examples={examples}"
        )
    return "\n".join(lines)


@dataclass(frozen=True)
class ExclusionGroup:
    brand: str
    count: int
    rules: tuple[str, ...]
    examples: tuple[str, ...]


def build_exclusion_groups(venues: Iterable[Venue]) -> list[ExclusionGroup]:
    groups: dict[str, dict[str, Any]] = {}
    for venue in venues:
        if venue.exclusion_reason is None or venue.exclusion_reason.value != "brand_deny":
            continue
        brand = venue.matched_brand or "(unknown)"
        group = groups.setdefault(
            brand, {"count": 0, "rules": set(), "examples": set()}
        )
        group["count"] += 1
        group["rules"].add(venue.matched_rule or "unknown")
        if venue.name:
            group["examples"].add(venue.name)
    result = [
        ExclusionGroup(
            brand=brand,
            count=group["count"],
            rules=tuple(sorted(group["rules"])),
            examples=tuple(sorted(group["examples"])[:3]),
        )
        for brand, group in groups.items()
    ]
    result.sort(key=lambda entry: (-entry.count, entry.brand.lower(), entry.brand))
    return result


def render_exclusion_explanation(venues: Iterable[Venue]) -> str:
    groups = build_exclusion_groups(venues)
    total = sum(group.count for group in groups)
    lines = [f"exclusions by brand: {total} venue(s) across {len(groups)} brand(s)"]
    if not groups:
        lines.append("none")
        return "\n".join(lines)
    for group in groups:
        rules = ",".join(group.rules)
        examples = "; ".join(group.examples) if group.examples else "-"
        lines.append(
            f"{group.brand} | count={group.count} | reason=brand_deny"
            f" | rules={rules} | examples={examples}"
        )
    return "\n".join(lines)
