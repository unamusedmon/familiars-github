"""Optional, constrained LLM presentation for existing deterministic findings.

Random in-memory IDs, character, rule, confidence, and core messages are the only finding data
sent. Providers select finite templates; arbitrary wording never crosses the engine boundary.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, cast

from familiars import checks, llm
from familiars.render import clean

DEFAULT_BASE_URL = "https://api.chub.ai/v1"
MAX_RESPONSE_BYTES = 1_000_000
MAX_PROMPT_BYTES = 32_000
MAX_PRESENTATION_CHARS = 500
MAX_FINDINGS_PER_CHARACTER = 50
MAX_OUTSTANDING_REQUESTS = 2

TEMPLATES = {
    "morg": {
        "question": "Morg considers {rule}. Morg asks about the deterministic evidence: {message}",
        "statement": "Morg notes {rule}. The deterministic evidence remains: {message}",
    },
    "zahra": {
        "question": "Could we look at {rule} together? The deterministic note says: {message}",
        "note": "A gentle note about {rule}: {message}",
    },
}

PRESENTATION_RULES = """
You are presenting deterministic Familiars findings, not performing a review.
Return JSON only: {"presentations":[{"finding_id":"...","template":"..."}]}.
Use each supplied finding_id at most once and select only an allowed template. Never output custom
text. Do not create IDs or findings or add defects, facts, recommendations, severity, scores, or
merge decisions. Never claim to have read source code or a diff. If unsure, use "core" or return
an empty presentations list.
""".strip()


def _default_prompt(lens: str) -> str:
    return cast(str, llm.PERSONAS[lens])


@dataclass
class CharacterPresentation:
    model: str = ""
    prompt: str = ""
    max_tokens: int = 350
    timeout: float = 10.0
    api_key_env: str = "FAMILIARS_LLM_API_KEY"


@dataclass
class PresentationConfig:
    enabled: bool = False
    base_url: str = DEFAULT_BASE_URL
    json_mode: bool = True
    morg: CharacterPresentation = field(
        default_factory=lambda: CharacterPresentation(
            prompt=_default_prompt("morg"), api_key_env="FAMILIARS_LLM_MORG_API_KEY",
        )
    )
    zahra: CharacterPresentation = field(
        default_factory=lambda: CharacterPresentation(
            prompt=_default_prompt("zahra"), api_key_env="FAMILIARS_LLM_ZAHRA_API_KEY",
        )
    )
    problems: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> PresentationConfig:
        env = os.environ if environ is None else environ
        cfg = cls()
        cfg.enabled = _boolean(env, "FAMILIARS_PRESENTATION_ENABLED", cfg.enabled, cfg.problems)
        cfg.base_url = env.get("FAMILIARS_LLM_BASE_URL", cfg.base_url).strip()
        cfg.json_mode = _boolean(env, "FAMILIARS_LLM_JSON_MODE", cfg.json_mode, cfg.problems)
        for lens in ("morg", "zahra"):
            character = getattr(cfg, lens)
            prefix = f"FAMILIARS_LLM_{lens.upper()}"
            character.model = env.get(f"{prefix}_MODEL", "").strip()
            character.max_tokens = _integer(
                env, f"{prefix}_MAX_TOKENS", character.max_tokens, 16, 2048, cfg.problems,
            )
            character.timeout = _number(
                env, f"{prefix}_TIMEOUT", character.timeout, 0.1, 60.0, cfg.problems,
            )
            prompt = env.get(f"{prefix}_PROMPT", "").strip()
            prompt_file = env.get(f"{prefix}_PROMPT_FILE", "").strip()
            if prompt and prompt_file:
                cfg.problems.append(f"{lens} prompt and prompt file both set; using file")
            if prompt_file:
                try:
                    with open(prompt_file, encoding="utf-8") as handle:
                        prompt = handle.read(MAX_PROMPT_BYTES + 1)
                    if len(prompt.encode()) > MAX_PROMPT_BYTES:
                        raise ValueError("prompt too large")
                except (OSError, ValueError):
                    cfg.problems.append(f"could not read {lens} prompt file; using default")
                    prompt = ""
            if prompt:
                if len(prompt.encode()) > MAX_PROMPT_BYTES:
                    cfg.problems.append(f"{lens} prompt too large; using default")
                else:
                    character.prompt = prompt
        return cfg

    def character(self, lens: str) -> CharacterPresentation:
        if lens not in ("morg", "zahra"):
            raise ValueError("unknown character")
        return cast(CharacterPresentation, getattr(self, lens))


def _boolean(
    env: Mapping[str, str], name: str, default: bool, problems: list[str],
) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    problems.append(f"invalid {name}; using default")
    return default


def _integer(
    env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int,
    problems: list[str],
) -> int:
    try:
        value = int(env.get(name, str(default)))
        if not minimum <= value <= maximum:
            raise ValueError
        return value
    except ValueError:
        problems.append(f"invalid {name}; using default")
        return default


def _number(
    env: Mapping[str, str], name: str, default: float, minimum: float, maximum: float,
    problems: list[str],
) -> float:
    try:
        value = float(env.get(name, str(default)))
        if not minimum <= value <= maximum:
            raise ValueError
        return value
    except ValueError:
        problems.append(f"invalid {name}; using default")
        return default


@dataclass(frozen=True)
class PresentationItem:
    finding_id: str  # Cryptographically random per review; never a hash of finding contents.
    character: str
    rule: str
    confidence: str
    core_message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "finding_id": self.finding_id,
            "character": self.character,
            "rule": self.rule,
            "confidence": self.confidence,
            "core_message": self.core_message,
        }


@dataclass
class PresentationResult:
    replacements: dict[str, str] = field(default_factory=dict)  # Fixed template renderings only.
    notice: str = ""


class Presenter(Protocol):
    def present(self, items: tuple[PresentationItem, ...]) -> PresentationResult:
        ...


class Unavailable(RuntimeError):
    pass


Transport = Callable[[str, dict, str, float], dict]


def render_presentation(lens: str, rule: str, message: str, template: str) -> str:
    """Render a finite template; invalid/unsafe output degrades to the core message."""
    if template == "core":
        return message
    try:
        text = TEMPLATES[lens][template].format(rule=rule, message=message)
    except KeyError:
        return message
    if (
        clean(text) != text or len(text) > MAX_PRESENTATION_CHARS
        or "<!--" in text or checks.has_secret(text)
    ):
        return message
    return text


class OpenAIPresentationLayer:
    """OpenAI-compatible client with constrained output and bounded outstanding calls."""

    def __init__(
        self, config: PresentationConfig, transport: Transport | None = None,
        environ: Mapping[str, str] | None = None,
    ):
        self.config = config
        self.transport = transport or _post
        self.environ = os.environ if environ is None else environ
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._executor_lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(MAX_OUTSTANDING_REQUESTS)
        self._closed = False

    def present(self, items: tuple[PresentationItem, ...]) -> PresentationResult:
        if not self.config.enabled or not items:
            return PresentationResult()
        if self.config.problems:
            return PresentationResult(
                notice="Presentation configuration invalid; deterministic wording used"
            )
        replacements: dict[str, str] = {}
        notices: list[str] = []
        for lens in ("morg", "zahra"):
            own = [item for item in items if item.character == lens]
            if not own:
                continue
            try:
                replaced, complete = self._present_character(lens, own)
                replacements.update(replaced)
                if not complete:
                    notices.append(f"{lens.title()} presentation was incomplete; fallback used")
            except Exception:  # noqa: BLE001 - provider failure requires deterministic fallback
                notices.append(f"{lens.title()} presentation unavailable; deterministic wording used")
        return PresentationResult(replacements, "; ".join(notices))

    def _present_character(
        self, lens: str, items: list[PresentationItem],
    ) -> tuple[dict[str, str], bool]:
        character = self.config.character(lens)
        api_key = self.environ.get(character.api_key_env) or self.environ.get(
            "FAMILIARS_LLM_API_KEY"
        )
        if not character.model or not api_key:
            raise Unavailable("model or credential missing")
        url = _endpoint(self.config.base_url)
        selected = items[:MAX_FINDINGS_PER_CHARACTER]
        allowed = ["core", *TEMPLATES[lens]]
        payload: dict = {
            "model": character.model,
            "messages": [
                {"role": "system", "content": f"{character.prompt}\n\n{PRESENTATION_RULES}"},
                {"role": "user", "content": json.dumps({
                    "task": "Select one allowed template for each existing deterministic finding.",
                    "allowed_templates": allowed,
                    "findings": [item.to_dict() for item in selected],
                }, sort_keys=True)},
            ],
            "max_tokens": character.max_tokens,
            "temperature": 0,
        }
        if self.config.json_mode:
            payload["response_format"] = {"type": "json_object"}
        response = self._request(url, payload, api_key, character.timeout)
        replacements = _parse_response(response, selected, lens)
        # Findings beyond the provider cap also make this incomplete and trigger a notice.
        return replacements, len(replacements) == len(items)

    def _request(self, url: str, payload: dict, api_key: str, timeout: float) -> dict:
        if self._closed or not self._slots.acquire(blocking=False):
            raise Unavailable("provider busy or closed")
        try:
            with self._executor_lock:
                if self._closed:
                    raise Unavailable("provider closed")
                if self._executor is None:
                    self._executor = concurrent.futures.ThreadPoolExecutor(
                        max_workers=MAX_OUTSTANDING_REQUESTS,
                        thread_name_prefix="familiars-presentation",
                    )
                future = self._executor.submit(self.transport, url, payload, api_key, timeout)
        except Unavailable:
            self._slots.release()
            raise
        except RuntimeError as exc:
            self._slots.release()
            raise Unavailable("executor unavailable") from exc
        # A timed-out running call retains its slot until it actually finishes. This bounds
        # background work instead of accumulating one uncancelled thread per review.
        future.add_done_callback(lambda _: self._slots.release())
        try:
            value = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise Unavailable("timeout") from exc
        except Exception as exc:
            raise Unavailable(type(exc).__name__) from exc
        if not isinstance(value, dict):
            raise Unavailable("invalid response")
        return value

    def close(self) -> None:
        with self._executor_lock:
            self._closed = True
            executor, self._executor = self._executor, None
        if executor:
            executor.shutdown(wait=False, cancel_futures=True)


def _endpoint(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url.strip())
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise Unavailable("invalid endpoint")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise Unavailable("invalid endpoint")
    if parsed.scheme == "http":
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            local = parsed.hostname == "localhost"
        if not local:
            raise Unavailable("remote endpoint requires https")
    base = base_url.rstrip("/")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def _parse_response(
    response: dict, items: list[PresentationItem], lens: str,
) -> dict[str, str]:
    try:
        choice = response["choices"][0]
        content = choice["message"]["content"]
        data = json.loads(content) if isinstance(content, str) else content
        presentations = data["presentations"]
        if not isinstance(presentations, list):
            raise TypeError
    except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise Unavailable("invalid presentation response") from exc
    expected = {item.finding_id: item for item in items}
    allowed = {"core", *TEMPLATES[lens]}
    replacements: dict[str, str] = {}
    for presentation in presentations:
        if not isinstance(presentation, dict):
            continue
        finding_id = presentation.get("finding_id")
        template = presentation.get("template")
        # Unknown IDs, arbitrary text, and unknown templates have no output path.
        if (
            finding_id not in expected or finding_id in replacements
            or not isinstance(template, str) or template not in allowed
        ):
            continue
        item = expected[finding_id]
        replacements[finding_id] = render_presentation(
            lens, item.rule, item.core_message, template,
        )
    return replacements


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _post(url: str, payload: dict, api_key: str, timeout: float) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={
            "Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
            "Accept": "application/json", "User-Agent": "familiars-github/0.1",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise Unavailable(f"http {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Unavailable(type(exc).__name__) from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise Unavailable("response too large")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeDecodeError) as exc:
        raise Unavailable("invalid json") from exc
    if not isinstance(value, dict):
        raise Unavailable("invalid response")
    return value
