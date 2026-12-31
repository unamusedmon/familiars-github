from __future__ import annotations

import pytest
from factories import pull_payload, push_payload, repository

from familiars_github.events import EventError, targets_from_event


def test_push_accepts_a_future_repository_and_attributes_head_author():
    target = targets_from_event("push", push_payload(), "zach")[0]
    assert target.kind == "push"
    assert target.repository.name == "future-repo"
    assert target.revision == "1" * 40 and target.base_revision == "2" * 40
    assert target.author.key == "github-id:42"
    assert target.pull_number is None


def test_push_by_a_different_sender_does_not_misattribute_the_head_author():
    payload = push_payload()
    payload["sender"] = {"id": 99, "login": "bob"}
    author = targets_from_event("push", payload, "zach")[0].author
    assert author.key == "login:alice" and author.login == "alice"


def test_new_branch_has_no_invented_base_and_tags_are_ignored():
    payload = push_payload(before="0" * 40)
    assert targets_from_event("push", payload, "zach")[0].base_revision == ""
    assert targets_from_event("push", push_payload(ref="refs/tags/v1"), "zach") == []
    assert targets_from_event("push", push_payload(deleted=True), "zach") == []


@pytest.mark.parametrize("action", ["opened", "synchronize", "reopened", "ready_for_review"])
def test_pull_request_review_actions(action):
    target = targets_from_event("pull_request", pull_payload(action=action), "zach")[0]
    assert target.kind == "pull_request" and target.pull_number == 7
    assert target.author.key == "github-id:42"


def test_normal_merge_is_a_closed_merged_pull_request():
    target = targets_from_event(
        "pull_request", pull_payload(action="closed", merged=True), "zach",
    )[0]
    assert target.kind == "merge"
    assert target.revision == "3" * 40 and target.target_id == "7:merge"
    assert targets_from_event(
        "pull_request", pull_payload(action="closed", merged=False), "zach",
    ) == []
    assert targets_from_event("pull_request", pull_payload(action="edited"), "zach") == []


def test_other_accounts_are_rejected_even_for_new_repositories():
    with pytest.raises(EventError) as error:
        targets_from_event("push", push_payload(repository=repository(owner="other")), "zach")
    assert error.value.status == 403
    payload = push_payload()
    payload["installation"]["account"]["login"] = "other"
    with pytest.raises(EventError) as error:
        targets_from_event("push", payload, "zach")
    assert error.value.status == 403
    payload = push_payload()
    del payload["installation"]["account"]
    with pytest.raises(EventError):
        targets_from_event("push", payload, "zach")


def test_non_numeric_or_empty_ids_are_rejected():
    payload = push_payload()
    payload["installation"]["id"] = "../other"
    with pytest.raises(EventError):
        targets_from_event("push", payload, "zach")
    payload = push_payload()
    payload["repository"]["id"] = ""
    with pytest.raises(EventError):
        targets_from_event("push", payload, "zach")
    payload = push_payload()
    payload["repository"]["name"] = ".."
    with pytest.raises(EventError):
        targets_from_event("push", payload, "zach")


def test_push_email_fallback_is_hashed():
    payload = push_payload()
    payload["head_commit"]["author"] = {"email": "Alice@Example.invalid"}
    payload["sender"] = {}
    payload["pusher"] = {}
    author = targets_from_event("push", payload, "zach")[0].author
    assert author.key.startswith("email-sha256:")
    assert "alice@example.invalid" not in author.key
