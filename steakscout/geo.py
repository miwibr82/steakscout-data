from __future__ import annotations

import json
import math
import os
import tempfile
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal

from .config import DEFAULT_ASGS_EDITION, Config
from .errors import SteakScoutError
from .identity import normalise_state_code

GeoKind = Literal["sal", "poa"]
SuburbSource = Literal["sal", "overture"]
POSSIBLE_MISGEOCODE = "possible_misgeocode"
ADDRESS_REVERSE_GEOCODED = "address_reverse_geocoded"
GENERIC_OVERTURE_LOCALITIES = frozenset({"melbourne"})

# ASGS Edition 4 (2026) boundary downloads. The URLs can be overridden with
# --sal-url/--poa-url or STEAKSCOUT_SAL_URL/STEAKSCOUT_POA_URL if the ABS moves
# a release. Cached polygons are used whenever present, so downloads happen at
# most once per edition.
DEFAULT_SAL_URL = (
    "https://www.abs.gov.au/statistics/standards/"
    "australian-statistical-geography-standard-asgs-edition-4/"
    "jul2026-jun2031/access-and-downloads/digital-boundary-files/"
    "ASGS_2026_SAL_20260615.zip"
)
DEFAULT_POA_URL = (
    "https://www.abs.gov.au/statistics/standards/"
    "australian-statistical-geography-standard-asgs-edition-4/"
    "jul2026-jun2031/access-and-downloads/digital-boundary-files/"
    "ASGS_2026_POA_20260615.zip"
)

# ASGS state numeric codes used in ABS boundary files.
_ASGS_STATE_CODES = {
    "1": "NSW",
    "2": "VIC",
    "3": "QLD",
    "4": "SA",
    "5": "WA",
    "6": "TAS",
    "7": "NT",
    "8": "ACT",
}

NEAREST_FALLBACK_METRES = 250.0
_METRES_PER_DEGREE_LAT = 111_320.0
_SIMPLIFY_TOLERANCE_DEGREES = 1e-6

_SAL_CODE_KEYS = (
    "SAL_CODE_2021",
    "SAL_CODE21",
    "SAL_CODE_2026",
    "SAL_CODE26",
    "SAL_CODE",
    "CODE",
)
_SAL_NAME_KEYS = (
    "SAL_NAME_2021",
    "SAL_NAME21",
    "SAL_NAME_2026",
    "SAL_NAME26",
    "SAL_NAME",
    "SUBURB",
    "NAME",
)
_STATE_KEYS = (
    "STATE",
    "STATE_CODE",
    "STATE_CODE_2021",
    "STATE_CODE_2026",
    "STE_CODE_2021",
    "STE_CODE21",
    "STE_CODE_2026",
    "STE_CODE26",
    "STE_CODE",
    "STE_NAME_2021",
    "STE_NAME21",
    "STE_NAME_2026",
    "STE_NAME26",
    "STE_NAME",
    "REGION",
)
_POA_CODE_KEYS = (
    "POA_CODE_2021",
    "POA_CODE21",
    "POA_CODE_2026",
    "POA_CODE26",
    "POA_CODE",
    "POSTCODE",
    "CODE",
    "POA_NAME_2021",
    "POA_NAME21",
    "POA_NAME",
    "NAME",
)
_POA_NAME_KEYS = (
    "POA_NAME_2021",
    "POA_NAME21",
    "POA_NAME_2026",
    "POA_NAME26",
    "POA_NAME",
    "NAME",
    "POSTCODE",
)


