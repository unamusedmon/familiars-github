# Optional LLM presentation (Chub.ai / OpenAI-compatible)

*Morg suspects the LLM. The rules below keep it presentation-only. Zahra agrees: the
deterministic review is the one that matters.*

The deterministic review always runs first and completes without a provider. Presentation is
**disabled by default** and is separate from the core project's local `[llm]` diff-review feature.
The GitHub service forcibly sets `cfg.llm.enabled = False`; enabling presentation does not enable
raw-diff review. Incomplete reviews skip presentation entirely.

## Chub.ai configuration

The initial Chub.ai target is preconfigured as `https://api.chub.ai/v1`, and the client posts to
`/chat/completions`. **Confirm the current base URL, model IDs, JSON-mode support, and credential
names in your Chub.ai account/documentation before enabling.** Set `FAMILIARS_LLM_BASE_URL`
explicitly if your account gives a different endpoint. Automated tests use fake transports and do
not assert live Chub.ai availability.

```bash
FAMILIARS_PRESENTATION_ENABLED=true
FAMILIARS_LLM_BASE_URL=https://api.chub.ai/v1
FAMILIARS_LLM_JSON_MODE=true

FAMILIARS_LLM_MORG_MODEL=your-morg-model-id
FAMILIARS_LLM_ZAHRA_MODEL=your-zahra-model-id
FAMILIARS_LLM_MORG_API_KEY=your-morg-credential
FAMILIARS_LLM_ZAHRA_API_KEY=your-zahra-credential

FAMILIARS_LLM_MORG_MAX_TOKENS=350
FAMILIARS_LLM_ZAHRA_MAX_TOKENS=350
FAMILIARS_LLM_MORG_TIMEOUT=10
FAMILIARS_LLM_ZAHRA_TIMEOUT=10

# Optional overrides; files may be used instead for long prompts.
FAMILIARS_LLM_MORG_PROMPT='Choose presentation templates as Morg'
FAMILIARS_LLM_ZAHRA_PROMPT_FILE=/etc/familiars/zahra-presentation.txt
```

`FAMILIARS_LLM_API_KEY` is a shared fallback when a character-specific key is absent. Credentials
are read only from environment variables. They are not accepted from repository config, stored in
SQLite, included in settings representations, or written to logs. Protect `.env` and
`/etc/familiars-github.env` with mode `0600`; `.dockerignore` prevents them entering the image.

| Variable | Meaning |
|---|---|
| `FAMILIARS_PRESENTATION_ENABLED` | Strict boolean; default `false`. |
| `FAMILIARS_LLM_BASE_URL` | OpenAI-compatible base URL, or a full `/chat/completions` URL. Remote HTTP is refused; HTTPS is required. |
| `FAMILIARS_LLM_JSON_MODE` | Send `response_format={"type":"json_object"}`; disable only if the provider requires it. |
| `FAMILIARS_LLM_{MORG,ZAHRA}_MODEL` | Independent model ID for each character. |
| `FAMILIARS_LLM_{MORG,ZAHRA}_PROMPT` | Independent character prompt. Immutable template-selection rules are appended. |
| `FAMILIARS_LLM_{MORG,ZAHRA}_PROMPT_FILE` | Read a prompt up to 32 KB instead. |
| `FAMILIARS_LLM_{MORG,ZAHRA}_MAX_TOKENS` | Completion cap, 16–2048; default 350. |
| `FAMILIARS_LLM_{MORG,ZAHRA}_TIMEOUT` | Wall-clock timeout per character, 0.1–60 seconds; default 10. |
| `FAMILIARS_LLM_{MORG,ZAHRA}_API_KEY` | Environment-only credential for that character. |

Prompts are transmitted to the configured provider. Do not put credentials, private source, or
sensitive instructions in a prompt or prompt file.

## Exactly what is sent

For each character, at most 50 existing findings are converted to this structure:

```json
{
  "finding_id": "32-random-hex-characters-generated-for-this-review",
  "character": "morg",
  "rule": "syntax-error",
  "confidence": "verified",
  "core_message": "Does not parse."
}
```

The user message also contains `allowed_templates`. The request contains the configured model,
system prompt, that JSON structure, temperature zero, the token cap, and optional JSON mode. It
does **not** contain a diff, raw source, file content, path, line number, repository name, commit
message, author, score, severity decision, merge decision, webhook payload, or API credential.
Core deterministic messages withhold credential values before this boundary.

Finding IDs are generated with `secrets.token_hex(16)` for each evaluation. They are not hashes of
the finding, path, line, or message, so offline dictionary recovery is not possible. The ID mapping
exists only in memory for that evaluation and is not persisted or used as a remote comment marker.

## Constrained output: templates, never custom claims

The requested response is:

```json
{
  "presentations": [
    {"finding_id": "the-same-random-id", "template": "question"}
  ]
}
```

Allowed templates are `core` plus a fixed set per character, imported from the canonical
`morg.presentation.PRESENTATION_TEMPLATES` catalog. Examples of the core-rendered forms are:

| Character | Template | Rendering |
|---|---|---|
| Morg | `question` | `Morg considers {rule}. Morg asks about the deterministic evidence: {message}` |
| Morg | `statement` | `Morg notes {rule}. The deterministic evidence remains: {message}` |
| Zahra | `question` | `*fidgets with her sleeve* ...could we look at {rule} together? The deterministic note says: {message}` |
| Zahra | `note` | `*tucks her hair back* ...just a small note about {rule}: {message}` |
| Either | `core` | The unchanged deterministic message |

`{rule}` and `{message}` come from the core finding; the core message remains verbatim inside the
selected template. The provider cannot supply either value or any other wording.

The client and engine independently enforce the boundary on receipt:

- Only random IDs supplied for that character are accepted. Unknown/invented IDs are ignored.
- Only an allowed template name is accepted. Arbitrary `text`, new claims, recommendations,
  severity, scores, and merge statements have no output path.
- At most one selection per existing finding is accepted. Unsafe or over-500-character renderings
  degrade to the core message.
- The engine recomputes the finite allowed renderings and rejects anything outside that set, even
  if a custom presenter is used. Rule, character, severity, confidence, path, line, and source stay
  fixed; only the message's fixed presentation form can change.
- Blockers and Check conclusion are computed **before** presentation. Morg's score uses core
  metadata, and durable history fingerprints use `core_findings`.
- Rendered text is escaped before GitHub Markdown/HTML rendering.

This is constrained presentation, not a second reviewer and not a source of evidence.

## Deterministic fallback and resource bounds

Missing models/credentials, invalid configuration or endpoints, HTTP errors, timeouts, malformed
JSON, unknown IDs, unknown templates, and arbitrary text never escape into the review. The original
deterministic message, character introduction, score, annotations, and gate result are used.
Partial responses use fixed templates only for valid returned IDs and deterministic wording for the
rest. Findings beyond the 50-item provider cap also produce an explicit fallback notice.

At most **two** provider calls may be outstanding across the presentation layer. A timed-out
running call retains its slot until it finishes; subsequent calls shed load and use deterministic
fallback immediately instead of creating unlimited threads. Queued calls are cancelled on shutdown,
and the executor is closed during service shutdown. Provider exception details and credentials are
not published.

The existing local hook LLM behavior in `morg` is unchanged. This presentation layer is used only
by the remote integration and never calls `familiars.llm.review()`.
