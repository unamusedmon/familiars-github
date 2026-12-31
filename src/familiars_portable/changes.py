"""Build the existing Familiars change model without cloning a repository."""

from __future__ import annotations

import re
from dataclasses import dataclass

from familiars.gitio import Changes, FileChange

HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
STATUSES = {
    "added": "A", "removed": "D", "modified": "M", "renamed": "R",
    "copied": "C", "changed": "M", "unchanged": "U",
}


@dataclass(frozen=True)
class RemoteFile:
    path: str
    status: str
    patch: str = ""
    content: str | None = None


def parse_hunks(patch: str) -> tuple[list[tuple[int, str]], int]:
    """Return (new line number, added text) pairs and the removed-line count."""
    added: list[tuple[int, str]] = []
    removed = 0
    line_number = 0
    in_hunk = False
    for line in patch.splitlines():
        match = HUNK.match(line)
        if match:
            line_number = int(match.group(1))
            in_hunk = True
            continue
        if not in_hunk or line.startswith("\\"):
            continue
        if line.startswith("+"):
            added.append((line_number, line[1:]))
            line_number += 1
        elif line.startswith("-"):
            removed += 1
        elif line.startswith(" "):
            line_number += 1
        else:
            in_hunk = False
    return added, removed


@dataclass
class ReviewChanges(Changes):
    incomplete: tuple[str, ...] = ()
    transient: tuple[str, ...] = ()


def build_changes(
    files: list[RemoteFile], incomplete: tuple[str, ...] = (),
    transient: tuple[str, ...] = (),
) -> ReviewChanges:
    changes: list[FileChange] = []
    patches: list[str] = []
    for remote in files:
        added, removed = parse_hunks(remote.patch)
        status = STATUSES.get(remote.status, remote.status[:1].upper() or "M")
        changes.append(FileChange(
            path=remote.path, status=status, added=added, removed=removed,
            content=remote.content, patch=remote.patch,
        ))
        patches.append(remote.patch)
    return ReviewChanges(
        files=changes, diff="".join(patches), incomplete=incomplete, transient=transient,
    )
