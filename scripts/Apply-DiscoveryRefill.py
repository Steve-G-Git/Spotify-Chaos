"""Install a curated discovery seed refill into an existing curation file."""

import argparse
import hashlib
import json
import os
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

from spotify_chaos.config import load_settings
from spotify_chaos.errors import ChaosError
from spotify_chaos.playlist_pool import read_curation
from spotify_chaos.publication_journal import daily_publish_lock


def apply_refill(curation: Path, seed_file: Path, *, append: bool = False) -> None:
    original = curation.read_bytes()
    data = tomllib.loads(original.decode("utf-8"))
    read_curation(curation)
    picks = json.loads(seed_file.read_text(encoding="utf-8"))
    track_genres = data.setdefault("track_genres", {})
    discoveries = data.setdefault("discoveries", {})
    seen = {track_id for ids in discoveries.values() for track_id in ids}
    added = {}

    for category in ("adjacent_discoveries", "wildcards"):
        new_ids = []
        for row in picks[category]:
            track_id = row["id"]
            if track_id in seen:
                continue
            seen.add(track_id)
            new_ids.append(track_id)
            track_genres.setdefault(track_id, row["genre"])
        if new_ids:
            current_ids = discoveries.get(category, [])
            discoveries[category] = current_ids + new_ids if append else new_ids + current_ids
        added[category] = len(new_ids)

    if not any(added.values()):
        print(f"Discovery refill already applied to {curation}.")
        return

    lines = []
    for table in ("artist_genres", "track_genres", "discoveries"):
        lines.append(f"[{table}]")
        for key, value in data.get(table, {}).items():
            lines.append(f"{json.dumps(key)} = {json.dumps(value, ensure_ascii=False)}")
        lines.append("")
    content = ("\n".join(lines) + "\n").encode("utf-8")
    original_hash = hashlib.sha256(original).hexdigest()[:12]
    backup = curation.with_name(f"{curation.stem}.before-refill-{original_hash}.toml")

    with TemporaryDirectory(dir=curation.parent) as directory:
        staged = Path(directory) / curation.name
        staged.write_bytes(content)
        read_curation(staged)
        if curation.read_bytes() != original:
            raise ValueError("The curation changed while preparing the refill. Run it again.")
        try:
            os.link(curation, backup)
        except FileExistsError:
            if backup.read_bytes() != original:
                raise ValueError(f"{backup} already exists with different contents.") from None
        os.replace(staged, curation)

    print(
        f"Added {added['adjacent_discoveries']} adjacent tracks and {added['wildcards']} wildcards."
    )
    print(f"Original curation backup: {backup}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seeds", type=Path)
    parser.add_argument("--curation", type=Path, required=True)
    parser.add_argument(
        "--append", action="store_true", help="Add new seeds after the existing discovery tracks."
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    settings = load_settings(args.env_file, args.config)
    with daily_publish_lock(settings.data_dir):
        apply_refill(args.curation, args.seeds, append=args.append)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ChaosError, ValueError) as error:
        raise SystemExit(str(error)) from None
