from __future__ import annotations

import pytest

from familiars_github.settings import Settings, SettingsError, load_familiars_config

PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"


def environment(**overrides):
    env = {
        "FAMILIARS_GITHUB_APP_ID": "123",
        "FAMILIARS_GITHUB_OWNER": "zach",
        "FAMILIARS_GITHUB_WEBHOOK_SECRET": "0123456789abcdef",
        "FAMILIARS_GITHUB_MARKER_SECRET": "independent-marker-secret",
        "FAMILIARS_GITHUB_PRIVATE_KEY": PRIVATE_KEY,
    }
    env.update(overrides)
    return env


def test_defaults_reuse_core_mode_and_disable_presentation():
    settings = Settings.from_env(environment())
    assert settings.mode == ""
    assert settings.host == "127.0.0.1"
    assert settings.api_url == "https://api.github.com"
    assert not settings.presentation.enabled
    assert "0123456789abcdef" not in repr(settings)
    assert PRIVATE_KEY not in repr(settings)


def test_enforcement_maps_to_gate_and_raw_diff_llm_is_forced_off(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text("mode = 'advisory'\n[llm]\nenabled = true\nmodel = 'local'\n")
    monkeypatch.setenv("FAMILIARS_CONFIG", str(config))
    settings = Settings.from_env(environment(FAMILIARS_GITHUB_MODE="enforcement"))
    cfg = load_familiars_config(settings)
    assert cfg.mode == "gate"
    assert not cfg.llm.enabled


def test_independent_marker_secret_is_supported_and_hidden():
    settings = Settings.from_env(environment(
        FAMILIARS_GITHUB_MARKER_SECRET="another-marker-secret",
    ))
    assert settings.marker_secret == "another-marker-secret"
    assert "another-marker-secret" not in repr(settings)


def test_invalid_or_explicitly_missing_core_config_is_rejected(tmp_path, monkeypatch):
    missing = tmp_path / "missing.toml"
    monkeypatch.setenv("FAMILIARS_CONFIG", str(missing))
    settings = Settings.from_env(environment())
    with pytest.raises(SettingsError):
        load_familiars_config(settings)

    missing.write_text("mode = 'not-a-mode'\n")
    with pytest.raises(SettingsError):
        load_familiars_config(settings)


def test_secret_files_are_supported_without_trailing_newline_in_webhook_secret(tmp_path):
    secret_file = tmp_path / "webhook-secret"
    key_file = tmp_path / "app.pem"
    secret_file.write_text("0123456789abcdef\n")
    key_file.write_text(PRIVATE_KEY)
    env = environment()
    del env["FAMILIARS_GITHUB_WEBHOOK_SECRET"]
    del env["FAMILIARS_GITHUB_PRIVATE_KEY"]
    env["FAMILIARS_GITHUB_WEBHOOK_SECRET_FILE"] = str(secret_file)
    env["FAMILIARS_GITHUB_PRIVATE_KEY_FILE"] = str(key_file)
    settings = Settings.from_env(env)
    assert settings.webhook_secret == "0123456789abcdef"
    assert settings.private_key_pem == PRIVATE_KEY


def test_missing_or_ambiguous_secrets_are_rejected(tmp_path):
    with pytest.raises(SettingsError):
        Settings.from_env({})
    with pytest.raises(SettingsError):
        Settings.from_env(environment(
            FAMILIARS_GITHUB_PRIVATE_KEY_FILE=str(tmp_path / "key"),
        ))
    with pytest.raises(SettingsError):
        Settings.from_env(environment(FAMILIARS_GITHUB_WEBHOOK_SECRET="short"))
    missing_marker = environment()
    del missing_marker["FAMILIARS_GITHUB_MARKER_SECRET"]
    with pytest.raises(SettingsError):
        Settings.from_env(missing_marker)
