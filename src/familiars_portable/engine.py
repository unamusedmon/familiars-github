"""Reusable deterministic review, scoring, character rendering, and presentation boundary."""

from __future__ import annotations

import io
import secrets
from dataclasses import replace

from familiars import checks, cli
from familiars.checks import Finding
from familiars.config import Config
from familiars.gitio import Changes
from familiars.render import Painter, clean

from .models import ReviewReport, ReviewTarget, finding_fingerprint
from .presentation import (
    TEMPLATES,
    PresentationItem,
    PresentationResult,
    Presenter,
    render_presentation,
)


def deduplicate(findings: list[Finding]) -> tuple[Finding, ...]:
    seen: set[str] = set()
    unique: list[Finding] = []
    for finding in findings:
        fingerprint = finding_fingerprint(finding)
        if fingerprint not in seen:
            seen.add(fingerprint)
            unique.append(finding)
    return tuple(unique)


class ReviewEngine:
    """Run the existing engine; a presenter may replace finding messages only."""

    def __init__(self, presenter: Presenter | None = None):
        self.presenter = presenter

    @staticmethod
    def deterministic(changes: Changes, cfg: Config) -> tuple[Finding, ...]:
        return deduplicate(checks.review(changes, cfg.exclude))

    def evaluate(
        self, target: ReviewTarget, changes: Changes, cfg: Config, repeated: set[str],
        incomplete: tuple[str, ...] | None = None, core: tuple[Finding, ...] | None = None,
    ) -> ReviewReport:
        if incomplete is None:
            incomplete = (
                getattr(changes, "incomplete", ()) + getattr(changes, "transient", ())
            )
        # Deliberately do not call familiars.llm.review: that API accepts a raw diff.
        # Callers that already ran the deterministic pass hand it in as `core`.
        if core is None:
            core = self.deterministic(changes, cfg)
        blockers = tuple(cli.blocking(list(core), cfg))
        blocker_ids = {id(finding) for finding in blockers}
        blocker_indexes = tuple(
            index for index, finding in enumerate(core) if id(finding) in blocker_ids
        )

        if incomplete:
            presentation = PresentationResult(
                notice="Presentation skipped because the review is incomplete"
            )
            presented = core
        else:
            items = self._presentation_items(core)
            presentation = self._present(items)
            presented = tuple(
                self._replace_message(
                    finding, presentation.replacements.get(item.finding_id)
                )
                for finding, item in zip(core, items, strict=True)
            )
        notice = presentation.notice
        summary = self._render(target, changes, cfg, presented, blockers, repeated)
        if incomplete:
            reasons = "\n".join(f"- {clean(reason)}" for reason in incomplete)
            summary = f"INCOMPLETE REVIEW — coverage was truncated or unavailable\n{reasons}\n\n{summary}"
        if notice:
            summary += f"\n\nPresentation notice: {clean(notice)}"

        if cfg.mode == "manual" or (incomplete and cfg.mode != "gate"):
            conclusion = "neutral"
        else:
            conclusion = "failure" if blockers or incomplete else "success"
        return ReviewReport(
            target=target, core_findings=core, findings=presented, blockers=blockers,
            blocker_indexes=blocker_indexes, mode=cfg.mode, conclusion=conclusion,
            summary=summary, repeated=set(repeated), notice=notice,
            files_changed=len(changes.files), incomplete=incomplete,
            added_lines={
                change.path: tuple(number for number, _ in change.added)
                for change in changes.files
            },
        )

    @staticmethod
    def _presentation_items(findings: tuple[Finding, ...]) -> tuple[PresentationItem, ...]:
        return tuple(
            PresentationItem(
                finding_id=secrets.token_hex(16), character=finding.lens, rule=finding.rule,
                confidence=finding.confidence, core_message=finding.message,
            )
            for finding in findings
        )

    def _present(self, items: tuple[PresentationItem, ...]) -> PresentationResult:
        if not self.presenter:
            return PresentationResult()
        try:
            return self.presenter.present(items)
        except Exception:  # noqa: BLE001 - presentation never blocks deterministic review
            return PresentationResult(notice="Presentation unavailable; deterministic wording used")

    @staticmethod
    def _replace_message(finding: Finding, replacement: str | None) -> Finding:
        if not isinstance(replacement, str):
            return finding
        allowed = {
            render_presentation(finding.lens, finding.rule, finding.message, template)
            for template in ("core", *TEMPLATES.get(finding.lens, {}))
        }
        if replacement not in allowed:
            return finding
        # Only a finite core-rendered template can replace message; all other fields stay fixed.
        return replace(finding, message=replacement)

    def close(self) -> None:
        close = getattr(self.presenter, "close", None)
        if close:
            try:
                close()
            except Exception:  # noqa: BLE001, S110 - shutdown must release the instance lock
                pass

    @staticmethod
    def _render(
        target: ReviewTarget, changes: Changes, cfg: Config, findings: tuple[Finding, ...],
        blockers: tuple[Finding, ...], repeated: set[str],
    ) -> str:
        stream = io.StringIO()
        tested = any(checks.is_test(change.path) and change.added for change in changes.files)
        earned = tested and any(checks.is_code(path) for path in changes.paths)
        Painter(cfg, stream, plain=True).review(
            list(findings), blocked=bool(blockers), repeated=repeated,
            accomplishments=cli.accomplishments(changes), portraits=False, earned=earned,
            seed=changes.diff, credit=bool(target.author.key),
        )
        return stream.getvalue().strip()
