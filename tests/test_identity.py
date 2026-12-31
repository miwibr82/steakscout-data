from __future__ import annotations

import pytest
from hypothesis import given, strategies as st

from steakscout.identity import (
    distance_meters,
    is_duplicate_row,
    is_fingerprint_relink,
    make_fingerprint,
    name_similarity,
    normalise_name,
    normalise_phone,
)


def test_fingerprint_uses_name_suburb_and_postcode() -> None:
    assert (
        make_fingerprint("Taylors Lakes Hotel", "Taylors Lakes", "3038")
        == "taylors-lakes-hotel|taylors-lakes|3038"
    )
    assert make_fingerprint("Taylors Lakes Hotel", None, "3038") == (
        "taylors-lakes-hotel|3038"
    )
    assert make_fingerprint("Taylors Lakes Hotel", "Taylors Lakes", None) == (
        "taylors-lakes-hotel|taylors-lakes"
    )


def test_normalised_phone_matches_formatting_and_country_code_variants() -> None:
    assert normalise_phone("+61 3 9217 9500") == normalise_phone("(03) 9217 9500")
    assert normalise_phone("+61 3 9217 9500") == normalise_phone("03 9217 9500")
    assert normalise_phone("+61 (0)3 9217 9500") == normalise_phone("03 9217 9500")
    assert normalise_phone("+61 412 345 678") == normalise_phone("0412 345 678")
    assert normalise_phone("+61 (0)412 345 678") == normalise_phone("0412 345 678")
    assert normalise_phone("+61 3 9217 9500") != normalise_phone("+61 3 9217 9501")
    assert normalise_phone("") is None
    assert normalise_phone(None) is None


@given(st.text(alphabet="0123456789 +-().", min_size=0, max_size=20))
def test_normalised_phone_is_idempotent(value: str) -> None:
    once = normalise_phone(value)
    assert normalise_phone(once) == once


def test_name_similarity_normalises_case_punctuation_and_typos() -> None:
    assert normalise_name("  The  Royal-Oak Hotel! ") == "the royal oak hotel"
    assert name_similarity("Taylors Lakes Hotel", "TAYLORS LAKES HOTEL!") == 1.0
    assert name_similarity("Taylors Lakes Hotel", "Taylors Lakes Hotal") >= 0.9
    assert name_similarity("Royal Oak", "Sushi Express") < 0.9


def test_distance_meters_is_zero_for_same_point_and_matches_short_offsets() -> None:
    assert distance_meters(-37.7, 144.8, -37.7, 144.8) == 0.0
    # ~22 m north inside the Taylors Lakes fixture polygon.
    assert 15.0 < distance_meters(-37.7, 144.8, -37.6998, 144.8) < 30.0
    # ~55 m north.
    assert 50.0 < distance_meters(-37.7, 144.8, -37.6995, 144.8) < 65.0


def test_duplicate_rule_merges_on_exact_phone_or_similar_name_within_30m() -> None:
    assert is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Completely Different Name",
        phone_a="+61 3 9217 9500",
        phone_b="03 9217 9500",
        lat_a=-37.7,
        lon_a=144.8,
        lat_b=-37.69,
        lon_b=144.81,
    )
    assert is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Taylors Lakes Hotal",
        lat_a=-37.70,
        lon_a=144.80,
        lat_b=-37.6998,
        lon_b=144.80,
    )
    assert not is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Taylors Lakes Hotel",
        lat_a=-37.70,
        lon_a=144.80,
        lat_b=-37.6995,
        lon_b=144.80,
    )
    assert not is_duplicate_row(
        name_a="Royal Oak",
        name_b="Sushi Express",
        lat_a=-37.70,
        lon_a=144.80,
        lat_b=-37.7001,
        lon_b=144.80,
    )
    assert not is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Taylors Lakes Hotel",
        lat_a=None,
        lon_a=None,
        lat_b=-37.70,
        lon_b=144.80,
    )
    assert is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Completely Different Name",
        phone_a=["+61 3 9217 9500", "03 9000 0000"],
        phone_b=["03 9000 0000"],
        lat_a=-37.70,
        lon_a=144.80,
        lat_b=-53.70,
        lon_b=144.80,
    )


@given(st.floats(min_value=0.0, max_value=100.0))
def test_duplicate_rule_without_phone_is_symmetric(offset: float) -> None:
    assert is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Taylors Lakes Hotel",
        lat_a=-37.7,
        lon_a=144.8,
        lat_b=-37.7 + offset / 111_320,
        lon_b=144.8,
    ) == is_duplicate_row(
        name_a="Taylors Lakes Hotel",
        name_b="Taylors Lakes Hotel",
        lat_a=-37.7 + offset / 111_320,
        lon_a=144.8,
        lat_b=-37.7,
        lon_b=144.8,
    )


def test_fingerprint_relink_requires_same_fingerprint_and_usable_point() -> None:
    assert is_fingerprint_relink(
        fingerprint_a="taylors-lakes-hotel|taylors-lakes|3038",
        fingerprint_b="taylors-lakes-hotel|taylors-lakes|3038",
        lat_a=-37.7,
        lon_a=144.8,
        lat_b=-37.6997,
        lon_b=144.8,
    )
    assert not is_fingerprint_relink(
        fingerprint_a="taylors-lakes-hotel|taylors-lakes|3038",
        fingerprint_b="other|taylors-lakes|3038",
        lat_a=-37.7,
        lon_a=144.8,
        lat_b=-37.6997,
        lon_b=144.8,
    )
    assert not is_fingerprint_relink(
        fingerprint_a="taylors-lakes-hotel|taylors-lakes|3038",
        fingerprint_b="taylors-lakes-hotel|taylors-lakes|3038",
        lat_a=None,
        lon_a=None,
        lat_b=-37.6997,
        lon_b=144.8,
    )


@given(st.floats(min_value=0.0, max_value=100.0))
def test_fingerprint_relink_is_symmetric_and_uses_50m_threshold(
    offset: float,
) -> None:
    lat_b = -37.7 + offset / 111_320
    forward = is_fingerprint_relink(
        fingerprint_a="taylors-lakes-hotel|taylors-lakes|3038",
        fingerprint_b="taylors-lakes-hotel|taylors-lakes|3038",
        lat_a=-37.7,
        lon_a=144.8,
        lat_b=lat_b,
        lon_b=144.8,
    )
    reverse = is_fingerprint_relink(
        fingerprint_a="taylors-lakes-hotel|taylors-lakes|3038",
        fingerprint_b="taylors-lakes-hotel|taylors-lakes|3038",
        lat_a=lat_b,
        lon_a=144.8,
        lat_b=-37.7,
        lon_b=144.8,
    )
    expected = distance_meters(-37.7, 144.8, lat_b, 144.8) <= 50.0
    assert forward is reverse is expected


def test_negative_phone_normalisation_preserves_none() -> None:
    assert normalise_phone(None) is None
    assert normalise_phone("   ") is None
    assert pytest.approx(distance_meters(-37.7, 144.8, -37.7, 144.8)) == 0.0
