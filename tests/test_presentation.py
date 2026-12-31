from __future__ import annotations

import json
import threading
import time

from conftest import make_changes, make_target
from familiars.config import Config
from morg.presentation import PRESENTATION_TEMPLATES

from familiars_portable.engine import ReviewEngine
from familiars_portable.presentation import (
    TEMPLATES,
    OpenAIPresentationLayer,
    PresentationConfig,
    PresentationItem,
    render_presentation,
)


def test_template_catalog_is_the_canonical_shared_object():
    assert TEMPLATES is PRESENTATION_TEMPLATES


def enabled_config():
    cfg = PresentationConfig(enabled=True, base_url="https://api.chub.ai/v1")
    cfg.morg.model = "morg-model"
    cfg.morg.prompt = "Custom Morg prompt"
    cfg.morg.max_tokens = 123
    cfg.morg.timeout = 1.5
    cfg.zahra.model = "zahra-model"
    cfg.zahra.prompt = "Custom Zahra prompt"
    cfg.zahra.max_tokens = 234
    cfg.zahra.timeout = 2.5
    return cfg


def credentials():
    return {
        "FAMILIARS_LLM_MORG_API_KEY": "morg-secret",
        "FAMILIARS_LLM_ZAHRA_API_KEY": "zahra-secret",
    }


def item(identifier="random-id", lens="morg", rule="debug-leftover", message="Core message"):
    return PresentationItem(identifier, lens, rule, "suspected", message)


def template_response(payload, template="question"):
    user = json.loads(payload["messages"][1]["content"])
    return {"choices": [{"message": {"content": json.dumps({
        "presentations": [
            {"finding_id": finding["finding_id"], "template": template}
            for finding in user["findings"]
        ]
    })}}]}


def test_disabled_by_default_and_does_not_call_transport():
    called = False

    def transport(*args):
        nonlocal called
        called = True

    result = OpenAIPresentationLayer(PresentationConfig(), transport).present((item(),))
    assert result.replacements == {}
    assert not called


def test_separate_models_prompts_limits_timeouts_and_minimal_payloads():
    calls = []

    def transport(url, payload, api_key, timeout):
        calls.append((url, payload, api_key, timeout))
        return template_response(payload)

    morg, zahra = item("random-morg"), item("random-zahra", lens="zahra", rule="missing-alt")
    result = OpenAIPresentationLayer(
        enabled_config(), transport, credentials(),
    ).present((morg, zahra))

    assert result.replacements == {
        morg.finding_id: render_presentation("morg", morg.rule, morg.core_message, "question"),
        zahra.finding_id: render_presentation("zahra", zahra.rule, zahra.core_message, "question"),
    }
    assert [call[1]["model"] for call in calls] == ["morg-model", "zahra-model"]
    assert [call[3] for call in calls] == [1.5, 2.5]
    assert [call[1]["max_tokens"] for call in calls] == [123, 234]
    assert calls[0][2] == "morg-secret" and calls[1][2] == "zahra-secret"
    assert "Custom Morg prompt" in calls[0][1]["messages"][0]["content"]
    assert "Custom Zahra prompt" in calls[1][1]["messages"][0]["content"]
    assert all(call[0] == "https://api.chub.ai/v1/chat/completions" for call in calls)
    serialized = json.dumps([call[1] for call in calls])
    assert "private-source.py" not in serialized and "breakpoint()" not in serialized
    assert "morg-secret" not in serialized and "zahra-secret" not in serialized
    for _, payload, _, _ in calls:
        user = json.loads(payload["messages"][1]["content"])
        assert set(user["findings"][0]) == {
            "finding_id", "character", "rule", "confidence", "core_message",
        }
        assert "allowed_templates" in user


def test_unknown_ids_and_arbitrary_text_cannot_create_claims():
    first, second = item("first"), item("second")

    def transport(url, payload, api_key, timeout):
        return {"choices": [{"message": {"content": json.dumps({"presentations": [
            {"finding_id": "first", "template": "question", "severity": "error"},
            {"finding_id": "second", "text": "Invented defect; score 100; merge approved"},
            {"finding_id": "invented", "template": "statement"},
        ]})}}]}

    result = OpenAIPresentationLayer(
        enabled_config(), transport, credentials(),
    ).present((first, second))
    assert result.replacements == {
        "first": render_presentation("morg", first.rule, first.core_message, "question"),
    }


