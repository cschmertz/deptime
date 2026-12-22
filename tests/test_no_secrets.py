"""No key or personal address in what the repository publishes (DT-OSS-27). Benchmarks keep text from other people's
projects, which can hold what their authors committed by mistake."""

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KEYS = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"sk-(?:proj-|ant-|or-|svcacct-)?[A-Za-z0-9_]{32,}"  # OpenAI, Anthropic, OpenRouter
    r"|AIza[0-9A-Za-z_-]{35}"  # Google
    r"|hf_[A-Za-z0-9]{30,}|gsk_[A-Za-z0-9]{30,}|pcsk_[A-Za-z0-9_]{30,}"  # Hugging Face, Groq, Pinecone
    r"|gh[pousr]_[A-Za-z0-9]{36}|github_pat_\w{40,}|xox[abprs]-[\w-]{20,}|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r")|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    # an older Pinecone or Azure key: a bare id given as a key
    r"|(?i:api_?key|secret|token)\w*['\"]?\s*[=:]\s*['\"](?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{32})['\"]"
)
# In a diff, an address in someone's code. Decorators (`+@pytest.mark.x`) and `git@github.com` aren't addresses.
ADDRESS = re.compile(r"(?<![\w.+-])(?!git@)[A-Za-z0-9][\w.%+-]*@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b")
RESERVED = re.compile(r"@(?:[\w-]+\.)*(?:example\.(?:com|org|net)|test|invalid|localhost)$")


def tracked() -> list[Path]:
    git = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True)
    if git.returncode != 0:
        pytest.skip("not a git checkout")
    return [ROOT / name for name in git.stdout.split("\0") if name]


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def test_no_tracked_file_holds_a_key():
    # the location only: a failing test must not print the key into a public log
    found = [
        f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, m.start()) + 1}"
        for path in tracked()
        if (text := _text(path))
        for m in KEYS.finditer(text)
    ]
    assert not found, "redact these: " + ", ".join(found)


def test_no_committed_diff_holds_an_address():
    found = [
        f"{path.relative_to(ROOT)}:{text.count(chr(10), 0, m.start()) + 1}"
        for path in tracked()
        if path.suffix == ".diff"
        if (text := _text(path))
        for m in ADDRESS.finditer(text)
        if not RESERVED.search(m.group())
    ]
    assert not found, "redact these: " + ", ".join(found)


# What a saved session or a pasted traceback calls the account it ran under.
PLACEHOLDERS = {"user", "xx", "xxx", "dev", "runner"}


def test_no_saved_session_names_who_ran_it():
    """A session of `claude -p` holds the paths of the machine it ran on (DT-QA-32)."""
    home = re.compile(r"(?:/(?:Users|home)/|[A-Z]:\\\\+Users\\\\+)([\w.-]+)")
    found = [
        str(path.relative_to(ROOT))
        for path in tracked()
        if "sessions" in path.parts
        if {m.group(1) for m in home.finditer(_text(path))} - PLACEHOLDERS
    ]
    assert not found, "replace the account's name with `user`: " + ", ".join(found)


@pytest.mark.parametrize(
    ("text", "is_key"),
    [
        ("openai_api_key='sk-" + "a1B2" * 12 + "'", True),
        ("sk-ant-" + "a1B2" * 12, True),
        ("pinecone.init(api_key='" + "0a1b2c3d-" + "0a1b-" * 3 + "0a1b2c3d4e5f')", True),
        ("flask-before-first-request-removed-in-2-3-somewhere", False),  # a benchmark case's name
        ("api_key='REDACTED-OPENAI-KEY'", False),
        ("sk-test", False),
    ],
)
def test_what_reads_as_a_key(text, is_key):
    assert bool(KEYS.search(text)) is is_key