def _normalise_state_value(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in _ASGS_STATE_CODES:
        return _ASGS_STATE_CODES[text]
    if text.endswith(".0") and text[:-2] in _ASGS_STATE_CODES:
        return _ASGS_STATE_CODES[text[:-2]]
    code = normalise_state_code(text)
    return code if code != "UNKNOWN" else None


def _lookup(properties: dict[str, Any], keys: Iterable[str]) -> str | None:
    normalised = {
        str(key).strip().upper(): value
        for key, value in properties.items()
        if value is not None
    }
    for key in keys:
        value = normalised.get(key.upper())
        if value is None:
            continue
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        text = str(value).strip()
        if text:
            return text
    return None


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip()
    return text or None


@dataclass(frozen=True)
class GeoPolygon:
    kind: GeoKind
    code: str
    name: str
    state: str | None
    geometry: Any  # shapely geometry; kept as Any to avoid a hard typing import

    @property
    def area(self) -> float:
        return float(self.geometry.area)


@dataclass(frozen=True)
class AddressResolution:
    suburb: str | None
    postcode: str | None
    state: str
    timezone: str
    locality_raw: str | None
    suburb_source: SuburbSource | None
    quality_flags: tuple[str, ...] = ()


def _import_shapely():
    try:
        from shapely import geometry as shapely_geometry  # type: ignore[import-untyped]
        from shapely.geometry import Point, box  # type: ignore[import-untyped]
        from shapely.ops import nearest_points  # type: ignore[import-untyped]
        from shapely.strtree import STRtree  # type: ignore[import-untyped]
        from shapely import wkb as shapely_wkb  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise SteakScoutError(
            "Offline address resolution requires the 'shapely' package; "
            "install project dependencies."
        ) from exc
    return (
        shapely_geometry,
        Point,
        box,
        nearest_points,
        STRtree,
        shapely_wkb,
    )


def _normalise_geometry(geometry: Any) -> Any:
    from shapely.geometry import MultiPolygon, Polygon  # type: ignore[import-untyped]

    if not geometry.is_valid:
        geometry = geometry.buffer(0)
    if isinstance(geometry, Polygon):
        polygons = [geometry]
    elif isinstance(geometry, MultiPolygon):
        polygons = list(geometry.geoms)
    elif hasattr(geometry, "geoms"):
        polygons = [
            part
            for part in geometry.geoms
            if isinstance(part, (Polygon, MultiPolygon))
        ]
        if any(isinstance(part, MultiPolygon) for part in polygons):
            flattened = []
            for part in polygons:
                if isinstance(part, MultiPolygon):
                    flattened.extend(part.geoms)
                else:
                    flattened.append(part)
            polygons = flattened
    else:
        raise ValueError("geometry must be a Polygon or MultiPolygon")
    polygons = [poly for poly in polygons if not poly.is_empty]
    if not polygons:
        raise ValueError("geometry is empty")
    if len(polygons) == 1:
        result = polygons[0]
    else:
        result = MultiPolygon(polygons)
    simplified = result.simplify(
        _SIMPLIFY_TOLERANCE_DEGREES, preserve_topology=True
    )
    return simplified if not simplified.is_empty else result


def _polygon_from_feature(
    feature: dict[str, Any], kind: GeoKind
) -> GeoPolygon:
    shapely_geometry, *_ = _import_shapely()
    geometry_data = (
        feature.get("geometry")
        if isinstance(feature, dict)
        else getattr(feature, "geometry", None)
    )
    properties = (
        feature.get("properties", {})
        if isinstance(feature, dict)
        else getattr(feature, "properties", {})
    )
    if not isinstance(properties, dict):
        properties = {}
    if geometry_data is None:
        raise ValueError("feature has no geometry")
    geometry = shapely_geometry.shape(geometry_data)
    geometry = _normalise_geometry(geometry)

    if kind == "sal":
        code = _lookup(properties, _SAL_CODE_KEYS)
        name = _lookup(properties, _SAL_NAME_KEYS)
        state = _normalise_state_value(_lookup(properties, _STATE_KEYS))
        if name is None:
            name = code
        if code is None:
            code = name
        if name is None or code is None:
            raise ValueError("SAL feature needs a code or name")
        return GeoPolygon(
            kind="sal",
            code=str(code),
            name=str(name),
            state=state,
            geometry=geometry,
        )

    code = _lookup(properties, _POA_CODE_KEYS)
    name = _lookup(properties, _POA_NAME_KEYS) or code
    if code is None:
        code = name
    if code is None:
        raise ValueError("POA feature needs a code or name")
    return GeoPolygon(
        kind="poa",
        code=str(code),
        name=str(name),
        state=None,
        geometry=geometry,
    )


def _read_geojson(path: Path, kind: GeoKind) -> list[GeoPolygon]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and data.get("type") == "FeatureCollection":
        features = data.get("features", [])
    elif isinstance(data, dict) and data.get("type") == "Feature":
        features = [data]
    elif isinstance(data, list):
        features = data
    else:
        raise SteakScoutError(f"Unsupported geo source format at {path}")
    polygons: list[GeoPolygon] = []
    for feature in features:
        if not isinstance(feature, dict):
            continue
        # Allow a combined FeatureCollection with an explicit kind property.
        feature_kind = str(
            (feature.get("properties") or {}).get("kind", kind)
        ).lower()
        if feature_kind in {"sal", "poa"} and feature_kind != kind:
            continue
        polygons.append(_polygon_from_feature(feature, kind))
    return polygons


def _read_shapefile(path: Path, kind: GeoKind) -> list[GeoPolygon]:
    try:
        import shapefile  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise SteakScoutError(
            "Reading ASGS shapefiles requires the 'pyshp' package"
        ) from exc

    reader = shapefile.Reader(str(path), encoding="utf-8", encodingErrors="replace")
    field_names = [field[0] for field in reader.fields[1:]]
    polygons: list[GeoPolygon] = []
    try:
        for shape_record in reader.iterShapeRecords():
            properties = dict(zip(field_names, shape_record.record))
            feature = {
                "type": "Feature",
                "properties": properties,
                "geometry": shape_record.shape.__geo_interface__,
            }
            polygons.append(_polygon_from_feature(feature, kind))
    finally:
        reader.close()
    return polygons


def _read_source(path: Path, kind: GeoKind) -> list[GeoPolygon]:
    if not path.exists():
        raise SteakScoutError(f"ASGS {kind.upper()} source not found at {path}")
    if path.is_dir():
        candidates = sorted(
            item
            for item in path.iterdir()
            if item.suffix.lower() in {".geojson", ".json", ".shp", ".zip"}
        )
        if not candidates:
            raise SteakScoutError(
                f"No ASGS {kind.upper()} polygon file found in {path}"
            )
        path = candidates[0]
    suffix = path.suffix.lower()
    if suffix in {".geojson", ".json"}:
        return _read_geojson(path, kind)
    if suffix == ".shp":
        return _read_shapefile(path, kind)
    if suffix == ".zip":
        with tempfile.TemporaryDirectory(prefix="steakscout-geo-") as tmp:
            with zipfile.ZipFile(path) as archive:
                archive.extractall(tmp)
            root = Path(tmp)
            geojson_files = sorted(
                item for item in root.rglob("*")
                if item.suffix.lower() in {".geojson", ".json"}
            )
            if geojson_files:
                # Prefer a file whose name mentions the kind, otherwise the first.
                preferred = next(
                    (
                        item
                        for item in geojson_files
                        if kind in item.name.lower()
                    ),
                    geojson_files[0],
                )
                return _read_geojson(preferred, kind)
            shapefiles = sorted(root.rglob("*.shp"))
            if not shapefiles:
                raise SteakScoutError(
                    f"Archive {path} contains no ASGS {kind.upper()} polygons"
                )
            preferred = next(
                (
                    item
                    for item in shapefiles
                    if kind in item.name.lower()
                ),
                shapefiles[0],
            )
            return _read_shapefile(preferred, kind)
    raise SteakScoutError(
        f"Unsupported ASGS {kind.upper()} source {path}; use .zip, .shp or .geojson"
    )


def _read_geo_cache(path: Path) -> list[GeoPolygon]:
    try:
        import duckdb  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise SteakScoutError(
            "Reading the geo cache requires the 'duckdb' package"
        ) from exc
    _, _, _, _, _, shapely_wkb = _import_shapely()
    connection = duckdb.connect()
    try:
        cursor = connection.execute(
            "SELECT kind, code, name, state, geometry "
            "FROM read_parquet(?)",
            [str(path)],
        )
        rows = cursor.fetchall()
    except Exception as exc:
        raise SteakScoutError(f"Invalid geo cache at {path}: {exc}") from exc
    finally:
        connection.close()

    polygons: list[GeoPolygon] = []
    for kind, code, name, state, geometry_wkb in rows:
        polygons.append(
            GeoPolygon(
                kind=kind,
                code=str(code),
                name=str(name),
                state=str(state) if state is not None else None,
                geometry=shapely_wkb.loads(bytes(geometry_wkb)),
            )
        )
    return polygons


def _write_geo_cache(path: Path, polygons: Iterable[GeoPolygon]) -> None:
    try:
        import duckdb  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise SteakScoutError(
            "Writing the geo cache requires the 'duckdb' package"
        ) from exc

    items = sorted(
        polygons, key=lambda item: (item.kind, item.code, item.name)
    )
    rows = [
        (
            polygon.kind,
            polygon.code,
            polygon.name,
            polygon.state,
            bytes(polygon.geometry.wkb),
        )
        for polygon in items
    ]
    bounds = [polygon.geometry.bounds for polygon in items]
    bbox = [
        min(bound[0] for bound in bounds),
        min(bound[1] for bound in bounds),
        max(bound[2] for bound in bounds),
        max(bound[3] for bound in bounds),
    ]
    geometry_column = {
        "encoding": "WKB",
        "geometry_types": ["Polygon", "MultiPolygon"],
        "crs": {
            "$schema": "https://proj.org/schemas/v0.7/projjson.schema.json",
            "type": "GeographicCRS",
            "name": "WGS 84 (CRS84)",
            "datum": {
                "type": "GeodeticReferenceFrame",
                "name": "World Geodetic System 1984",
            },
            "edges": "planar",
        },
        "bbox": bbox,
    }
    geoparquet_metadata = json.dumps(
        {
            "version": "1.0.0",
            "primary_column": "geometry",
            "columns": {"geometry": geometry_column},
        },
        separators=(",", ":"),
    ).replace("'", "''")

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    connection = duckdb.connect()
    try:
        connection.execute(
            "CREATE TABLE geo (kind VARCHAR, code VARCHAR, name VARCHAR, "
            "state VARCHAR, geometry BLOB)"
        )
        connection.executemany("INSERT INTO geo VALUES (?, ?, ?, ?, ?)", rows)
        escaped = str(tmp_path).replace("'", "''")
        connection.execute(
            f"COPY geo TO '{escaped}' (FORMAT PARQUET, "
            f"KV_METADATA {{geo: '{geoparquet_metadata}'}})"
        )
    finally:
        connection.close()
    tmp_path.replace(path)


def _download_source(url: str, destination: Path) -> Path:
    try:
        import httpx
    except ImportError as exc:  # pragma: no cover - exercised only without httpx
        raise SteakScoutError("Downloading ASGS polygons requires httpx") from exc
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = destination.with_name(f"{destination.name}.part")
    try:
        with httpx.stream(
            "GET", url, follow_redirects=True, timeout=120.0
        ) as response:
            response.raise_for_status()
            with tmp_path.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink()
        raise SteakScoutError(f"Failed to download ASGS polygons from {url}: {exc}") from exc
    tmp_path.replace(destination)
    return destination


def _fixture_source(config: Config, kind: GeoKind) -> Path | None:
    geo_dir = config.geo_fixture_dir
    if geo_dir.exists():
        suffix_order = {".geojson": 0, ".json": 1, ".zip": 2, ".shp": 3}
        candidates = sorted(
            (
                item
                for item in geo_dir.iterdir()
                if item.is_file()
                and item.suffix.lower() in suffix_order
                and kind in item.name.lower()
            ),
            key=lambda item: (suffix_order[item.suffix.lower()], item.name.lower()),
        )
        if candidates:
            return candidates[0]
        single = geo_dir / f"{kind}"
        if single.is_dir():
            return single
    return None


def geo_cache_path(config: Config, edition: str = DEFAULT_ASGS_EDITION) -> Path:
    return config.geo_cache_path(edition)


def build_geo_cache(
    config: Config,
    *,
    edition: str = DEFAULT_ASGS_EDITION,
    sal_source: Path | str | None = None,
    poa_source: Path | str | None = None,
    sal_url: str | None = None,
    poa_url: str | None = None,
    refresh: bool = False,
    offline: bool = False,
) -> Path:
    """Trim ASGS SAL/POA polygons to lookup fields and cache them by edition."""
    edition = str(edition).strip()
    if not edition or any(char in edition for char in "/\\.."):
        raise SteakScoutError(f"Invalid ASGS edition: {edition!r}")
    cache_path = geo_cache_path(config, edition)
    if cache_path.exists() and not refresh:
        return cache_path

    fixture_sal = _fixture_source(config, "sal")
    fixture_poa = _fixture_source(config, "poa")
    has_explicit_sources = sal_source is not None or poa_source is not None
    if (
        edition != DEFAULT_ASGS_EDITION
        and not has_explicit_sources
        and fixture_sal is None
        and fixture_poa is None
    ):
        raise SteakScoutError(
            f"Only ASGS Edition {DEFAULT_ASGS_EDITION} downloads are configured; "
            "pass --sal and --poa for another edition"
        )

    sal_url = sal_url or os.environ.get("STEAKSCOUT_SAL_URL") or DEFAULT_SAL_URL
    poa_url = poa_url or os.environ.get("STEAKSCOUT_POA_URL") or DEFAULT_POA_URL

    def _source(
        kind: str,
        explicit: Path | str | None,
        fixture: Path | None,
        url: str,
    ) -> Path:
        if explicit is not None:
            return Path(explicit)
        if fixture is not None:
            return fixture
        if offline:
            raise SteakScoutError(
                f"No offline ASGS {kind.upper()} source found; place a .geojson, "
                f".zip or .shp file under {config.geo_fixture_dir} or pass "
                f"--{kind}"
            )
        downloads = config.geo_cache_dir / "downloads" / f"asgs-ed{edition}"
        suffix = Path(url).suffix or ".zip"
        return _download_source(url, downloads / f"{kind}{suffix}")

    sal_path = _source("sal", sal_source, fixture_sal, sal_url)
    poa_path = _source("poa", poa_source, fixture_poa, poa_url)

    sal_polygons = _read_source(sal_path, "sal")
    poa_polygons = _read_source(poa_path, "poa")
    if not sal_polygons:
        raise SteakScoutError(f"No SAL polygons found in {sal_path}")
    if not poa_polygons:
        raise SteakScoutError(f"No POA polygons found in {poa_path}")

    _write_geo_cache(cache_path, [*sal_polygons, *poa_polygons])
    return cache_path


@lru_cache(maxsize=1)
def _timezone_finder():
    try:
        from timezonefinder import TimezoneFinder  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise SteakScoutError(
            "Coordinate timezone lookup requires the 'timezonefinder' package"
        ) from exc
    return TimezoneFinder()


def timezone_for_coordinates(lat: float, lon: float) -> str:
    timezone = _timezone_finder().timezone_at(lng=lon, lat=lat)
    return timezone or "UTC"


def _haversine_metres(
    lat1: float, lon1: float, lat2: float, lon2: float
) -> float:
    radius = 6_371_008.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    haversine = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )
    return 2 * radius * math.asin(min(1.0, math.sqrt(haversine)))


