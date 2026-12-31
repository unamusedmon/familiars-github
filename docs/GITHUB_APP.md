# GitHub App registration, installation, and deployment

These are instructions for **you** to perform after reviewing them. The implementation agent has
not registered or installed an App, changed repository settings, or deployed a service.

> **Zahra:** *taps her foot softly* ...these steps are yours, in your own time. Morg will wait.
> **Morg:** Morg has not done them either. Morg remembers that.

## 1. Prerequisites

- The GitHub account login that will own the installation (or the organization login).
- A public DNS name and HTTPS reverse proxy for the webhook, for example
  `https://review.example.com/webhooks/github`.
- Python 3.10+ or Docker with BuildKit and Compose's `additional_contexts` support.
- The canonical core dependency. Python/systemd installs use `requirements/core.txt`; the offline
  Docker example assumes this repository and `morg` are siblings at the same pinned commit. See
  [CORE_DEPENDENCY.md](CORE_DEPENDENCY.md).
- Permission to manage GitHub App settings, install the App, and administer the account's
  repositories. No OAuth user flow or callback URL is needed.

## 2. Register the GitHub App

On GitHub, open **Settings → Developer settings → GitHub Apps → New GitHub App**. For an
organization, use the organization's **Settings → Developer settings → GitHub Apps** page.

1. Enter a name such as `Zach Familiars` and an optional homepage.
2. Set **Webhook URL** to `https://review.example.com/webhooks/github` (replace the host).
3. Generate a webhook secret locally and save it for the environment:

   ```bash
   openssl rand -hex 32  # webhook secret
   openssl rand -hex 32  # independent marker secret
   ```

   Enter the first value as the app's **Webhook secret**. Save the second as
   `FAMILIARS_GITHUB_MARKER_SECRET`; it signs remote deduplication markers and should remain
   stable across webhook/private-key rotation. Leave SSL verification enabled.
4. Under **Repository permissions**, select only:

   | Permission | Access | Why |
   |---|---|---|
   | **Checks** | Read and write | List the App's check runs and create completed Checks with annotations. |
   | **Contents** | Read | Read compares, commits, patches, and parseable file content. |
   | **Pull requests** | Read and write | Create/list summary and inline PR comments. |
   | **Metadata** | Read | Mandatory repository metadata; GitHub selects this automatically. |

   Leave **Issues**, **Actions**, **Administration**, **Members**, **Webhooks**, and all other
   permissions at **No access**. PR issue-style commentary uses Pull requests write; no Issues
   permission is requested. The App cannot change branch protection or repository settings.
5. Under **Subscribe to events**, select only **Push** and **Pull request**. GitHub's normal ping
   is handled automatically. A normal merge arrives as `pull_request` with `action=closed` and
   `merged=true`; no extra merge permission or event is needed.
6. Set **Where can this GitHub App be installed** to **Only on this account**.
7. Create the App. Record the **App ID** from its General page.
8. Under **Private keys**, select **Generate a private key**. Download the PEM, then protect it:

   ```bash
   chmod 0600 github-app.pem
   ```

   Never commit the PEM or webhook secret. This integration needs no client secret because it
   does not implement OAuth.

## 3. Install on all current and future repositories

Open the new App's **Install App** page and choose the same account.

- Select **All repositories**, not **Only select repositories**. GitHub's all-repositories
  installation automatically includes repositories created later.
- Complete the installation yourself. The service also requires
  `FAMILIARS_GITHUB_OWNER=your-account-login` and rejects deliveries whose repository owner or
  installation account differs.
- There is no repository allowlist or per-repository registration step in the code. A newly
  created repository under that account needs no code or config change.
- If an existing installation was limited to selected repositories, change it to **All
  repositories**. Future repositories are included only with that installation setting.

Installing the App activates its permissions. Review the requested permissions before approving.

## 4. Configuration

Copy `.env.example` to `.env` (local/Docker) or `deploy/environment.example` to
`/etc/familiars-github.env` (systemd), then set:

