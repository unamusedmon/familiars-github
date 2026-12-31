"""Environment-only secrets and GitHub App service configuration."""

from __future__ import annotations

import os
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from familiars import config as familiar_config
from familiars.store import data_dir as familiar_data_dir

from familiars_portable.presentation import PresentationConfig

OWNER = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
MODES = ("", "advisory", "gate", "enforcement", "manual")


class SettingsError(RuntimeError):
    pass


@dataclass
class Settings:
    app_id: int
    owner: str
    webhook_secret: str = field(repr=False)
    private_key_pem: str = field(repr=False)
    marker_secret: str = field(repr=False, default="")
    data_dir: Path = Path("/var/lib/familiars-github")
    config_cwd: str = "/"
    mode: str = ""
    api_url: str = "https://api.github.com"
    host: str = "127.0.0.1"
    port: int = 8080
    webhook_path: str = "/webhooks/github"
    max_body_bytes: int = 1_000_000
    max_attempts: int = 5
    worker_poll: float = 1.0
    presentation: PresentationConfig = field(default_factory=PresentationConfig)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        app_id = _integer(env, "FAMILIARS_GITHUB_APP_ID", 0, 1, 2**31 - 1, required=True)
        owner = env.get("FAMILIARS_GITHUB_OWNER", "").strip()
        if not OWNER.fullmatch(owner):
            raise SettingsError("FAMILIARS_GITHUB_OWNER must be one GitHub account login")
        secret = _secret(
            env, "FAMILIARS_GITHUB_WEBHOOK_SECRET", "FAMILIARS_GITHUB_WEBHOOK_SECRET_FILE",
        )
        if len(secret.encode()) < 16:
            raise SettingsError("webhook secret must contain at least 16 bytes")
        private_key = _secret(
            env, "FAMILIARS_GITHUB_PRIVATE_KEY", "FAMILIARS_GITHUB_PRIVATE_KEY_FILE",
        )
        if "PRIVATE KEY" not in private_key:
            raise SettingsError("GitHub App private key is not a PEM private key")
        marker_secret = _secret(
            env, "FAMILIARS_GITHUB_MARKER_SECRET", "FAMILIARS_GITHUB_MARKER_SECRET_FILE",
        )
        if len(marker_secret.encode()) < 16:
            raise SettingsError("marker secret must contain at least 16 bytes")
        mode = env.get("FAMILIARS_GITHUB_MODE", "advisory").strip().lower()
        if mode not in MODES:
            raise SettingsError("FAMILIARS_GITHUB_MODE must be advisory, gate, enforcement, or manual")
        # An explicit default of advisory would override the reused core config. Treat an
        # untouched environment as no override; the core default is already advisory.
        if "FAMILIARS_GITHUB_MODE" not in env:
            mode = ""
        api_url = env.get("FAMILIARS_GITHUB_API_URL", "https://api.github.com").rstrip("/")
        _validate_api_url(api_url)
        webhook_path = env.get("FAMILIARS_GITHUB_WEBHOOK_PATH", "/webhooks/github")
        if not webhook_path.startswith("/") or ".." in webhook_path or "?" in webhook_path:
            raise SettingsError("invalid webhook path")
        return cls(
            app_id=app_id, owner=owner, webhook_secret=secret, private_key_pem=private_key,
            marker_secret=marker_secret,
            data_dir=Path(env.get("FAMILIARS_DATA_DIR", str(familiar_data_dir()))),
            config_cwd=env.get("FAMILIARS_GITHUB_CONFIG_CWD", "/"),
            mode=mode, api_url=api_url,
            host=env.get("FAMILIARS_GITHUB_HOST", "127.0.0.1"),
            port=_integer(env, "FAMILIARS_GITHUB_PORT", 8080, 1, 65535),
            webhook_path=webhook_path,
            max_body_bytes=_integer(
                env, "FAMILIARS_GITHUB_MAX_BODY_BYTES", 1_000_000, 4096, 10_000_000,
            ),
            max_attempts=_integer(env, "FAMILIARS_GITHUB_MAX_ATTEMPTS", 5, 1, 20),
            worker_poll=_number(env, "FAMILIARS_GITHUB_WORKER_POLL", 1.0, 0.1, 30.0),
            presentation=PresentationConfig.from_env(env),
        )


def _secret(env: Mapping[str, str], value_name: str, file_name: str) -> str:
    value = env.get(value_name, "")
    path = env.get(file_name, "").strip()
    if value and path:
        raise SettingsError(f"set only one of {value_name} and {file_name}")
    if path:
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.read(65_537)
        except OSError as exc:
            raise SettingsError(f"could not read {file_name}") from exc
        if len(value.encode()) > 65_536:
            raise SettingsError(f"{file_name} is too large")
        value = value.rstrip("\r\n")
    if not value:
        raise SettingsError(f"missing {value_name} or {file_name}")
    if value_name.endswith("PRIVATE_KEY") and "\\n" in value and "\n" not in value:
        value = value.replace("\\n", "\n")
    return value.strip() + "\n" if value_name.endswith("PRIVATE_KEY") else value


def _integer(
    env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int,
    required: bool = False,
) -> int:
    raw = env.get(name)
    if required and not raw:
        raise SettingsError(f"missing {name}")
    try:
        value = int(raw if raw is not None else str(default))
    except ValueError as exc:
        raise SettingsError(f"invalid {name}") from exc
    if not minimum <= value <= maximum:
        raise SettingsError(f"invalid {name}")
    return value


def _number(
    env: Mapping[str, str], name: str, default: float, minimum: float, maximum: float,
) -> float:
    try:
        value = float(env.get(name, str(default)))
    except ValueError as exc:
        raise SettingsError(f"invalid {name}") from exc
    if not minimum <= value <= maximum:
        raise SettingsError(f"invalid {name}")
    return value


def _validate_api_url(value: str) -> None:
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme not in ("https", "http") or not parsed.hostname
        or parsed.username or parsed.password or parsed.query or parsed.fragment
    ):
        raise SettingsError("invalid GitHub API URL")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise SettingsError("remote GitHub API URLs require https")


def load_familiars_config(settings: Settings) -> familiar_config.Config:
    """Reuse user configuration without silently weakening security-relevant settings."""
    if os.environ.get("FAMILIARS_CONFIG") and not familiar_config.config_path().is_file():
        raise SettingsError("configured Familiars config file does not exist")
    cfg = familiar_config.load(cwd=settings.config_cwd)
    if cfg.problems:
        raise SettingsError("invalid Familiars config: " + "; ".join(cfg.problems)[:500])
    if settings.mode:
        cfg.mode = "gate" if settings.mode == "enforcement" else settings.mode
    cfg.llm.enabled = False
    return cfg
