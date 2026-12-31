"""Small, serializable domain objects shared by current and future forge adapters."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from familiars.checks import Finding


@dataclass(frozen=True)
class Author:
    """A stable provider-specific author key and a display login.

    The key may be a numeric provider ID, a normalized login, or a hashed email. Raw email
    addresses are deliberately not required by the history store.
    """

    key: str
    login: str


@dataclass(frozen=True)
class Repository:
    provider: str
    id: str
    owner: str
    name: str

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class ReviewTarget:
    repository: Repository
    kind: str  # push | pull_request | merge; adapters may add more kinds
    target_id: str
    revision: str
    base_revision: str
    author: Author
    installation_id: str
    pull_number: int | None = None
    ref: str = ""

    @property
    def provider(self) -> str:
        return self.repository.provider

    @property
    def key(self) -> str:
        """Stable across webhook retries, but distinct for each reviewed revision."""
        identity = {
            "provider": self.provider,
            "repository": self.repository.id,
            "kind": self.kind,
            "target": self.target_id,
            "revision": self.revision,
            "base": self.base_revision,
        }
        raw = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(raw).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "repository": {
                "provider": self.repository.provider,
                "id": self.repository.id,
                "owner": self.repository.owner,
                "name": self.repository.name,
            },
            "kind": self.kind,
            "target_id": self.target_id,
            "revision": self.revision,
            "base_revision": self.base_revision,
            "author": {"key": self.author.key, "login": self.author.login},
            "installation_id": self.installation_id,
            "pull_number": self.pull_number,
            "ref": self.ref,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewTarget:
        repo = data["repository"]
        author = data["author"]
        return cls(
            repository=Repository(
                provider=str(repo["provider"]), id=str(repo["id"]),
                owner=str(repo["owner"]), name=str(repo["name"]),
            ),
            kind=str(data["kind"]), target_id=str(data["target_id"]),
            revision=str(data["revision"]), base_revision=str(data["base_revision"]),
            author=Author(key=str(author["key"]), login=str(author["login"])),
            installation_id=str(data["installation_id"]),
            pull_number=data.get("pull_number"),
            ref=str(data.get("ref", "")),
        )


@dataclass(frozen=True)
class DeliveryEnvelope:
    """The minimum metadata needed by a worker; raw webhook payloads are never stored."""

    provider: str
    delivery_id: str
    event: str
    payload_hash: str
    targets: tuple[ReviewTarget, ...] = ()


@dataclass(frozen=True)
class Publication:
    check_id: str = ""
    comment_id: str = ""
    inline_comment_ids: tuple[str, ...] = ()


@dataclass
class ReviewReport:
    target: ReviewTarget
    core_findings: tuple[Finding, ...]
    findings: tuple[Finding, ...]
    blockers: tuple[Finding, ...]
    blocker_indexes: tuple[int, ...]
    mode: str
    conclusion: str
    summary: str
    repeated: set[str] = field(default_factory=set)
    notice: str = ""
    files_changed: int = 0
    added_lines: dict[str, tuple[int, ...]] = field(default_factory=dict)
    incomplete: tuple[str, ...] = ()

    @property
    def blocking(self) -> bool:
        return bool(self.blocker_indexes) or (self.mode == "gate" and bool(self.incomplete))


def finding_fingerprint(finding: Finding) -> str:
    """Identity used for durable deduplication; presentation wording is not involved."""
    raw = json.dumps(finding.to_dict(), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()
