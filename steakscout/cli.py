from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from .brands import (
    load_brand_rules,
    render_brands_report,
    render_exclusion_explanation,
)
from .config import (
    DEFAULT_ASGS_EDITION,
    Bbox,
    Config,
    resolve_as_of,
    resolve_bbox_selector,
    validate_release,
)
from .crawl import crawl
from .derive import derive
from .errors import SteakScoutError
from .extract import extract
from .geo import build_geo_cache
from .models import ExclusionReason
from .overture import discover, load_overture_extract
from .plan import plan_venues
from .publish import publish
from .state import read_venues


def _normalise_argv(argv: list[str]) -> list[str]:
    """Allow negative-leading bbox values as separate CLI arguments."""
    output: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--bbox" and index + 1 < len(argv):
            output.append(f"--bbox={argv[index + 1]}")
            index += 2
        else:
            output.append(token)
            index += 1
    return output


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--offline",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Make every network call fail fast; use recorded fixtures",
    )
    parser.add_argument(
        "--refresh-llm",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Invalidate the optional Workers AI triage cache for this run",
    )
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        default=None,
        help="Fix the pipeline clock to YYYY-MM-DD",
    )


def _add_geo_build_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--edition",
        default=DEFAULT_ASGS_EDITION,
        help=f"ASGS edition used in the cache key (default: {DEFAULT_ASGS_EDITION})",
    )
    parser.add_argument(
        "--sal",
        default=None,
        help="Local ASGS SAL source (.zip, .shp or .geojson)",
    )
    parser.add_argument(
        "--poa",
        default=None,
        help="Local ASGS POA source (.zip, .shp or .geojson)",
    )
    parser.add_argument("--sal-url", default=None, help="Override SAL download URL")
    parser.add_argument("--poa-url", default=None, help="Override POA download URL")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Rebuild the trimmed cache even if it already exists",
    )
    _add_common(parser)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="steakscout")
    parser.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Make every network call fail fast; use recorded fixtures",
    )
    parser.add_argument(
        "--refresh-llm",
        action="store_true",
        default=False,
        help="Invalidate the optional Workers AI triage cache for this run",
    )
    subparsers = parser.add_subparsers(dest="stage", required=True)

    discover_parser = subparsers.add_parser("discover", help="Discover Venues")
    selectors = discover_parser.add_mutually_exclusive_group()
    selectors.add_argument("--bbox", help="Bounding box south,west,north,east")
    selectors.add_argument("--state", help="State/territory code, e.g. VIC")
    selectors.add_argument("--metro", help="Metro preset, e.g. melbourne")
    discover_parser.add_argument("--release", default=None)
    discover_parser.add_argument(
        "--refresh-overture",
        "--refresh",
        dest="refresh_overture",
        action="store_true",
    )
    discover_parser.add_argument("--brands-report", action="store_true")
    discover_parser.add_argument("--explain-exclusions", action="store_true")
    _add_common(discover_parser)

    plan_parser = subparsers.add_parser("plan", help="Build the crawl queue")
    plan_parser.add_argument("--tier", default=None)
    plan_parser.add_argument("--max-venues", type=int, default=None)
    _add_common(plan_parser)

    crawl_parser = subparsers.add_parser("crawl", help="Crawl queued websites")
    crawl_parser.add_argument("--max-venues", type=int, default=None)
    crawl_parser.add_argument("--max-browser-minutes", type=int, default=None)
    crawl_parser.add_argument("--max-bytes", type=int, default=None)
    crawl_parser.add_argument("--refresh", action="store_true")
    crawl_parser.add_argument(
        "--refresh-render",
        action="store_true",
        help="Invalidate the render cache for this run",
    )
    _add_common(crawl_parser)

    extract_parser = subparsers.add_parser("extract", help="Extract evidence")
    extract_parser.add_argument("--ruleset-version", default=None)
    _add_common(extract_parser)

    derive_parser = subparsers.add_parser("derive", help="Derive publication state")
    _add_common(derive_parser)

    publish_parser = subparsers.add_parser("publish", help="Publish artifacts")
    publish_parser.add_argument("--out", default="dist")
    publish_parser.add_argument("--store", choices=["local", "pages"], default="local")
    _add_common(publish_parser)

    report_parser = subparsers.add_parser("report", help="Print the pipeline funnel")
    _add_common(report_parser)

    calibrate_parser = subparsers.add_parser("calibrate", help="Calibrate confidence")
    _add_common(calibrate_parser)

    overture_bbox_parser = subparsers.add_parser(
        "overture-bbox", help="Inspect an Overture bbox selector"
    )
    overture_bbox_parser.add_argument("--bbox", required=True)
    _add_common(overture_bbox_parser)

    geo_parser = subparsers.add_parser(
        "geo", help="Build and cache trimmed offline ASGS polygons"
    )
    geo_subparsers = geo_parser.add_subparsers(
        dest="geo_action", required=True
    )
    geo_build_parser = geo_subparsers.add_parser(
        "build", help="Trim ASGS SAL/POA polygons into the geo cache"
    )
    _add_geo_build_args(geo_build_parser)

    return parser


