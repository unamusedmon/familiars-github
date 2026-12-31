"""GitHub implementation of the portable load/publish adapter port."""

from __future__ import annotations

import hashlib
import hmac
import html
import time
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import TypeGuard

from familiars import checks
from familiars.checks import Finding
from familiars.gitio import Changes
from familiars.render import clean

from familiars_portable.changes import RemoteFile, build_changes, parse_hunks
from familiars_portable.models import (
    Author,
    Publication,
    ReviewReport,
    ReviewTarget,
    finding_fingerprint,
)

from .api import GitHubAPI

CHECK_NAME = "Familiars"
MAX_CHECK_ANNOTATIONS = 50


class AdapterError(RuntimeError):
    pass


class GitHubAdapter:
    def __init__(
        self, api: GitHubAPI, *, app_id: int, marker_secret: str,
        max_files: int = 300, max_annotations: int = 50, clock=time.time,
    ):
        if len(marker_secret.encode()) < 16:
            raise ValueError("marker secret must contain at least 16 bytes")
        self.api = api
        self.app_id = str(app_id)
        self.bot_login: str | None = None
        self.marker_key = marker_secret.encode()
        self.max_files = max_files
        self.max_annotations = max(0, min(max_annotations, MAX_CHECK_ANNOTATIONS))
        self.clock = clock

    def _signature(self, purpose: str, review_key: str, finding_hash: str = "") -> str:
        message = f"familiars\0{purpose}\0{review_key}\0{finding_hash}".encode()
        return hmac.new(self.marker_key, message, hashlib.sha256).hexdigest()[:32]

    def _own_check(self, run: object, external_id: str) -> bool:
        if not isinstance(run, dict) or run.get("external_id") != external_id:
            return False
        app = run.get("app")
        return isinstance(app, dict) and str(app.get("id")) == self.app_id

    def _own_comment(self, comment: object) -> bool:
        if not isinstance(comment, dict):
            return False
        if self.bot_login is None:
            self.bot_login = self.api.app_bot_login()
        user = comment.get("user")
        return isinstance(user, dict) and user.get("login") == self.bot_login

    @staticmethod
    def _check_is_incomplete(run: dict) -> bool:
        output = run.get("output")
        return isinstance(output, dict) and (
            str(output.get("title", "")).startswith("INCOMPLETE:")
            or "INCOMPLETE REVIEW" in str(output.get("summary", ""))
        )

    def resolve_author(self, target: ReviewTarget) -> Author | None:
        if target.kind != "push":
            return target.author
        response = self.api.commit(target.repository, target.revision, target.installation_id)
        author = response.get("author") if isinstance(response, dict) else None
        if not isinstance(author, dict):
            return None
        identifier, login = author.get("id"), author.get("login")
        if (
            isinstance(identifier, bool) or not isinstance(identifier, (int, str))
            or not str(identifier).isdigit() or not isinstance(login, str) or not login.strip()
        ):
            return None
        return Author(key=f"github-id:{identifier}", login=clean(login.strip())[:100])

    def load_changes(self, target: ReviewTarget) -> Changes:
        installation = target.installation_id
        incomplete: list[str] = []
        transient: list[str] = []
        if target.kind == "merge":
            metadata = self.api.commit(target.repository, target.revision, installation)
            parents = metadata.get("parents") if isinstance(metadata, dict) else None
            base = target.base_revision
            if isinstance(parents, list) and len(parents) > 1 and parents:
                first = parents[0].get("sha") if isinstance(parents[0], dict) else None
                if _valid_sha(first):
                    base = first  # A true merge is reviewed against its first parent.
            if _valid_sha(base):
                # Squash/rebase merges use the PR base, covering every rebased commit.
                response = self.api.compare(target.repository, base, target.revision, installation)
                raw_files = response.get("files") if isinstance(response, dict) else None
            else:
                raw_files = metadata.get("files") if isinstance(metadata, dict) else None
                incomplete.append("merge base unavailable; only the head commit was reviewed")
        elif not target.base_revision:
            response = self.api.commit(target.repository, target.revision, installation)
            raw_files = response.get("files") if isinstance(response, dict) else None
        else:
            # Compare immutable SHAs so a queued older PR cannot pick up a newer sync's diff.
            response = self.api.compare(
                target.repository, target.base_revision, target.revision, installation,
            )
            raw_files = response.get("files") if isinstance(response, dict) else None
        if not isinstance(raw_files, list):
            raise AdapterError("GitHub returned no file list")
        if len(raw_files) >= self.max_files:
            incomplete.append(f"file list reached the {self.max_files}-file limit; coverage may be truncated")
        files: list[RemoteFile] = []
        for raw in raw_files[: self.max_files]:
            if not isinstance(raw, dict):
                raise AdapterError("invalid GitHub file entry")
            path = raw.get("filename")
            status = raw.get("status")
            patch = raw.get("patch", "")
            if (
                not isinstance(path, str) or not _safe_path(path)
                or not isinstance(status, str) or not isinstance(patch, str)
            ):
                raise AdapterError("invalid GitHub file metadata")
            if status != "removed":
                added, removed = parse_hunks(patch)
                expected_added = raw.get("additions")
                expected_removed = raw.get("deletions")
                counts_valid = (
                    not isinstance(expected_added, bool) and isinstance(expected_added, int)
                    and not isinstance(expected_removed, bool) and isinstance(expected_removed, int)
                )
                if not counts_valid:
                    incomplete.append(f"{path}: change counts unavailable")
                elif not patch and (expected_added or expected_removed):
                    incomplete.append(f"{path}: textual patch unavailable")
                elif patch and (len(added) != expected_added or removed != expected_removed):
                    incomplete.append(f"{path}: patch does not match addition/deletion counts")
            content = None
            parseable = (
                status != "removed"
                and PurePosixPath(path).suffix.lower() in (".py", ".toml", ".json")
            )
            if parseable and checks.is_sensitive(path):
                incomplete.append(f"{path}: sensitive parseable content was withheld")
            elif parseable:
                content = self.api.content(target.repository, path, target.revision, installation)
                if content is None:
                    transient.append(f"{path}: parseable content temporarily unavailable")
            files.append(RemoteFile(path=path, status=status, patch=patch, content=content))
        return build_changes(
            files, tuple(dict.fromkeys(incomplete)), tuple(dict.fromkeys(transient)),
        )

    def publish(self, target: ReviewTarget, report: ReviewReport) -> Publication:
        installation = target.installation_id
        external_id = f"familiars:{target.key}:{self._signature('check', target.key)}"
        existing = next(
            (
                run for run in self.api.check_runs(target.repository, target.revision, installation)
                if self._own_check(run, external_id)
            ),
            None,
        )
        if existing:
            check_id = _identifier(existing.get("id"), "check")
            if not report.incomplete and self._check_is_incomplete(existing):
                payload = self._check_payload(target, report, external_id)
                self.api.update_check(
                    target.repository, check_id, installation,
                    {
                        key: payload[key]
                        for key in ("name", "external_id", "status", "conclusion", "completed_at", "output")
                    },
                )
        else:
            created = self.api.create_check(
                target.repository, installation, self._check_payload(target, report, external_id),
            )
            check_id = _identifier(created.get("id"), "check")

        comment_id = ""
        inline_ids: tuple[str, ...] = ()
        if target.pull_number is not None:
            comment_id = self._publish_summary(target, report)
            if target.kind == "pull_request" and self.max_annotations and not report.incomplete:
                inline_ids = self._publish_inline(target, report)
        return Publication(
            check_id=check_id, comment_id=comment_id, inline_comment_ids=inline_ids,
        )

    def _check_payload(self, target: ReviewTarget, report: ReviewReport, external_id: str) -> dict:
        annotations = [] if report.incomplete else [
            self._annotation(index, finding, report)
            for index, finding in self._eligible(report)[: self.max_annotations]
        ]
        completed_at = datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(
            timespec="seconds"
        ).replace("+00:00", "Z")
        prefix = "INCOMPLETE: " if report.incomplete else ""
        title = f"{prefix}{len(report.core_findings)} finding(s), {report.mode}"
        return {
            "name": CHECK_NAME,
            "head_sha": target.revision,
            "external_id": external_id,
            "status": "completed",
            "conclusion": report.conclusion,
            "completed_at": completed_at,
            "output": {
                "title": title[:255],
                "summary": _pre(report.summary, 65_535),
                "text": (
                    f"Deterministic findings: {len(report.core_findings)}. "
                    f"Files changed: {report.files_changed}."
                )[:65_535],
                "annotations": annotations,
            },
        }

    def _annotation(self, index: int, finding: Finding, report: ReviewReport) -> dict:
        if index in report.blocker_indexes:
            level = "failure"
        elif finding.severity in ("error", "warning"):
            level = "warning"
        else:
            level = "notice"
        message = f"{finding.lens}/{finding.rule} ({finding.confidence}): {finding.message}"
        return {
            "path": finding.path,
            "start_line": finding.line,
            "end_line": finding.line,
            "annotation_level": level,
            "title": f"{finding.lens}: {finding.rule}"[:255],
            "message": clean(message)[:64_000],
            "raw_details": clean(finding.message)[:64_000],
        }

    def _eligible(self, report: ReviewReport) -> list[tuple[int, Finding]]:
        eligible: list[tuple[int, Finding]] = []
        for index, finding in enumerate(report.findings):
            lines = report.added_lines.get(finding.path, ())
            if finding.path and finding.line > 0 and finding.line in lines:
                eligible.append((index, finding))
        return eligible

    def _publish_summary(self, target: ReviewTarget, report: ReviewReport) -> str:
        marker = (
            f"<!-- familiars:summary:{target.key}:"
            f"{self._signature('summary', target.key)} -->"
        )
        body = (
            f"{marker}\n## Familiars review\n\n"
            f"**Mode:** {html.escape(report.mode)}  \n"
            f"**Revision:** `{target.revision[:12]}`\n\n"
            f"{_pre(report.summary, 60_000)}"
        )
        number = target.pull_number
        assert number is not None
        installation = target.installation_id
        comments = self.api.issue_comments(target.repository, number, installation)
        for comment in comments:
            if not self._own_comment(comment):
                continue
            existing_body = str(comment.get("body", ""))
            if existing_body.startswith(marker + "\n"):
                comment_id = _identifier(comment.get("id"), "comment")
                if not report.incomplete and "INCOMPLETE REVIEW" in existing_body:
                    self.api.update_issue_comment(
                        target.repository, comment_id, installation, body,
                    )
                # Complete objects are first-write-wins; only incomplete ones may be upgraded.
                return comment_id
        created = self.api.create_issue_comment(target.repository, number, installation, body)
        return _identifier(created.get("id"), "comment")

    def _publish_inline(self, target: ReviewTarget, report: ReviewReport) -> tuple[str, ...]:
        number = target.pull_number
        assert number is not None
        installation = target.installation_id
        eligible = self._eligible(report)[: self.max_annotations]
        markers = {
            index: self._inline_marker(target, report, index) for index, _ in eligible
        }
        existing: dict[str, str] = {}
        for comment in self.api.review_comments(target.repository, number, installation):
            if not self._own_comment(comment):
                continue
            body = str(comment.get("body", ""))
            for marker in markers.values():
                if body.startswith(marker + "\n") and marker not in existing:
                    existing[marker] = _identifier(comment.get("id"), "inline comment")
        identifiers: list[str] = []
        for index, finding in eligible:
            marker = markers[index]
            if marker in existing:
                identifiers.append(existing[marker])
                continue
            body = (
                f"{marker}\n**{html.escape(finding.lens)} · {html.escape(finding.rule)}**  \n"
                f"{html.escape(finding.severity)}/{html.escape(finding.confidence)}\n\n"
                f"{_pre(finding.message, 4_000)}"
            )
            created = self.api.create_review_comment(
                target.repository, number, installation,
                {
                    "body": body, "commit_id": target.revision, "path": finding.path,
                    "side": "RIGHT", "line": finding.line,
                },
            )
            identifiers.append(_identifier(created.get("id"), "inline comment"))
        return tuple(identifiers)

    def _inline_marker(self, target: ReviewTarget, report: ReviewReport, index: int) -> str:
        fingerprint = finding_fingerprint(report.core_findings[index])
        signature = self._signature("inline", target.key, fingerprint)
        return f"<!-- familiars:finding:{target.key}:{fingerprint}:{signature} -->"


def _pre(text: str, limit: int) -> str:
    """Escape untrusted presentation text and keep a closing tag within the provider limit."""
    budget = max(0, limit - len("<pre></pre>"))
    escaped = html.escape(text, quote=False)
    if len(escaped) > budget:
        escaped = escaped[: max(0, budget - 1)] + "…"
    return f"<pre>{escaped}</pre>"


def _valid_sha(value: object) -> TypeGuard[str]:
    return (
        isinstance(value, str) and len(value) == 40
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _safe_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(path) and not path.startswith("/") and "\0" not in path and ".." not in pure.parts


def _identifier(value: object, kind: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value):
        raise AdapterError(f"GitHub returned no {kind} id")
    return str(value)
