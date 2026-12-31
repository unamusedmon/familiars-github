# Familiars GitHub App

*Ancient Goblin Familiar, now dwelling in GitHub. Keeper of Score. Both are watching.*

A native GitHub App adapter for the existing Morg and Zahra Familiars engine. This repository
**references** the canonical core project; it does not copy or modify that project, its CLI, or its
local Git hooks. Python installations use the immutable Git pin in `requirements/core.txt`, while
the offline Docker example uses a `../morg` checkout at the same commit.

> **Morg:** Morg has read this adapter end to end. Signatures are verified before anything is
> parsed, the dependency direction is one-way, and the database stores no diffs, no paths, no
> messages. Morg is... approximately satisfied.
>
> **Zahra:** *fidgets with her sleeve* ...and the guides below walk you through registering the
> App yourself, one small step at a time. You can do this.

## What it does

- Accepts signed push and pull-request webhooks for every current and future repository in the
  configured GitHub account; ordinary merges are handled as closed, merged PR events.
- Reuses `familiars.checks`, deterministic gate rules, `Painter` character voice and scoring,
  and the existing `Store` experience history.
- Publishes completed GitHub Checks, PR summary commentary, Check annotations, and inline PR
  review comments on added RIGHT-side lines.
- Preserves advisory, gate/enforcement, and manual modes. Only verified deterministic findings
  in `gate_rules` can block; incomplete coverage is explicitly neutral in advisory mode and fails
  enforcement rather than appearing clean.
- Persists author-specific finding history across repositories, delivery/review deduplication,
  and retry state in SQLite.
- Keeps an optional OpenAI-compatible **presentation-only** LLM disabled by default. It selects
  finite core-rendered templates for existing findings; arbitrary text cannot review source,
  create findings, alter scores, or control merge eligibility. See
  [the presentation guide](docs/LLM_PRESENTATION.md).

Morg has not registered a GitHub App, installed one, deployed a service, or connected a provider.
Those steps are yours; Morg is watching, and Morg remembers.

## Architecture

```text
familiars_github  GitHub webhooks, App auth, REST API, Checks and PR comments
      |
familiars_portable  domain model, review service, durable store, presentation boundary
      |
morg / familiars  deterministic checks, personalities, scoring, config, local hooks/history
```

The dependency direction is one-way. The portable package has no GitHub imports, so GitLab and
Forgejo adapters can implement the same `PlatformAdapter` port. See
[ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Development

Python 3.10+ is required. From this directory, install the immutable core revision and this
adapter:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements/core.txt
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

For local core development, install a sibling checkout with `.venv/bin/pip install ../morg`
instead. Tests also accept `FAMILIARS_CORE_PATH=/path/to/morg/python`. The suite uses fake
GitHub/provider systems and makes no external network calls.
`tests/test_loopback_integration.py` additionally exercises real HTTP webhook ingress, JWT and
installation authentication, REST transport, the worker, Checks/comments, and replay against a
loopback GitHub server; **no public webhook URL is required**. With pytest already on the path,
plain `python3 -m pytest` works from this directory because `tests/conftest.py` puts `src` and the
core checkout on `sys.path`. See [CORE_DEPENDENCY.md](docs/CORE_DEPENDENCY.md) for the update
process; personality changes are not propagated automatically or in real time.

## Run locally (after your own App registration)

1. Follow [docs/GITHUB_APP.md](docs/GITHUB_APP.md) to register and install the App yourself.
2. Copy `.env.example` to `.env`, replace every placeholder, and download the App PEM as
   `github-app.pem`. Keep both files private (`.gitignore` excludes them).
3. Load the environment and start the service:

   ```bash
   set -a; . ./.env; set +a
   .venv/bin/familiars-github serve
   ```

The default listener is `127.0.0.1:8080`. Use an HTTPS reverse proxy for GitHub webhooks;
`deploy/Caddyfile.example` is a starting point. Health is available at `/health`.

## Deployment examples

- **Docker:** `compose.yaml` builds with `../morg` as the named `familiars-core` build context,
  runs as UID/GID 10001 with a read-only root filesystem, and persists `/data` in a named volume.
  After creating `.env` and `github-app.pem`, make the PEM readable by container UID/GID 10001
  (the deployment guide gives the `chown`/`chmod` commands), then run
  `docker compose up --build -d` yourself.
- **systemd:** after App registration, `deploy/install-systemd.sh` provides a user-run sudo
  installer that preserves secrets, validates configuration, and starts only with `--start`.
  See [docs/GITHUB_APP.md](docs/GITHUB_APP.md), `deploy/familiars-github.service`, and
  `deploy/environment.example` for the guided and manual installation options.

Both examples publish only loopback HTTP and expect a TLS reverse proxy. Run exactly one service
per data directory; an OS lock prevents overlapping recovery. Back up the persistent data
directory to retain history and replay protection.

## History and local hooks

```bash
familiars-github history --author-key github-id:42 --limit 50 --json
```

History is a read-only command: it opens the existing database read-only and never creates the
data directory. If no review has run yet, Morg finds no history and says so.

The integration never runs `familiars git install-hooks` and does not alter existing hooks.
Local hook installation and behavior remain entirely in the core `morg` project.

## License

GPL-3.0-only. See [LICENSE](LICENSE). Copyright (C) Zach Aletheia.

---

*Both are watching. Both care deeply. Morg remembers all of them fondly. Morg will not say this.*
