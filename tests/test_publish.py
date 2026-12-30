from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path

import pytest

from steakscout.models import Manifest, PublishedSnapshot
from tests.test_crawl import _run_to_crawl
from tests.test_discover import TRIAL_BBOX, ULID_RE, _state_records


def _run_chain_to(workspace: Path, run_cli, target: str) -> None:
    _run_to_crawl(workspace, run_cli)
    stages = [
        ("extract", "--offline", "--as-of", "2026-12-21"),
        ("derive", "--offline", "--as-of", "2026-12-21"),
        (
            "publish",
            "--offline",
            "--as-of",
            "2026-12-21",
            "--out",
            "dist",
            "--store",
            "local",
        ),
    ]
    for stage in stages:
        result = run_cli(*stage)
        assert result.returncode == 0, result.stderr
        if stage[0] == target:
            break


def test_derive_publishes_confirmed_steak_night_under_skeleton_rules(
    workspace: Path, run_cli
) -> None:
    _run_chain_to(workspace, run_cli, "derive")

    venue = _state_records(workspace)[0]
    assert venue["evidence_status"] == "steak_night"
    assert venue["publication_state"] == "published"
    assert venue["check_tier"] == "T3"
    assert venue["next_check_at"] == "2026-12-28"


def test_publish_writes_manifest_gzip_snapshot_and_headers(
    workspace: Path, run_cli
) -> None:
    _run_chain_to(workspace, run_cli, "publish")

    dist = workspace / "dist"
    manifest_path = dist / "manifest.json"
    gz_path = dist / "v1" / "venues.json.gz"
    headers_path = dist / "_headers"

    assert manifest_path.exists()
    assert gz_path.exists()
    assert headers_path.exists()
    assert not (dist / "v1" / "venues.json").exists()

    manifest_data = json.loads(manifest_path.read_text("utf-8"))
    manifest = Manifest.model_validate(manifest_data)
    assert manifest.schema_version == 1
    assert manifest.generated_at.strftime("%Y-%m-%dT%H:%M:%SZ") == "2026-12-21T00:00:00Z"
    assert manifest.overture_release == "2026-12-16.0"
    assert manifest.bounds == [-43.7, 112.9, -10.6, 153.6]
    assert manifest.counts.venues == 1
    assert manifest.counts.steak_night == 1
    assert manifest.counts.steak_general == 0
    assert manifest.gazetteer is None
    assert manifest.attribution == ["Overture Maps Foundation, CDLA-Permissive-2.0"]
    assert manifest.shards == []

    assert len(manifest.files) == 1
    file_entry = manifest.files[0]
    gz_bytes = gz_path.read_bytes()
    raw_bytes = gzip.decompress(gz_bytes)
    assert file_entry.path == manifest_data["files"][0]["path"] == "v1/venues.json.gz"
    assert file_entry.encoding == "gzip"
    assert file_entry.bytes == len(gz_bytes)
    assert file_entry.uncompressed_bytes == len(raw_bytes)
    assert file_entry.sha256 == hashlib.sha256(gz_bytes).hexdigest()
    assert file_entry.venues == 1

    snapshot = PublishedSnapshot.model_validate_json(raw_bytes)
    assert snapshot.schema_version == 1
    assert len(snapshot.venues) == 1
    published = snapshot.venues[0]

    state_venue = _state_records(workspace)[0]
    assert published.id == state_venue["id"]
    assert ULID_RE.match(published.id)
    assert published.name == "Taylors Lakes Hotel"
    assert published.category.value == "pub"
    assert published.lat == pytest.approx(-37.7017638)
    assert published.lon == pytest.approx(144.7986194)
    assert published.address == "7 Melton Highway, Taylors Lakes VIC 3038"
    assert published.suburb == "Taylors Lakes"
    assert published.postcode == "3038"
    assert published.state == "VIC"
    assert published.tz == "Australia/Melbourne"
    assert published.website == "https://www.taylorslakeshotel.com.au/"
    assert published.phone == "+61 3 9217 9500"
    assert published.evidence_status == "steak_night"
    assert published.confidence == state_venue["offer_confidence"]
    assert published.open_days == []
    assert published.first_seen_at.isoformat() == "2026-12-21"
    assert published.last_checked_at.isoformat() == "2026-12-21"
    assert len(published.specials) == 1
    assert published.specials[0].days == ["tue"]
    assert published.specials[0].deal == (
        "Every Tuesday night, enjoy a 250g rump steak with chips for $25"
    )
    assert published.specials[0].source_label == "Weekly Specials"
    assert published.specials[0].last_verified_at.isoformat() == "2026-12-21"

    published_dict = json.loads(raw_bytes)["venues"][0]
    assert "opening_hours" not in published_dict
    assert published_dict["booking_url"] is None
    assert published_dict["image_url"] is None
    assert published_dict["favicon_url"] is None
    for internal in (
        "venue_confidence",
        "check_tier",
        "crawl_stats",
        "exclusion_reason",
        "attempts",
    ):
        assert internal not in published_dict

    headers = headers_path.read_text("utf-8")
    assert "/manifest.json\n  Cache-Control: public, max-age=300\n  Access-Control-Allow-Origin: *" in headers
    assert "/v1/venues.json.gz\n  Cache-Control: public, max-age=300\n  Access-Control-Allow-Origin: *" in headers
    assert "/v1/venues-*.json.gz\n  Cache-Control: public, max-age=31536000, immutable" in headers
    assert "/review/*\n  Cache-Control: public, max-age=60" in headers


def test_full_cli_chain_runs_offline_against_fixtures(workspace: Path, run_cli) -> None:
    chain = [
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"),
        ("plan", "--offline", "--as-of", "2026-12-21"),
        ("crawl", "--offline", "--as-of", "2026-12-21"),
        ("extract", "--offline", "--as-of", "2026-12-21"),
        ("derive", "--offline", "--as-of", "2026-12-21"),
        ("publish", "--offline", "--as-of", "2026-12-21", "--out", "dist"),
    ]
    for stage in chain:
        result = run_cli(*stage)
        assert result.returncode == 0, f"{stage[0]} failed: {result.stderr}"

    assert (workspace / "dist" / "manifest.json").exists()
    assert (workspace / "dist" / "v1" / "venues.json.gz").exists()
    assert _state_records(workspace)[0]["publication_state"] == "published"
