from __future__ import annotations

import sqlite3
import stat
from contextlib import closing

import pytest
from conftest import finding, make_target

from familiars_portable.models import DeliveryEnvelope, Publication
from familiars_portable.store import IntegrationStore, StoreLockError


def envelope(target, delivery_id="delivery-1", payload_hash="a" * 64):
    return DeliveryEnvelope("github", delivery_id, "pull_request", payload_hash, (target,))


def test_delivery_replay_conflict_claim_and_persistence(tmp_path):
    store = IntegrationStore(tmp_path)
    target = make_target()
    assert store.enqueue(envelope(target)) == "inserted"
    assert store.enqueue(envelope(target)) == "duplicate"
    assert store.enqueue(envelope(target, payload_hash="b" * 64)) == "conflict"

    claimed = store.claim_next()
    assert claimed["attempts"] == 1 and claimed["status"] == "running"
    store.complete_delivery("github", "delivery-1")
    assert store.stats()["pending"] == 0

    reopened = IntegrationStore(tmp_path)
    assert reopened.enqueue(envelope(target)) == "duplicate"
    assert reopened.claim_next() is None


def test_database_permissions_are_private_even_when_reopened(tmp_path):
    store = IntegrationStore(tmp_path)
    store.path.chmod(0o644)
    store.directory.chmod(0o755)
    reopened = IntegrationStore(tmp_path)
    assert stat.S_IMODE(reopened.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(reopened.directory.stat().st_mode) == 0o700


def test_author_history_crosses_repositories_and_deduplicates_findings(tmp_path):
    store = IntegrationStore(tmp_path)
    first = make_target(repository_id="1")
    assert store.begin_review(first, "delivery-1")
    item = finding(rule="syntax-error", severity="error", confidence="verified")
    store.record_findings(first, (item, item))
    store.complete_review(first, Publication("check"))

    second = make_target(repository_id="2")
    other_author = make_target(repository_id="3", author_key="github-id:99", login="bob")
    assert store.repeated_rules(first, {"syntax-error"}) == set()
    assert store.repeated_rules(second, {"syntax-error"}) == {"syntax-error"}
    assert store.repeated_rules(other_author, {"syntax-error"}) == set()
    assert len(store.history("github-id:42")) == 1
    assert len(store.history("github-id:99")) == 0
    reopened = IntegrationStore(tmp_path)
    assert reopened.repeated_rules(second, {"syntax-error"}) == {"syntax-error"}
    assert len(reopened.history("github-id:42")) == 1

    with closing(sqlite3.connect(store.path)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(findings)")}
    assert "path" not in columns and "message" not in columns and "patch" not in columns


def test_review_claim_failure_recovery_and_published_deduplication(tmp_path):
    store = IntegrationStore(tmp_path)
    target = make_target()
    assert store.begin_review(target, "delivery-1")
    assert not store.begin_review(target, "delivery-2")
    store.fail_review(target)
    assert store.begin_review(target, "delivery-2")
    store.acquire_instance_lock()
    store.recover_in_progress()
    assert store.begin_review(target, "delivery-3")
    store.complete_review(target, Publication("check", "comment", ("inline",)))
    assert not store.begin_review(target, "delivery-4")
    store.close()


def test_incomplete_review_can_be_redelivered_but_published_review_cannot(tmp_path):
    store = IntegrationStore(tmp_path)
    target = make_target()
    store.enqueue(envelope(target))
    assert store.begin_review(target, "delivery-1")
    store.complete_review(target, status="incomplete")
    store.complete_delivery("github", "delivery-1")
    assert store.enqueue(envelope(target)) == "requeued"

    other = make_target(repository_id="2")
    store.enqueue(envelope(other, delivery_id="delivery-2"))
    assert store.begin_review(other, "delivery-2")
    store.complete_review(other, status="published")
    store.complete_delivery("github", "delivery-2")
    assert store.enqueue(envelope(other, delivery_id="delivery-2")) == "duplicate"


def test_overlapping_instance_lock_and_unlocked_recovery_are_refused(tmp_path):
    store = IntegrationStore(tmp_path)
    with pytest.raises(StoreLockError):
        store.recover_in_progress()
    store.acquire_instance_lock()
    other = IntegrationStore(tmp_path)
    with pytest.raises(StoreLockError):
        other.acquire_instance_lock()
    store.close()
    other.acquire_instance_lock()
    other.close()


def test_retry_backoff_and_attempt_limit(tmp_path):
    now = [1000.0]
    store = IntegrationStore(tmp_path, clock=lambda: now[0])
    target = make_target()
    store.enqueue(envelope(target))
    first = store.claim_next()
    assert first["attempts"] == 1
    assert store.retry_delivery("github", "delivery-1", "Error", max_attempts=2) == "pending"
    assert store.claim_next() is None
    now[0] = 1002.0
    second = store.claim_next()
    assert second["attempts"] == 2
    assert store.retry_delivery("github", "delivery-1", "Error", max_attempts=2) == "failed"
    assert store.stats()["failed"] == 1
    assert store.enqueue(envelope(target)) == "requeued"
    assert store.claim_next()["attempts"] == 1


def test_read_only_store_never_creates_and_rejects_writes(tmp_path):
    absent = tmp_path / "absent"
    with pytest.raises(ValueError):
        IntegrationStore(absent, create=False)
    assert not absent.exists()

    store = IntegrationStore(tmp_path / "state")
    target = make_target()
    assert store.begin_review(target, "delivery-1")
    store.record_findings(target, (finding(),))
    store.complete_review(target, Publication("check"))
    store.close()

    reader = IntegrationStore(tmp_path / "state", create=False)
    assert len(reader.history("github-id:42")) == 1
    assert not (tmp_path / "state" / "service.lock").exists()
    with pytest.raises(sqlite3.OperationalError):
        reader.enqueue(envelope(target, delivery_id="delivery-2"))
    reader.close()
