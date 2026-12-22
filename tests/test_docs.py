import json
import re
from pathlib import Path

import pytest

from deptime import __version__
from deptime.config import load_coverage

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
SDIST = (ROOT / "PKG-INFO").is_file()


def test_readme_package_count_matches_coverage():
    """The README states the coverage count once; it has to change in the same commit as coverage.toml."""
    counts = re.findall(r"\b(\d+) fast-moving packages\b", README.read_text(encoding="utf-8"))
    assert counts == [str(len(load_coverage().packages))], "update the count in README.md's Tools table"


def test_the_plugin_runs_this_release_and_names_its_icon():
    """Anthropic's plugin directory rejects a launcher that isn't pinned to an exact version and takes the listing's
    icon from the manifest, so the plugin runs the release its manifest names: a release moves both."""
    plugin = ROOT / "integrations" / "claude-code"
    manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    server = json.loads((plugin / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["deptime"]
    assert manifest["version"] == __version__
    assert (server["command"], server["args"]) == ("uvx", [f"deptime=={__version__}", "mcp"])
    assert (plugin / manifest["icon"]).is_file()
    # The fix-upgrade command (DT-GTM-07) runs the same release; every `deptime==` in it is that release.
    command = (plugin / "commands" / "fix-upgrade.md").read_text(encoding="utf-8")
    pins = re.findall(r"deptime==([\w.]+)", command)
    assert pins and set(pins) == {__version__}


def test_registry_server_json_matches_the_release():
    """The MCP Registry rejects a publish unless server.json names this release and the README carries its mcp-name."""
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert server["version"] == __version__
    assert [p["version"] for p in server["packages"]] == [__version__]
    assert re.findall(r"mcp-name: (\S+) ", README.read_text(encoding="utf-8")) == [server["name"]]


@pytest.mark.skipif(SDIST, reason="action.yml is not included in the sdist")
def test_the_action_runs_this_release_and_keeps_inputs_out_of_scripts():
    """The GitHub Action (DT-GTM-06) installs the release it ships with, so a release moves its pin; and every input
    reaches a script through `env:`, never `${{ }}` inside `run:`, where a value would become shell code."""
    action = (ROOT / "action.yml").read_text(encoding="utf-8")
    assert re.findall(r'default: "deptime==([^"]+)"', action) == [__version__]
    runs = re.findall(r"run: \|\n((?:        .*\n|\n)+)|run: (.*)", action)
    assert runs and all("${{" not in block + line for block, line in runs)


@pytest.mark.skipif(SDIST, reason=".github/workflows is not included in the sdist")
def test_every_workflow_installs_the_index_only_once_its_provenance_is_verified():
    """B2, N1: build-index starts from the published index, then signs what it builds. Without `--verify` it would
    sign a file uploaded by hand; with a fallback after a failed pull, it would build from the snapshots alone and
    drop the releases only the published index keeps."""
    pulls = []
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if re.search(r"\buv run .*deptime index pull", line):
                pulls.append(path.name)
                assert "--verify" in line and "||" not in line, f"{path.name}: {line.strip()}"
    assert {"bench.yml", "build-index.yml", "pages.yml"} <= set(pulls)


@pytest.mark.skipif(SDIST, reason=".github/workflows is not included in the sdist")
def test_a_release_publishes_only_a_tagged_commit_on_main():
    """G1: the `pypi` environment accepts only `v*` tags (a repository setting), but a tag can name a commit on any
    branch, so the first job checks that the tagged commit is on `main` before anything is built."""
    test, build, pypi = _release_jobs("test", "build", "pypi")
    assert "fetch-depth: 0" in test, "the check needs main's history"
    assert re.search(r"git merge-base --is-ancestor \S+ origin/main", test)
    assert "needs: test" in build and "needs: build" in pypi and "environment: pypi" in pypi


def _release_jobs(*names: str) -> list[str]:
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    jobs = dict(re.findall(r"(?ms)^  ([\w-]+):\n(.*?)(?=^  [\w-]+:\n|\Z)", workflow.split("\njobs:\n", 1)[1]))
    return [jobs[name] for name in names]


@pytest.mark.skipif(SDIST, reason=".github/workflows is not included in the sdist")
def test_the_job_that_can_publish_runs_nothing_else():
    """S9: the tests' dependencies and the build backend ran beside the token that uploads to PyPI."""
    test, build, pypi = _release_jobs("test", "build", "pypi")
    assert "id-token" not in test + build
    assert "id-token: write" in pypi
    assert re.findall(r"uses: ([\w./-]+)@", pypi) == [
        "actions/download-artifact",
        "pypa/gh-action-pypi-publish",
    ]
    assert not re.search(r"(?m)^\s*(?:- )?run:", pypi)
    # The backend is the one uv.lock pins by hash, not the newest one at release time.
    assert "--no-build-isolation" in build and "--locked --only-group build" in build
    assert re.search(r'name = "hatchling"\nversion = ', (ROOT / "uv.lock").read_text(encoding="utf-8"))


@pytest.mark.skipif(SDIST, reason=".github/workflows is not included in the sdist")
def test_ci_runs_once_per_change():
    """#56: push runs on every branch (`**`), never tags (release tags point at commits already tested on main);
    pull_request runs every job for forks and skips branches in this repository, whose push already ran."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    on_block = workflow.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
    on_code = "\n".join(
        line.split("#", 1)[0].rstrip() for line in on_block.splitlines() if line.split("#", 1)[0].strip()
    )
    assert on_code == '  push:\n    branches: ["**"]\n  pull_request:'
    jobs_block = workflow.split("\njobs:\n", 1)[1]
    headers = list(re.finditer(r"(?m)^  ([a-z0-9-]+):\n", jobs_block))
    jobs = {
        m.group(1): jobs_block[m.end() : headers[i + 1].start() if i + 1 < len(headers) else len(jobs_block)]
        for i, m in enumerate(headers)
    }
    assert set(jobs) >= {"test", "test-windows", "audit"}
    guard = (
        "    if: github.event_name == 'push'"
        " || github.event.pull_request.head.repo.full_name != github.repository"
    )
    for name, body in jobs.items():
        job_ifs = [line.split("#", 1)[0].rstrip() for line in body.splitlines() if line.startswith("    if:")]
        assert job_ifs == [guard], f"{name}: {job_ifs}"


@pytest.mark.skipif(SDIST, reason="docs/ is not included in the sdist")
def test_the_code_map_names_every_module_and_command():
    """docs/04's code map is where a new contributor looks first; it had fallen eleven modules behind (DT-QA-32)."""
    code_map = (ROOT / "docs" / "04-architecture.md").read_text(encoding="utf-8").split("## Code map", 1)[1]
    code_map = code_map.split("\n## ", 1)[0]
    source = ROOT / "src" / "deptime"
    named = set(re.findall(r"[\w/]+\.(?:py|toml|sql|txt)", code_map))
    missing = [
        str(path.relative_to(source))
        for path in sorted(source.rglob("*"))
        if path.suffix in {".py", ".toml", ".sql", ".txt"} and path.name != "__init__.py"
        if f"deptime/{path.relative_to(source).as_posix()}" not in named and path.name not in named
    ]
    assert not missing
    commands = re.findall(r'sub\.add_parser\(\s*"([\w-]+)"', (source / "cli.py").read_text(encoding="utf-8"))
    assert (
        len(commands) > 8
        and [c for c in commands if f"`{c}`" not in code_map and f"`{c} " not in code_map] == []
    )


@pytest.mark.skipif(SDIST, reason="site/ is not included in the sdist")
def test_the_sites_readme_lists_every_map():
    from deptime.site import MIGRATIONS

    text = (ROOT / "site" / "README.md").read_text(encoding="utf-8")
    assert [m.title for m in MIGRATIONS if m.title not in text] == []
