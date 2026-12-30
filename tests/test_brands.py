from __future__ import annotations

import string
from pathlib import Path

import pytest
from hypothesis import assume, given, strategies as st

from steakscout.brands import (
    BrandMatch,
    BrandRules,
    load_brand_rules,
    match_brand,
    normalise_brand_name,
)
from tests.test_discover import (
    GLOBAL_BBOX,
    TRIAL_BBOX,
    _base_row,
    _state_records,
    _write_overture_rows,
)

word_strategy = st.text(
    alphabet=string.ascii_letters + string.digits, min_size=1, max_size=8
)


def _write_brands(workspace: Path, text: str) -> None:
    path = workspace / "steakscout" / "brands.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_rows(workspace: Path, rows: list[dict]) -> None:
    _write_overture_rows(workspace, rows)


@given(st.lists(word_strategy, min_size=1, max_size=4))
def test_normalisation_is_stable_under_case_whitespace_and_punctuation(
    words: list[str],
) -> None:
    plain = " ".join(words)
    noisy = "  " + "  !  ".join(f"{word.upper()}." for word in words) + " Pty Ltd  "
    assert normalise_brand_name(noisy) == normalise_brand_name(plain)


@given(word_strategy)
def test_normalisation_is_idempotent_and_drops_a_trailing_country(word: str) -> None:
    normalised = normalise_brand_name(word)
    assert normalise_brand_name(normalised) == normalised
    assert normalise_brand_name(f"{word} Australia") == normalised


@given(word_strategy)
def test_uppercase_overture_brand_matches_generated_deny_entry(word: str) -> None:
    assume(normalise_brand_name(word))
    rules = BrandRules.from_dict(
        {
            "version": 1,
            "deny": [{"brand": word}],
            "allow": [],
            "per_venue_hotels": [],
            "never_deny_categories": [],
        }
    )

    match = match_brand(rules, name="Some Venue", brand_name=word.upper())

    assert match is not None
    assert match.denied is True
    assert match.matched_rule == "overture_brand"


def test_brand_normalisation_folds_case_diacritics_punctuation_and_suffixes() -> None:
    assert normalise_brand_name("The McDonald's Australia Pty Ltd") == "mcdonalds"
    assert normalise_brand_name("MACCAS") == "maccas"
    assert normalise_brand_name("Grill'd") == "grilld"
    assert normalise_brand_name("Café   Néro!") == "cafe nero"
    assert normalise_brand_name("Hungry Jack's Pty. Ltd.") == "hungry jacks"
    assert normalise_brand_name("7-Eleven") == "7 eleven"


def test_matching_order_is_overture_brand_then_alias_then_name_prefix() -> None:
    rules = BrandRules.from_dict(
        {
            "version": 1,
            "deny": [
                {"brand": "McDonald's", "aliases": ["Maccas"]},
                {"brand": "Hungry Jack's", "aliases": ["HJ's"]},
            ],
            "allow": [{"brand": "Hog's Breath Cafe"}],
            "per_venue_hotels": [{"brand": "Accor"}],
            "never_deny_categories": ["pub"],
        }
    )

    by_brand = match_brand(
        rules, name="Maccas Melbourne Central", brand_name="McDonald's"
    )
    assert isinstance(by_brand, BrandMatch)
    assert by_brand.brand == "McDonald's"
    assert by_brand.denied is True
    assert by_brand.matched_rule == "overture_brand"

    by_alias = match_brand(rules, name="Maccas")
    assert by_alias is not None
    assert by_alias.brand == "McDonald's"
    assert by_alias.matched_rule == "alias"

    by_alias_on_brand = match_brand(rules, name="Some Venue", brand_name="Maccas")
    assert by_alias_on_brand is not None
    assert by_alias_on_brand.brand == "McDonald's"
    assert by_alias_on_brand.matched_rule == "alias"

    by_prefix = match_brand(rules, name="Hungry Jack's Burgers Richmond")
    assert by_prefix is not None
    assert by_prefix.brand == "Hungry Jack's"
    assert by_prefix.matched_rule == "name_prefix"

    by_exact_name = match_brand(rules, name="McDonald's")
    assert by_exact_name is not None
    assert by_exact_name.brand == "McDonald's"
    assert by_exact_name.matched_rule == "name_prefix"


