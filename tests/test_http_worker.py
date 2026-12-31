from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

from conftest import make_target
from factories import pull_payload

from familiars_github.server import Worker, create_http_server
from familiars_github.settings import Settings
from familiars_github.webhook import WebhookApplication
from familiars_portable.models import DeliveryEnvelope
from familiars_portable.store import IntegrationStore

SECRET = "0123456789abcdef"


def test_http_health_signed_webhook_and_replay(tmp_path):
    store = IntegrationStore(tmp_path)
    application = WebhookApplication(store, SECRET, "zach")
    settings = Settings(
        app_id=123, owner="zach", webhook_secret=SECRET, private_key_pem="unused",
        data_dir=tmp_path, host="127.0.0.1", port=0,
    )
    httpd = create_http_server(settings, application, store)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        connection.request("GET", "/health")
        response = connection.getresponse()
        assert response.status == 200 and response.getheader("Server") == "familiars-github"
        assert json.loads(response.read())["status"] == "ok"
        connection.close()

        body = json.dumps(pull_payload()).encode()
        signature = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": f"sha256={signature}",
            "X-GitHub-Delivery": "123e4567-e89b-42d3-a456-426614174000",
            "X-GitHub-Event": "pull_request",
        }
        for expected in (202, 202):
            connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
            connection.request("POST", "/webhooks/github", body=body, headers=headers)
            response = connection.getresponse()
            assert response.status == expected
            response.read()
            connection.close()
        assert store.stats()["pending"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_health_reports_a_stopped_worker(tmp_path):
    store = IntegrationStore(tmp_path)
    application = WebhookApplication(store, SECRET, "zach")
    settings = Settings(
        app_id=123, owner="zach", webhook_secret=SECRET, private_key_pem="unused",
        data_dir=tmp_path, host="127.0.0.1", port=0,
    )
    worker = Worker(store, object(), poll=0.01, max_attempts=1)
    httpd = create_http_server(settings, application, store, worker)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        connection.request("GET", "/health")
        response = connection.getresponse()
        payload = json.loads(response.read())
        assert response.status == 503 and payload["status"] == "degraded"
        assert payload["worker"] == "stopped"
        connection.close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_worker_completes_and_sanitizes_terminal_errors(tmp_path):
    store = IntegrationStore(tmp_path)
    target = make_target()

    class Service:
        def __init__(self, fail=False):
            self.calls = 0
            self.fail = fail

        def process(self, delivery):
            self.calls += 1
            if self.fail:
                raise RuntimeError("sensitive-provider-detail")

    def enqueue(delivery_id):
        store.enqueue(DeliveryEnvelope(
            "github", delivery_id, "pull_request", delivery_id * 64, (target,),
        ))

    enqueue("d" * 8)
    successful = Service()
    worker = Worker(store, successful, poll=0.01, max_attempts=2)
    worker.start()
    wait_for(lambda: database_status(store.path) == "done")
    worker.stop()
    worker.join(timeout=2)
    assert successful.calls == 1

    enqueue("e" * 8)
    failing = Service(fail=True)
    worker = Worker(store, failing, poll=0.01, max_attempts=1)
    worker.start()
    wait_for(lambda: database_status(store.path, "e" * 8) == "failed")
    worker.stop()
    worker.join(timeout=2)
    with closing(sqlite3.connect(store.path)) as db:
        row = db.execute(
            "SELECT last_error FROM deliveries WHERE delivery_id=?", ("e" * 8,),
        ).fetchone()
    assert row[0] == "RuntimeError"
    assert "sensitive-provider-detail" not in row[0]


def test_retry_state_failure_recovers_the_exact_delivery_before_health_recovers(tmp_path):
    class FlakyStore(IntegrationStore):
        def __init__(self, directory):
            super().__init__(directory)
            self.recover_calls = 0

        def retry_delivery(self, *args, **kwargs):
            raise sqlite3.OperationalError("temporary write failure")

        def recover_running_delivery(self, *args, **kwargs):
            self.recover_calls += 1
            if self.recover_calls == 1:
                raise sqlite3.OperationalError("still unavailable")
            return super().recover_running_delivery(*args, **kwargs)

    store = FlakyStore(tmp_path)
    store.enqueue(DeliveryEnvelope(
        "github", "d" * 8, "pull_request", "a" * 64, (make_target(),),
    ))
    delivery = store.claim_next()
    worker = Worker(store, object(), poll=0.01, max_attempts=2)
    worker._retry(delivery, RuntimeError("review failed"))
    assert worker.degraded_delivery == ("github", "d" * 8)

    worker.recover_interrupted()
    assert worker.degraded_delivery is not None and worker.last_error is not None
    worker.recover_interrupted()
    assert worker.degraded_delivery is None and worker.last_error is None
    assert database_status(store.path) == "pending"


def database_status(path: Path, delivery_id="d" * 8):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT status FROM deliveries WHERE delivery_id=?", (delivery_id,),
        ).fetchone()[0]


def wait_for(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true")
