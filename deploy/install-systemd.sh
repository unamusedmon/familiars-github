#!/usr/bin/env bash
# Run with sudo after registering the GitHub App. No secrets are printed by this script.
set -euo pipefail
umask 077

usage() {
    printf 'Usage: sudo %s APP_ID PEM_PATH OWNER [--start]\n' "$0" >&2
}

fail() {
    printf 'install-systemd: %s\n' "$1" >&2
    exit 1
}

if (( $# < 3 || $# > 4 )); then
    usage
    exit 2
fi
START=0
if (( $# == 4 )); then
    [[ $4 == '--start' ]] || { usage; exit 2; }
    START=1
fi
APP_ID=$1
PEM_SOURCE=$2
OWNER=$3

(( EUID == 0 )) || fail 'run with sudo; the installer needs root'
[[ $APP_ID =~ ^[1-9][0-9]{0,9}$ ]] || fail 'APP_ID must be a positive numeric GitHub App ID'
[[ $OWNER =~ ^[A-Za-z0-9_.-]{1,100}$ ]] || fail 'OWNER must be one GitHub account login'
[[ -f $PEM_SOURCE && ! -L $PEM_SOURCE ]] || fail 'PEM_PATH must be a regular, non-symlink file'
grep -q -- 'PRIVATE KEY' "$PEM_SOURCE" || fail 'PEM_PATH does not contain a private key'

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(dirname "$SCRIPT_DIR")
[[ -f $REPO_ROOT/pyproject.toml && -f $REPO_ROOT/requirements/core.txt ]] || \
    fail 'run the installer from the Familiars GitHub repository'

ENV_FILE=/etc/familiars-github.env
PEM_DEST=/etc/familiars/github-app.pem
UNIT_DEST=/etc/systemd/system/familiars-github.service
VENV=/opt/familiars-github
DATA_DIR=/var/lib/familiars-github
[[ ! -L $ENV_FILE && ! -L $PEM_DEST && ! -L $UNIT_DEST ]] || \
    fail 'refusing to replace a symlink at a system configuration path'

for command in python3 install systemctl getent; do
    command -v "$command" >/dev/null || fail "required command not found: $command"
done

if ! getent group familiars >/dev/null; then
    groupadd --system familiars
fi
if ! id familiars >/dev/null 2>&1; then
    NOLOGIN=$(command -v nologin)
    useradd --system --gid familiars --home-dir "$DATA_DIR" --shell "$NOLOGIN" familiars
fi
[[ $(id -gn familiars) == familiars ]] || fail 'the existing familiars user has the wrong primary group'

install -d -o familiars -g familiars -m 0700 "$DATA_DIR"
install -d -o root -g familiars -m 0750 /etc/familiars
if [[ ! -x $VENV/bin/python ]]; then
    python3 -m venv "$VENV"
fi
if ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
    "$VENV/bin/python" -m ensurepip --upgrade
fi
PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV/bin/python" -m pip install -r "$REPO_ROOT/requirements/core.txt"
PIP_DISABLE_PIP_VERSION_CHECK=1 "$VENV/bin/python" -m pip install "$REPO_ROOT"

if [[ ! -e $ENV_FILE ]]; then
    if [[ -f $REPO_ROOT/.env && ! -L $REPO_ROOT/.env ]]; then
        install -o root -g root -m 0600 "$REPO_ROOT/.env" "$ENV_FILE"
    else
        WEBHOOK_SECRET=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
        MARKER_SECRET=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
        install -o root -g root -m 0600 /dev/null "$ENV_FILE"
        cat >> "$ENV_FILE" <<EOF
FAMILIARS_GITHUB_APP_ID=
FAMILIARS_GITHUB_OWNER=$OWNER
FAMILIARS_GITHUB_WEBHOOK_SECRET=$WEBHOOK_SECRET
FAMILIARS_GITHUB_MARKER_SECRET=$MARKER_SECRET
FAMILIARS_GITHUB_PRIVATE_KEY_FILE=$PEM_DEST
FAMILIARS_DATA_DIR=$DATA_DIR
FAMILIARS_GITHUB_HOST=127.0.0.1
FAMILIARS_GITHUB_PORT=8080
FAMILIARS_GITHUB_MODE=advisory
FAMILIARS_PRESENTATION_ENABLED=false
EOF
    fi
elif [[ ! -f $ENV_FILE ]]; then
    fail "$ENV_FILE exists but is not a regular file"
fi
chown root:root "$ENV_FILE"
chmod 0600 "$ENV_FILE"

set_env() {
    local key=$1 value=$2
    if grep -q "^${key}=" "$ENV_FILE"; then
        sed -i "s|^${key}=.*|${key}=${value}|" "$ENV_FILE"
    else
        printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
    fi
}
set_env FAMILIARS_GITHUB_APP_ID "$APP_ID"
set_env FAMILIARS_GITHUB_OWNER "$OWNER"
set_env FAMILIARS_GITHUB_PRIVATE_KEY_FILE "$PEM_DEST"

if [[ -e $PEM_DEST && $PEM_SOURCE -ef $PEM_DEST ]]; then
    chown root:familiars "$PEM_DEST"
    chmod 0640 "$PEM_DEST"
else
    install -o root -g familiars -m 0640 "$PEM_SOURCE" "$PEM_DEST"
fi

# Validate the same Settings object used by the service, without printing environment values.
"$VENV/bin/python" - "$ENV_FILE" <<'PY'
import os
from pathlib import Path
import sys

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from familiars_github.settings import Settings, load_familiars_config

values = {}
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    if not line or line.lstrip().startswith("#"):
        continue
    key, separator, value = line.partition("=")
    if separator and key:
        values[key] = value
os.environ.update(values)
settings = Settings.from_env(values)
load_familiars_config(settings)
key = serialization.load_pem_private_key(settings.private_key_pem.encode(), password=None)
if not isinstance(key, rsa.RSAPrivateKey):
    raise ValueError("GitHub App private key must be RSA")
print(f"configuration and RSA key valid for GitHub owner {settings.owner}")
PY

install -o root -g root -m 0644 "$SCRIPT_DIR/familiars-github.service" "$UNIT_DEST"
systemd-analyze verify "$UNIT_DEST"
systemctl daemon-reload

if (( START )); then
    systemctl enable familiars-github
    if systemctl is-active --quiet familiars-github; then
        systemctl restart familiars-github
    else
        systemctl start familiars-github
    fi
    if ! "$VENV/bin/python" - <<'PY'
import time
import urllib.request

for _ in range(15):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=2) as response:
            if response.status == 200:
                print("Familiars service is healthy on loopback")
                break
    except Exception:
        pass
    time.sleep(1)
else:
    raise SystemExit("service did not become healthy on loopback")
PY
    then
        systemctl status familiars-github --no-pager || true
        journalctl -u familiars-github -n 50 --no-pager || true
        fail 'service startup or health check failed'
    fi
else
    if systemctl is-active --quiet familiars-github; then
        printf 'Installed; the running service was not restarted. To load this version, run:\n'
        printf '  sudo systemctl restart familiars-github\n'
    else
        printf 'Installed without starting. After configuring HTTPS, run:\n'
        printf '  sudo systemctl enable --now familiars-github\n'
    fi
fi
