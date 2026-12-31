from __future__ import annotations

import base64

import pytest

from familiars_github.api import GitHubClient, HttpGitHubAPI
from familiars_github.transport import TransportError
from familiars_portable.models import Repository


class Auth:
    def installation_token(self, installation_id):
        return f"token-{installation_id}"


class Transport:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.responses:
            return self.responses.pop(0)
        return {}


def repository():
    return Repository("github", "1", "zach", "repo")


def test_client_uses_installation_token_and_bounded_pagination():
    transport = Transport([ [ {"id": number} for number in range(100) ], [{"id": 100}] ])
    client = GitHubClient(transport, Auth(), "https://api.github.com")
    items = client.paginate("/repos/zach/repo/issues/7/comments", "99")
    assert len(items) == 101
    assert len(transport.calls) == 2
    method, url, kwargs = transport.calls[0]
    assert method == "GET" and url == "https://api.github.com/repos/zach/repo/issues/7/comments"
    assert kwargs["token"] == "token-99"
    assert kwargs["query"]["per_page"] == 100 and kwargs["query"]["page"] == 1
    with pytest.raises(ValueError):
        client.request("GET", "https://evil.invalid", "99")


def test_pagination_continues_past_one_thousand_objects():
    responses = [
        [{"id": page * 100 + index} for index in range(100)] for page in range(10)
    ] + [[{"id": 1000}]]
    transport = Transport(responses)
    client = GitHubClient(transport, Auth(), "https://api.github.com")
    items = client.paginate("/repos/zach/repo/issues/7/comments", "99")
    assert len(items) == 1001 and len(transport.calls) == 11


def test_content_is_decoded_from_the_fixed_repository_api():
    class Client:
        def __init__(self):
            self.calls = []

        def request(self, method, path, installation, query=None):
            self.calls.append((method, path, installation, query))
            return {
                "encoding": "base64",
                "content": base64.b64encode(b"print('ok')\n").decode(),
            }

    client = Client()
    api = HttpGitHubAPI(client)
    assert api.content(repository(), "dir/a.py", "1" * 40, "99") == "print('ok')\n"
    assert client.calls[0] == (
        "GET", "/repos/zach/repo/contents/dir/a.py", "99", {"ref": "1" * 40},
    )


def test_missing_content_is_not_a_review_failure():
    class Client:
        def request(self, *args, **kwargs):
            raise TransportError(404, "not found")

    assert HttpGitHubAPI(Client()).content(repository(), "gone.py", "abc", "99") is None

    class Malformed:
        def request(self, *args, **kwargs):
            return {"encoding": "base64", "content": {"not": "text"}}

    assert HttpGitHubAPI(Malformed()).content(repository(), "bad.py", "abc", "99") is None
