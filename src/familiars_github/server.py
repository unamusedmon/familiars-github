"""HTTP ingress, persistent worker, and command-line entry point."""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sqlite3
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from familiars.render import clean
from familiars.store import Store

from familiars_portable.engine import ReviewEngine
from familiars_portable.presentation import OpenAIPresentationLayer
from familiars_portable.service import ReviewService
from familiars_portable.store import IntegrationStore, StoreLockError

from .adapter import GitHubAdapter
from .api import GitHubClient, HttpGitHubAPI
from .auth import GitHubAuth
from .settings import Settings, SettingsError, load_familiars_config
from .transport import UrllibTransport
from .webhook import WebhookApplication

LOG = logging.getLogger("familiars_github")


class Worker(threading.Thread):
    def __init__(
        self, store: IntegrationStore, service: ReviewService, poll: float, max_attempts: int,
    ):
        super().__init__(name="familiars-worker", daemon=True)
        self.store = store
        self.service = service
        self.poll = poll
        self.max_attempts = max_attempts
        self.stop_event = threading.Event()
        self.last_error: str | None = None
        self.degraded_delivery: tuple[str, str] | None = None

    @property
    def healthy(self) -> bool:
        return self.is_alive() and self.last_error is None

    def run(self) -> None:
        while not self.stop_event.is_set():
            self.recover_interrupted()
            if self.degraded_delivery is not None:
                continue
            try:
                delivery = self.store.claim_next()
            except Exception as exc:  # noqa: BLE001 - fail-open service boundary
                self.last_error = type(exc).__name__
                LOG.error("queue claim failed: %s", type(exc).__name__)
                self.stop_event.wait(self.poll)
                continue
            self.last_error = None
            if not delivery:
                self.stop_event.wait(self.poll)
                continue
            try:
                self.service.process(delivery)
            except Exception as exc:  # noqa: BLE001 - fail-open service boundary
                self._retry(delivery, exc)
            else:
                try:
                    self.store.complete_delivery(delivery["provider"], delivery["delivery_id"])
                except Exception as exc:  # noqa: BLE001 - retry idempotent completion later
                    self.last_error = type(exc).__name__
                    self._retry(delivery, exc)

    def _retry(self, delivery: dict, error: Exception) -> None:
        try:
            status = self.store.retry_delivery(
                delivery["provider"], delivery["delivery_id"],
                type(error).__name__, self.max_attempts,
            )
        except Exception as state_error:  # noqa: BLE001 - keep the worker alive for the next poll
            self.last_error = type(state_error).__name__
            self.degraded_delivery = (delivery["provider"], delivery["delivery_id"])
            LOG.error("delivery retry state failed: %s", type(state_error).__name__)
            self.stop_event.wait(self.poll)
            return
        LOG.warning(
            "delivery %s failed (%s); queue status %s",
            delivery["delivery_id"], type(error).__name__, status,
        )

    def recover_interrupted(self) -> None:
        if self.degraded_delivery is None:
            return
        provider, delivery_id = self.degraded_delivery
        try:
            status = self.store.recover_running_delivery(
                provider, delivery_id, self.max_attempts,
            )
        except Exception as exc:  # noqa: BLE001 - remain degraded until recovery succeeds
            self.last_error = type(exc).__name__
            LOG.error("delivery recovery failed: %s", type(exc).__name__)
            self.stop_event.wait(self.poll)
            return
        self.degraded_delivery = None
        self.last_error = None
        if status == "failed":
            LOG.error("delivery %s exhausted attempts during recovery", delivery_id)

    def stop(self) -> None:
        self.stop_event.set()