@dataclass
class _IndexedPolygons:
    polygons: list[GeoPolygon]
    tree: Any

    @classmethod
    def build(cls, polygons: Iterable[GeoPolygon]) -> "_IndexedPolygons":
        _, _, _, _, STRtree, _ = _import_shapely()
        items = sorted(
            polygons, key=lambda item: (item.code, item.name, item.state or "")
        )
        if not items:
            return cls(polygons=[], tree=None)
        return cls(polygons=items, tree=STRtree([item.geometry for item in items]))

    def containing(self, point: Any) -> GeoPolygon | None:
        if self.tree is None:
            return None
        indices = self.tree.query(point, predicate="intersects")
        hits = [self.polygons[int(raw_index)] for raw_index in indices]
        if not hits:
            return None
        # Multi-hit: the smallest-area polygon is the most specific match.
        return min(hits, key=lambda item: (item.area, item.code, item.name))

    def nearest_within(
        self,
        point: Any,
        *,
        lat: float,
        lon: float,
        max_metres: float = NEAREST_FALLBACK_METRES,
    ) -> tuple[GeoPolygon, float] | None:
        if self.tree is None:
            return None
        _, _, box, nearest_points, _, _ = _import_shapely()
        lat_delta = max_metres / _METRES_PER_DEGREE_LAT
        lon_delta = lat_delta / max(0.1, math.cos(math.radians(lat)))
        # Slightly expand the search box to avoid floating point edge misses.
        search_box = box(
            lon - lon_delta * 1.05,
            lat - lat_delta * 1.05,
            lon + lon_delta * 1.05,
            lat + lat_delta * 1.05,
        )
        indices = self.tree.query(search_box, predicate="intersects")
        best_key: tuple[float, float, str] | None = None
        best: tuple[GeoPolygon, float] | None = None
        for raw_index in indices:
            polygon = self.polygons[int(raw_index)]
            _, nearest_point = nearest_points(point, polygon.geometry)
            distance = _haversine_metres(
                lat, lon, float(nearest_point.y), float(nearest_point.x)
            )
            if distance > max_metres + 1e-6:
                continue
            key = (distance, polygon.area, polygon.code)
            if best_key is None or key < best_key:
                best_key = key
                best = (polygon, distance)
        return best


