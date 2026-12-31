from __future__ import annotations

from conftest import finding, make_changes, make_target
from familiars import llm
from familiars.config import Config

from familiars_portable.engine import ReviewEngine, deduplicate
from familiars_portable.models import finding_fingerprint
from familiars_portable.presentation import PresentationResult, render_presentation


def config(mode="advisory"):
    return Config(mode=mode, color=False, portraits=False)


def test_advisory_and_gate_preserve_existing_scoring_and_blocking():
    target, changes = make_target(), make_changes()
    advisory = ReviewEngine().evaluate(target, changes, config(), set())
    gate = ReviewEngine().evaluate(target, changes, config("gate"), set())

    assert advisory.conclusion == "success"
    assert not advisory.blocking
    assert gate.conclusion == "failure"
    assert [item.rule for item in gate.blockers] == ["syntax-error"]
    assert "Morg keeps score:" in gate.summary
    assert "Zahra" in gate.summary


def test_presentation_replaces_only_message_never_gate_metadata():
    class Presenter:
        def present(self, items):
            return PresentationResult({
                item.finding_id: render_presentation(
                    item.character, item.rule, item.core_message, "question"
                )
                for item in items
            })

    report = ReviewEngine(Presenter()).evaluate(
        make_target(), make_changes(), config("gate"), set(),
    )
    expected = [
        render_presentation(item.lens, item.rule, item.message, "question")
        for item in report.core_findings
    ]
    assert report.conclusion == "failure"
    assert report.blockers[0].rule == "syntax-error"
    assert [item.message for item in report.findings] == expected
    assert [item.rule for item in report.findings] == [item.rule for item in report.core_findings]
    assert [item.severity for item in report.findings] == [
        item.severity for item in report.core_findings
    ]
    assert report.blocker_indexes


def test_invalid_presentation_text_uses_deterministic_fallback():
    class Presenter:
        def present(self, items):
            return PresentationResult({
                item.finding_id: "password = 'abcdefghijkl'" for item in items
            })

    report = ReviewEngine(Presenter()).evaluate(make_target(), make_changes(), config(), set())
    assert [item.message for item in report.findings] == [
        item.message for item in report.core_findings
    ]


def test_presentation_ids_are_random_not_content_derivable_hashes():
    class Capture:
        def __init__(self):
            self.calls = []

        def present(self, items):
            self.calls.append(items)
            return PresentationResult()

    presenter = Capture()
    engine = ReviewEngine(presenter)
    first = engine.evaluate(make_target(), make_changes(), config(), set())
    engine.evaluate(make_target(), make_changes(), config(), set())
    first_items, second_items = presenter.calls
    assert all(len(item.finding_id) == 32 for item in first_items)
    assert {item.finding_id for item in first_items} != {
        item.finding_id for item in second_items
    }
    for item, core in zip(first_items, first.core_findings, strict=True):
        assert item.finding_id != finding_fingerprint(core)[:24]


def test_raw_diff_review_llm_is_never_called(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("raw-diff LLM must not be called")

    monkeypatch.setattr(llm, "review", forbidden)
    cfg = config()
    cfg.llm.enabled = True
    report = ReviewEngine().evaluate(make_target(), make_changes(), cfg, set())
    assert report.core_findings


def test_duplicate_findings_are_removed_and_repetition_is_rendered():
    item = finding()
    assert deduplicate([item, item]) == (item,)
    report = ReviewEngine().evaluate(
        make_target(), make_changes(), config(), {"syntax-error"},
    )
    assert "Morg remembers the last time" in report.summary
