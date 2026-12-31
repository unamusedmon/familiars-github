from __future__ import annotations

import base64
import json
from datetime import datetime, timezone

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from familiars_github.auth import GitHubAuth


@pytest.fixture(scope="module")
def private_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return key, pem


def decode(segment):
    return json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))


def test_app_jwt_is_rs256_with_bounded_lifetime_and_valid_signature(private_key):
    key, pem = private_key
    now = [1_700_000_000.0]

    class Transport:
        def request(self, *args, **kwargs):
            raise AssertionError("not needed")

    auth = GitHubAuth(123, pem, Transport(), clock=lambda: now[0])
    token = auth.app_jwt()
    header, payload, signature = token.split(".")
    assert decode(header) == {"alg": "RS256", "typ": "JWT"}
    claims = decode(payload)
    assert claims["iss"] == "123"
    assert claims["iat"] == int(now[0]) - 60
    assert claims["exp"] - claims["iat"] == 600
    key.public_key().verify(
        base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4)),
        f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256(),
    )


def test_installation_tokens_are_scoped_cached_and_refreshed(private_key):
    _, pem = private_key
    now = [1_700_000_000.0]

    class Transport:
        def __init__(self):
            self.calls = []

        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            installation = url.rsplit("/", 2)[-2]
            expiry = datetime.fromtimestamp(now[0] + 3600, timezone.utc).isoformat()
            return {"token": f"token-for-{installation}", "expires_at": expiry}

    transport = Transport()
    auth = GitHubAuth(123, pem, transport, clock=lambda: now[0])
    assert auth.installation_token("99") == "token-for-99"
    assert auth.installation_token("99") == "token-for-99"
    assert auth.installation_token("100") == "token-for-100"
    assert len(transport.calls) == 2
    assert transport.calls[0][0] == "POST"
    assert "/app/installations/99/access_tokens" in transport.calls[0][1]
    assert transport.calls[0][2]["body"] == {}

    now[0] += 3301  # one second beyond the five-minute early-refresh window
    assert auth.installation_token("99") == "token-for-99"
    assert len(transport.calls) == 3
    with pytest.raises(ValueError):
        auth.installation_token("../other")
    assert len(transport.calls) == 3


def test_app_bot_login_is_resolved_from_app_metadata_and_cached(private_key):
    _, pem = private_key

    class Transport:
        def __init__(self):
            self.calls = []

        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return {"slug": "familiars-test"}

    transport = Transport()
    auth = GitHubAuth(123, pem, transport)
    assert auth.app_bot_login() == "familiars-test[bot]"
    assert auth.app_bot_login() == "familiars-test[bot]"
    assert len(transport.calls) == 1
    method, url, kwargs = transport.calls[0]
    assert method == "GET" and url.endswith("/app")
    assert len(kwargs["token"].split(".")) == 3
