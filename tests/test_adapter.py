from __future__ import annotations

import copy

import pytest
from conftest import finding, make_target
from familiars.config import Config

from familiars_github.adapter import AdapterError, GitHubAdapter
from familiars_portable.engine import ReviewEngine
from familiars_portable.models import ReviewReport


def github_adapter(api, **kwargs):
    return GitHubAdapter(
        api, app_id=123, marker_secret="test-marker-secret", **kwargs,
    )


class FakeAPI:
    def __init__(self):
        self.files = []
        self.commit_response = None
        self.content_map = {}
        self.content_calls = []
        self.compare_calls = 0
        self.compare_bases = []
        self.commit_calls = 0
        self.checks = []
        self.issues = []
        self.reviews = []
        self.check_creates = 0
        self.check_updates = 0
        self.issue_creates = 0
        self.issue_updates = 0
        self.review_creates = 0

    def app_bot_login(self):
        return "familiars-test[bot]"

    def pull_files(self, repository, number, installation):
        raise AssertionError("mutable PR files must not be used for an immutable review")

    def compare(self, repository, base, head, installation):
        self.compare_calls += 1
        self.compare_bases.append(base)
        return {"files": copy.deepcopy(self.files)}

    def commit(self, repository, sha, installation):
        self.commit_calls += 1
        if self.commit_response is not None:
            return copy.deepcopy(self.commit_response)
        return {"files": copy.deepcopy(self.files)}

    def content(self, repository, path, ref, installation):
        self.content_calls.append(path)
        return self.content_map.get(path)

    def check_runs(self, repository, ref, installation):
        return copy.deepcopy(self.checks)

    def create_check(self, repository, installation, payload):
        self.check_creates += 1
        created = copy.deepcopy(payload)
        created["id"] = 1000 + self.check_creates
        created["app"] = {"id": 123}
        self.checks.append(created)
        return copy.deepcopy(created)

    def update_check(self, repository, check_id, installation, payload):
        self.check_updates += 1
        check = next(item for item in self.checks if str(item["id"]) == check_id)
        check.update(copy.deepcopy(payload))
        return copy.deepcopy(check)

    def issue_comments(self, repository, number, installation):
        return copy.deepcopy(self.issues)

    def create_issue_comment(self, repository, number, installation, body):
        self.issue_creates += 1
        created = {
            "id": 2000 + self.issue_creates, "body": body,
            "user": {"login": "familiars-test[bot]"},
        }
        self.issues.append(created)
        return copy.deepcopy(created)

    def update_issue_comment(self, repository, comment_id, installation, body):
        self.issue_updates += 1
        comment = next(item for item in self.issues if str(item["id"]) == comment_id)
        comment["body"] = body
        return copy.deepcopy(comment)

    def review_comments(self, repository, number, installation):
        return copy.deepcopy(self.reviews)

    def create_review_comment(self, repository, number, installation, payload):
        self.review_creates += 1
        created = copy.deepcopy(payload)
        created["id"] = 3000 + self.review_creates
        created["user"] = {"login": "familiars-test[bot]"}
        self.reviews.append(created)
        return copy.deepcopy(created)


def manual_report(target, findings, added_lines=None, summary="Deterministic summary"):
    core = tuple(findings)
    return ReviewReport(
        target=target, core_findings=core, findings=core, blockers=(), blocker_indexes=(),
        mode="advisory", conclusion="success", summary=summary, files_changed=1,
        added_lines=added_lines or {"a.py": tuple(range(1, 61))},
    )


def test_load_publish_annotations_comments_and_retry_idempotency():
    api = FakeAPI()
    api.files = [{
        "filename": "a.py", "status": "added", "additions": 2, "deletions": 0,
        "patch": "@@ -0,0 +1,2 @@\n+def f(:\n+breakpoint()\n",
    }]
    api.content_map["a.py"] = "def f(:\nbreakpoint()\n"
    adapter = github_adapter(api, clock=lambda: 1_700_000_000)
    target = make_target()

    changes = adapter.load_changes(target)
    assert changes.files[0].added == [(1, "def f(:"), (2, "breakpoint()")]
    assert changes.files[0].content == api.content_map["a.py"]
    assert api.content_calls == ["a.py"]
    assert api.compare_calls == 1
    assert changes.incomplete == ()
    report = ReviewEngine().evaluate(
        target, changes, Config(mode="gate", color=False), set(), incomplete=changes.incomplete,
    )
    first = adapter.publish(target, report)
    second = adapter.publish(target, report)

    assert first == second
    assert api.check_creates == 1 and len(api.checks) == 1
    assert api.issue_creates == 1 and api.issue_updates == 0 and len(api.issues) == 1
    assert api.review_creates == 2 and len(api.reviews) == 2
    check = api.checks[0]
    assert check["external_id"] == (
        f"familiars:{target.key}:{adapter._signature('check', target.key)}"
    )
    assert check["conclusion"] == "failure"
    annotations = check["output"]["annotations"]
    assert {(item["path"], item["start_line"]) for item in annotations} == {
        ("a.py", 1), ("a.py", 2),
    }
    assert {item["annotation_level"] for item in annotations} == {"failure", "warning"}
    assert all(item["side"] == "RIGHT" for item in api.reviews)
    assert "Morg" in api.issues[0]["body"]


