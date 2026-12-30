from __future__ import annotations

import json
from pathlib import Path

from hypothesis import given, settings, strategies as st
from shapely.geometry import box

from steakscout.geo import GeoPolygon, GeoResolver
from tests.test_discover import (
    TRIAL_BBOX,
    _base_row,
    _state_records,
    _write_overture_rows,
)

POINT_LAT = -37.70
POINT_LON = 144.80


def _feature(
    code: str,
    name: str,
    *,
    west: float,
    south: float,
    east: float,
    north: float,
    state: str | None = None,
) -> dict:
    properties = {"code": code, "name": name}
    if state is not None:
        properties["state"] = state
    return {
        "type": "Feature",
        "properties": properties,
        "geometry": {
            "type": "Polygon",
            "coordinates": [
                [
                    [west, south],
                    [east, south],
                    [east, north],
                    [west, north],
                    [west, south],
                ]
            ],
        },
    }


def _write_geo_fixture(
    workspace: Path,
    sal_features: list[dict],
    poa_features: list[dict],
) -> None:
    geo_dir = workspace / "fixtures" / "geo"
    geo_dir.mkdir(parents=True, exist_ok=True)
    (geo_dir / "sal.geojson").write_text(
        json.dumps(
            {"type": "FeatureCollection", "features": sal_features}
        ),
        encoding="utf-8",
    )
    (geo_dir / "poa.geojson").write_text(
        json.dumps(
            {"type": "FeatureCollection", "features": poa_features}
        ),
        encoding="utf-8",
    )


def _sal_around_point(name: str = "Taylors Lakes", **overrides: object) -> dict:
    values = {
        "west": 144.79,
        "south": -37.71,
        "east": 144.81,
        "north": -37.69,
        "state": "AU-VIC",
    }
    values.update(overrides)
    polygon_code = str(values.pop("code", "SAL20001"))
    return _feature(polygon_code, name, **values)


def _poa_around_point(code: str = "3038", **overrides: object) -> dict:
    values = {
        "west": 144.79,
        "south": -37.71,
        "east": 144.81,
        "north": -37.69,
    }
    values.update(overrides)
    return _feature(code, code, **values)


def test_geo_build_trims_and_caches_polygons_by_edition(
    workspace: Path, run_cli
) -> None:
    result = run_cli("geo", "build", "--offline", "--edition", "4")

    assert result.returncode == 0, result.stderr
    cache = workspace / ".cache" / "geo" / "asgs-ed4-sal-poa.parquet"
    assert cache.exists() and cache.stat().st_size > 0
    assert "asgs-ed4-sal-poa.parquet" in result.stdout

    import duckdb

    connection = duckdb.connect()
    try:
        metadata = dict(
            connection.execute(
                "SELECT key, value FROM parquet_kv_metadata(?)", [str(cache)]
            ).fetchall()
        )
    finally:
        connection.close()
    geo_metadata = json.loads(metadata[b"geo"].decode("utf-8"))
    assert geo_metadata["primary_column"] == "geometry"
    assert geo_metadata["columns"]["geometry"]["encoding"] == "WKB"

    # Cache reuse does not need the raw sources or network.
    (workspace / "fixtures" / "geo" / "sal.geojson").unlink()
    (workspace / "fixtures" / "geo" / "poa.geojson").unlink()
    reused = run_cli("geo", "build", "--offline", "--edition", "4")
    assert reused.returncode == 0, reused.stderr
    assert cache.exists()

    # Refreshing offline without sources fails loudly instead of calling out.
    refreshed = run_cli("geo", "build", "--offline", "--edition", "4", "--refresh")
    assert refreshed.returncode == 1
    assert "offline" in refreshed.stderr.lower()


def test_discover_uses_containing_sal_and_poa_and_derives_timezone(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality="Melbourne",
                postcode="3038",
                region="AU-VIC",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]

    assert venue["suburb"] == "Taylors Lakes"
    assert venue["suburb_source"] == "sal"
    assert venue["postcode"] == "3038"
    assert venue["state"] == "VIC"
    assert venue["timezone"] == "Australia/Melbourne"
    assert venue["locality_raw"] is None
    assert venue["street"] == "7 Melton Highway"
    assert venue["quality_flags"] == ["address_reverse_geocoded"]
    assert venue["fingerprint"] == "taylors-lakes-hotel|taylors-lakes|3038"


