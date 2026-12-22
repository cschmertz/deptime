"""`deptime` command line.

Everyday use (local, private):
  deptime mcp                     run the MCP server over stdio for Claude Code / Cursor / Codex / VS Code
  deptime explain|history|check|diff|coverage
  deptime check-upgrade [path]    what a dependency update breaks in a project's code
  deptime index pull|status       manage the prebuilt index (downloaded from GitHub Releases)
Building the index yourself / CI:
  deptime ingest <pkg>|--all      analyse PyPI releases into a locally built index
  deptime index pack --out DIR    produce index.sqlite.xz + .gz + manifest.json for publishing
Hosting (optional):
  deptime serve                   MCP over HTTP at /mcp plus a JSON API at /v1/*
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from packaging.utils import canonicalize_name

from deptime.config import Coverage, Settings, SettingsError, load_coverage
from deptime.index.store import IndexStore
from deptime.models import DependencyChange, SymbolQuery
from deptime.query import DepTime


def _err(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _dt(settings: Settings) -> DepTime:
    """Query-command setup: download the index on first use, or a newer one when a day has passed since the last look
    (DT-CORE-103), then open it read-only. A failed refresh keeps the index there is."""
    from deptime.index.distribution import ensure_index
    from deptime.index.location import active_index, open_index

    first = not active_index(settings.index_path).exists()
    if first and not settings.offline:
        _err(f"deptime: no index at {settings.index_path}; downloading it…")
    result = ensure_index(settings, log=lambda message: _err(f"deptime: {message}…"))
    if first or result.changed or result.failed:
        _err(f"deptime: {result.message}")
    from deptime import suppressions

    return DepTime(
        open_index(settings.index_path),
        load_coverage(settings.coverage_file),
        settings.index_path,
        suppressions.load(),
    )


def _print(model) -> None:
    print(model.model_dump_json(indent=2, exclude_none=True))


def cmd_ingest(args: argparse.Namespace, settings: Settings) -> int:
    from deptime.index.distribution import adopt_downloaded, mark_locally_built, read_local_meta
    from deptime.ingest.pipeline import IngestReport, coverage_summary, ingest_package, one_line

    coverage = load_coverage(settings.coverage_file)
    names = [p.name for p in coverage.packages] if args.all else args.packages
    if not names:
        _err("name at least one package, or pass --all")
        return 2
    if read_local_meta(settings.index_path) is not None and not args.into_downloaded:
        _err(
            f"{settings.index_path} is the downloaded index; ingesting into it would stop its daily updates.\n"
            "Build your own elsewhere (e.g. DEPTIME_HOME=./.deptime deptime ingest ...), "
            "or pass --into-downloaded to turn this one into a locally built index."
        )
        return 2
    adopt_downloaded(settings.index_path)  # a versioned download becomes the file ingest writes (DT-OSS-08)
    store = IndexStore.open(settings.index_path, readonly=False)
    marked = False
    failures = 0
    reports: list[IngestReport] = []
    for name in names:
        spec = coverage.get(name)
        if spec is None:
            _err(f"{name}: not in the coverage list (src/deptime/coverage.toml or $DEPTIME_COVERAGE_FILE)")
            failures += 1
            continue
        try:
            report = ingest_package(
                spec,
                coverage.policy,
                store,
                settings.cache_dir,
                versions=args.versions or None,
                cached_only=args.cached_only,
                assemble=not args.snapshots_only,
                log=_err,
            )
        except Exception as exc:  # one broken package must not stop the rest of the run
            _err(f"[{name}] FAILED: {type(exc).__name__}: {one_line(str(exc))}")
            failures += 1
            reports.append(IngestReport(name, failed={"*": f"{type(exc).__name__}: {exc}"}))
            continue
        reports.append(report)
        if (report.stats is not None or report.unchanged) and not marked:
            mark_locally_built(
                settings.index_path
            )  # from now on this index is yours; it is never auto-replaced
            marked = True
        failures += bool(report.failed)
        if report.failed:
            _err(json.dumps({"package": name, "failed": report.failed}, indent=2))
    store.close()
    if args.summary:  # appended, as $GITHUB_STEP_SUMMARY expects
        with open(args.summary, "a", encoding="utf-8") as fh:
            fh.write(coverage_summary(reports))
    return 1 if failures else 0


def _installed_pin(item: str) -> tuple[str, str]:
    if "==" in item:
        pkg, ver = item.split("==", 1)
        if pkg and ver:
            return pkg, ver
    raise argparse.ArgumentTypeError(f"expected PKG==VER, got {item!r}")


def cmd_explain(args: argparse.Namespace, settings: Settings) -> int:
    from deptime.lockfiles import decode

    try:
        text = decode(Path(args.file).read_bytes() if args.file else sys.stdin.buffer.read())
        freeze = decode(Path(args.freeze).read_bytes()) if args.freeze else None
    except OSError as exc:
        _err(f"deptime: can't read {exc.filename}: {exc.strerror}")
        return 2
    installed = dict(args.installed)
    _print(_dt(settings).explain_error(text, installed or None, freeze, args.min_confidence))
    return 0


def cmd_history(args: argparse.Namespace, settings: Settings) -> int:
    _print(_dt(settings).symbol_history(args.package, args.path))
    return 0


def cmd_check(args: argparse.Namespace, settings: Settings) -> int:
    queries = []
    for raw in args.symbols:
        path, _, kw = raw.partition(":")
        queries.append(SymbolQuery(path=path, kwargs=[k for k in kw.split(",") if k]))
    _print(_dt(settings).check_symbols(args.package, args.version, queries))
    return 0


def cmd_diff(args: argparse.Namespace, settings: Settings) -> int:
    _print(
        _dt(settings).diff_versions(
            args.package,
            args.from_version,
            args.to_version,
            args.used or None,
            args.include_added,
            args.limit,
        )
    )
    return 0


@dataclass
class _Updates:
    """What `check-upgrade` is asked to check."""

    changes: list[DependencyChange]
    base: str | None = None  # the git revision the changes were read against (DT-CORE-66)
    pins_unread: list[str] = field(default_factory=list)  # with the reason (DT-CORE-80)
    unresolved: list[str] = field(default_factory=list)  # changes that name no version (DT-CORE-101)
    elsewhere: Callable[[DependencyChange, list[str]], dict[str, str]] | None = None  # DT-CORE-100


def _upgrade_changes(args: argparse.Namespace, root: Path, coverage: Coverage) -> _Updates:
    from packaging.version import InvalidVersion, Version

    from deptime import lockfiles

    if args.package:
        if not args.to:
            raise ValueError("--package needs --to VERSION")
        for flag, value in (("--to", args.to), ("--from", args.from_version)):
            try:
                Version(value) if value is not None else None
            except InvalidVersion:
                raise ValueError(f"{flag} {value} isn't a version (a pin such as 1.2.3)") from None
        name = canonicalize_name(args.package)
        before, source = args.from_version, None
        if before is None:
            head = lockfiles.read_pins(root)
            found = head.versions(name)
            source = next((f for f in [*lockfiles.LOCKFILES, *found] if f in found), None)
            before = found.get(source) if source else None
            if before is None:
                raise ValueError(
                    f"no pinned version of {name} found in the project's files; pass --from VERSION"
                )
        change = DependencyChange(package=name, from_version=before, to_version=args.to, source=source)
        return _Updates([change])
    base_rev = args.base or "HEAD"
    base = lockfiles.read_pins(root, base_rev)
    head = lockfiles.read_pins(root)
    unread = [x.replace(": ", f" at {base_rev}: ", 1) for x in base.problems] + head.problems
    for problem in unread:
        _err(f"deptime: not read: {problem}")
    own = lockfiles.project_name(root)
    found = {
        (c.package, c.from_version, c.to_version): c
        for c in lockfiles.changes(base, head)
        if c.package != own
    }
    known = {
        canonicalize_name(name)
        for spec in coverage.packages
        for name in (spec.name, *(r.name for r in spec.installed_as))
    }
    return _Updates(
        [
            DependencyChange(package=name, from_version=a, to_version=b, source=c.source)
            for (name, a, b), c in found.items()
        ],
        base_rev,
        unread,
        lockfiles.unresolved(base, head, known),
        lambda c, files: lockfiles.elsewhere(found[c.package, c.from_version, c.to_version], files, head),
    )


def cmd_check_upgrade(args: argparse.Namespace, settings: Settings) -> int:
    """Exit 0: no break; 1: a confirmed break; 2: the check couldn't run (CHANGELOG's versioning section). Exit 1 fails
    a pull request as broken, so nothing unexpected may end in it (DT-CORE-80)."""
    try:
        return _check_upgrade(args, settings)
    except Exception as exc:
        _err(f"deptime: the check couldn't run: {type(exc).__name__}: {exc}")  # no traceback (Invariant 8)
        return 2


OWN_STREAM_RE = re.compile(r"/dev/(?:stdout|stderr|fd/\d+)")  # what `--output` names a stream by


def _can_write(out: Path) -> bool:
    """Whether `--output` may write here: a new file, or one that is empty or an earlier report (DT-OSS-29). A project
    can hold a link named like the report, so a link to nothing is refused and a link to a file is judged by the file."""
    from deptime import upgrade

    if OWN_STREAM_RE.fullmatch(str(out)):
        return True  # `--output /dev/stdout > file`: the shell opened that file, not DepTime
    if not out.exists():
        return not out.is_symlink()
    if not out.is_file():
        return True  # /dev/null, a pipe; a directory fails with its own message
    with out.open("rb") as f:
        start = f.read(200).decode("utf-8", "replace").replace("\r\n", "\n")
    return not start or start.startswith((upgrade.REPORT_TITLE + "\n", upgrade.REPORT_JSON))


def _check_upgrade(args: argparse.Namespace, settings: Settings) -> int:
    from deptime import suppressions, upgrade

    root = Path(args.path).resolve()
    if not root.is_dir():
        _err(f"deptime: {args.path} is not a directory")
        return 2
    if args.output and not _can_write(Path(args.output)):
        _err(f"deptime: {args.output} wasn't written by deptime, so it isn't replaced; name another file")
        return 2
    try:
        updates = _upgrade_changes(args, root, load_coverage(settings.coverage_file))
    except (ValueError, OSError) as exc:
        _err(f"deptime: {exc}")
        return 2
    dt = _dt(settings)
    covered = [
        c for c in updates.changes if dt.coverage.get(c.package) or dt.coverage.installed_under(c.package)
    ]
    if dt.store is None and covered:
        _err(
            f"deptime: no index at {settings.index_path}, so {covered[0].package}'s update couldn't be checked;"
            " run `deptime index pull`"
        )
        return 2
    dt.suppressions = suppressions.load(root)
    files = upgrade.project_files(root)
    code = upgrade.read_code(root, files)
    result = upgrade.check_upgrade(
        dt,
        args.path,
        code,
        updates.changes,
        updates.base,
        unread=files,
        pins_unread=updates.pins_unread,
        unresolved=updates.unresolved,
        elsewhere=updates.elsewhere,
    )
    text = (
        result.model_dump_json(indent=2, exclude_none=True) + "\n"
        if args.format == "json"
        else upgrade.to_markdown(result)
    )
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if args.annotations:
        try:
            prefix = os.path.relpath(root, Path.cwd()).replace(os.sep, "/")
        except ValueError:  # on Windows, a project on another drive: no path leads there from here
            prefix = "."
        sys.stdout.write(upgrade.to_annotations(result, "" if prefix == "." else prefix))
    return 1 if result.breaks else 2 if result.pins_unread else 0


def cmd_coverage(args: argparse.Namespace, settings: Settings) -> int:
    _print(_dt(settings).coverage_report())
    return 0


_UNCHANGED = "Nothing was installed; the current index is unchanged."


def cmd_index(args: argparse.Namespace, settings: Settings) -> int:
    import httpx

    from deptime.index import distribution as dist

    if args.action == "pull":
        local = dist.read_local_meta(settings.index_path)
        if settings.index_path.exists() and local is None and not args.force:
            _err(
                f"{settings.index_path} was built locally; pass --force to replace it with the published index"
            )
            return 1
        verify = args.verify or settings.verify_index
        with dist.http_client() as client:
            try:
                manifest = dist.fetch_manifest(settings.index_url, client)
                installed = local and dist.active_index(settings.index_path).exists()
                current = installed and local.get("manifest", {}).get("sha256") == manifest.sha256
                # A current index installed without verifying is downloaded again and verified, and its file
                # replaced unless it has the verified bytes.
                if current and not args.force and (not verify or local.get("provenance")):
                    checked = ", build provenance verified" if local.get("provenance") else ""
                    _err(f"deptime: index already up to date (built {manifest.built_at}{checked})")
                    return 0
                dist.download(
                    settings.index_url, settings.index_path, client, manifest=manifest, verify=verify
                )
            except (dist.ProvenanceError, dist.IndexIncompatible) as exc:
                _err(f"deptime: {str(exc).rstrip('.')}. {_UNCHANGED}")
                return 1
            # network, HTTP status, checksum, size, a bad manifest or file; OSError: a full disk, a file in use
            except (httpx.HTTPError, ValueError, OSError) as exc:
                if isinstance(exc, httpx.HTTPStatusError):  # a redirect's signed query string stays out
                    url = exc.request.url.copy_with(query=None)
                    reason = f"HTTP {exc.response.status_code} {exc.response.reason_phrase} from {url}"
                else:
                    reason = f"{type(exc).__name__}: {exc}"
                _err(f"deptime: could not pull the index ({reason}). {_UNCHANGED}")
                return 1
        _err(f"deptime: installed index with {manifest.packages} packages, built {manifest.built_at}")
        provenance = (dist.read_local_meta(settings.index_path) or {}).get("provenance")
        if provenance:
            _err(
                f"deptime: build provenance verified: {provenance['repository']} {provenance['workflow']},"
                f" commit {(provenance.get('commit') or '?')[:12]}, run {provenance.get('run') or '?'}"
            )
        return 0

    if args.action == "pack":
        index_file = dist.active_index(settings.index_path)
        if not index_file.exists():
            _err(f"no index at {settings.index_path}; run `deptime ingest` first")
            return 1
        manifest = dist.pack(index_file, Path(args.out))
        print(json.dumps(manifest.__dict__, indent=2))
        return 0

    # status
    local = dist.read_local_meta(settings.index_path)
    index_file = dist.active_index(settings.index_path)
    exists = index_file.exists()
    status: dict[str, object] = {
        "index_path": str(settings.index_path),
        "index_file": str(index_file),  # a downloaded index lives in a file named after its build (DT-OSS-08)
        "exists": exists,
        "source": "downloaded" if local else ("locally built" if exists else None),
        "index_url": settings.index_url,
        "offline": settings.offline,
    }
    if exists:
        store = IndexStore.open(index_file)
        status.update(
            built_at=store.built_at(),
            packages=len(store.package_rows()),
            size_bytes=index_file.stat().st_size,
        )
        store.close()
    status["verify_index"] = settings.verify_index
    if local:
        status.update(downloaded_at=local.get("downloaded_at"), checked_at=local.get("checked_at"))
        # Set only when this file's build provenance was verified at download (DT-OSS-09).
        status["provenance"] = local.get("provenance")
    print(json.dumps(status, indent=2))
    return 0


def cmd_mcp(args: argparse.Namespace, settings: Settings) -> int:
    """Local stdio MCP server. stdout is the protocol channel: everything else goes to stderr."""
    from deptime import suppressions
    from deptime.index.distribution import start_background_refresh
    from deptime.index.location import open_index
    from deptime.server.mcp_app import build_mcp

    # The project the client started the server in: its suppressions apply here, never in hosted mode (DT-CORE-30).
    dt = DepTime(
        open_index(settings.index_path),
        load_coverage(settings.coverage_file),
        settings.index_path,
        suppressions.load(),
    )
    start_background_refresh(dt, settings)
    build_mcp(dt).run(transport="stdio")
    return 0


def cmd_serve(args: argparse.Namespace, settings: Settings) -> int:
    from dataclasses import replace

    import uvicorn

    from deptime.server.http_app import create_app

    # One host for both: the MCP transport checks Host/Origin only when the app is told it serves loopback (D3).
    settings = replace(settings, host=args.host or settings.host, port=args.port or settings.port)
    # uvicorn believes `X-Forwarded-For` from 127.0.0.1 unless told not to, before `metering.identify` applies
    # DEPTIME_TRUST_PROXY_HEADERS; its access log prints callers' addresses (DT-OSS-29, docs/08).
    uvicorn.run(
        create_app(settings), host=settings.host, port=settings.port, proxy_headers=False, access_log=False
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        # On Windows, Python before 3.15 gives a pipe the system's code page, which has no `→`.
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        prog="deptime", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("mcp", help="run the MCP server over stdio (local mode)")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("explain", help="explain a traceback (stdin or --file)")
    p.add_argument("--file")
    p.add_argument("--installed", nargs="*", default=[], metavar="PKG==VER", type=_installed_pin)
    p.add_argument("--freeze", help="path to `pip freeze` output")
    p.add_argument(
        "--min-confidence", choices=["high", "medium", "low"], help="leave out findings below this"
    )
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("history", help="version history of one symbol")
    p.add_argument("package")
    p.add_argument("path")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("check", help="check symbols (path or path:kw1,kw2) at a version")
    p.add_argument("package")
    p.add_argument("version")
    p.add_argument("symbols", nargs="+")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("diff", help="breaking changes between versions (from may be YYYY-MM-DD)")
    p.add_argument("package")
    p.add_argument("from_version")
    p.add_argument("to_version", nargs="?")
    p.add_argument("--used", nargs="*")
    p.add_argument("--include-added", action="store_true")
    p.add_argument("--limit", type=int, default=200)
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser(
        "check-upgrade",
        help="what a dependency update breaks in a project's code (exit 1 on a confirmed break)",
        description="Compare the project's pinned versions (uv.lock, poetry.lock and requirements*.txt in any"
        " directory, pyproject.toml)"
        " at --base (default HEAD) with the working tree, or check one package with --package and --to, then check"
        " every use of each changed covered package in the project's Python files at the new version.",
    )
    p.add_argument("path", nargs="?", default=".", help="the project directory (default: .)")
    p.add_argument(
        "--base", metavar="REV", help="git revision the old versions are read from (default: HEAD)"
    )
    p.add_argument("--package", help="check this package instead of reading changes from git")
    p.add_argument("--to", metavar="VERSION", help="with --package: the new version")
    p.add_argument(
        "--from",
        dest="from_version",
        metavar="VERSION",
        help="with --package: the old version (default: the project's pin)",
    )
    p.add_argument("--format", choices=["markdown", "json"], default="markdown")
    p.add_argument("--output", metavar="FILE", help="write the report here instead of stdout")
    p.add_argument(
        "--annotations",
        action="store_true",
        help="also print a GitHub Actions annotation for each line a break reaches (paths relative to the working"
        " directory)",
    )
    p.set_defaults(func=cmd_check_upgrade)

    p = sub.add_parser("coverage", help="what is indexed")
    p.set_defaults(func=cmd_coverage)

    p = sub.add_parser("index", help="manage the index: pull | status | pack")
    p.add_argument("action", choices=["pull", "status", "pack"])
    p.add_argument("--force", action="store_true", help="pull: replace a locally built or current index")
    p.add_argument(
        "--verify",
        action="store_true",
        help="pull: install the index only if its signed build provenance verifies (needs the GitHub CLI, gh)",
    )
    p.add_argument("--out", default="dist", help="pack: output directory")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("ingest", help="build or extend a local index from PyPI releases")
    p.add_argument("packages", nargs="*")
    p.add_argument("--all", action="store_true", help="every package in the coverage list")
    p.add_argument(
        "--versions",
        nargs="*",
        help="add these versions instead of the policy's selection (indexed ones are kept)",
    )
    p.add_argument(
        "--into-downloaded",
        action="store_true",
        help="allow ingesting into a downloaded index (it then stops receiving daily updates)",
    )
    p.add_argument(
        "--cached-only",
        action="store_true",
        help="use only cached snapshots: never download or analyse a release (CI's publish job)",
    )
    p.add_argument(
        "--snapshots-only",
        action="store_true",
        help="build and cache snapshots, but leave the index alone (CI's per-package jobs)",
    )
    p.add_argument(
        "--summary",
        metavar="FILE",
        help="append a Markdown coverage summary (indexed share and failures per package) to FILE",
    )
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("serve", help="host MCP over HTTP (/mcp) plus the JSON API (/v1/*)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
    except SettingsError as exc:  # never exit 1, which `check-upgrade` keeps for a break (DT-CORE-109)
        _err(f"deptime: {exc}")
        return 2
    return args.func(args, settings)


if __name__ == "__main__":
    raise SystemExit(main())
