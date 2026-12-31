from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from contextlib import closing

from factories import pull_payload

from familiars_github.webhook import WebhookApplication
from familiars_portable.store import IntegrationStore

SECRET = "0123456789abcdef"
DELIVERY = "123e4567-e89b-42d3-a456-426614174000"


def signed_headers(body, event="pull_request", delivery=DELIVERY, secret=SECRET):
    signature = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Hub-Signature-256": f"sha256={signature}",
        "X-GitHub-Delivery": delivery,
        "X-GitHub-Event": event,
    }


def application(tmp_path, **kwargs):
    store = IntegrationStore(tmp_path)
    return WebhookApplication(store, SECRET, "zach", **kwargs), store


def test_valid_webhook_and_exact_replay_are_idempotent(tmp_path):
    app, store = application(tmp_path)
    body = json.dumps(pull_payload(), separators=(",", ":")).encode()
    status, response = app.handle(signed_headers(body), body)
    assert status == 202 and response == {"status": "accepted", "reviews": 1}
    status, response = app.handle(signed_headers(body), body)
    assert status == 202 and response == {"status": "duplicate"}
    assert store.stats()["pending"] == 1


def test_same_delivery_id_with_different_body_is_a_conflict(tmp_path):
    app, store = application(tmp_path)
    first = json.dumps(pull_payload(action="opened")).encode()
    second = json.dumps(pull_payload(action="synchronize")).encode()
    assert app.handle(signed_headers(first), first)[0] == 202
    status, _ = app.handle(signed_headers(second), second)
    assert status == 409
    assert store.stats()["pending"] == 1


def test_bad_signature_and_malformed_json_are_rejected_without_queueing(tmp_path):
    app, store = application(tmp_path)
    body = json.dumps(pull_payload()).encode()
    headers = signed_headers(body, secret="fedcba9876543210")
    assert app.handle(headers, body)[0] == 401
    malformed = b"{not-json"
    assert app.handle(signed_headers(malformed), malformed)[0] == 400
    duplicate = b'{"action":"opened","action":"synchronize"}'
    assert app.handle(signed_headers(duplicate), duplicate)[0] == 400
    deep = b'{"value":' + b'[' * 2000 + b'0' + b']' * 2000 + b'}'
    assert app.handle(signed_headers(deep), deep)[0] == 400
    assert store.stats() == {"pending": 0, "running": 0, "failed": 0, "failed_reviews": 0}


def test_exact_redelivery_requeues_only_a_failed_delivery(tmp_path):
    app, store = application(tmp_path)
    body = json.dumps(pull_payload()).encode()
    assert app.handle(signed_headers(body), body)[0] == 202
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute("UPDATE deliveries SET status='failed',attempts=5")
    status, response = app.handle(signed_headers(body), body)
    assert status == 202 and response["status"] == "requeued"
    with closing(sqlite3.connect(store.path)) as db:
        row = db.execute("SELECT status,attempts FROM deliveries").fetchone()
    assert row == ("pending", 0)
    assert app.handle(signed_headers(body), body)[1]["status"] == "duplicate"


def test_raw_payload_and_secret_markers_are_not_persisted(tmp_path):
    app, store = application(tmp_path)
    payload = pull_payload()
    payload["private_marker"] = "do-not-persist-this-value"
    body = json.dumps(payload).encode()
    assert app.handle(signed_headers(body), body)[0] == 202
    with closing(sqlite3.connect(store.path)) as db:
        row = db.execute("SELECT targets_json,payload_hash FROM deliveries").fetchone()
    assert "do-not-persist-this-value" not in row[0]
    assert "do-not-persist-this-value" not in store.path.read_bytes().decode("latin1")
    assert len(row[1]) == 64


def test_ignored_events_ping_owner_rejection_and_body_limit(tmp_path):
    app, store = application(tmp_path, max_body_bytes=4096)
    body = json.dumps(pull_payload()).encode()
    assert app.handle(signed_headers(body, event="issues"), body) == (202, {"status": "ignored"})
    assert app.handle(signed_headers(body, event="ping"), body)[0] == 200

    other = json.dumps(pull_payload(repository={"id": 1, "name": "r", "owner": {"login": "other"}})).encode()
    assert app.handle(signed_headers(other), other)[0] == 403
    assert app.handle(signed_headers(b"x" * 5000), b"x" * 5000)[0] == 413
    assert store.stats()["pending"] == 0
