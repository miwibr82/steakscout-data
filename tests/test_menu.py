from __future__ import annotations

from datetime import date

from steakscout.menu import (
    extract_specials_from_html,
    has_steak_subject,
    is_recurring_offer,
    parse_members_only,
    parse_price,
    parse_session,
    parse_weekdays,
)


def test_parse_weekdays_handles_abbreviations_lists_and_ranges() -> None:
    assert parse_weekdays("Every Tuesday night") == ["tue"]
    assert parse_weekdays("Tuesdays and Thursdays") == ["tue", "thu"]
    assert parse_weekdays("Tues.-Thu") == ["tue", "wed", "thu"]
    assert parse_weekdays("Fri–Mon") == ["mon", "fri", "sat", "sun"]
    assert parse_weekdays("Tue to Thu") == ["tue", "wed", "thu"]
    assert parse_weekdays("Tue through Thu") == ["tue", "wed", "thu"]
    assert parse_weekdays("Tue thru Thu") == ["tue", "wed", "thu"]
    assert parse_weekdays("Tue/Thu") == ["tue", "wed", "thu"]
    assert parse_weekdays("Tuesday, Wednesday & Thursday") == ["tue", "wed", "thu"]


def test_parse_weekdays_handles_group_words_and_rejects_ambiguous_tokens() -> None:
    assert parse_weekdays("weeknights") == ["mon", "tue", "wed", "thu", "fri"]
    assert parse_weekdays("weekends") == ["sat", "sun"]
    assert parse_weekdays("7 days a week") == [
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
        "sat",
        "sun",
    ]
    assert parse_weekdays("T-bone special") == []
    assert parse_weekdays("available tu and th") == []


def test_recurrence_guards_reject_one_off_and_monthly_offers() -> None:
    assert is_recurring_offer("Every Tuesday night steak special", ["tue"])
    assert not is_recurring_offer("This Friday steak night", ["fri"])
    assert not is_recurring_offer("First Friday of the month steak night", ["fri"])
    assert not is_recurring_offer("Friday 25th steak night", ["fri"])
    assert not is_recurring_offer("Tonight only steak", ["tue"])


def test_steak_subject_applies_species_and_non_steak_form_guards() -> None:
    assert has_steak_subject("Every Tuesday night, 250g rump steak with chips")
    assert has_steak_subject("Rump & chips night")
    assert has_steak_subject("Porterhouse $25")
    assert not has_steak_subject("Porterhouse burger night")
    assert not has_steak_subject("Steak sandwich special")
    assert not has_steak_subject("Lamb rump special")
    assert not has_steak_subject("Pork scotch fillet special")
    assert not has_steak_subject("Salmon steak special")


def test_price_session_and_members_parsing() -> None:
    assert parse_price("Steak night $25") == ("$25", 25.0)
    assert parse_price("Steak night $32.50") == ("$32.50", 32.5)
    assert parse_price("Steak night") == (None, None)
    assert parse_session("Tuesday lunch steak special") == "lunch"
    assert parse_session("Tuesday night steak special") == "dinner"
    assert parse_session("Tuesday all day steak special") == "all_day"
    assert parse_session("Tuesday lunch and dinner steak") == "all_day"
    assert parse_session("Tuesday steak special") is None
    assert parse_members_only("Members only Tuesday steak night")
    assert not parse_members_only("Tuesday steak night")


def test_extract_specials_from_html_is_deterministic() -> None:
    html = (
        "<html><body>"
        "<h2>Steak Night</h2>"
        "<p>Every Tuesday night, 250g rump steak with chips for $25.</p>"
        "<p>Steak sandwich available Tuesday for $12.</p>"
        "</body></html>"
    )
    specials = extract_specials_from_html(
        html,
        source_url="https://example.com.au/specials",
        source_label="Specials",
        source_kind="static_html",
        verified_at=date(2026, 12, 21),
    )
    assert len(specials) == 1
    special = specials[0]
    assert special.days == ["tue"]
    assert special.session == "dinner"
    assert special.price_aud == 25.0
    assert special.deal == "Every Tuesday night, 250g rump steak with chips for $25"
