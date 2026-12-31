from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import http.client
import json
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from factories import pull_payload

from familiars_github.server import Worker, build_application, create_http_server
from familiars_github.settings import Settings
from familiars_portable.store import IntegrationStore

WEBHOOK_SECRET = "loopback-webhook-secret"
MARKER_SECRET = "loopback-marker-secret"
DELIVERY_ID = "123e4567-e89b-42d3-a456-426614174000"
HEAD_SHA = "1" * 40
BASE_SHA = "2" * 40
SOURCE = "def f(:\nbreakpoint()\n"
PATCH = "@@ -0,0 +1,2 @@\n+def f(:\n+breakpoint()\n"


class GitHubState:
    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.checks = []
        self.issues = [{
            "id": 1, "body": "unrelated", "user": {"login": "familiars-test[bot]"},
        }]
        self.reviews = [{
            "id": 2, "body": "unrelated", "user": {"login": "familiars-test[bot]"},
        }]
        self.issue_creates = 0
        self.review_creates = 0
        self.token_calls = 0
        self.app_calls = 0


class GitHubHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        state = self.server.state
        parsed = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        payload = json.loads(raw) if raw else {}
        with state.lock:
            state.calls.append((self.command, parsed.path))
            status, response = self._route(state, parsed.path, payload)
        self._json(status, response)

    def _route(self, state, path, payload):
        if self.command == "POST" and path == "/app/installations/99/access_tokens":
            state.token_calls += 1
            assert self.headers["Authorization"].count(".") == 2
            expires = datetime.now(timezone.utc) + timedelta(hours=1)
            return 201, {"token": "installation-token-for-99", "expires_at": expires.isoformat()}
        if self.command == "GET" and path == "/app":
            state.app_calls += 1
            assert self.headers["Authorization"].count(".") == 2
            return 200, {"slug": "familiars-test"}

        assert self.headers["Authorization"] == "Bearer installation-token-for-99"
        if self.command == "GET" and path == (
            f"/repos/zach/future-repo/compare/{BASE_SHA}...{HEAD_SHA}"
        ):
            return 200, {"files": [{
                "filename": "a.py", "status": "added", "additions": 2, "deletions": 0,
                "patch": PATCH,
            }]}
        if self.command == "GET" and path == "/repos/zach/future-repo/contents/a.py":
            assert urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query) == {
                "ref": [HEAD_SHA],
            }
            return 200, {
                "encoding": "base64",
                "content": base64.b64encode(SOURCE.encode()).decode(),
            }
        if self.command == "GET" and path == (
            f"/repos/zach/future-repo/commits/{HEAD_SHA}/check-runs"
        ):
            return 200, copy.deepcopy(state.checks)
        if self.command == "POST" and path == "/repos/zach/future-repo/check-runs":
            created = copy.deepcopy(payload)
            created.update({"id": 1001, "app": {"id": 123}})
            state.checks.append(created)
            return 201, copy.deepcopy(created)
        if self.command == "GET" and path == "/repos/zach/future-repo/issues/7/comments":
            return 200, copy.deepcopy(state.issues)
        if self.command == "POST" and path == "/repos/zach/future-repo/issues/7/comments":
            state.issue_creates += 1
            created = {
                "id": 2000 + state.issue_creates,
                "body": payload["body"],
                "user": {"login": "familiars-test[bot]"},
            }
            state.issues.append(created)
            return 201, copy.deepcopy(created)
        if self.command == "GET" and path == "/repos/zach/future-repo/pulls/7/comments":
            return 200, copy.deepcopy(state.reviews)
        if self.command == "POST" and path == "/repos/zach/future-repo/pulls/7/comments":
            state.review_creates += 1
            created = copy.deepcopy(payload)
            created.update({
                "id": 3000 + state.review_creates,
                "user": {"login": "familiars-test[bot]"},
            })
            state.reviews.append(created)
            return 201, copy.deepcopy(created)
        return 404, {"message": f"unexpected loopback route: {self.command} {path}"}

    def _json(self, status, payload):
        raw = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class GitHubServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), GitHubHandler)
        self.state = GitHubState()


