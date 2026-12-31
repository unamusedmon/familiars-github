"""Durable, provider-neutral delivery, review, and author-history persistence."""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TextIO

from familiars.checks import Finding
from familiars.store import data_dir

from .models import DeliveryEnvelope, Publication, ReviewTarget, finding_fingerprint

SCHEMA_VERSION = 2


class StoreLockError(RuntimeError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    provider TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    event TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    targets_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (provider, delivery_id)
);
CREATE TABLE IF NOT EXISTS reviews (
    review_key TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    repository_id TEXT NOT NULL,
    repository_label TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    status TEXT NOT NULL,
    check_id TEXT NOT NULL DEFAULT '',
    comment_id TEXT NOT NULL DEFAULT '',
    inline_comment_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reviews_delivery ON reviews(provider, delivery_id);
CREATE TABLE IF NOT EXISTS findings (
    review_key TEXT NOT NULL REFERENCES reviews(review_key),
    finding_hash TEXT NOT NULL,
    author_key TEXT NOT NULL,
    author_login TEXT NOT NULL,
    repository_id TEXT NOT NULL,
    rule TEXT NOT NULL,
    lens TEXT NOT NULL,
    severity TEXT NOT NULL,
    confidence TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (review_key, finding_hash)
);
CREATE INDEX IF NOT EXISTS findings_author_rule
    ON findings(author_key, rule, severity);
CREATE TABLE IF NOT EXISTS author_aliases (
    alias_key TEXT PRIMARY KEY,
    canonical_key TEXT NOT NULL,
    author_login TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS author_aliases_canonical
    ON author_aliases(canonical_key);
"""


class IntegrationStore:
    """SQLite persistence with atomic claims and idempotency constraints.

    A new connection per operation keeps the HTTP server and worker threads independent.
    The database contains no raw payloads, patches, file contents, paths, or finding messages.
    """

    def __init__(self, directory: Path | None = None, clock=time.time, create: bool = True):
        self._lock_handle: TextIO | None = None
        self.directory = directory or data_dir()
        self.path = self.directory / "integrations.db"
        self.clock = clock
        self._read_only = not create
        if create:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.directory, 0o700)
            os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
            os.chmod(self.path, 0o600)
            with self._connection() as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=NORMAL")
                db.executescript(SCHEMA)
                db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        elif not self.path.is_file():
            raise ValueError(f"no finding history database at {self.path}; run 'serve' first")

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self._read_only:
            uri = f"file:{urllib.parse.quote(str(self.path))}?mode=ro"
            db = sqlite3.connect(uri, uri=True, timeout=30)
        else:
            db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _now(self) -> str:
        return datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _targets_json(targets: tuple[ReviewTarget, ...]) -> str:
        return json.dumps([target.to_dict() for target in targets], sort_keys=True)

    def enqueue(self, envelope: DeliveryEnvelope) -> str:
        """Return inserted, duplicate, requeued, or conflict for a provider delivery ID."""
        targets = self._targets_json(envelope.targets)
        now = self._now()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT event,payload_hash,targets_json,status FROM deliveries"
                " WHERE provider=? AND delivery_id=?",
                (envelope.provider, envelope.delivery_id),
            ).fetchone()
            if row:
                if (
                    row["event"] == envelope.event
                    and row["payload_hash"] == envelope.payload_hash
                    and row["targets_json"] == targets
                ):
                    incomplete = db.execute(
                        "SELECT 1 FROM reviews WHERE provider=? AND delivery_id=?"
                        " AND status='incomplete' LIMIT 1",
                        (envelope.provider, envelope.delivery_id),
                    ).fetchone()
                    if row["status"] == "done" and incomplete:
                        db.execute(
                            "UPDATE deliveries SET status='pending',attempts=0,available_at=?,"
                            " last_error='',updated_at=? WHERE provider=? AND delivery_id=?",
                            (self.clock(), now, envelope.provider, envelope.delivery_id),
                        )
                        return "requeued"
                    if row["status"] == "failed":
                        db.execute(
                            "UPDATE deliveries SET status='pending',attempts=0,available_at=?,"
                            " last_error='',updated_at=? WHERE provider=? AND delivery_id=?",
                            (self.clock(), now, envelope.provider, envelope.delivery_id),
                        )
                        return "requeued"
                    return "duplicate"
                return "conflict"
            status = "pending" if envelope.targets else "done"
            db.execute(
                "INSERT INTO deliveries (provider,delivery_id,event,payload_hash,targets_json,"
                " status,attempts,available_at,created_at,updated_at) VALUES (?,?,?,?,?,?,0,?,?,?)",
                (
                    envelope.provider, envelope.delivery_id, envelope.event,
                    envelope.payload_hash, targets, status, self.clock(), now, now,
                ),
            )
            return "inserted"

    def claim_next(self) -> dict | None:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM deliveries WHERE status='pending' AND available_at<=?"
                " ORDER BY created_at,provider,delivery_id LIMIT 1",
                (self.clock(),),
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE deliveries SET status='running',attempts=attempts+1,updated_at=?"
                " WHERE provider=? AND delivery_id=?",
                (self._now(), row["provider"], row["delivery_id"]),
            )
            claimed = db.execute(
                "SELECT * FROM deliveries WHERE provider=? AND delivery_id=?",
                (row["provider"], row["delivery_id"]),
            ).fetchone()
            return dict(claimed)

    def complete_delivery(self, provider: str, delivery_id: str) -> None:
        with self._connection() as db:
            db.execute(
                "UPDATE deliveries SET status='done',last_error='',updated_at=?"
                " WHERE provider=? AND delivery_id=?",
                (self._now(), provider, delivery_id),
            )

    def retry_delivery(
        self, provider: str, delivery_id: str, error: str, max_attempts: int = 5,
    ) -> str:
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT attempts FROM deliveries WHERE provider=? AND delivery_id=?",
                (provider, delivery_id),
            ).fetchone()
            if not row:
                return "missing"
            if row["attempts"] >= max_attempts:
                status, available = "failed", self.clock()
            else:
                status = "pending"
                available = self.clock() + min(300, 2 ** min(row["attempts"], 8))
            db.execute(
                "UPDATE deliveries SET status=?,available_at=?,last_error=?,updated_at=?"
                " WHERE provider=? AND delivery_id=?",
                (status, available, error[:500], self._now(), provider, delivery_id),
            )
            return status

    def recover_running_delivery(
        self, provider: str, delivery_id: str, max_attempts: int,
    ) -> str:
        """Conditionally recover one delivery after a retry-state write failure."""
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status,attempts FROM deliveries WHERE provider=? AND delivery_id=?",
                (provider, delivery_id),
            ).fetchone()
            if not row or row["status"] != "running":
                return "not-running"
            status = "failed" if row["attempts"] >= max_attempts else "pending"
            db.execute(
                "UPDATE deliveries SET status=?,available_at=?,last_error=?,updated_at=?"
                " WHERE provider=? AND delivery_id=? AND status='running'",
                (
                    status, self.clock(), "retry state recovered", self._now(),
                    provider, delivery_id,
                ),
            )
            return status

    def acquire_instance_lock(self) -> None:
        """Prevent overlapping servers from recovering or fencing each other's claims."""
        if self._lock_handle is not None:
            return
        handle = open(  # noqa: SIM115 - the lock handle stays open for the process lifetime
            self.directory / "service.lock", "a+", encoding="utf-8"
        )
        os.chmod(self.directory / "service.lock", 0o600)
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            raise StoreLockError("another Familiars service holds this data directory") from exc
        self._lock_handle = handle

    def recover_in_progress(self) -> None:
        """Make claims recoverable only while holding the single-instance lock."""
        if self._lock_handle is None:
            raise StoreLockError("recovery requires the single-instance lock")
        with self._connection() as db:
            db.execute(
                "UPDATE deliveries SET status='pending',available_at=?,updated_at=?"
                " WHERE status='running'",
                (self.clock(), self._now()),
            )
            db.execute(
                "UPDATE reviews SET status='failed',updated_at=? WHERE status='running'",
                (self._now(),),
            )

    def begin_review(self, target: ReviewTarget, delivery_id: str) -> bool:
        """Claim atomically; incomplete reviews may be upgraded, others are not repeated."""
        now = self._now()
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO reviews (review_key,provider,delivery_id,repository_id,"
                " repository_label,kind,target_id,revision,status,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?, 'pending',?,?)",
                (
                    target.key, target.provider, delivery_id, target.repository.id,
                    target.repository.full_name, target.kind, target.target_id,
                    target.revision, now, now,
                ),
            )
            row = db.execute(
                "SELECT status FROM reviews WHERE review_key=?", (target.key,),
            ).fetchone()
            if not row or row["status"] not in ("pending", "failed", "incomplete"):
                return False
            changed = db.execute(
                "UPDATE reviews SET status='running',delivery_id=?,updated_at=?"
                " WHERE review_key=? AND status IN ('pending','failed','incomplete')",
                (delivery_id, now, target.key),
            )
            return changed.rowcount == 1

    def complete_review(
        self, target: ReviewTarget, publication: Publication | None = None,
        status: str = "published",
    ) -> None:
        publication = publication or Publication()
        with self._connection() as db:
            db.execute(
                "UPDATE reviews SET status=?,check_id=?,comment_id=?,inline_comment_ids=?,"
                " updated_at=? WHERE review_key=?",
                (
                    status, publication.check_id, publication.comment_id,
                    json.dumps(publication.inline_comment_ids), self._now(), target.key,
                ),
            )

    def fail_review(self, target: ReviewTarget) -> None:
        with self._connection() as db:
            db.execute(
                "UPDATE reviews SET status='failed',updated_at=? WHERE review_key=?",
                (self._now(), target.key),
            )

    def record_author_alias(self, alias_key: str, canonical_key: str, login: str) -> None:
        """Remember an identity alias without ever reassigning it to a different person."""
        if alias_key == canonical_key:
            return
        with self._connection() as db:
            db.execute(
                "INSERT OR IGNORE INTO author_aliases (alias_key,canonical_key,author_login,created_at)"
                " VALUES (?,?,?,?)",
                (alias_key, canonical_key, login, self._now()),
            )

    @staticmethod
    def _author_keys(db: sqlite3.Connection, author_key: str) -> tuple[str, ...]:
        canonical = author_key
        for _ in range(10):
            row = db.execute(
                "SELECT canonical_key FROM author_aliases WHERE alias_key=?", (canonical,),
            ).fetchone()
            if not row or row["canonical_key"] == canonical:
                break
            canonical = row["canonical_key"]
        keys = {author_key, canonical}
        keys.update(
            row["alias_key"] for row in db.execute(
                "SELECT alias_key FROM author_aliases WHERE canonical_key=?", (canonical,),
            )
        )
        return tuple(sorted(keys))

    def record_findings(self, target: ReviewTarget, findings: tuple[Finding, ...]) -> None:
        now = self._now()
        with self._connection() as db:
            for finding in findings:
                db.execute(
                    "INSERT OR IGNORE INTO findings (review_key,finding_hash,author_key,"
                    " author_login,repository_id,rule,lens,severity,confidence,source,created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        target.key, finding_fingerprint(finding), target.author.key,
                        target.author.login, target.repository.id, finding.rule, finding.lens,
                        finding.severity, finding.confidence, finding.source, now,
                    ),
                )

    def repeated_rules(
        self, target: ReviewTarget, rules: set[str],
    ) -> set[str]:
        """Find earlier non-note rules for this author across every repository."""
        rules = {rule for rule in rules if rule}
        if not rules:
            return set()
        marks = ",".join("?" for _ in rules)
        with self._connection() as db:
            authors = self._author_keys(db, target.author.key)
            author_marks = ",".join("?" for _ in authors)
            rows = db.execute(
                f"SELECT DISTINCT rule FROM findings WHERE author_key IN ({author_marks})"
                f" AND review_key!=? AND severity!='note' AND rule IN ({marks})",
                (*authors, target.key, *sorted(rules)),
            ).fetchall()
        return {row["rule"] for row in rows}

    def history(self, author_key: str = "", limit: int = 50) -> list[dict]:
        limit = max(1, min(limit, 500))
        with self._connection() as db:
            if author_key:
                authors = self._author_keys(db, author_key)
                where = f"WHERE f.author_key IN ({','.join('?' for _ in authors)})"
                args: tuple = (*authors, limit)
            else:
                where, args = "", (limit,)
            rows = db.execute(
                "SELECT f.created_at,f.author_key,f.author_login,f.rule,f.lens,f.severity,"
                " f.confidence,f.source,r.repository_label,r.revision,r.kind"
                " FROM findings f JOIN reviews r ON r.review_key=f.review_key "
                f"{where} ORDER BY f.created_at DESC,f.rule LIMIT ?",
                args,
            ).fetchall()
        return [dict(row) for row in rows]

    def stats(self) -> dict[str, int]:
        with self._connection() as db:
            deliveries = {
                row["status"]: row["count"] for row in db.execute(
                    "SELECT status,COUNT(*) AS count FROM deliveries GROUP BY status"
                )
            }
            failed_reviews = db.execute(
                "SELECT COUNT(*) FROM reviews WHERE status='failed'"
            ).fetchone()[0]
        return {
            "pending": deliveries.get("pending", 0),
            "running": deliveries.get("running", 0),
            "failed": deliveries.get("failed", 0),
            "failed_reviews": failed_reviews,
        }

    def close(self) -> None:
        """Release the instance lock; operation-scoped connections close themselves."""
        if self._lock_handle is not None:
            fcntl.flock(self._lock_handle.fileno(), fcntl.LOCK_UN)
            self._lock_handle.close()
            self._lock_handle = None