def _cmd_discover(config: Config, args: argparse.Namespace) -> int:
    as_of = resolve_as_of(args.as_of)
    resolved_bbox = resolve_bbox_selector(
        config, bbox=args.bbox, state=args.state, metro=args.metro
    )
    selected_release = validate_release(args.release or config.overture_release)
    count = discover(
        config,
        bbox=resolved_bbox,
        release=selected_release,
        refresh=args.refresh_overture,
        as_of=as_of,
        offline=args.offline,
        refresh_llm=args.refresh_llm,
    )
    print(f"discover: {count} venue(s) discovered")
    if args.brands_report or args.explain_exclusions:
        venues = read_venues(config)
        if args.brands_report:
            rules = load_brand_rules(config)
            rows = load_overture_extract(
                config,
                bbox=resolved_bbox,
                release=selected_release,
                refresh=False,
                offline=args.offline,
            )
            excluded_ids = {
                venue.overture_id
                for venue in venues.values()
                if venue.exclusion_reason == ExclusionReason.BRAND_DENY
            }
            print(
                render_brands_report(
                    rules, rows, excluded_overture_ids=excluded_ids
                )
            )
        if args.explain_exclusions:
            print(render_exclusion_explanation(venues.values()))
    return 0


def _cmd_plan(config: Config, args: argparse.Namespace) -> int:
    as_of = resolve_as_of(args.as_of)
    tiers = (
        [tier for tier in args.tier.split(",") if tier.strip()]
        if args.tier
        else None
    )
    venue_ids = plan_venues(
        config, tiers=tiers, max_venues=args.max_venues, as_of=as_of
    )
    print(f"plan: {len(venue_ids)} venue(s) queued")
    return 0


def _cmd_crawl(config: Config, args: argparse.Namespace) -> int:
    as_of = resolve_as_of(args.as_of)
    count = crawl(
        config,
        offline=args.offline,
        refresh=args.refresh,
        as_of=as_of,
        max_venues=args.max_venues,
        max_browser_minutes=args.max_browser_minutes,
        max_bytes=args.max_bytes,
        refresh_render=args.refresh_render,
        refresh_llm=args.refresh_llm,
    )
    print(f"crawl: {count} venue(s) crawled")
    return 0


def _cmd_extract(config: Config, args: argparse.Namespace) -> int:
    as_of = resolve_as_of(args.as_of)
    count = extract(
        config, as_of=as_of, ruleset_version=args.ruleset_version
    )
    print(f"extract: {count} venue(s) extracted")
    return 0


def _cmd_derive(config: Config, args: argparse.Namespace) -> int:
    as_of = resolve_as_of(args.as_of)
    count = derive(
        config,
        as_of=as_of,
        offline=args.offline,
        refresh_llm=args.refresh_llm,
    )
    print(f"derive: {count} venue(s) derived")
    return 0


def _cmd_publish(config: Config, args: argparse.Namespace) -> int:
    count = publish(
        config,
        out_dir=Path(args.out),
        as_of=args.as_of,
        store=args.store,
    )
    print(f"publish: {count} venue(s) -> {args.out}")
    return 0


def _cmd_geo(config: Config, args: argparse.Namespace) -> int:
    path = build_geo_cache(
        config,
        edition=args.edition,
        sal_source=args.sal,
        poa_source=args.poa,
        sal_url=args.sal_url,
        poa_url=args.poa_url,
        refresh=args.refresh,
        offline=args.offline,
    )
    print(f"geo build: cached ASGS edition {args.edition} polygons -> {path}")
    return 0


def _not_implemented(stage: str) -> int:
    raise SteakScoutError(f"Stage '{stage}' is not implemented yet")


def run(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_args = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(_normalise_argv(raw_args))
    config = Config.for_workspace(Path.cwd())

    try:
        if args.stage == "discover":
            return _cmd_discover(config, args)
        if args.stage == "plan":
            return _cmd_plan(config, args)
        if args.stage == "crawl":
            return _cmd_crawl(config, args)
        if args.stage == "extract":
            return _cmd_extract(config, args)
        if args.stage == "derive":
            return _cmd_derive(config, args)
        if args.stage == "publish":
            return _cmd_publish(config, args)
        if args.stage == "overture-bbox":
            bbox = Bbox.from_csv(args.bbox)
            print(f"{bbox.south},{bbox.west},{bbox.north},{bbox.east}")
            return 0
        if args.stage == "geo":
            return _cmd_geo(config, args)
        return _not_implemented(args.stage)
    except SteakScoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    return run()