def test_allow_list_wins_over_deny_list() -> None:
    rules = BrandRules.from_dict(
        {
            "version": 1,
            "deny": [{"brand": "Hog's Breath Cafe", "aliases": ["Hog's"]}],
            "allow": [{"brand": "Hog's Breath Cafe"}],
            "per_venue_hotels": [],
            "never_deny_categories": [],
        }
    )

    direct = match_brand(rules, name="Hog's Breath Cafe", brand_name="Hog's Breath Cafe")
    assert direct is not None
    assert direct.denied is False
    assert direct.decision == "allow"

    alias = match_brand(rules, name="Hog's Breath Cafe Melbourne")
    assert alias is not None
    assert alias.denied is False
    assert alias.matched_rule == "name_prefix"


def test_per_venue_hotel_protection_wins_even_when_group_is_also_denied() -> None:
    rules = BrandRules.from_dict(
        {
            "version": 1,
            "deny": [{"brand": "Accor"}],
            "allow": [],
            "per_venue_hotels": [{"brand": "Accor", "aliases": ["Novotel"]}],
            "never_deny_categories": ["pub", "hotel"],
        }
    )

    hotel = match_brand(rules, name="Novotel")
    assert hotel is not None
    assert hotel.denied is False
    assert hotel.decision == "per_venue_hotel"
    assert hotel.matched_rule == "alias"

    hotel_by_brand = match_brand(
        rules, name="Novotel Melbourne", brand_name="Accor"
    )
    assert hotel_by_brand is not None
    assert hotel_by_brand.denied is False
    assert hotel_by_brand.matched_rule == "overture_brand"


def test_never_deny_categories_matches_curated_category_phrases() -> None:
    rules = BrandRules.from_dict(
        {
            "version": 1,
            "deny": [],
            "allow": [],
            "per_venue_hotels": [],
            "never_deny_categories": ["pub", "sports bar", "hotel"],
        }
    )

    assert rules.category_never_deny(category="pub")
    assert rules.category_never_deny(category_raw="sports bar")
    assert rules.category_never_deny(extra_categories=["food_and_drink", "pub"])
    assert not rules.category_never_deny(category="cafe")


def test_default_brands_config_ships_curated_groups_and_version() -> None:
    rules = load_brand_rules(Path(__file__).resolve().parents[1] / "steakscout")

    assert rules.version >= 1
    assert rules.content_hash
    denied = {entry.brand for entry in rules.deny}
    assert {
        "McDonald's",
        "KFC",
        "Woolworths",
        "Event Cinemas",
        "Wagamama",
    } <= denied
    allowed = {entry.brand for entry in rules.allow}
    assert {
        "Hog's Breath Cafe",
        "Outback Steakhouse",
        "Sizzler",
        "ALH Hotels",
        "Australian Venue Co",
        "Endeavour Group",
    } <= allowed
    hotels = {entry.brand for entry in rules.per_venue_hotels}
    assert {"Accor", "IHG"} <= hotels
    assert {
        "pub",
        "bar",
        "sports bar",
        "bistro",
        "steakhouse",
        "club",
        "winery",
        "hotel",
    } <= set(rules.never_deny_categories)


