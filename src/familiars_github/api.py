"""Only the GitHub REST operations required by the Familiars adapter."""

from __future__ import annotations

import base64
import urllib.parse
from typing import Any, Protocol, cast

from familiars_portable.models import Repository

from .auth import GitHubAuth
from .transport import Transport, TransportError

MAX_BLOB_BYTES = 1_000_000
MAX_PAGES = 1_000


def _quoted(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _repo_path(repository: Repository) -> str:
    return f"/repos/{_quoted(repository.owner)}/{_quoted(repository.name)}"


class GitHubClient:
    def __init__(self, transport: Transport, auth: GitHubAuth, api_url: str):
        self.transport = transport
        self.auth = auth
        self.api_url = api_url.rstrip("/")

    def app_bot_login(self) -> str:
        return self.auth.app_bot_login()

    def request(
        self, method: str, path: str, installation_id: str, body: dict | None = None,
        query: dict | None = None,
    ) -> Any:
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("API path must be relative to the configured GitHub origin")
        token = self.auth.installation_token(installation_id)
        return self.transport.request(
            method, self.api_url + path, token=token, body=body, query=query, timeout=20.0,
        )

    def paginate(self, path: str, installation_id: str, query: dict | None = None) -> list:
        items: list = []
        for page in range(1, MAX_PAGES + 1):
            parameters = dict(query or {})
            parameters.update({"per_page": 100, "page": page})
            response = self.request("GET", path, installation_id, query=parameters)
            if not isinstance(response, list):
                raise TransportError(0, "invalid paginated response")
            items.extend(response)
            if len(response) < 100:
                return items
        raise TransportError(0, "pagination limit exceeded")


class GitHubAPI(Protocol):
    def app_bot_login(self) -> str: ...
    def compare(self, repository: Repository, base: str, head: str, installation: str) -> dict: ...
    def commit(self, repository: Repository, sha: str, installation: str) -> dict: ...
    def content(self, repository: Repository, path: str, ref: str, installation: str) -> str | None: ...
    def check_runs(self, repository: Repository, ref: str, installation: str) -> list: ...
    def create_check(self, repository: Repository, installation: str, payload: dict) -> dict: ...
    def update_check(self, repository: Repository, check_id: str, installation: str, payload: dict) -> dict: ...
    def issue_comments(self, repository: Repository, number: int, installation: str) -> list: ...
    def create_issue_comment(self, repository: Repository, number: int, installation: str, body: str) -> dict: ...
    def update_issue_comment(self, repository: Repository, comment_id: str, installation: str, body: str) -> dict: ...
    def review_comments(self, repository: Repository, number: int, installation: str) -> list: ...
    def create_review_comment(self, repository: Repository, number: int, installation: str, payload: dict) -> dict: ...


class HttpGitHubAPI:
    def __init__(self, client: GitHubClient):
        self.client = client

    def app_bot_login(self) -> str:
        return self.client.app_bot_login()

    def _request_dict(
        self, method: str, path: str, installation_id: str,
        body: dict | None = None, query: dict | None = None,
    ) -> dict:
        return cast(dict, self.client.request(
            method, path, installation_id, body=body, query=query,
        ))

    def compare(self, repository: Repository, base: str, head: str, installation: str) -> dict:
        path = f"{_repo_path(repository)}/compare/{_quoted(base)}...{_quoted(head)}"
        return self._request_dict("GET", path, installation)

    def commit(self, repository: Repository, sha: str, installation: str) -> dict:
        return self._request_dict("GET", f"{_repo_path(repository)}/commits/{_quoted(sha)}", installation)

    def content(self, repository: Repository, path: str, ref: str, installation: str) -> str | None:
        encoded_path = "/".join(_quoted(part) for part in path.split("/"))
        try:
            response = self.client.request(
                "GET", f"{_repo_path(repository)}/contents/{encoded_path}", installation,
                query={"ref": ref},
            )
        except TransportError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(response, dict) or response.get("encoding") != "base64":
            return None
        encoded = response.get("content")
        if not isinstance(encoded, str):
            return None
        try:
            raw = base64.b64decode("".join(encoded.split()), validate=True)
        except (ValueError, TypeError):
            return None
        if len(raw) > MAX_BLOB_BYTES or b"\0" in raw:
            return None
        return raw.decode("utf-8", "replace")

    def check_runs(self, repository: Repository, ref: str, installation: str) -> list:
        return self.client.paginate(
            f"{_repo_path(repository)}/commits/{_quoted(ref)}/check-runs", installation,
            query={"check_name": "Familiars"},
        )

    def create_check(self, repository: Repository, installation: str, payload: dict) -> dict:
        return self._request_dict("POST", f"{_repo_path(repository)}/check-runs", installation, payload)

    def update_check(
        self, repository: Repository, check_id: str, installation: str, payload: dict,
    ) -> dict:
        return self._request_dict(
            "PATCH", f"{_repo_path(repository)}/check-runs/{_quoted(check_id)}",
            installation, payload,
        )

    def issue_comments(self, repository: Repository, number: int, installation: str) -> list:
        return self.client.paginate(f"{_repo_path(repository)}/issues/{number}/comments", installation)

    def create_issue_comment(
        self, repository: Repository, number: int, installation: str, body: str,
    ) -> dict:
        return self._request_dict(
            "POST", f"{_repo_path(repository)}/issues/{number}/comments", installation,
            {"body": body},
        )

    def update_issue_comment(
        self, repository: Repository, comment_id: str, installation: str, body: str,
    ) -> dict:
        return self._request_dict(
            "PATCH", f"{_repo_path(repository)}/issues/comments/{_quoted(comment_id)}",
            installation, {"body": body},
        )

    def review_comments(self, repository: Repository, number: int, installation: str) -> list:
        return self.client.paginate(f"{_repo_path(repository)}/pulls/{number}/comments", installation)

    def create_review_comment(
        self, repository: Repository, number: int, installation: str, payload: dict,
    ) -> dict:
        return self._request_dict(
            "POST", f"{_repo_path(repository)}/pulls/{number}/comments", installation, payload,
        )