class GeoResolver:
    """Offline point-in-polygon resolver backed by trimmed ASGS polygons."""

    def __init__(self, polygons: Iterable[GeoPolygon]) -> None:
        grouped: dict[GeoKind, list[GeoPolygon]] = {"sal": [], "poa": []}
        for polygon in polygons:
            if polygon.kind in grouped:
                grouped[polygon.kind].append(polygon)
        self._sal = _IndexedPolygons.build(grouped["sal"])
        self._poa = _IndexedPolygons.build(grouped["poa"])

    def resolve_point(
        self,
        lat: float,
        lon: float,
        *,
        locality: str | None = None,
        postcode: str | None = None,
        region: str | None = None,
    ) -> AddressResolution:
        _, Point, *_ = _import_shapely()
        point = Point(lon, lat)
        flags: set[str] = set()
        raw_locality = _clean_text(locality)
        raw_postcode = _clean_text(postcode)

        sal_polygon = self._sal.containing(point)
        if sal_polygon is None:
            nearest_sal = self._sal.nearest_within(point, lat=lat, lon=lon)
            if nearest_sal is not None:
                sal_polygon, _ = nearest_sal
                flags.add(POSSIBLE_MISGEOCODE)
        if sal_polygon is not None:
            suburb: str | None = sal_polygon.name
            suburb_source: SuburbSource | None = "sal"
            state = sal_polygon.state or "UNKNOWN"
            flags.add(ADDRESS_REVERSE_GEOCODED)
        else:
            suburb = raw_locality
            suburb_source = "overture" if raw_locality else None
            state = normalise_state_code(region)

        poa_polygon = self._poa.containing(point)
        if poa_polygon is None:
            nearest_poa = self._poa.nearest_within(point, lat=lat, lon=lon)
            if nearest_poa is not None:
                poa_polygon, _ = nearest_poa
                flags.add(POSSIBLE_MISGEOCODE)
        if poa_polygon is not None:
            resolved_postcode: str | None = poa_polygon.code
            flags.add(ADDRESS_REVERSE_GEOCODED)
        else:
            resolved_postcode = raw_postcode

        if (
            poa_polygon is not None
            and raw_postcode is not None
            and raw_postcode != resolved_postcode
        ):
            # The polygon wins; the disagreement flags the venue for review.
            flags.add(POSSIBLE_MISGEOCODE)

        locality_raw: str | None = None
        if raw_locality is not None:
            normalised_locality = raw_locality.casefold()
            is_generic = normalised_locality in GENERIC_OVERTURE_LOCALITIES
            differs = (
                suburb is None or normalised_locality != suburb.casefold()
            )
            if differs and not is_generic:
                locality_raw = raw_locality

        return AddressResolution(
            suburb=suburb,
            postcode=resolved_postcode,
            state=state,
            timezone=timezone_for_coordinates(lat, lon),
            locality_raw=locality_raw,
            suburb_source=suburb_source,
            quality_flags=tuple(sorted(flags)),
        )


def load_geo_resolver(
    config: Config,
    *,
    edition: str = DEFAULT_ASGS_EDITION,
) -> GeoResolver:
    """Load cached ASGS polygons, or build from local offline fixtures.

    Discovery never downloads ASGS data: the explicit ``geo build`` stage owns
    network access, while tests (and offline demos) provide local fixtures.
    """
    cache_path = geo_cache_path(config, edition)
    if not cache_path.exists():
        fixture_sal = _fixture_source(config, "sal")
        fixture_poa = _fixture_source(config, "poa")
        if fixture_sal is None or fixture_poa is None:
            raise SteakScoutError(
                f"No ASGS geo cache at {cache_path}. Run 'steakscout geo build' "
                "or provide offline fixtures under "
                f"{config.geo_fixture_dir}."
            )
        cache_path = build_geo_cache(
            config,
            edition=edition,
            sal_source=fixture_sal,
            poa_source=fixture_poa,
            offline=True,
        )
    return GeoResolver(_read_geo_cache(cache_path))