def test_loading_brands_config_from_workspace_changes_version_and_hash(
    workspace: Path,
) -> None:
    _write_brands(
        workspace,
        """
version: 4
deny:
  - brand: Test Chain
    aliases: [TestCo]
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    from steakscout.config import Config

    rules = load_brand_rules(Config.for_workspace(workspace))
    assert rules.version == 4
    assert match_brand(rules, name="TestCo")

    _write_brands(
        workspace,
        """
version: 5
deny:
  - brand: Test Chain
    aliases: [TestCo, TestCo Express]
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    updated = load_brand_rules(Config.for_workspace(workspace))
    assert updated.version == 5
    assert updated.content_hash != rules.content_hash

    _write_brands(
        workspace,
        """
version: 5
deny:
  - brand: Test Chain
    aliases: [TestCo, TestCo Express, TestCo Drive]
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    unissued_bump = load_brand_rules(Config.for_workspace(workspace))
    assert unissued_bump.version == updated.version
    assert unissued_bump.content_hash != updated.content_hash


def test_loading_invalid_brands_config_raises_clear_error(workspace: Path) -> None:
    _write_brands(workspace, "version: nope\ndeny: []\n")
    from steakscout.config import Config
    from steakscout.errors import SteakScoutError

    with pytest.raises(SteakScoutError, match="brands"):
        load_brand_rules(Config.for_workspace(workspace))


def test_discover_excludes_denied_chains_regardless_of_category_and_records_match(
    workspace: Path, run_cli
) -> None:
    _write_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000201",
                name="McDonald's Melbourne Central",
                brand_name="McDonald's",
                brand_wikidata="Q38076",
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000202",
                name="Maccas Airport West",
                brand_name=None,
                basic_category="bar",
                category_primary="pub",
                category_path=["food_and_drink", "bar", "pub"],
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000203",
                name="Hog's Breath Cafe",
                brand_name="Hog's Breath Cafe",
                basic_category="restaurant",
                category_primary="steakhouse",
                category_path=["food_and_drink", "restaurant", "steakhouse"],
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000204",
                name="Accor Melbourne",
                brand_name="Accor",
                basic_category="hotel",
                category_primary="hotel",
                category_path=["accommodation", "hotel"],
            ),
        ],
    )

    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
    )
    assert result.returncode == 0, result.stderr

    records = {record["name"]: record for record in _state_records(workspace)}
    mcdonalds = records["McDonald's Melbourne Central"]
    assert mcdonalds["publication_state"] == "excluded"
    assert mcdonalds["check_tier"] == "T0"
    assert mcdonalds["exclusion_reason"] == "brand_deny"
    assert mcdonalds["matched_brand"] == "McDonald's"
    assert mcdonalds["matched_rule"] == "overture_brand"
    assert mcdonalds["brand_name"] == "McDonald's"
    assert mcdonalds["brand_wikidata"] == "Q38076"
    assert mcdonalds["brand_rules_version"] == 1
    assert mcdonalds["brand_rules_hash"]

    alias = records["Maccas Airport West"]
    assert alias["publication_state"] == "excluded"
    assert alias["exclusion_reason"] == "brand_deny"
    assert alias["matched_brand"] == "McDonald's"
    assert alias["matched_rule"] == "name_prefix"

    allowed = records["Hog's Breath Cafe"]
    assert allowed["publication_state"] == "draft"
    assert allowed["exclusion_reason"] is None
    assert allowed["matched_brand"] == "Hog's Breath Cafe"
    assert allowed["matched_rule"] == "overture_brand"

    hotel = records["Accor Melbourne"]
    assert hotel["publication_state"] == "draft"
    assert hotel["exclusion_reason"] is None
    assert hotel["matched_brand"] == "Accor"


def test_changing_brand_rules_re_evaluates_existing_exclusions_on_next_discover(
    workspace: Path, run_cli
) -> None:
    _write_brands(
        workspace,
        """
version: 1
deny:
  - brand: Test Chain
    aliases: [TestCo]
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    _write_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000301",
                name="Test Chain Airport",
                brand_name="Test Chain",
                lat=-37.7,
                lon=144.8,
            )
        ],
    )
    first = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
    )
    assert first.returncode == 0, first.stderr
    venue = _state_records(workspace)[0]
    assert venue["exclusion_reason"] == "brand_deny"
    assert venue["brand_rules_version"] == 1
    first_hash = venue["brand_rules_hash"]

    _write_brands(
        workspace,
        """
version: 2
deny: []
allow:
  - brand: Test Chain
    aliases: [TestCo]
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    # A different selector produces an empty cached extract: the next discover
    # must still re-evaluate the affected brand exclusion from durable state.
    second = run_cli(
        "discover",
        "--offline",
        "--bbox",
        TRIAL_BBOX,
        "--as-of",
        "2026-12-28",
    )
    assert second.returncode == 0, second.stderr
    updated = _state_records(workspace)[0]
    assert updated["id"] == venue["id"]
    assert updated["exclusion_reason"] is None
    assert updated["publication_state"] == "draft"
    assert updated["check_tier"] == "T1"
    assert updated["next_check_at"] == "2026-12-28"
    assert updated["brand_rules_version"] == 2
    assert updated["brand_rules_hash"] != first_hash
    assert updated["matched_brand"] == "Test Chain"


def test_adding_a_denied_brand_excludes_existing_venues_outside_the_extract(
    workspace: Path, run_cli
) -> None:
    _write_brands(
        workspace,
        """
version: 1
deny: []
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    _write_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000311",
                name="Test Chain Airport",
                brand_name="Test Chain",
                lat=-37.7,
                lon=144.8,
            )
        ],
    )
    first = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
    )
    assert first.returncode == 0, first.stderr
    assert _state_records(workspace)[0]["publication_state"] == "draft"

    _write_brands(
        workspace,
        """
version: 2
deny:
  - brand: Test Chain
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    second = run_cli(
        "discover",
        "--offline",
        "--bbox",
        TRIAL_BBOX,
        "--as-of",
        "2026-12-28",
    )
    assert second.returncode == 0, second.stderr
    updated = _state_records(workspace)[0]
    assert updated["publication_state"] == "excluded"
    assert updated["check_tier"] == "T0"
    assert updated["exclusion_reason"] == "brand_deny"
    assert updated["matched_brand"] == "Test Chain"
    assert updated["brand_rules_version"] == 2


def test_re_evaluation_preserves_other_hard_exclusions_from_stored_category_context(
    workspace: Path, run_cli
) -> None:
    _write_brands(
        workspace,
        """
version: 1
deny:
  - brand: Test Chain
allow: []
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    _write_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000321",
                name="Test Chain Airport",
                brand_name="Test Chain",
                basic_category="restaurant",
                category_primary="restaurant",
                category_path=["food_and_drink", "restaurant", "sushi_restaurant"],
                lat=-37.7,
                lon=144.8,
            )
        ],
    )
    first = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
    )
    assert first.returncode == 0, first.stderr
    assert _state_records(workspace)[0]["exclusion_reason"] == "brand_deny"

    _write_brands(
        workspace,
        """
version: 2
deny: []
allow:
  - brand: Test Chain
per_venue_hotels: []
never_deny_categories: [pub]
""",
    )
    second = run_cli(
        "discover",
        "--offline",
        "--bbox",
        TRIAL_BBOX,
        "--as-of",
        "2026-12-28",
    )
    assert second.returncode == 0, second.stderr
    updated = _state_records(workspace)[0]
    assert updated["publication_state"] == "excluded"
    assert updated["exclusion_reason"] == "irrelevant_category"
    assert updated["matched_brand"] == "Test Chain"
    assert updated["brand_rules_version"] == 2


