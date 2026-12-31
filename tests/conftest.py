from __future__ import annotations

import os
import sys
from importlib import import_module
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CORE = Path(os.environ.get("FAMILIARS_CORE_PATH", ROOT.parent / "morg" / "python"))
for path in (ROOT / "src", CORE):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

Finding = import_module("familiars.checks").Finding
Changes = import_module("familiars.gitio").Changes
FileChange = import_module("familiars.gitio").FileChange
models = import_module("familiars_portable.models")
Author, Repository, ReviewTarget = models.Author, models.Repository, models.ReviewTarget


@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("FAMILIARS_", "GIT_", "XDG_")):
            monkeypatch.delenv(key)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAMILIARS_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("FAMILIARS_DATA_DIR", str(tmp_path / "data"))


def make_target(
    repository_id: str = "1", kind: str = "pull_request", revision: str = "1" * 40,
    author_key: str = "github-id:42", login: str = "alice", base_revision: str = "2" * 40,
) -> ReviewTarget:
    return ReviewTarget(
        repository=Repository("github", repository_id, "zach", f"repo-{repository_id}"),
        kind=kind, target_id="7" if kind == "pull_request" else kind,
        revision=revision, base_revision=base_revision,
        author=Author(author_key, login), installation_id="99",
        pull_number=7 if kind in ("pull_request", "merge") else None,
        ref="refs/heads/feature",
    )


def make_changes(text: str = "def f(:\n", path: str = "a.py") -> Changes:
    lines = text.splitlines()
    patch = f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)
    change = FileChange(
        path=path, status="A", added=list(enumerate(lines, 1)),
        content=text, patch=patch,
    )
    return Changes([change], patch)


def finding(
    rule: str = "debug-leftover", lens: str = "morg", severity: str = "warning",
    confidence: str = "suspected", message: str = "Core message", path: str = "a.py",
    line: int = 1,
) -> Finding:
    return Finding(rule, lens, severity, confidence, message, path, line)
