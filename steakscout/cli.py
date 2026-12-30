from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

from .config import Bbox, Config, STATE_BBOXES, resolve_as_of
from .crawl import crawl
from .derive import derive
from .errors import SteakScoutError
from .extract import extract
from .overture import discover
from .plan import plan_venues
from .publish import publish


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
        "--as-of",
        type=date.fromisoformat,
        default=None,
        help="Fix the pipeline clock to YYYY-MM-DD",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="steakscout")
    parser.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Make every network call fail fast; use recorded fixtures",
    )
    subparsers = parser.add_subparsers(dest="stage", required=True)

    discover_parser = subparsers.add_parser("discover", help="Discover Venues")
    selectors = discover_parser.add_mutually_exclusive_group()
    selectors.add_argument("--bbox", help="Bounding box south,west,north,east")
    selectors.add_argument("--state", help="State/territory code, e.g. VIC")
    selectors.add_argument("--metro", help="Metro preset, e.g. melbourne")
    discover_parser.add_argument("--release", default=None)
    discover_parser.add_argument("--refresh-overture", action="store_true")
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

    return parser


def _resolve_discover_bbox(config: Config, args: argparse.Namespace) -> Bbox:
    if args.bbox:
        return Bbox.from_csv(args.bbox)
    if args.metro:
        metro = args.metro.strip().lower()
        if metro != "melbourne":
            raise SteakScoutError(f"Unknown metro preset: {args.metro}")
        return config.trial_bbox
    if args.state:
        state = args.state.strip().upper()
        if state not in STATE_BBOXES:
            raise SteakScoutError(f"Unknown state selector: {args.state}")
        return Bbox(*STATE_BBOXES[state])
    return config.trial_bbox


def _cmd_discover(config: Config, args: argparse.Namespace) -> int:
    if args.brands_report or args.explain_exclusions:
        raise SteakScoutError(
            "Brand reports are not part of the walking skeleton (issue #4)"
        )
    bbox = _resolve_discover_bbox(config, args)
    as_of = resolve_as_of(args.as_of)
    count = discover(
        config,
        bbox=bbox,
        release=args.release,
        refresh=args.refresh_overture,
        as_of=as_of,
    )
    print(f"discover: {count} venue(s) discovered")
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
    count = derive(config, as_of=as_of)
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
        return _not_implemented(args.stage)
    except SteakScoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    return run()
