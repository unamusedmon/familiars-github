# Architecture and trust boundaries

*Morg has mapped these boundaries. Morg asks that you read them before touching them.*

## Dependency direction

```text
GitHub webhook
    |
    v
familiars_github.webhook  -- HMAC-SHA256, size/JSON/header validation
    |
    v
DeliveryEnvelope --------> familiars_portable.store.IntegrationStore
    |                         (normalized metadata only)
    v
Worker -> ReviewService -> PlatformAdapter -> familiars_github.adapter -> GitHub REST
             |                  ^
             |                  |-- load_changes(): normalize to familiars.gitio.Changes
             |                  `-- publish(): idempotent Checks and PR commentary
             v
       ReviewEngine
         |-- familiars.checks.review (deterministic findings)
         |-- familiars.cli.blocking (existing gate policy)
         |-- optional Presenter (random IDs + metadata + finite templates only)
         |-- familiars.render.Painter (Morg/Zahra voice and Morg's score)
         `-- author history + familiars.store.Store (legacy experiences)
```

`familiars_portable` imports the existing engine but never imports `familiars_github`.
`familiars_github` contains all GitHub URLs, JWTs, installation tokens, payload shapes, Check
payloads, and comment markers.

## Port for future forges

A GitLab or Forgejo adapter should:

1. Verify that forge's webhook authenticator at its own ingress.
2. Normalize events into `ReviewTarget` and `DeliveryEnvelope` values.
3. Optionally implement `resolve_author()` for stable numeric identities and aliases.
4. Implement `PlatformAdapter.load_changes()` by constructing the existing `Changes` model and
   reporting any incomplete coverage explicitly.
5. Implement `PlatformAdapter.publish()` with native checks/statuses and comments, using stable,
   authenticated remote idempotency markers where the forge supports them.
6. Reuse `ReviewService`, `ReviewEngine`, `IntegrationStore`, and the presentation boundary.

Forge authentication, API pagination, markup, and event parsing remain outside the portable
package. No GitLab or Forgejo behavior is claimed by this repository yet.

## Events and review inputs

| Event | Review |
|---|---|
| `push` on a branch | Compare `before...after`; a new branch reviews its head commit because no before SHA exists. Deletions and tags are ignored. |
| PR `opened`, `synchronize`, `reopened`, `ready_for_review` | Compare the immutable `base...head` SHAs; never use the PR's mutable current file list for a queued older delivery. |
| PR `closed` with `merged=true` | Read merge metadata, then compare the first parent for a true merge or the immutable PR base for squash/rebase merges, covering all introduced commits; publish a final Check/summary. Normal merges do not emit a separate generic `merge` webhook. |
| Closed unmerged, edited, deleted, tag, and unsupported events | Ignore without remote writes. |

The adapter caps a review at 300 files and marks coverage at that limit as potentially truncated.
Python, TOML, and JSON content is fetched only for the existing syntax checks, is limited to 1 MB,
and sensitive filenames are not fetched. Missing patches, addition/deletion count mismatches,
unavailable parse content, and truncated file lists mark the report `INCOMPLETE`: advisory Checks
are `neutral`, enforcement Checks `failure`, and presentation is skipped. Empty, mode-only, and
binary entries with zero textual additions/deletions are not incomplete by themselves. Transient
input failures retry up to the attempt limit; only the final attempt publishes an incomplete
outcome. Partial findings never appear as a clean, complete review. Check annotations and inline comments are
limited to 50 per review (GitHub's Check batch limit); the summary retains review output subject
to GitHub's length limits. Only added lines present in the normalized patch are eligible for
RIGHT-side annotations.

## Modes and merge eligibility

| Mode | Check result |
|---|---|
| `advisory` | `success` for complete reviews, including when findings exist; `neutral` for incomplete coverage. |
| `gate` / `enforcement` | `failure` when `cli.blocking` returns a blocker **or coverage is incomplete**. |
| `manual` | No remote review or publication; the durable review is marked skipped. |

Only verified, deterministic findings listed in `gate_rules` block in gate mode. Suspected
findings and all presentation output are non-blocking. A failing Check affects merging only if a
repository administrator separately makes the `Familiars` Check required; this App has no
Administration permission and does not change branch protection.

## Idempotency and replay defense

1. **Webhook delivery:** `(provider, delivery_id)` is unique. The raw-body SHA-256 and normalized
   targets must also match; reuse with a different body is a `409 conflict`.
2. **Queue:** atomic SQLite claims, bounded attempts, and backoff prevent repeated claims. One OS
   lock per data directory prohibits overlapping servers; only the lock holder can recover running
   claims after a restart. Retry-state write failures keep health degraded while the worker
   conditionally requeues or terminally fails the exact affected delivery. `/health` reports worker
   liveness and infrastructure errors as well as queue state.
3. **Review:** a SHA-256 key covers provider, repository, kind, target, base, and revision.
   Published/skipped/running reviews are not claimed again.
4. **Findings:** exact core finding fingerprints are deduplicated before presentation and stored
   with a `(review_key, finding_hash)` primary key.
5. **Remote writes:** Check `external_id`s and summary/inline markers include domain-separated
   HMAC-SHA256 signatures from the marker secret. Checks must also belong to the configured App ID.
   Comment markers must match at the start of the body **and** the author must be this App's bot,
   resolved and cached from GitHub's `GET /app` metadata. Copied markers in foreign comments are
   ignored and can never be patched. Visible repository metadata alone cannot forge deduplication
   identity. Complete objects are first-write-wins. Incomplete Checks
   and summaries may be upgraded in place by a later complete evaluation; incomplete Checks carry
   no annotations and create no inline comments, so the upgrade adds them exactly once. This also
   covers a crash after GitHub accepts a write but before SQLite records its ID.

The marker secret is required independently of the webhook secret and must remain stable. Unsigned
legacy markers are deliberately not trusted because they can be forged; no app was registered or
deployed from this repository, so there is no production legacy population to migrate.

A new SHA or PR synchronization is a new review, not a replay. Older inline discussions can
remain as history; retrying the same review does not create another set. Exact redelivery of a
**failed or incomplete** delivery requeues it with a fresh attempt budget; successful complete
replays remain duplicates.

## Author-specific history

- PR and merge reviews use the PR author's numeric GitHub ID.
- Push reviews use the sender's numeric ID when its login matches the head author (joining routine
  push and PR history), otherwise the head author's normalized username. Hashed email and sender
  ID are fallbacks; raw email addresses are not stored, and a different pusher is not misattributed.
- When GitHub resolves a push head commit to a numeric author, the service persists a
  non-reassignable alias from the earlier login/email key. History and repeated-rule queries expand
  aliases in both directions; identity lookup failure never blocks the deterministic review.
- `IntegrationStore.repeated_rules()` queries earlier non-note findings by author key across all
  repositories, excluding the current review. `Painter` receives that set for Morg's existing
  repeated-finding voice.
- The existing `familiars.store.Store` also records finding experiences for compatibility with
  local history. Its schema has no author field, so the new portable store is authoritative for
  author-specific remote history.

The SQLite databases contain repository IDs/labels, revisions, author keys/logins, rules,
character, severity, confidence, source, delivery state, and remote object IDs. They do **not**
contain raw webhook bodies, access tokens, private keys, diffs, source contents, file paths in
the finding table, finding messages, or LLM credentials. Back up and protect the data volume as
personal/project metadata.

## Security boundaries

- Webhook HMAC is verified over the raw body before JSON parsing; signatures use
  `hmac.compare_digest`. Request bodies and API responses are bounded.
- The configured account login is checked against both repository owner and installation
  account. There is no repository allowlist, so future repositories work automatically.
- GitHub App JWTs are RS256-signed locally. Installation tokens are scoped per installation,
  cached only until five minutes before expiry, and never logged.
- HTTP transports disable redirects and environment proxies so credentials are not forwarded to
  another origin. Enterprise API URLs must use HTTPS except explicit loopback testing.
- Explicitly configured missing files and all core config validation problems stop startup/review;
  invalid security config cannot silently downgrade enforcement to defaults.
- The presentation provider receives no diff, source, path, line, repository, author, score, or
  severity decision. Random IDs and finite core-rendered templates prevent content-derived IDs and
  arbitrary model claims; at most two provider calls may be outstanding. See
  [LLM_PRESENTATION.md](LLM_PRESENTATION.md).
- Existing local hooks are a separate entry point in `morg`; this service neither installs nor
  modifies them.