class WebhookHandler(BaseHTTPRequestHandler):
    application: WebhookApplication
    settings: Settings
    store: IntegrationStore
    worker: Worker | None = None
    server_version = "familiars-github"
    sys_version = ""
    timeout = 30

    def version_string(self) -> str:
        return "familiars-github"

    def log_message(self, fmt: str, *args) -> None:
        # Do not log request targets, headers, or bodies; they may contain sensitive query data.
        LOG.debug("http request")

    def do_GET(self) -> None:
        if urllib.parse.urlsplit(self.path).path == "/health":
            try:
                stats = self.store.stats()
            except Exception:  # noqa: BLE001 - report every health-store failure as unavailable
                self._json(503, {"status": "unavailable"})
                return
            if self.worker is None:
                healthy, worker_status = True, "not-configured"
            else:
                healthy = self.worker.healthy
                worker_status = "running" if healthy else (
                    "stopped" if not self.worker.is_alive() else "degraded"
                )
            self._json(
                200 if healthy else 503,
                {
                    "status": "ok" if healthy else "degraded",
                    "worker": worker_status,
                    "queue": stats,
                },
            )
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if urllib.parse.urlsplit(self.path).path != self.settings.webhook_path:
            self._json(404, {"error": "not found"})
            return
        if self.headers.get("Transfer-Encoding"):
            self._json(400, {"error": "content length required"})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._json(411, {"error": "content length required"})
            return
        if length < 0:
            self._json(400, {"error": "invalid content length"})
            return
        if length > self.settings.max_body_bytes:
            self._json(413, {"error": "webhook body too large"})
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self._json(400, {"error": "incomplete request body"})
            return
        try:
            status, payload = self.application.handle(dict(self.headers.items()), body)
        except Exception as exc:  # noqa: BLE001 - fail-open service boundary
            LOG.error("webhook enqueue failed: %s", type(exc).__name__)
            self._json(500, {"error": "could not enqueue webhook"})
            return
        self._json(status, payload)

    def _json(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.close_connection = True


def build_application(settings: Settings, store: IntegrationStore) -> tuple[ReviewService, WebhookApplication]:
    transport = UrllibTransport()
    auth = GitHubAuth(
        settings.app_id, settings.private_key_pem, transport, settings.api_url,
    )
    client = GitHubClient(transport, auth, settings.api_url)
    if len(settings.marker_secret.encode()) < 16:
        raise SettingsError("an independent marker secret is required")
    adapter = GitHubAdapter(
        HttpGitHubAPI(client), app_id=settings.app_id,
        marker_secret=settings.marker_secret,
    )
    presenter = OpenAIPresentationLayer(settings.presentation)
    engine = ReviewEngine(presenter)
    service = ReviewService(
        store, adapter, engine, lambda: load_familiars_config(settings),
        legacy_store_factory=lambda: Store(settings.data_dir),
        max_attempts=settings.max_attempts,
    )
    application = WebhookApplication(
        store, settings.webhook_secret, settings.owner, settings.max_body_bytes,
    )
    return service, application


def create_http_server(
    settings: Settings, application: WebhookApplication, store: IntegrationStore,
    worker: Worker | None = None,
) -> ThreadingHTTPServer:
    handler = type(
        "ConfiguredWebhookHandler", (WebhookHandler,),
        {"application": application, "settings": settings, "store": store, "worker": worker},
    )
    server = ThreadingHTTPServer((settings.host, settings.port), handler)
    server.daemon_threads = True
    return server


def serve(settings: Settings) -> int:
    load_familiars_config(settings)  # Fail before opening a listener on invalid security config.
    store = IntegrationStore(settings.data_dir)
    service = None
    worker = None
    httpd = None
    try:
        store.acquire_instance_lock()
        store.recover_in_progress()
        service, application = build_application(settings, store)
        worker = Worker(store, service, settings.worker_poll, settings.max_attempts)
        httpd = create_http_server(settings, application, store, worker)

        def request_shutdown(*_) -> None:
            threading.Thread(target=httpd.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, request_shutdown)
        signal.signal(signal.SIGINT, request_shutdown)
        worker.start()
        LOG.info(
            "listening on %s:%s for GitHub account %s",
            settings.host, settings.port, settings.owner,
        )
        LOG.info("Morg opens one eye. Morg is watching. Morg has opinions.")
        httpd.serve_forever()
    finally:
        if worker is not None:
            worker.stop()
            if worker.ident is not None:
                worker.join(timeout=5)
        if httpd is not None:
            httpd.server_close()
        if service is not None:
            service.engine.close()
        store.close()
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="familiars-github")
    groups = root.add_subparsers(dest="command", required=True)
    groups.add_parser("serve", help="run webhook ingress and the persistent worker")
    history = groups.add_parser("history", help="show author-specific finding history")
    history.add_argument("--author-key", default="")
    history.add_argument("--limit", type=int, default=50)
    history.add_argument("--json", action="store_true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        if args.command == "serve":
            return serve(Settings.from_env())
        # History is a read-only command: it must never create the data directory or database.
        store = IntegrationStore(create=False)
        rows = store.history(args.author_key, args.limit)
        if args.json:
            print(json.dumps(rows, indent=2))
        elif not rows:
            print("Morg finds no history here. Morg remembers nothing — yet.")
        else:
            for row in rows:
                print(
                    f"{row['created_at'][:10]} {row['author_login']} "
                    f"{row['repository_label']} {row['revision'][:8]} "
                    f"{row['lens']}/{row['rule']} [{row['severity']}/{row['confidence']}]"
                )
        return 0
    except (SettingsError, StoreLockError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        print(f"familiars-github: {clean(str(exc))}", file=sys.stderr)
        return 2
