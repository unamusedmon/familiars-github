"""Provider-neutral application service joining persistence, engine, and forge ports."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace

from familiars.config import Config
from familiars.store import Store

from .changes import ReviewChanges
from .engine import ReviewEngine
from .models import Author, ReviewReport, ReviewTarget
from .ports import PlatformAdapter
from .store import IntegrationStore

LOG = logging.getLogger(__name__)


class TransientReview(RuntimeError):
    pass


class ReviewService:
    def __init__(
        self, store: IntegrationStore, adapter: PlatformAdapter, engine: ReviewEngine,
        config_loader: Callable[[], Config], legacy_store_factory: Callable[[], Store] = Store,
        max_attempts: int = 5,
    ):
        self.store = store
        self.adapter = adapter
        self.engine = engine
        self.config_loader = config_loader
        self.legacy_store_factory = legacy_store_factory
        self.max_attempts = max_attempts

    def process(self, delivery: dict) -> list[ReviewReport]:
        targets = [
            ReviewTarget.from_dict(item) for item in json.loads(delivery["targets_json"])
        ]
        reports: list[ReviewReport] = []
        for target in targets:
            report = self._process_target(
                target, delivery["delivery_id"], attempts=delivery["attempts"],
            )
            if report:
                reports.append(report)
        return reports

    def _process_target(
        self, target: ReviewTarget, delivery_id: str, attempts: int,
    ) -> ReviewReport | None:
        if not self.store.begin_review(target, delivery_id):
            return None
        try:
            cfg = self.config_loader()
            if cfg.mode == "manual":
                self.store.complete_review(target, status="skipped")
                return None
            target = self._resolve_author(target)
            try:
                changes = self.adapter.load_changes(target)
            except Exception as exc:
                if attempts < self.max_attempts:
                    raise
                changes = ReviewChanges(
                    files=[], diff="",
                    transient=(f"review input unavailable after retries ({type(exc).__name__})",),
                )
            transient = getattr(changes, "transient", ())
            if transient and attempts < self.max_attempts:
                raise TransientReview("temporary review input unavailability")
            coverage = getattr(changes, "incomplete", ()) + transient
            # One deterministic pass feeds both author history and evaluation.
            core = self.engine.deterministic(changes, cfg)
            rules = {finding.rule for finding in core if finding.severity != "note"}
            repeated = self.store.repeated_rules(target, rules)
            report = self.engine.evaluate(
                target, changes, cfg, repeated, incomplete=coverage, core=core,
            )
            self.store.record_findings(target, report.core_findings)
            self._record_legacy(target, report)
            publication = self.adapter.publish(target, report)
            self.store.complete_review(
                target, publication, status="incomplete" if report.incomplete else "published",
            )
            return report
        except Exception:
            self.store.fail_review(target)
            raise

    def _resolve_author(self, target: ReviewTarget) -> ReviewTarget:
        resolver = getattr(self.adapter, "resolve_author", None)
        if not resolver:
            return target
        try:
            resolved = resolver(target)
        except Exception as exc:  # noqa: BLE001 - identity lookup is optional, review is not
            LOG.warning("author resolution unavailable: %s", type(exc).__name__)
            return target
        if not isinstance(resolved, Author) or resolved.key == target.author.key:
            return target
        self.store.record_author_alias(target.author.key, resolved.key, resolved.login)
        return replace(target, author=resolved)

    def _record_legacy(self, target: ReviewTarget, report: ReviewReport) -> None:
        """Reuse Familiars' experience store without making review depend on it."""
        store = None
        try:
            store = self.legacy_store_factory()
            for finding in report.core_findings:
                if finding.severity == "note":
                    continue
                store.record(
                    target.repository.id, target.repository.full_name, target.revision,
                    target.key, "finding", finding.confidence, finding.rule,
                )
        except Exception as exc:  # noqa: BLE001 - legacy memory is optional
            LOG.warning("legacy finding history unavailable: %s", type(exc).__name__)
        finally:
            if store:
                try:
                    store.close()
                except Exception as exc:  # noqa: BLE001 - legacy memory is optional
                    LOG.warning("legacy history close failed: %s", type(exc).__name__)
