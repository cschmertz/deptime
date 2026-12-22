"""Stop a build that lost most of one package's releases from being published (DT-DATA-112).

    python tools/shrink_guard.py counts [index.sqlite] > before.json
    python tools/shrink_guard.py check before.json [index.sqlite]     # exit 1 when a package shrank

Without a file, the index DepTime reads now: `deptime ingest` renames a downloaded one before it writes.

build-index.yml also compares the totals with the published manifest, which one package of 60 barely moves."""

import json
import sqlite3
import sys
from pathlib import Path

from deptime.config import Settings, load_coverage
from deptime.index.location import active_index

SHARE = 0.9  # of a package's releases, less one: the version policy lets a few old ones go


def counts(index: Path | str) -> dict[str, int]:
    with sqlite3.connect(f"file:{Path(index).resolve()}?mode=ro", uri=True) as db:
        return dict(db.execute("SELECT package, COUNT(*) FROM releases GROUP BY package ORDER BY package"))


def shrunk(before: dict[str, int], after: dict[str, int], covered: set[str]) -> list[str]:
    """The covered packages with fewer than `SHARE` of the releases they had, allowing one."""
    return [
        f"{name}: {had} releases published, {after.get(name, 0)} built"
        for name, had in sorted(before.items())
        if name in covered and after.get(name, 0) < SHARE * had and had - after.get(name, 0) > 1
    ]


def main(argv: list[str]) -> int:
    settings = Settings.from_env()
    if argv[:1] == ["counts"] and len(argv) <= 2:
        print(json.dumps(counts(argv[1] if argv[1:] else active_index(settings.index_path))))
        return 0
    if argv[:1] == ["check"] and len(argv) in (2, 3):
        covered = {p.name for p in load_coverage(settings.coverage_file).packages}
        after = counts(argv[2] if argv[2:] else active_index(settings.index_path))
        found = shrunk(json.loads(Path(argv[1]).read_text()), after, covered)
        for line in found:
            print(f"::error::{line}; refusing to publish")
        return 1 if found else 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