def test_provider_failure_never_prevents_deterministic_review():
    def unavailable(*args):
        raise RuntimeError("provider unavailable")

    presenter = OpenAIPresentationLayer(enabled_config(), unavailable, credentials())
    result = presenter.present((item(),))
    assert result.replacements == {}
    assert "unavailable" in result.notice

    report = ReviewEngine(presenter).evaluate(
        make_target(), make_changes(), Config(mode="gate"), set(),
    )
    assert report.conclusion == "failure"
    assert [finding.message for finding in report.findings] == [
        finding.message for finding in report.core_findings
    ]


def test_missing_credentials_and_insecure_endpoint_fall_back_without_transport():
    called = False

    def transport(*args):
        nonlocal called
        called = True

    missing = OpenAIPresentationLayer(enabled_config(), transport, {})
    assert missing.present((item(),)).replacements == {}
    cfg = enabled_config()
    cfg.base_url = "http://example.com/v1"
    insecure = OpenAIPresentationLayer(cfg, transport, credentials())
    assert insecure.present((item(),)).replacements == {}
    assert not called


def test_invalid_configuration_uses_fallback_without_calling_provider():
    cfg = PresentationConfig.from_env({
        "FAMILIARS_PRESENTATION_ENABLED": "true",
        "FAMILIARS_LLM_MORG_MODEL": "morg-id",
        "FAMILIARS_LLM_MORG_MAX_TOKENS": "not-a-number",
        "FAMILIARS_LLM_MORG_API_KEY": "secret",
    })
    called = False

    def transport(*args):
        nonlocal called
        called = True

    result = OpenAIPresentationLayer(cfg, transport, {}).present((item(),))
    assert result.replacements == {}
    assert "configuration invalid" in result.notice
    assert not called


def test_findings_beyond_cap_have_an_explicit_fallback_notice():
    items = tuple(item(f"id-{number}") for number in range(51))

    def transport(url, payload, api_key, timeout):
        return template_response(payload)

    result = OpenAIPresentationLayer(
        enabled_config(), transport, credentials(),
    ).present(items)
    assert len(result.replacements) == 50
    assert "incomplete" in result.notice


def test_timeouts_bound_outstanding_provider_calls():
    cfg = enabled_config()
    cfg.morg.timeout = 0.05
    lock = threading.Lock()
    active = 0
    maximum = 0
    calls = 0

    def slow_transport(url, payload, api_key, timeout):
        nonlocal active, maximum, calls
        with lock:
            active += 1
            calls += 1
            maximum = max(maximum, active)
        try:
            time.sleep(0.2)
            return template_response(payload, template="core")
        finally:
            with lock:
                active -= 1

    layer = OpenAIPresentationLayer(cfg, slow_transport, credentials())
    results = [layer.present((item(),)) for _ in range(4)]
    assert all(not result.replacements for result in results)
    assert maximum <= 2 and calls <= 2
    time.sleep(0.25)
    layer.close()


def test_environment_configuration_is_separate_and_contains_no_credentials():
    env = {
        "FAMILIARS_PRESENTATION_ENABLED": "true",
        "FAMILIARS_LLM_BASE_URL": "https://api.chub.ai/v1",
        "FAMILIARS_LLM_MORG_MODEL": "morg-id",
        "FAMILIARS_LLM_ZAHRA_MODEL": "zahra-id",
        "FAMILIARS_LLM_MORG_PROMPT": "Morg prompt",
        "FAMILIARS_LLM_ZAHRA_PROMPT": "Zahra prompt",
        "FAMILIARS_LLM_MORG_MAX_TOKENS": "111",
        "FAMILIARS_LLM_ZAHRA_MAX_TOKENS": "222",
        "FAMILIARS_LLM_MORG_TIMEOUT": "3.5",
        "FAMILIARS_LLM_ZAHRA_TIMEOUT": "4.5",
        "FAMILIARS_LLM_MORG_API_KEY": "do-not-store-this",
    }
    cfg = PresentationConfig.from_env(env)
    assert cfg.enabled
    assert cfg.morg.model == "morg-id" and cfg.zahra.model == "zahra-id"
    assert cfg.morg.max_tokens == 111 and cfg.zahra.max_tokens == 222
    assert cfg.morg.timeout == 3.5 and cfg.zahra.timeout == 4.5
    assert "do-not-store-this" not in repr(cfg)
