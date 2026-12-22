"""tools/shrink_guard.py: a build that lost most of one package's releases isn't published (DT-DATA-112)."""

import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

TOOL = Path(__file__).parents[1] / "tools" / "shrink_guard.py"
spec = importlib.util.spec_from_file_location("shrink_guard", TOOL)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def _index(path: Path, counts: dict[str, int]) -> Path:
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE releases (package TEXT, version TEXT)")
        db.executemany(
            "INSERT INTO releases VALUES (?, ?)", [(p, f"{i}.0") for p, n in counts.items() for i in range(n)]
        )
    return path


@pytest.mark.parametrize(
    ("after", "wrong"),
    [
        ({"numpy": 40, "flask": 20, "rich": 3}, []),
        ({"numpy": 41, "flask": 19, "rich": 2, "new": 1}, []),  # one release yanked, or past the window
        ({"numpy": 400, "flask": 2, "rich": 3}, ["flask"]),  # the totals grew
        ({"numpy": 40, "rich": 3}, ["flask"]),
        ({"flask": 20, "numpy": 40, "rich": 1}, ["rich"]),
    ],
)
def test_one_package_losing_its_releases_is_found(tmp_path, after, wrong):
    before = guard.counts(_index(tmp_path / "a.sqlite", {"numpy": 40, "flask": 20, "rich": 3}))
    found = guard.shrunk(
        before, guard.counts(_index(tmp_path / "b.sqlite", after)), {"numpy", "flask", "rich"}
    )
    assert [line.partition(":")[0] for line in found] == wrong


def test_a_package_taken_out_of_coverage_may_go(tmp_path):
    assert guard.shrunk({"numpy": 40, "old": 9}, {"numpy": 40}, {"numpy"}) == []


def test_the_command_fails_the_build(tmp_path, capsys):
    before = tmp_path / "before.json"
    assert guard.main(["counts", str(_index(tmp_path / "a.sqlite", {"numpy": 40}))]) == 0
    before.write_text(capsys.readouterr().out)
    assert json.loads(before.read_text()) == {"numpy": 40}
    assert guard.main(["check", str(before), str(_index(tmp_path / "b.sqlite", {"numpy": 39}))]) == 0
    assert guard.main(["check", str(before), str(_index(tmp_path / "c.sqlite", {"numpy": 3}))]) == 1
    assert "::error::numpy: 40 releases published, 3 built" in capsys.readouterr().out
