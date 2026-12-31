"""The boundary implemented by GitHub today and GitLab/Forgejo adapters later."""

from __future__ import annotations

from typing import Protocol

from familiars.gitio import Changes

from .models import Author, Publication, ReviewReport, ReviewTarget


class PlatformAdapter(Protocol):
    def resolve_author(self, target: ReviewTarget) -> Author | None:
        """Optionally resolve a stable numeric author; failures must not block review."""
        ...

    def load_changes(self, target: ReviewTarget) -> Changes:
        """Fetch and normalize one immutable review target."""
        ...

    def publish(self, target: ReviewTarget, report: ReviewReport) -> Publication:
        """Idempotently publish a report using provider-native facilities."""
        ...