def test_foreign_checks_and_forged_markers_do_not_suppress_publication():
    api = FakeAPI()
    adapter = github_adapter(api)
    target = make_target()
    report = manual_report(target, [finding()])
    external_id = f"familiars:{target.key}:{adapter._signature('check', target.key)}"
    api.checks = [{"id": 1, "external_id": external_id, "app": {"id": 999}}]
    api.issues = [{
        "id": 2, "body": f"<!-- familiars:summary:{target.key} -->\nforged",
    }]
    api.reviews = [{
        "id": 3, "body": f"<!-- familiars:finding:{target.key}:forged -->\nforged",
    }]

    first = adapter.publish(target, report)
    second = adapter.publish(target, report)
    assert first == second
    assert api.check_creates == 1 and api.issue_creates == 1 and api.review_creates == 1
    assert len(api.checks) == 2 and len(api.issues) == 2 and len(api.reviews) == 2


def test_complete_review_upgrades_incomplete_remote_objects_exactly_once():
    api = FakeAPI()
    adapter = github_adapter(api)
    target = make_target()
    incomplete = manual_report(target, [finding()], summary="INCOMPLETE REVIEW\ntemporary")
    incomplete.incomplete = ("temporary",)
    incomplete.conclusion = "neutral"
    adapter.publish(target, incomplete)
    assert api.checks[0]["output"]["annotations"] == [] and not api.reviews

    complete = manual_report(target, [finding()])
    adapter.publish(target, complete)
    adapter.publish(target, complete)
    assert api.check_creates == 1 and api.check_updates == 1
    assert api.issue_creates == 1 and api.issue_updates == 1
    assert api.review_creates == 1
    assert len(api.checks[0]["output"]["annotations"]) == 1
    assert not api.checks[0]["output"]["title"].startswith("INCOMPLETE:")


def test_copied_valid_marker_from_a_foreign_author_is_ignored():
    api = FakeAPI()
    adapter = github_adapter(api)
    target = make_target()
    incomplete = manual_report(target, [finding()], summary="INCOMPLETE REVIEW\ntemporary")
    incomplete.incomplete = ("temporary",)
    incomplete.conclusion = "neutral"
    adapter.publish(target, incomplete)

    foreign_issue = copy.deepcopy(api.issues[0])
    foreign_issue["id"] = 1
    foreign_issue["user"] = {"login": "attacker"}
    foreign_issue_body = foreign_issue["body"]
    api.issues.insert(0, foreign_issue)
    complete = manual_report(target, [finding()])
    adapter.publish(target, complete)

    assert api.issue_updates == 1 and api.check_updates == 1
    assert api.issues[0]["body"] == foreign_issue_body
    assert "INCOMPLETE REVIEW" not in api.issues[1]["body"]
    assert api.review_creates == 1

    foreign_inline = copy.deepcopy(api.reviews[0])
    foreign_inline["id"] = 1
    foreign_inline["user"] = {"login": "attacker"}
    foreign_inline_body = foreign_inline["body"]
    api.reviews.insert(0, foreign_inline)
    adapter.publish(target, complete)
    assert api.review_creates == 1 and api.issue_updates == 1 and api.check_updates == 1
    assert api.reviews[0]["body"] == foreign_inline_body


def test_summary_and_inline_presentation_text_is_escaped():
    api = FakeAPI()
    target = make_target()
    item = finding(message="<script>alert(1)</script>")
    report = manual_report(target, [item], {"a.py": (1,)}, "<script>alert(1)</script>")
    github_adapter(api).publish(target, report)

    assert "<script>" not in api.checks[0]["output"]["summary"]
    assert "&lt;script&gt;" in api.checks[0]["output"]["summary"]
    assert "<script>" not in api.issues[0]["body"]
    assert "<script>" not in api.reviews[0]["body"]
    assert "&lt;script&gt;" in api.reviews[0]["body"]


def test_annotation_cap_and_non_diff_lines():
    api = FakeAPI()
    target = make_target()
    findings = [finding(line=line, message=f"Message {line}") for line in range(1, 61)]
    findings.append(finding(line=99, message="Not in the diff"))
    report = manual_report(target, findings)
    github_adapter(api).publish(target, report)

    annotations = api.checks[0]["output"]["annotations"]
    assert len(annotations) == 50 and len(api.reviews) == 50
    assert all(item["start_line"] != 99 for item in annotations)
    assert all(item["line"] != 99 for item in api.reviews)