def test_brands_report_lists_top_brands_with_counts_examples_wikidata_and_status(
    workspace: Path, run_cli
) -> None:
    _write_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000401",
                name="Starbucks Bourke Street",
                brand_name="Starbucks",
                brand_wikidata="Q37158",
                lat=-37.7,
                lon=144.8,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000402",
                name="Starbucks Collins Street",
                brand_name="Starbucks",
                brand_wikidata="Q37158",
                lat=-37.7,
                lon=144.8,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000405",
                name="Starbucks Closed Street",
                brand_name="Starbucks",
                brand_wikidata="Q37158",
                operating_status="permanently_closed",
                lat=-37.7,
                lon=144.8,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000403",
                name="Hog's Breath Cafe",
                brand_name="Hog's Breath Cafe",
                basic_category="restaurant",
                category_primary="steakhouse",
                category_path=["food_and_drink", "restaurant", "steakhouse"],
                lat=-37.7,
                lon=144.8,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000404",
                name="Accor Melbourne",
                brand_name="Accor",
                basic_category="hotel",
                category_primary="hotel",
                category_path=["accommodation", "hotel"],
                lat=-37.7,
                lon=144.8,
            ),
        ],
    )

    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
        "--brands-report",
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    starbucks = next(line for line in lines if line.startswith("Starbucks |"))
    assert "count=3" in starbucks
    # The permanently closed candidate was excluded by a prior hard filter,
    # so brand denial only saved work for the two open venues.
    assert "excluded=2" in starbucks
    assert "wikidata=Q37158" in starbucks
    assert "status=denied" in starbucks
    assert "Starbucks Bourke Street" in starbucks
    assert "Starbucks Collins Street" in starbucks

    hogs = next(line for line in lines if line.startswith("Hog's Breath Cafe |"))
    assert "count=1" in hogs
    assert "status=allowed" in hogs

    accor = next(line for line in lines if line.startswith("Accor |"))
    assert "status=per_venue" in accor

    # Sorted by candidate count descending.
    assert result.stdout.index("Starbucks |") < result.stdout.index(
        "Hog's Breath Cafe |"
    )


def test_explain_exclusions_groups_brand_denials_by_brand(
    workspace: Path, run_cli
) -> None:
    _write_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000501",
                name="McDonald's Melbourne",
                brand_name="McDonald's",
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000502",
                name="Maccas Richmond",
                brand_name=None,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000503",
                name="Closed Pub",
                brand_name=None,
                operating_status="permanently_closed",
            ),
        ],
    )

    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
        "--explain-exclusions",
    )
    assert result.returncode == 0, result.stderr
    line = next(
        line for line in result.stdout.splitlines() if line.startswith("McDonald's |")
    )
    assert "count=2" in line
    assert "reason=brand_deny" in line
    assert "rules=" in line and "overture_brand" in line and "name_prefix" in line
    assert "McDonald's Melbourne" in line
    assert "Maccas Richmond" in line
    assert "Closed Pub" not in result.stdout