| Variable | Required / default | Purpose |
|---|---|---|
| `FAMILIARS_GITHUB_APP_ID` | Required | Numeric App ID from the General page. |
| `FAMILIARS_GITHUB_OWNER` | Required | Only this account/organization is accepted. |
| `FAMILIARS_GITHUB_WEBHOOK_SECRET` | Required, or `_FILE` | Must match registration; at least 16 bytes. |
| `FAMILIARS_GITHUB_MARKER_SECRET` | Required, or `_FILE` | Independent HMAC key for remote deduplication. Generate a second random value and keep it stable across credential rotation; there is no webhook-secret fallback. |
| `FAMILIARS_GITHUB_PRIVATE_KEY_FILE` | Required, or direct `_PRIVATE_KEY` | Downloaded RSA PEM; must be readable by the service UID (see deployment sections). |
| `FAMILIARS_DATA_DIR` | Persistent path | Stores `integrations.db` and the existing `experiences.db`. Back it up. |
| `FAMILIARS_CONFIG` | Core default | Optional existing Familiars `config.toml`; no tracked repository file is read. |
| `FAMILIARS_GITHUB_MODE` | Core mode / advisory | `advisory`, `gate`, `enforcement` (alias for gate), or `manual`. Omit to inherit core config. |
| `FAMILIARS_GITHUB_API_URL` | `https://api.github.com` | GitHub Enterprise API origin; remote HTTP is refused. |
| `FAMILIARS_GITHUB_HOST` | `127.0.0.1` | Docker overrides to `0.0.0.0` inside the container. |
| `FAMILIARS_GITHUB_PORT` | `8080` | Loopback HTTP port behind TLS. |
| `FAMILIARS_PRESENTATION_ENABLED` | `false` | Optional presentation-only LLM; see the separate guide. |

Default Docker and systemd files leave `FAMILIARS_CONFIG` unset so an optional file is not
required. Set it only when you actually supply a readable file; an explicitly configured missing
path is an error.

The existing core configuration remains reusable:

```toml
mode = "advisory"
characters = ["morg", "zahra"]
gate_rules = ["secret", "conflict-marker", "syntax-error"]
exclude = ["vendor/*"]

[llm]
# This raw-diff review LLM is always disabled in the GitHub service, even if true locally.
enabled = false
```

Startup refuses an explicitly configured missing file and any core configuration validation
problem; invalid security settings never silently fall back to advisory defaults. Only verified
deterministic findings in `gate_rules` block, and incomplete coverage also fails enforcement.
Presentation cannot alter that policy. See [LLM_PRESENTATION.md](LLM_PRESENTATION.md) before
setting any `FAMILIARS_LLM_*` variables.

## 5A. Run with Python

From this repository, using the immutable core revision:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements/core.txt
.venv/bin/pip install -e '.[dev]'
cp .env.example .env
# Edit .env and place the downloaded key at ./github-app.pem.
chmod 0600 .env github-app.pem
set -a; . ./.env; set +a
.venv/bin/familiars-github serve
```

The process creates no Git hooks. To inspect persistent author history later:

```bash
set -a; . ./.env; set +a
.venv/bin/familiars-github history --author-key github-id:42 --limit 50 --json
```

## 5B. Run with Docker Compose

The Dockerfile uses a named build context so the core remains a reference rather than a copy:

```yaml
build:
  context: .
  additional_contexts:
    familiars-core: ../morg
```

After editing `.env` and placing the PEM at `./github-app.pem`:

```bash
chmod 0600 .env
sudo chown 10001:10001 github-app.pem
sudo chmod 0400 github-app.pem
docker compose up --build -d
docker compose ps
docker compose logs --tail=100 familiars
```

The `chown` is required on native Linux because the container runs as UID/GID 10001; a host-owned
`0600` file is otherwise unreadable. For local Python, keep the PEM owned by your own UID with
mode `0600` instead. Rootless container UID mappings differ; map the key to the container's UID or
use an equivalent readable secret mount.

Compose publishes `127.0.0.1:8080`, drops all capabilities, enables `no-new-privileges`, uses a
read-only root filesystem, and stores both databases in the `familiars-data` volume. The PEM is a
read-only bind mount and is not baked into the image. The Dockerfile selectively copies only the
core's package/build files, not its `.git` or checkout metadata. Before building, check out the
same commit recorded in `requirements/core.txt` at `../morg`; this keeps the offline image aligned
with Python/systemd installations. To use a different core checkout, change only
`additional_contexts.familiars-core` and update the documented pin through the normal compatibility
process.

To supply an existing core config, add a read-only bind mount from your private config file to
`/config/config.toml` and set `FAMILIARS_CONFIG=/config/config.toml`. Do not commit that file.

## 5C. Run with systemd

After registering the App, the simplest installation is the reviewed helper (replace the example
App ID, PEM path, and owner):

```bash
sudo /path/to/familiars-github/deploy/install-systemd.sh \
  123456 /path/to/github-app.pem unamusedmon