def test_push_has_check_only_merge_has_summary_but_no_inline_comments():
    push_api = FakeAPI()
    push = make_target(kind="push")
    github_adapter(push_api).publish(push, manual_report(push, [finding()]))
    assert len(push_api.checks) == 1 and not push_api.issues and not push_api.reviews

    merge_api = FakeAPI()
    merge = make_target(kind="merge", revision="3" * 40)
    github_adapter(merge_api).publish(merge, manual_report(merge, [finding()]))
    assert len(merge_api.checks) == 1 and len(merge_api.issues) == 1
    assert not merge_api.reviews


def test_push_author_resolution_uses_githubs_numeric_author_when_available():
    api = FakeAPI()
    api.commit_response = {"author": {"id": 42, "login": "alice"}, "files": []}
    target = make_target(kind="push", author_key="login:alice")
    resolved = github_adapter(api).resolve_author(target)
    assert resolved.key == "github-id:42" and resolved.login == "alice"
    api.commit_response = {"author": None, "files": []}
    assert github_adapter(api).resolve_author(target) is None


def test_incomplete_diff_is_explicit_and_never_false_clean():
    api = FakeAPI()
    api.files = [{
        "filename": "large.py", "status": "modified", "additions": 2, "deletions": 0,
    }]
    api.content_map["large.py"] = "x = 1\n"
    adapter = github_adapter(api)
    target = make_target()
    changes = adapter.load_changes(target)
    assert any("textual patch unavailable" in reason for reason in changes.incomplete)

    class Presenter:
        def present(self, findings):
            raise AssertionError("presentation must be skipped for incomplete reviews")

    advisory = ReviewEngine(Presenter()).evaluate(
        target, changes, Config(mode="advisory"), set(), incomplete=changes.incomplete,
    )
    gate = ReviewEngine(Presenter()).evaluate(
        target, changes, Config(mode="gate"), set(), incomplete=changes.incomplete,
    )
    assert advisory.conclusion == "neutral" and gate.conclusion == "failure"
    assert "INCOMPLETE REVIEW" in advisory.summary
    adapter.publish(target, advisory)
    assert api.checks[0]["conclusion"] == "neutral"
    assert api.checks[0]["output"]["title"].startswith("INCOMPLETE:")


def test_count_mismatch_and_file_limit_are_marked_incomplete():
    api = FakeAPI()
    api.files = [{
        "filename": "a.py", "status": "modified", "additions": 2, "deletions": 0,
        "patch": "@@ -0,0 +1,1 @@\n+x = 1\n",
    }]
    api.content_map["a.py"] = "x = 1\n"
    target = make_target()
    changes = github_adapter(api).load_changes(target)
    assert any("does not match" in reason for reason in changes.incomplete)

    capped_api = FakeAPI()
    capped_api.files = api.files
    capped_api.content_map = api.content_map
    capped = github_adapter(capped_api, max_files=1).load_changes(target)
    assert any("file limit" in reason for reason in capped.incomplete)


def test_empty_and_binary_zero_change_files_are_not_incomplete():
    api = FakeAPI()
    api.files = [
        {"filename": "empty.py", "status": "added", "additions": 0, "deletions": 0},
        {"filename": "asset.bin", "status": "added", "additions": 0, "deletions": 0},
    ]
    api.content_map["empty.py"] = ""
    changes = github_adapter(api).load_changes(make_target())
    assert changes.incomplete == ()


def test_true_merge_uses_first_parent_and_rebase_merge_uses_pr_base():
    api = FakeAPI()
    api.files = [{"filename": "a.py", "status": "modified", "patch": ""}]
    api.commit_response = {
        "files": [], "parents": [{"sha": "4" * 40}, {"sha": "5" * 40}],
    }
    merge = make_target(kind="merge", revision="3" * 40)
    github_adapter(api).load_changes(merge)
    assert api.commit_calls == 1 and api.compare_bases == ["4" * 40]

    rebase_api = FakeAPI()
    rebase_api.files = api.files
    rebase_api.commit_response = {"files": [], "parents": [{"sha": "4" * 40}]}
    changes = github_adapter(rebase_api).load_changes(merge)
    assert changes.files[0].path == "a.py"
    assert rebase_api.commit_calls == 1 and rebase_api.compare_bases == [merge.base_revision]


def test_new_branch_uses_head_commit_and_unsafe_paths_are_rejected():
    api = FakeAPI()
    api.files = [{"filename": "a.py", "status": "added", "patch": ""}]
    target = make_target(kind="push", base_revision="")
    github_adapter(api).load_changes(target)
    assert api.commit_calls == 1 and api.compare_calls == 0

    api.files = [{"filename": "../secret.py", "status": "added", "patch": ""}]
    with pytest.raises(AdapterError):
        github_adapter(api).load_changes(target)
