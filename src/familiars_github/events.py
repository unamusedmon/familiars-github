"""Validate GitHub webhooks and normalize them into portable review targets."""

from __future__ import annotations

import hashlib
import re
from typing import cast

from familiars.render import clean

from familiars_portable.models import Author, Repository, ReviewTarget

ZERO_SHA = "0" * 40
SHA = re.compile(r"^[0-9a-fA-F]{40}$")
NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
REVIEW_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


class EventError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        self.status = status
        super().__init__(message)


def _mapping(value: object, name: str) -> dict:
    if not isinstance(value, dict):
        raise EventError(f"invalid {name}")
    return value


def _text(value: object, name: str, maximum: int = 200) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise EventError(f"invalid {name}")
    return cast(str, clean(value))


def _sha(value: object, name: str) -> str:
    text = _text(value, name, 40).lower()
    if not SHA.fullmatch(text):
        raise EventError(f"invalid {name}")
    return text


def _numeric_id(value: object, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise EventError(f"invalid {name}")
    text = str(value)
    if not text.isdigit() or not 1 <= len(text) <= 20 or int(text) <= 0:
        raise EventError(f"invalid {name}")
    return text


def _repository(payload: dict, allowed_owner: str) -> tuple[Repository, str]:
    raw = _mapping(payload.get("repository"), "repository")
    owner = _mapping(raw.get("owner"), "repository owner")
    owner_login = _text(owner.get("login"), "repository owner", 100)
    name = _text(raw.get("name"), "repository name", 100)
    if (
        not NAME.fullmatch(owner_login) or not NAME.fullmatch(name)
        or owner_login in (".", "..") or name in (".", "..")
    ):
        raise EventError("invalid repository identity")
    if owner_login.casefold() != allowed_owner.casefold():
        raise EventError("repository owner is not allowed", 403)
    installation = _mapping(payload.get("installation"), "installation")
    account = _mapping(installation.get("account"), "installation account")
    account_login = _text(account.get("login"), "installation account", 100)
    if account_login.casefold() != allowed_owner.casefold():
        raise EventError("installation account is not allowed", 403)
    installation_id = _numeric_id(installation.get("id"), "installation")
    repo_id = _numeric_id(raw.get("id"), "repository id")
    repository = Repository(
        provider="github", id=repo_id, owner=owner_login, name=name,
    )
    return repository, installation_id


def _github_author(user: object) -> Author:
    data = _mapping(user, "author")
    login = _text(data.get("login"), "author login", 100)
    identifier = _numeric_id(data.get("id"), "author id")
    return Author(key=f"github-id:{identifier}", login=login)


def _push_author(payload: dict) -> Author:
    head = payload.get("head_commit")
    if isinstance(head, dict):
        author = head.get("author")
        if isinstance(author, dict):
            username = author.get("username")
            if isinstance(username, str) and username.strip():
                login = clean(username.strip())[:100]
                sender = payload.get("sender")
                if (
                    isinstance(sender, dict)
                    and isinstance(sender.get("login"), str)
                    and sender["login"].casefold() == login.casefold()
                    and sender.get("id") is not None
                ):
                    # Routine pushes and PRs then share one stable numeric author identity.
                    return _github_author(sender)
                return Author(key=f"login:{login.casefold()}", login=login)
            email = author.get("email")
            if isinstance(email, str) and email.strip():
                digest = hashlib.sha256(email.strip().casefold().encode()).hexdigest()
                return Author(key=f"email-sha256:{digest}", login="unknown")
    sender = payload.get("sender")
    if isinstance(sender, dict) and sender.get("id") is not None:
        return _github_author(sender)
    pusher = payload.get("pusher")
    if isinstance(pusher, dict) and isinstance(pusher.get("name"), str):
        login = clean(pusher["name"].strip())[:100]
        if login:
            return Author(key=f"login:{login.casefold()}", login=login)
    raise EventError("invalid push author")


def targets_from_event(event: str, payload: dict, allowed_owner: str) -> list[ReviewTarget]:
    """Return zero or one target; ordinary merges are closed+merged PR events."""
    if event == "push":
        ref = _text(payload.get("ref"), "ref", 300)
        after = _sha(payload.get("after"), "after")
        if not ref.startswith("refs/heads/") or payload.get("deleted") is True or after == ZERO_SHA:
            return []
        before = _sha(payload.get("before"), "before")
        repository, installation = _repository(payload, allowed_owner)
        return [ReviewTarget(
            repository=repository, kind="push", target_id=ref, revision=after,
            base_revision="" if before == ZERO_SHA else before,
            author=_push_author(payload), installation_id=installation, ref=ref,
        )]

    if event != "pull_request":
        return []
    action = _text(payload.get("action"), "action", 50)
    pull = _mapping(payload.get("pull_request"), "pull request")
    merged = pull.get("merged") is True
    if action not in REVIEW_ACTIONS and not (action == "closed" and merged):
        return []
    number = payload.get("number", pull.get("number"))
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise EventError("invalid pull request number")
    base = _mapping(pull.get("base"), "pull request base")
    head = _mapping(pull.get("head"), "pull request head")
    base_sha = _sha(base.get("sha"), "base sha")
    head_sha = _sha(head.get("sha"), "head sha")
    repository, installation = _repository(payload, allowed_owner)
    author = _github_author(pull.get("user"))
    if action == "closed":
        merge_sha = _sha(pull.get("merge_commit_sha"), "merge commit sha")
        return [ReviewTarget(
            repository=repository, kind="merge", target_id=f"{number}:merge",
            revision=merge_sha, base_revision=base_sha, author=author,
            installation_id=installation, pull_number=number,
            ref=_text(head.get("ref"), "head ref", 300),
        )]
    return [ReviewTarget(
        repository=repository, kind="pull_request", target_id=str(number), revision=head_sha,
        base_revision=base_sha, author=author, installation_id=installation,
        pull_number=number, ref=_text(head.get("ref"), "head ref", 300),
    )]
