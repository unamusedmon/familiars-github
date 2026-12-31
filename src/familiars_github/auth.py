"""GitHub App RS256 JWTs and cached, installation-scoped access tokens."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from datetime import datetime, timezone

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .transport import Transport, TransportError


def _segment(value: dict) -> str:
    raw = json.dumps(value, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class GitHubAuth:
    def __init__(
        self, app_id: int, private_key_pem: str, transport: Transport,
        api_url: str = "https://api.github.com", clock=time.time,
    ):
        self.app_id = app_id
        self.transport = transport
        self.api_url = api_url.rstrip("/")
        self.clock = clock
        key = serialization.load_pem_private_key(
            private_key_pem.encode(), password=None,
        )
        if not isinstance(key, rsa.RSAPrivateKey):
            raise TypeError("GitHub App private key must be RSA")
        self.key = key
        self._tokens: dict[str, tuple[str, float]] = {}
        self._bot_login: str | None = None
        self._lock = threading.Lock()

    def app_jwt(self) -> str:
        now = int(self.clock())
        header = _segment({"alg": "RS256", "typ": "JWT"})
        payload = _segment({"iat": now - 60, "exp": now + 9 * 60, "iss": str(self.app_id)})
        signing_input = f"{header}.{payload}".encode()
        signature = self.key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        encoded = base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
        return f"{header}.{payload}.{encoded}"

    def app_bot_login(self) -> str:
        """Resolve and cache this App's bot login for comment authorship checks."""
        with self._lock:
            if self._bot_login:
                return self._bot_login
            response = self.transport.request(
                "GET", f"{self.api_url}/app", token=self.app_jwt(), timeout=20.0,
            )
            slug = response.get("slug") if isinstance(response, dict) else None
            if (
                not isinstance(slug, str) or len(slug) > 100
                or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug)
            ):
                raise TransportError(0, "invalid GitHub App metadata")
            self._bot_login = f"{slug}[bot]"
            return self._bot_login

    def installation_token(self, installation_id: str) -> str:
        if not installation_id.isdigit() or not 1 <= len(installation_id) <= 20:
            raise ValueError("invalid installation id")
        with self._lock:
            cached = self._tokens.get(installation_id)
            if cached and self.clock() < cached[1]:
                return cached[0]
            response = self.transport.request(
                "POST",
                f"{self.api_url}/app/installations/{installation_id}/access_tokens",
                token=self.app_jwt(), body={}, timeout=20.0,
            )
            if not isinstance(response, dict):
                raise TransportError(0, "invalid installation token response")
            token = response.get("token")
            expires_at = response.get("expires_at")
            if not isinstance(token, str) or not isinstance(expires_at, str):
                raise TransportError(0, "invalid installation token response")
            try:
                parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                expiry = parsed.timestamp() - 300
            except ValueError as exc:
                raise TransportError(0, "invalid installation token expiry") from exc
            self._tokens[installation_id] = (token, expiry)
            return token