```

The helper uses the repository's mode-0600 `.env` when present, or generates independent webhook
and marker secrets. On reruns it preserves the existing `/etc/familiars-github.env` secrets while
updating the App ID, owner, and PEM path. It installs the pinned core and adapter, validates the
real application settings, and verifies the unit. It does **not** start or restart the service
unless you append `--start`; that flag also restarts an already-running service and checks loopback
health. After configuring HTTPS, start an installed-but-stopped service with:

```bash
sudo systemctl enable --now familiars-github
```

The script never prints environment values or asks for credentials. Review its paths and the unit
before running it. The manual equivalent remains available below:


```bash
sudo useradd --system --home /var/lib/familiars-github \
  --shell /usr/sbin/nologin familiars
sudo python3 -m venv /opt/familiars-github
sudo /opt/familiars-github/bin/pip install -r /path/to/familiars-github/requirements/core.txt
sudo /opt/familiars-github/bin/pip install /path/to/familiars-github

sudo install -d -o familiars -g familiars -m 0700 /var/lib/familiars-github
sudo install -d -o root -g familiars -m 0750 /etc/familiars
sudo install -o root -g familiars -m 0640 github-app.pem /etc/familiars/github-app.pem
sudo install -o root -g root -m 0600 deploy/environment.example /etc/familiars-github.env
sudoedit /etc/familiars-github.env
# Optional: install a private core config at /etc/familiars/config.toml (0640 root:familiars)
# and set FAMILIARS_CONFIG=/etc/familiars/config.toml in /etc/familiars-github.env.

sudo install -m 0644 deploy/familiars-github.service /etc/systemd/system/familiars-github.service
sudo systemctl daemon-reload
sudo systemctl enable --now familiars-github
sudo systemctl status familiars-github
```

The unit runs unprivileged, with no capabilities, strict system/home protection, private tmp and
devices, restricted address families, and write access only to `/var/lib/familiars-github`.
Logs are available with `sudo journalctl -u familiars-github -n 100 --no-pager`.

Run exactly **one** service per data directory. `service.lock` prevents a second process from
resetting active claims during recovery; do not scale replicas or share the directory over a
filesystem with unreliable lock semantics. `/health` returns `degraded`/HTTP 503 if the worker is
not alive, so monitoring can restart the service.

## 6. HTTPS reverse proxy

For either deployment option, terminate public TLS before the loopback listener. With Caddy,
replace `review.example.com` in `deploy/Caddyfile.example`, point DNS at the server, install the
example in Caddy's configuration, and reload Caddy. Open firewall ports 80/443 for Caddy, not 8080
to the public internet. Caddy obtains and renews the certificate.

The application itself bounds webhook bodies to 1 MB and exposes only `/health` and the configured
webhook path. Do not put the webhook secret or PEM in reverse-proxy logs or URLs.

## 7. Verify and operate

1. Check `https://review.example.com/health`; it should return `{"status":"ok",...}`.
2. Open a test PR in a repository covered by the installation. The App should create one
   `Familiars` Check, one marked summary comment, and inline comments only for eligible added
   lines.
3. In the App's **Advanced → Webhooks** delivery view, inspect response statuses. Redelivering a
   successful delivery returns `duplicate` and creates nothing. Redelivering a delivery that
   exhausted its attempts returns `requeued` with a fresh attempt budget. Incomplete outcomes can
   also be redelivered; a later complete evaluation upgrades the same App-owned Check/summary and
   adds annotations/inline comments once. Remote HMAC markers prevent duplicate writes after
   partial publication.
4. For enforcement testing, use a disposable repository and a verified `gate_rules` finding.
   Complete advisory Checks remain successful; incomplete advisory coverage is `neutral`, and
   incomplete enforcement coverage fails. Optionally make `Familiars` a required Check in branch
   protection yourself; the App cannot do this.
5. Back up `/var/lib/familiars-github` or the Docker `familiars-data` volume and protect your
   environment/secret backup, including the stable marker secret. Losing the database loses author
   history and delivery replay memory; losing the marker secret makes old remote markers impossible
   to verify.

Unsigned markers from any manual early-development deployment are deliberately not honored
because they are forgeable; migrate or remove those old objects yourself before enabling the
signed version. No app was registered or deployed from this repository.

To rotate the webhook secret or App private key, update those credentials and restart, but keep
`FAMILIARS_GITHUB_MARKER_SECRET` unchanged. Rotating the marker secret changes deduplication
identities and requires a planned migration of old remote objects. To disable reviews, uninstall
the App or revoke the installation; to stop only the local receiver, stop the service. These are
administrative actions for you, not actions performed by this implementation.
