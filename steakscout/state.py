from __future__ import annotations

from collections import defaultdict
from typing import Iterable

from .config import Config
from .errors import SteakScoutError
from .identity import state_shard_name
from .models import Venue


def read_venues(config: Config) -> dict[str, Venue]:
    venues: dict[str, Venue] = {}
    if not config.venues_dir.exists():
        return venues
    for shard in sorted(config.venues_dir.glob("*.jsonl")):
        with shard.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    venue = Venue.model_validate_json(stripped)
                except Exception as exc:  # pragma: no cover - defensive context
                    raise SteakScoutError(
                        f"Invalid state record in {shard.name}:{line_number}: {exc}"
                    ) from exc
                venues[venue.id] = venue
    return venues


def write_venues(config: Config, venues: Iterable[Venue]) -> None:
    grouped: dict[str, list[Venue]] = defaultdict(list)
    for venue in venues:
        grouped[state_shard_name(venue.state)].append(venue)

    directory = config.venues_dir
    directory.mkdir(parents=True, exist_ok=True)

    for shard_name, shard_venues in sorted(grouped.items()):
        path = directory / f"{shard_name}.jsonl"
        shard_venues.sort(key=lambda venue: venue.id)
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for venue in shard_venues:
                handle.write(venue.model_dump_json(by_alias=True))
                handle.write("\n")

    # Empty shards are never committed (SPEC §8.5).
    for existing in directory.glob("*.jsonl"):
        if existing.stem not in grouped:
            existing.unlink()
