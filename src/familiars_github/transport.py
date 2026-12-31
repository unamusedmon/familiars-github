"""Minimal JSON transport with no redirects, environment proxies, or unbounded reads."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Protocol

from familiars.render import clean

MAX_RESPONSE_BYTES = 10_000_000


class TransportError(RuntimeError):
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(f"HTTP {status}: {message}" if status else message)


class Transport(Protocol):
    def request(
        self, method: str, url: str, *, token: str = "", body: dict | None = None,
        query: dict | None = None, timeout: float = 20.0,
    ) -> Any:
        ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class UrllibTransport:
    def request(
        self, method: str, url: str, *, token: str = "", body: dict | None = None,
        query: dict | None = None, timeout: float = 20.0,
    ) -> Any:
        if query:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(query, doseq=True)
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "familiars-github/0.1",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
        except urllib.error.HTTPError as exc:
            # Read only a small error object; never include headers or request data.
            try:
                error = json.loads(exc.read(4096))
                message = clean(str(error.get("message", "request failed")))[:200]
            except Exception:  # noqa: BLE001 - sanitize malformed error responses
                message = "request failed"
            raise TransportError(exc.code, message) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransportError(0, type(exc).__name__) from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise TransportError(0, "response too large")
        if status == 204 or not raw:
            return None
        try:
            return json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            raise TransportError(0, "invalid JSON response") from exc
