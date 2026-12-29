from __future__ import annotations

from pathlib import Path

from tests.test_crawl import _run_to_crawl
from tests.test_discover import _state_records


def test_extract_finds_weekday_anchored_steak_special(
    workspace: Path, run_cli
) -> None:
    _run_to_crawl(workspace, run_cli)

    result = run_cli("extract", "--offline", "--as-of", "2026-12-21")

    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["evidence_status"] == "steak_night"
    assert len(venue["specials"]) == 1

    special = venue["specials"][0]
    assert special["days"] == ["tue"]
    assert special["session"] == "dinner"
    assert special["members_only"] is False
    assert special["price_text"] == "$25"
    assert special["price_aud"] == 25.0
    assert special["deal"] == (
        "Every Tuesday night, enjoy a 250g rump steak with chips for $25"
    )
    assert special["source_url"] == "https://www.taylorslakeshotel.com.au/specials"
    assert special["source_label"] == "Weekly Specials"
    assert special["source_kind"] == "static_html"
    assert special["evidence"] == (
        "Every Tuesday night, enjoy a 250g rump steak with chips for $25."
    )
    assert special["last_verified_at"] == "2026-12-21"
    assert venue["offer_confidence"] is not None
    assert 0.0 <= venue["offer_confidence"] <= 1.0
