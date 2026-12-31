# Canonical core dependency

*Morg does not copy himself into other repos. The core is imported and pinned, deliberately.*

`morg` is the canonical, independently evolving personality and deterministic-review project.
This adapter imports it; it does not contain a second copy of Morg or Zahra. The portable and
GitHub packages therefore receive personality changes only when their core dependency is
deliberately updated. Presentation templates are imported directly from
`morg.presentation.PRESENTATION_TEMPLATES`; the adapter has no second template catalog.

## Reproducible installation

The core currently has no release tags, so `requirements/core.txt` pins this full Git commit:

```text
a7feb480573054bb5d4028bd98f894036c8ee413
```

A commit pin is reproducible even while the core's package version remains `0.1.0`. Do not replace
it with `main`, a branch name, or an unpinned `morg>=0.1.0` installation for production.

From this repository:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements/core.txt
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

For local core development only, `.venv/bin/pip install ../morg` can replace the Git requirement
with a sibling checkout. That is a development override, not the production distribution method.

## Updating the shared personality

Personality changes do not propagate in real time. For each consumer, including this bot:

1. Finish, test, commit, and push the change in the canonical `morg` repository.
2. Record its full commit ID with `git -C /path/to/morg rev-parse HEAD`.
3. Replace the commit in this repository's `requirements/core.txt`; never pin a moving branch.
4. Reinstall into a clean environment, or use `--force-reinstall` when upgrading an existing
   environment because the core package version may not have changed:

   ```bash
   .venv/bin/pip install --force-reinstall -r requirements/core.txt
   .venv/bin/pip install --force-reinstall -e '.[dev]'
   ```

5. Run this repository's complete tests and Ruff checks, then review the resulting diff before
   committing the new pin. Other software sharing `morg` chooses and tests its own update time.

For the offline Docker build, check out that **same commit** in `../morg` before running
`docker compose up --build`. The named `familiars-core` context is a build input, not a fork or a
second personality implementation. Rebuilding and restarting a deployed service remains a separate
administrative action.
