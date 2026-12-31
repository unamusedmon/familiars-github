from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_default_deployments_do_not_require_an_optional_config_file():
    for relative in (
        "Dockerfile", "compose.yaml", "deploy/familiars-github.service",
        "deploy/environment.example",
    ):
        assert "FAMILIARS_CONFIG" not in (ROOT / relative).read_text(), relative


def test_environment_examples_require_an_independent_marker_secret():
    for relative in (".env.example", "deploy/environment.example"):
        text = (ROOT / relative).read_text()
        assert "FAMILIARS_GITHUB_MARKER_SECRET=" in text
        assert "FAMILIARS_GITHUB_MARKER_SECRET=replace-with-a-second" in text


def test_core_dependency_uses_an_immutable_git_revision():
    lines = (ROOT / "requirements/core.txt").read_text().splitlines()
    requirements = [line for line in lines if line and not line.startswith("#")]
    assert len(requirements) == 1
    assert re.fullmatch(
        r"morg @ git\+https://github\.com/unamusedmon/morg\.git@[0-9a-f]{40}",
        requirements[0],
    )


def test_systemd_installer_has_valid_syntax_and_opt_in_start():
    installer = ROOT / "deploy/install-systemd.sh"
    subprocess.run(["bash", "-n", str(installer)], check=True, capture_output=True)
    result = subprocess.run([str(installer)], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "Usage:" in result.stderr and "--start" in result.stderr
    text = installer.read_text()
    assert "START=0" in text and "if (( START )); then" in text
    assert 'cat "$ENV_FILE"' not in text