def private_key_pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def post_webhook(port, body, secret=WEBHOOK_SECRET):
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", "/webhooks/github", body=body, headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": f"sha256={signature}",
            "X-GitHub-Delivery": DELIVERY_ID,
            "X-GitHub-Event": "pull_request",
        })
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def test_real_http_webhook_worker_api_publication_and_replay(tmp_path, monkeypatch):
    monkeypatch.delenv("FAMILIARS_CONFIG", raising=False)
    github = GitHubServer()
    github_thread = threading.Thread(target=github.serve_forever, daemon=True)
    github_thread.start()
    store = IntegrationStore(tmp_path)
    service = None
    worker = None
    httpd = None
    httpd_thread = None
    try:
        settings = Settings(
            app_id=123,
            owner="zach",
            webhook_secret=WEBHOOK_SECRET,
            marker_secret=MARKER_SECRET,
            private_key_pem=private_key_pem(),
            data_dir=tmp_path,
            config_cwd=str(tmp_path),
            mode="advisory",
            api_url=f"http://127.0.0.1:{github.server_port}",
            host="127.0.0.1",
            port=0,
            worker_poll=0.01,
            max_attempts=1,
        )
        store.acquire_instance_lock()
        store.recover_in_progress()
        service, application = build_application(settings, store)
        worker = Worker(store, service, poll=0.01, max_attempts=1)
        httpd = create_http_server(settings, application, store, worker)
        httpd_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        httpd_thread.start()
        worker.start()

        body = json.dumps(pull_payload(), separators=(",", ":")).encode()
        assert post_webhook(httpd.server_port, body, secret="wrong-secret")[0] == 401
        status, response = post_webhook(httpd.server_port, body)
        assert status == 202 and response == {"status": "accepted", "reviews": 1}

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with github.state.lock:
                published = (
                    len(github.state.checks) == 1
                    and github.state.issue_creates == 1
                    and github.state.review_creates == 2
                    and github.state.app_calls == 1
                )
            stats = store.stats()
            if published and stats["pending"] == 0 and stats["running"] == 0:
                break
            time.sleep(0.01)
        else:
            raise AssertionError(
                f"loopback review did not finish: calls={github.state.calls}, stats={store.stats()}",
            )

        with github.state.lock:
            check = copy.deepcopy(github.state.checks[0])
            issues = copy.deepcopy(github.state.issues)
            reviews = copy.deepcopy(github.state.reviews)
            calls = list(github.state.calls)
            assert github.state.token_calls == 1
        assert check["conclusion"] == "success"
        assert check["app"] == {"id": 123}
        assert check["external_id"].startswith("familiars:")
        assert len(check["output"]["annotations"]) == 2
        assert issues[-1]["body"].startswith("<!-- familiars:summary:")
        assert "## Familiars review" in issues[-1]["body"]
        assert len(reviews) == 3
        assert all(item["side"] == "RIGHT" and item["path"] == "a.py" for item in reviews[1:])
        assert {item["line"] for item in reviews[1:]} == {1, 2}
        assert ("GET", f"/repos/zach/future-repo/compare/{BASE_SHA}...{HEAD_SHA}") in calls
        assert store.history("github-id:42")

        status, response = post_webhook(httpd.server_port, body)
        assert status == 202 and response == {"status": "duplicate"}
        time.sleep(0.05)
        with github.state.lock:
            assert github.state.calls == calls
            assert len(github.state.checks) == 1
            assert github.state.issue_creates == 1
            assert github.state.review_creates == 2

        connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        try:
            connection.request("GET", "/health")
            health = connection.getresponse()
            payload = json.loads(health.read())
            assert health.status == 200
            assert payload["status"] == "ok" and payload["worker"] == "running"
        finally:
            connection.close()
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if httpd_thread is not None:
            httpd_thread.join(timeout=5)
        if worker is not None:
            worker.stop()
            worker.join(timeout=5)
        if service is not None:
            service.engine.close()
        store.close()
        github.shutdown()
        github.server_close()
        github_thread.join(timeout=5)
