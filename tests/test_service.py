from __future__ import annotations

import pytest
from conftest import make_changes, make_target
from familiars.config import Config
from familiars.store import Store

from familiars_portable.changes import ReviewChanges
from familiars_portable.engine import ReviewEngine
from familiars_portable.models import Author, DeliveryEnvelope, Publication
from familiars_portable.service import ReviewService, TransientReview
from familiars_portable.store import IntegrationStore


class FakeAdapter:
    def __init__(self):
        self.load_calls = 0
        self.publish_calls = 0
        self.fail_publish = False

    def load_changes(self, target):
        self.load_calls += 1
        return make_changes()

    def publish(self, target, report):
        self.publish_calls += 1
        if self.fail_publish:
            self.fail_publish = False
            raise RuntimeError("temporary publication failure")
        return Publication("check", "comment", ("inline",))


def claimed(store, target, delivery_id):
    result = store.enqueue(DeliveryEnvelope(
        "github", delivery_id, "pull_request", delivery_id * 64, (target,),
    ))
    assert result == "inserted"
    return store.claim_next()


def service(store, adapter, tmp_path, mode="advisory"):
    return ReviewService(
        store, adapter, ReviewEngine(), lambda: Config(mode=mode, color=False),
        legacy_store_factory=lambda: Store(tmp_path / "legacy"),
    )


def test_service_reuses_legacy_history_and_deduplicates_review_publication(tmp_path):
    store = IntegrationStore(tmp_path / "state")
    adapter = FakeAdapter()
    review_service = service(store, adapter, tmp_path)
    first = make_target(repository_id="1")

    reports = review_service.process(claimed(store, first, "d" * 8))
    assert len(reports) == 1 and adapter.publish_calls == 1
    assert store.history("github-id:42")
    legacy = Store(tmp_path / "legacy")
    assert legacy.count() > 0
    legacy.close()

    # A new delivery ID for the same immutable review must not publish again.
    assert review_service.process(claimed(store, first, "e" * 8)) == []
    assert adapter.publish_calls == 1

    second = make_target(repository_id="2")
    repeated = review_service.process(claimed(store, second, "f" * 8))
    assert "syntax-error" in repeated[0].repeated
    assert adapter.publish_calls == 2


def test_manual_mode_skips_remote_work(tmp_path):
    store = IntegrationStore(tmp_path / "state")
    adapter = FakeAdapter()
    review_service = service(store, adapter, tmp_path, mode="manual")
    target = make_target()
    assert review_service.process(claimed(store, target, "d" * 8)) == []
    assert adapter.load_calls == 0 and adapter.publish_calls == 0
    assert not store.begin_review(target, "e" * 8)


def test_transient_review_retries_then_allows_a_complete_upgrade(tmp_path):
    class TransientAdapter(FakeAdapter):
        def __init__(self):
            super().__init__()
            self.load_calls = 0

        def load_changes(self, target):
            self.load_calls += 1
            if self.load_calls <= 2:
                return ReviewChanges(files=[], diff="", transient=("temporary",))
            return make_changes()

    store = IntegrationStore(tmp_path / "state")
    adapter = TransientAdapter()
    review_service = service(store, adapter, tmp_path)
    review_service.max_attempts = 2
    target = make_target()

    with pytest.raises(TransientReview):
        review_service.process(claimed(store, target, "d" * 8))
    assert adapter.publish_calls == 0

    final_attempt = claimed(store, target, "e" * 8)
    final_attempt["attempts"] = 2
    incomplete = review_service.process(final_attempt)[0]
    assert incomplete.incomplete and incomplete.conclusion == "neutral"
    assert adapter.publish_calls == 1

    complete = review_service.process(claimed(store, target, "f" * 8))[0]
    assert not complete.incomplete and complete.conclusion == "success"
    assert adapter.publish_calls == 2
    assert review_service.process(claimed(store, target, "a" * 8)) == []
    assert adapter.publish_calls == 2


def test_numeric_author_aliases_join_history_in_both_directions(tmp_path):
    class AliasAdapter(FakeAdapter):
        def resolve_author(self, target):
            return Author("github-id:42", "alice")

    store = IntegrationStore(tmp_path / "state")
    adapter = AliasAdapter()
    review_service = service(store, adapter, tmp_path)
    first = make_target(repository_id="1", author_key="login:alice")
    report = review_service.process(claimed(store, first, "d" * 8))[0]
    assert report.target.author.key == "github-id:42"
    canonical = store.history("github-id:42")
    assert canonical == store.history("login:alice") and len(canonical) >= 1

    second = make_target(repository_id="2", author_key="github-id:42")
    repeated = review_service.process(claimed(store, second, "e" * 8))
    assert "syntax-error" in repeated[0].repeated


def test_failed_publication_can_be_retried_without_losing_history(tmp_path):
    store = IntegrationStore(tmp_path / "state")
    adapter = FakeAdapter()
    adapter.fail_publish = True
    review_service = service(store, adapter, tmp_path)
    target = make_target()

    with pytest.raises(RuntimeError):
        review_service.process(claimed(store, target, "d" * 8))
    assert store.stats()["failed_reviews"] == 1
    assert store.history("github-id:42")

    reports = review_service.process(claimed(store, target, "e" * 8))
    assert len(reports) == 1
    assert adapter.publish_calls == 2
    assert store.stats()["failed_reviews"] == 0


def test_deterministic_pass_runs_once_per_review(tmp_path):
    class CountingEngine(ReviewEngine):
        def __init__(self):
            super().__init__()
            self.passes = 0

        def deterministic(self, changes, cfg):
            self.passes += 1
            return super().deterministic(changes, cfg)

    store = IntegrationStore(tmp_path / "state")
    adapter = FakeAdapter()
    engine = CountingEngine()
    review_service = ReviewService(
        store, adapter, engine, lambda: Config(mode="advisory", color=False),
        legacy_store_factory=lambda: Store(tmp_path / "legacy"),
    )
    reports = review_service.process(claimed(store, make_target(), "d" * 8))
    assert len(reports) == 1
    assert engine.passes == 1
