"""Private discovery leads kept alongside, and separate from, hand-written curation."""

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

from .catalog import SPOTIFY_ID, valid_search_genre
from .config import Settings
from .errors import ChaosError
from .playlist_pool import Curation, read_curation
from .recent import recent_tracks

DISCOVERY_GROUPS = ("adjacent_discoveries", "wildcards")
MAX_LEADS = 4096


@dataclass
class DiscoveryBank:
    # track -> (category, expected primary artist, genre search filter)
    leads: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    artists: dict[str, str] = field(default_factory=dict)
    offsets: dict[str, int] = field(default_factory=dict)
    searches: int = 0


def _bank_path(settings: Settings, path: Path) -> Path:
    scope = [
        settings.client_id,
        settings.market,
        os.path.normcase(str(settings.token_path.resolve())),
        os.path.normcase(str(path.resolve())),
    ]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
    return settings.data_dir / "discovery-v1" / f"{key}.json"


def load_bank(settings: Settings, path: Path) -> DiscoveryBank:
    try:
        content = _bank_path(settings, path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return DiscoveryBank()
    try:
        data = json.loads(content)
        if not isinstance(data, dict) or data.keys() != {"leads", "artists", "offsets", "searches"}:
            raise ValueError
        bank = DiscoveryBank(**data)
        if type(bank.searches) is not int or bank.searches < 0:
            raise ValueError
        for label, offset in bank.offsets.items():
            if (
                not valid_search_genre(label)
                or type(offset) is not int
                or offset not in range(0, 1000, 10)
            ):
                raise ValueError
        for artist, label in bank.artists.items():
            if (
                not SPOTIFY_ID.fullmatch(artist)
                or not isinstance(label, str)
                or not 1 <= len(label) <= 80
                or not label.isprintable()
            ):
                raise ValueError
        if len(bank.leads) > MAX_LEADS * len(DISCOVERY_GROUPS):
            raise ValueError
        for key, value in bank.leads.items():
            if not isinstance(value, list):
                raise ValueError
            category, artist, genre = value
            if (
                category not in DISCOVERY_GROUPS
                or not SPOTIFY_ID.fullmatch(key)
                or not SPOTIFY_ID.fullmatch(artist)
                or not valid_search_genre(genre)
            ):
                raise ValueError
            bank.leads[key] = (category, artist, genre)
        return bank
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise ChaosError("Invalid local discovery data. Check the discovery-v1 folder.") from None


def save_bank(settings: Settings, path: Path, bank: DiscoveryBank) -> None:
    target = _bank_path(settings, path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(asdict(bank), stream)
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def effective_curation(settings: Settings, path: Path | None, as_of: date) -> Curation:
    """Read local data only. Manual assignments take precedence in both categories."""
    manual = read_curation(path)
    if path is None:
        return manual
    bank = load_bank(settings, path)
    heard = recent_tracks(settings, as_of)
    manual_ids = {key for group in manual.discoveries.values() for key in group}
    groups = {
        category: [key for key in manual.discoveries.get(category, ()) if key not in heard]
        for category in DISCOVERY_GROUPS
    }
    hints = {}
    for key, (category, artist, genre) in bank.leads.items():
        if key not in manual_ids and key not in heard:
            groups[category].append(key)
            hints[key] = (artist, genre)
    return Curation(
        tracks=manual.tracks,
        artists=bank.artists | manual.artists,
        discoveries={category: tuple(keys) for category, keys in groups.items()},
        search_genres=hints,
    )
