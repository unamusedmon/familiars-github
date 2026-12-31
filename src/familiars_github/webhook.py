"""Signed GitHub webhook ingress with durable replay protection."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable, Mapping

from familiars_portable.models import DeliveryEnvelope, ReviewTarget
from familiars_portable.store import IntegrationStore

from .events import EventError, targets_from_event

DELIVERY = re.compile(r"^[A-Za-z0-9-]{8,128}$")
EVENT = re.compile(r"^[a-z_]{1,50}$")
SIGNATURE = re.compile(r"^sha256=([0-9a-fA-F]{64})$")


class WebhookApplication:
    def __init__(
        self, store: IntegrationStore, webhook_secret: str, allowed_owner: str,
        max_body_bytes: int = 1_000_000,
        parser: Callable[[str, dict, str], list[ReviewTarget]] = targets_from_event,
    ):
        self.store = store
        self.webhook_secret = webhook_secret
        self.allowed_owner = allowed_owner
        self.max_body_bytes = max_body_bytes
        self.parser = parser

    def handle(self, headers: Mapping[str, str], body: bytes) -> tuple[int, dict]:
        normalized = {key.lower(): value for key, value in headers.items()}
        try:
            content_type = normalized.get("content-type", "").split(";", 1)[0].strip()
            if content_type != "application/json":
                raise EventError("content type must be application/json", 415)
            if len(body) > self.max_body_bytes:
                raise EventError("webhook body too large", 413)
            self.verify_signature(
                self.webhook_secret, body, normalized.get("x-hub-signature-256", ""),
            )
            delivery_id = normalized.get("x-github-delivery", "")
            event = normalized.get("x-github-event", "")
            if not DELIVERY.fullmatch(delivery_id) or not EVENT.fullmatch(event):
                raise EventError("invalid delivery or event header")
            if event == "ping":
                return 200, {"status": "ok"}
            if event not in ("push", "pull_request"):
                return 202, {"status": "ignored"}
            payload = _strict_json(body)
            targets = self.parser(event, payload, self.allowed_owner)
            envelope = DeliveryEnvelope(
                provider="github", delivery_id=delivery_id, event=event,
                payload_hash=hashlib.sha256(body).hexdigest(), targets=tuple(targets),
            )
            result = self.store.enqueue(envelope)
            if result == "conflict":
                raise EventError("delivery id was already used for a different payload", 409)
            if result == "duplicate":
                return 202, {"status": "duplicate"}
            if result == "requeued":
                return 202, {"status": "requeued", "reviews": len(targets)}
            return 202, {"status": "accepted" if targets else "ignored", "reviews": len(targets)}
        except EventError as exc:
            return exc.status, {"error": str(exc)}
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            return 400, {"error": "invalid JSON payload"}

    @staticmethod
    def verify_signature(secret: str, body: bytes, header: str) -> None:
        match = SIGNATURE.fullmatch(header)
        if not match:
            raise EventError("missing or invalid webhook signature", 401)
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, match.group(1).lower()):
            raise EventError("webhook signature verification failed", 401)


def _strict_json(body: bytes) -> dict:
    def object_pairs(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    value = json.loads(body.decode("utf-8"), object_pairs_hook=object_pairs)
    if not isinstance(value, dict):
        raise ValueError("webhook payload must be an object")  # noqa: TRY004 - schema value error
    return value