def test_discover_retains_non_generic_differing_locality_raw(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality="Keilor",
                postcode="3038",
                region="AU-VIC",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["suburb"] == "Taylors Lakes"
    assert venue["locality_raw"] == "Keilor"


def test_discover_multi_hit_uses_smallest_area_polygon(
    workspace: Path, run_cli
) -> None:
    _write_geo_fixture(
        workspace,
        [
            _sal_around_point(
                "Large Suburb",
                code="SAL-BIG",
                west=144.78,
                south=-37.72,
                east=144.82,
                north=-37.68,
            ),
            _sal_around_point(
                "Small Suburb",
                code="SAL-SMALL",
                west=144.795,
                south=-37.705,
                east=144.805,
                north=-37.695,
            ),
        ],
        [
            _poa_around_point(
                "3038",
                west=144.78,
                south=-37.72,
                east=144.82,
                north=-37.68,
            ),
            _poa_around_point(
                "3039",
                west=144.795,
                south=-37.705,
                east=144.805,
                north=-37.695,
            ),
        ],
    )
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality="Melbourne",
                postcode="3039",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["suburb"] == "Small Suburb"
    assert venue["postcode"] == "3039"


def test_discover_postcode_disagreement_uses_poa_and_flags_review(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality="Melbourne",
                postcode="3000",
                region="AU-VIC",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["postcode"] == "3038"
    assert "possible_misgeocode" in venue["quality_flags"]


def test_discover_nearest_within_250m_falls_back_and_flags(
    workspace: Path, run_cli
) -> None:
    # Point is ~0.001 degrees west of both polygons (~88 m at this latitude).
    _write_geo_fixture(
        workspace,
        [
            _sal_around_point(
                "Nearby Suburb",
                west=144.801,
                south=-37.705,
                east=144.81,
                north=-37.695,
            )
        ],
        [
            _poa_around_point(
                "3040",
                west=144.801,
                south=-37.705,
                east=144.81,
                north=-37.695,
            )
        ],
    )
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality="Overture Locality",
                postcode="3000",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["suburb"] == "Nearby Suburb"
    assert venue["postcode"] == "3040"
    assert venue["state"] == "VIC"
    assert "possible_misgeocode" in venue["quality_flags"]


def test_discover_far_from_polygons_keeps_overture_locality_and_postcode(
    workspace: Path, run_cli
) -> None:
    _write_geo_fixture(
        workspace,
        [
            _sal_around_point(
                "Far Suburb",
                west=144.84,
                south=-37.74,
                east=144.86,
                north=-37.72,
            )
        ],
        [
            _poa_around_point(
                "3999",
                west=144.84,
                south=-37.74,
                east=144.86,
                north=-37.72,
            )
        ],
    )
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality="Overture Locality",
                postcode="3000",
                region="AU-VIC",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["suburb"] == "Overture Locality"
    assert venue["suburb_source"] == "overture"
    assert venue["postcode"] == "3000"
    assert venue["state"] == "VIC"
    assert venue["quality_flags"] == []


def test_missing_street_address_is_not_disqualifying(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                address_freeform=None,
                locality="Melbourne",
                postcode="3038",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["publication_state"] == "draft"
    assert venue["exclusion_reason"] is None
    assert venue["street"] is None
    assert venue["suburb"] == "Taylors Lakes"


def test_resolver_excludes_venue_with_no_polygon_or_overture_locality(
    workspace: Path, run_cli
) -> None:
    _write_geo_fixture(
        workspace,
        [
            _sal_around_point(
                "Far Suburb",
                west=144.84,
                south=-37.74,
                east=144.86,
                north=-37.72,
            )
        ],
        [
            _poa_around_point(
                "3999",
                west=144.84,
                south=-37.74,
                east=144.86,
                north=-37.72,
            )
        ],
    )
    _write_overture_rows(
        workspace,
        [
            _base_row(
                locality=None,
                postcode="3000",
                region="AU-VIC",
                lat=POINT_LAT,
                lon=POINT_LON,
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["publication_state"] == "excluded"
    assert venue["exclusion_reason"] == "address_unresolved"


def _box_polygon(
    kind: str,
    code: str,
    name: str,
    *,
    state: str | None = None,
) -> GeoPolygon:
    return GeoPolygon(
        kind=kind,  # type: ignore[arg-type]
        code=code,
        name=name,
        state=state,
        geometry=box(144.79, -37.71, 144.81, -37.69),
    )


def _unit_resolver() -> GeoResolver:
    return GeoResolver(
        [
            _box_polygon("sal", "SAL20001", "Taylors Lakes", state="VIC"),
            _box_polygon("poa", "3038", "3038"),
        ]
    )


def test_resolver_unit_rules_for_hits_flags_and_locality() -> None:
    resolver = _unit_resolver()

    hit = resolver.resolve_point(
        -37.70, 144.80, locality="Melbourne", postcode="3038", region="AU-VIC"
    )
    assert hit.suburb == "Taylors Lakes"
    assert hit.suburb_source == "sal"
    assert hit.postcode == "3038"
    assert hit.state == "VIC"
    assert hit.timezone == "Australia/Melbourne"
    assert hit.locality_raw is None
    assert hit.quality_flags == ("address_reverse_geocoded",)

    mismatch = resolver.resolve_point(
        -37.70, 144.80, locality="Keilor", postcode="3000", region="AU-VIC"
    )
    assert mismatch.postcode == "3038"
    assert mismatch.locality_raw == "Keilor"
    assert "possible_misgeocode" in mismatch.quality_flags

    generic = resolver.resolve_point(
        -37.70, 144.80, locality="melbourne", postcode="3038", region="AU-VIC"
    )
    assert generic.locality_raw is None


def test_resolver_unit_nearest_fallback_and_far_overture_fallback() -> None:
    resolver = _unit_resolver()

    # ~88 m west of the polygon: inside the 250 m nearest fallback.
    near = resolver.resolve_point(
        -37.70, 144.789, locality="Overture", postcode="3000", region="AU-VIC"
    )
    assert near.suburb == "Taylors Lakes"
    assert near.postcode == "3038"
    assert set(near.quality_flags) == {
        "address_reverse_geocoded",
        "possible_misgeocode",
    }

    # ~440 m west of the polygon: keep Overture locality/postcode.
    far = resolver.resolve_point(
        -37.70,
        144.785,
        locality="Overture Locality",
        postcode="3000",
        region="AU-VIC",
    )
    assert far.suburb == "Overture Locality"
    assert far.suburb_source == "overture"
    assert far.postcode == "3000"
    assert far.state == "VIC"
    assert far.quality_flags == ()


def test_timezone_is_derived_from_coordinates_not_state() -> None:
    resolver = GeoResolver([])
    cases = [
        (-31.955, 141.465, "NSW", "Australia/Broken_Hill"),
        (-31.555, 159.082, "NSW", "Australia/Lord_Howe"),
        (-31.677, 128.883, "WA", "Australia/Eucla"),
    ]
    for lat, lon, region, expected in cases:
        result = resolver.resolve_point(
            lat, lon, locality="Test", postcode="2000", region=region
        )
        assert result.timezone == expected


@given(
    lat=st.floats(min_value=-37.705, max_value=-37.695),
    lon=st.floats(min_value=144.795, max_value=144.805),
)
@settings(max_examples=25)
def test_property_point_inside_polygon_resolves_to_polygon(
    lat: float, lon: float
) -> None:
    result = _unit_resolver().resolve_point(lat, lon)
    assert result.suburb == "Taylors Lakes"
    assert result.postcode == "3038"


@given(
    lat=st.floats(min_value=-37.80, max_value=-37.75),
    lon=st.floats(min_value=144.70, max_value=144.75),
)
@settings(max_examples=25)
def test_property_point_far_outside_polygon_keeps_overture_fields(
    lat: float, lon: float
) -> None:
    result = _unit_resolver().resolve_point(
        lat, lon, locality="Overture Locality", postcode="3000", region="AU-VIC"
    )
    assert result.suburb == "Overture Locality"
    assert result.suburb_source == "overture"
    assert result.postcode == "3000"
    assert "possible_misgeocode" not in result.quality_flags
