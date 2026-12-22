"""What a hostile or broken input, file or proxy can't make DepTime do (DT-OSS-29)."""

import sys

import httpx
import pytest

from deptime import cli, lockfiles, snippet, suppressions
from deptime.index import distribution as dist
from deptime.models import DependencyChange
from deptime.upgrade import REPORT_TITLE, check_upgrade

DEEP = "[" * 200_000


# ---------------------------------------------------------------- input nested past what a parser follows (S6)
def test_code_that_overflows_the_parser_is_unreadable_not_a_crash(dt):
    code = "import httpx\nif a:\n    pass\n" + "elif a:\n    pass\n" * 30_000
    assert snippet.uses_in(code, ("httpx",), limit=None) is None
    change = DependencyChange(package="httpx", from_version="0.27.2", to_version="0.28.1")
    files = {"deep.py": code, "ok.py": "import httpx\nhttpx.Client(proxies={})\n"}
    result = check_upgrade(dt, "p", files, [change])
    assert result.breaks == 1 and result.files_unreadable == ["deep.py"]


def test_a_parser_out_of_memory_is_unreadable_too(monkeypatch):
    """Python 3.12 to 3.15 raise `MemoryError: Parser stack overflowed`, not RecursionError."""

    def overflow(*args, **kwargs):
        raise MemoryError("Parser stack overflowed")

    monkeypatch.setattr(snippet.ast, "parse", overflow)
    assert snippet.uses_in("import httpx\n", ("httpx",)) is None


@pytest.mark.parametrize("name", ["deptime.toml", "pyproject.toml"])
def test_deeply_nested_project_settings_are_reported_not_a_crash(tmp_path, capsys, name):
    (tmp_path / name).write_text(f"x = {DEEP}")
    assert suppressions.load(tmp_path) == ()
    assert "suppressions not read" in capsys.readouterr().err


def test_deeply_nested_pins_are_a_file_that_wasnt_read(tmp_path):
    (tmp_path / "uv.lock").write_text(f"x = {DEEP}")
    (tmp_path / "pyproject.toml").write_text(f"x = {DEEP}")
    assert {p.partition(":")[0] for p in lockfiles.read_pins(tmp_path).problems} == {
        "uv.lock",
        "pyproject.toml",
    }
    assert lockfiles.project_name(tmp_path) is None


def test_a_deeply_nested_manifest_is_a_bad_manifest(settings):
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=DEEP)))
    with pytest.raises(ValueError, match="nests too deeply"):
        dist.fetch_manifest("https://example.invalid", client)


# ---------------------------------------------------------------- `--output` (S7)
def _output(monkeypatch, settings, project, out, *more: str) -> int:
    monkeypatch.setattr(cli.Settings, "from_env", classmethod(lambda cls: settings))
    change = ["--package", "httpx", "--from", "0.27.2", "--to", "0.28.1"]
    return cli.main(["check-upgrade", str(project), *change, "--output", str(out), *more])


def test_output_never_replaces_a_file_deptime_didnt_write(tmp_path, settings, store, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_dt", lambda s: _query(store))
    project = tmp_path / "p"
    project.mkdir()
    (project / "a.py").write_text("import httpx\n")
    shell = tmp_path / ".zshrc"
    shell.write_text("export PATH=/usr/bin\n")
    link = project / ".deptime-report.md"
    if sys.platform != "win32":
        link.symlink_to(shell)
        assert _output(monkeypatch, settings, project, link) == 2
        link.unlink()
        link.symlink_to(tmp_path / "not-there")  # a link to nothing would create a file somewhere else
        assert _output(monkeypatch, settings, project, link) == 2
        assert not (tmp_path / "not-there").exists()
        link.unlink()
    assert _output(monkeypatch, settings, project, shell) == 2
    assert (
        shell.read_text() == "export PATH=/usr/bin\n"
        and "wasn't written by deptime" in capsys.readouterr().err
    )
    # A new file, an empty one, and its own earlier reports in either format are fine.
    report = tmp_path / "report"
    for more in ((), ("--format", "json"), ("--format", "markdown")):
        assert _output(monkeypatch, settings, project, report, *more) == 0
    empty = tmp_path / "empty"
    empty.write_text("")
    assert _output(monkeypatch, settings, project, empty) == 0
    if sys.platform != "win32":
        assert _output(monkeypatch, settings, project, "/dev/null") == 0
        # `--output /dev/stdout >> log`: the shell chose the file, whatever is in it.
        log = tmp_path / "log"
        log.write_text("an earlier step\n")
        with log.open("a") as f:
            assert _output(monkeypatch, settings, project, f"/dev/fd/{f.fileno()}") == 0
        assert REPORT_TITLE in log.read_text()


def _query(store):
    from deptime.config import load_coverage
    from deptime.query import DepTime

    return DepTime(store, load_coverage(None))


# ---------------------------------------------------------------- hosted mode (S8, S10)
def test_the_server_reads_no_forwarded_address_and_logs_none(settings, monkeypatch):
    """uvicorn trusts `X-Forwarded-For` from 127.0.0.1 by default, which let a caller behind a proxy there pick its own
    address, and its access log prints addresses, which docs/08 says aren't stored."""
    import uvicorn

    given = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: given.update(kwargs))
    monkeypatch.setattr(cli.Settings, "from_env", classmethod(lambda cls: settings))
    assert cli.main(["serve"]) == 0
    assert given["proxy_headers"] is False and given["access_log"] is False
