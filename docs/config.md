# Configuration

Runtime config lives at `~/.openchronicle/config.toml` (or `$OPENCHRONICLE_ROOT/config.toml`). It's created with sensible defaults the first time you run `openchronicle status`.

View the resolved config any time with:

```bash
openchronicle config
```

## `[models.*]` — LLM per stage

LLM stages use [LiteLLM](https://github.com/BerriAI/litellm) by default. A stage can opt in to the native llama.cpp adapter below.

```toml
[models.default]
model = "gpt-5.4-nano"
api_key_env = "OPENAI_API_KEY"
# base_url = "https://your-gateway/v1"
# api_key  = "sk-..."        # overrides api_key_env if set

[models.timeline]     # short-window normalizer — runs constantly, keep cheap but not weak
# inherits from default

[models.reducer]      # session → event-daily entry
# Consider a stronger model:
# model = "claude-haiku-4-5"
# api_key_env = "ANTHROPIC_API_KEY"

[models.classifier]   # durable-fact extraction via tool calls
# Accuracy-sensitive; a weak model here poisons dedup.

[models.compact]      # file compaction — accuracy matters
# e.g. same as classifier
```

Each stage section **inherits every field** from `[models.default]` and overrides only what it sets. If you want a single model everywhere, set `[models.default]` and leave the rest empty.

Stage → purpose:

| Stage | Runs | What it does |
|---|---|---|
| `timeline` | every 60s while captures exist | Normalizes a short (default 1-min) capture window into a list of activity records with authored text preserved verbatim. |
| `reducer` | on session end + daily safety net | Turns a session's timeline blocks into one event-daily entry with time-ranged sub_tasks. |
| `classifier` | after each successful reducer run | Reads the just-written entry + context, extracts durable facts into user-/project-/tool-/topic-/person-/org- files via a tool-call loop. |
| `compact` | after commits that flag files | Rewrites a fat file; rejects if >5% noun-phrase loss. |

### Self-hosted llama.cpp over HTTPS

```toml
[models.default]
model = "openai/your-server-model-alias"
base_url = "https://your-llama-host/v1"
api_key = ""
api_key_env = ""
llama_cpp = true
max_tokens = 2048
max_input_tokens = 16000
```

This adapter uses the server's `/props`, `/apply-template` and `/tokenize` endpoints before generation. `max_tokens` reserves output. The optional `max_input_tokens` caps input below the active slot size. Classifier calls also reserve room for tool history. Each stage can override the defaults. Clear both credential fields on a stage that inherits credentials for another provider.

Inference through one llama.cpp endpoint is serialized across the daemon and CLI. The existing timeline cursor and session retries retain pending work. The compact tick verifies model proposals against local entry IDs, dates, bodies, tags and supersession links. It also merges locally verified exact duplicates that the model skips.

### Generated text language

In `[writer]`, `output_language = "default"` keeps the original five templates.
Choose `output_language = "zh-CN"` to request Simplified Chinese for new narrative,
summaries and memory descriptions. Preserve quotations, names, code, identifiers,
tool keys, JSON fields, timestamps and protocol markers. Compaction retains the
language of existing entries. This option guides model output and leaves history
unchanged. Return to `"default"` to select the original templates.

### Durable queue

The local queue transport is selected by exact base URL match against
`PA_OC_QUEUE_URL` (default `http://127.0.0.1:18747/v1`). Only loopback HTTP
with an explicit port and the `/v1` path is supported. An empty setting disables
queue selection. Queue requests carry a privacy revision and idempotency key.
The queue health probe reads the model catalogue. Other URLs retain their usual
transport. The service and its credentials are provisioned independently.

### Fully local with Ollama

OpenChronicle has no hard dependency on a cloud provider — any model litellm can reach works, including a local [Ollama](https://ollama.com/) server. Minimum config:

```toml
[models.default]
model = "ollama/llama3.1:8b"            # any model you've pulled; prefix with ollama/ or ollama_chat/
base_url = "http://localhost:11434"
api_key_env = ""                        # leave blank — Ollama needs no key
```

Tiered assignment is usually worth the trouble — timeline fires every minute, classifier is accuracy-sensitive:

```toml
[models.timeline]
model = "ollama/qwen2.5:7b"             # cheap-but-not-weak; runs constantly

[models.reducer]
model = "ollama/qwen2.5:14b"            # compresses a whole session — precision matters

[models.classifier]
model = "ollama/qwen2.5:14b"            # tool-calling; weak models here poison dedup

[models.compact]
model = "ollama/qwen2.5:14b"            # match classifier or stronger
```

Things to check before trusting a local setup:

- **Tool-calling support is required for the classifier.** It drives `append` / `create` / `supersede` through a function-call loop. `qwen2.5`, `llama3.1`, `mistral-nemo` and `command-r` all work; small Llama-3.2 and Phi variants are unreliable.
- **JSON mode is required for `timeline` and `reducer`.** They pass `response_format={"type":"json_object"}`, which litellm forwards to Ollama as `format: "json"`. If the model ignores it and returns prose, both stages will log parse errors — pick a bigger model.
- **Context window.** Timeline blocks are 1-min, reducer flushes consume ~5 blocks, a 2-hour session can stack ~24 blocks. Set Ollama's `num_ctx` to ≥ 16 k for `timeline`, ≥ 32 k for `reducer` / `classifier`. Tiny defaults (2–4 k) will silently truncate.
- **Leave `api_key_env` empty.** If you keep the default `"OPENAI_API_KEY"` and don't have one exported, litellm complains even though Ollama wouldn't use it.

## `[capture]`

See [content privacy](content-privacy.md) for detector, console and recovery checks.

```toml
[capture]
content_privacy_enabled = false
content_privacy_timeout_seconds = 30.0
content_privacy_endpoint = ""        # empty selects the local detector socket
content_privacy_retention_hours = 24 # encrypted pending queue; integer 1–720, independent of the caps
event_driven = true                  # consume mac-ax-watcher events
heartbeat_minutes = 10               # periodic capture even when nothing happens (0 disables entirely)
debounce_seconds = 3.0               # AXValueChanged bursts collapse to one capture
min_capture_gap_seconds = 2.0        # hard floor between consecutive captures, regardless of event reason
dedup_interval_seconds = 1.0         # same-event-type dedup window
same_window_dedup_seconds = 5.0      # non-focus-change events in the same bundle+window are dropped if within this gap
buffer_retention_hours = 168         # 7 days; stale absorbed captures past this are deleted
screenshot_retention_hours = 24      # after 24h, strip screenshot payloads but keep AX+text
buffer_max_mb = 2000                 # hard ceiling (MB); oldest absorbed files evicted first (0 disables)
include_screenshot = true
screenshot_monitor = "primary"       # "primary", "all", or "separate"
screenshot_privacy_mode = "skip-monitor" # "off", "skip-monitor", "mask-window", or "exclude-window"
screenshot_privacy_fail_closed = true # abort the capture tick if window/display inventory fails
privacy_indicator_style = "pill"     # off | border | shield | pill | quiet-shield | banner
privacy_reason_display = "hybrid"    # overlay | diagnostics | hybrid
privacy_reason_detail = "exact"      # category | exact | tiered
privacy_reason_trigger = "hover"     # always | hover | click
screenshot_max_width = 1920
screenshot_jpeg_quality = 80
ax_depth = 100                       # Electron apps need deep trees; 8 only reaches chrome
ax_timeout_seconds = 3
deny_app_names = []                  # exact app-name denylist, case-insensitive
deny_bundle_ids = []                 # exact bundle-id denylist, case-insensitive
protect_unknown_title_bundle_ids = [ # exact apps protected when title identity is unavailable
  "com.microsoft.edgemac",
  "com.google.Chrome",
  "org.mozilla.firefox",
]
deny_window_title_patterns = []      # regex denylist for window titles
deny_url_patterns = []               # regex denylist for extracted URLs
deny_text_patterns = []              # regex denylist for focused value + visible text
```

Tuning notes:

- **`ax_depth`.** Native Cocoa apps are fine at 20. Electron apps (Claude Desktop, VS Code, Slack, Notion) put user content past layer 20 — stay at 100 unless you're CPU-constrained.
- **`debounce_seconds`.** Lower = more captures during typing; higher = fewer near-duplicates.
- **`same_window_dedup_seconds`.** When the user types for a long time in the same document, this is the knob that decides how frequently you re-capture the same (bundle, window) pair. Focus changes always bypass this.
- **`heartbeat_minutes`.** Periodic capture as a safety net. `0` disables it completely (watcher-only). Values `>0` are clamped to a 60s floor.
- **`content_privacy_retention_hours`.** Pending encrypted captures default to 24 hours; configure 168 for a week of offline tolerance. The independent 5,000-record / 128 MiB caps still apply. Status reports the oldest capture, next expiry, records due within six hours, and recorded loss ranges. Status reads do not expire records; the capture/replay/health workers do. Historical loss counters without recorded ranges remain explicitly unknown.
- **`buffer_retention_hours`.** Whole-JSON deletion cutoff. Default 7 days lets `read_recent_capture` reach back that far — shrink to a few hours if you only care about the current work session, bump if you want longer recall.
- **`screenshot_retention_hours`.** After this many hours screenshot payload fields are stripped (rest of the JSON stays). Screenshots aren't used by timeline / reducer / classifier today — setting this ≪ `buffer_retention_hours` is what makes long retention cheap. `0` or very large values keep screenshots for the full window.
- **`screenshot_monitor`.** `primary` keeps the legacy single-monitor `screenshot` field. `all` stores one `screenshot` image for the full virtual desktop across all monitors. `separate` stores one image per physical monitor in `screenshots[]` and also keeps the first image in `screenshot` for compatibility.
- **`screenshot_privacy_mode`.** The supported values are `off`, `skip-monitor`, `mask-window`, and `exclude-window`; the default remains `skip-monitor`. With `skip-monitor`, OpenChronicle inventories only alpha-positive, positive-size, normal layer-0 windows returned by CoreGraphics as on-screen immediately before capture. App, bundle, and title rules apply to that inventory. If a CoreGraphics title is blank, top-level AX supplies only the title, and only after a globally unique exact match on the same PID and `CGWindowID`; AX position, size, or other geometry never authorizes fallback. An unresolved title remains a typed unknown record instead of failing the complete inventory. When at least one title rule is configured, an unknown-title window is protected only if its exact Bundle ID is in `protect_unknown_title_bundle_ids`; reliable title matches remain global. If exact focused-window identity is unavailable, frontmost-PID layer-0 windows become active candidates and AX is suppressed only where a candidate display overlaps a protected display. Menus, popovers, and non-layer-0 floating panels are not independently protected as full-display windows by their titles. In `mask-window` and `exclude-window`, each matched protected/overlay window must resolve to one owning application and ScreenCaptureKit excludes that complete application, intentionally removing all of its normal and auxiliary windows. The helper compares complete pre/post shareable-content fingerprints before encoding PNG; a different application's privacy window that appears and disappears entirely between those snapshots remains outside what the OS APIs can prove absent. Genuine helper, parse, and display-inventory failures remain fixed-code failures. The helper does not traverse background AX trees, and the detection inventory is not copied into capture JSON or downstream processing. In `separate` and `primary` modes a safe-display capture JSON may still be written; `all` skips the whole virtual-desktop image if any denied inventoried window is present. Set `off` to disable the background guard and indicator while retaining every foreground app, bundle, title, URL, and text deny rule.
- **`screenshot_privacy_fail_closed`.** When true, a missing, timed-out, malformed, or invalid window/display inventory aborts the complete capture tick. When false, only legacy `skip-monitor` and `off` may capture without background protection after an ordinary inventory failure; stale indicators are cleared and visual confirmation remains false. `mask-window` and `exclude-window` always fail closed on inventory, ownership, helper, protocol, limit, image, or indicator-confirmation failure regardless of this setting. If the pause state cannot be read, OpenChronicle shows the yellow failed indicator and aborts the complete capture regardless of this setting. The default is true.
- **`privacy_indicator_style`.** Chooses the local macOS indicator used when a same-generation protection decision excludes a display. `off` preserves the protection behavior without displaying an indicator. The available values are `off`, `border`, `shield`, `pill`, `quiet-shield`, and `banner`.
- **`privacy_reason_display`.** Chooses where protection reasons appear: `overlay`, the native Protection Diagnostics page, or `hybrid` for both. The default is `hybrid`. `diagnostics` sends no reason values to the overlay; the status indicator can remain visible, but `privacy_reason_trigger` has no overlay effect. `overlay` disables diagnostics-page subscription.
- **`privacy_reason_detail`.** `category` exposes only fixed reason codes. `exact` permits bounded app, bundle, title, rule, source-display, or resume-time fields only on an already protected overlay display or through a confirmed diagnostics lease. `tiered` keeps the overlay category-only and requires an explicit reveal in Protection Diagnostics. The default is `exact`.
- **`privacy_reason_trigger`.** Controls overlay detail reveal: `always`, pointer `hover`, or a small `click` target. The default is `hover`. The saved value is retained but has no effect when `privacy_indicator_style = "off"` or `privacy_reason_display = "diagnostics"`.
- **`protect_unknown_title_bundle_ids`.** Exact, case-insensitive Bundle IDs whose windows are protected when no trustworthy CoreGraphics or identity-authorized AX title can be read and at least one title pattern exists. The default is Edge (`com.microsoft.edgemac`), Chrome (`com.google.Chrome`), and Firefox (`org.mozilla.firefox`). An explicit empty list disables only this per-window uncertainty branch; reliable title matches, direct app/bundle matches, and complete inventory failures keep their existing behavior. This is a configurable risk scope, not browser private-mode detection.
- **Reason fallbacks.** The regular config loader normalizes invalid display/detail/trigger values to `hybrid`, `exact`, and `hover`; the native config editor rejects invalid values before writing. With indicator style `off`, overlay reasons are not rendered, while `diagnostics` and `hybrid` still use the owner-only diagnostics lease protocol.
- **macOS permissions.** The privacy helper requires Screen Recording permission, the same permission needed by screenshot capture. A missing individual title is represented conservatively per display; loss of the helper or its display inventory follows `screenshot_privacy_fail_closed`.
- **`buffer_max_mb`.** Hard ceiling in MB. When exceeded, the cleanup pass evicts oldest absorbed files until under. Set to `0` to disable (pure time-based retention).
- **Denylist fields.** App/bundle lists are exact case-insensitive matches. The `*_patterns` lists are case-insensitive Python regular expressions. A foreground match skips the capture before JSON write, FTS indexing, timeline ingestion, and model processing. Window-title matches run before AX and screenshot capture; URL/text matches run after AX parsing but still before screenshot capture. The screenshot privacy guard can also apply app/bundle/title rules to non-focused windows in its normal layer-0 CoreGraphics inventory; URL/text rules remain foreground-only because it does not read background AX trees.

Common privacy starter:

```toml
deny_app_names = ["Passwords", "1Password"]
protect_unknown_title_bundle_ids = [
  "com.microsoft.edgemac",
  "com.google.Chrome",
  "org.mozilla.firefox",
]
deny_window_title_patterns = [
  "InPrivate",
  "Incognito",
  "Private Browsing",
  "无痕",
  "密码",
]
deny_url_patterns = [
  "account\\.example",
  "bank",
]
deny_text_patterns = [
  "password",
  "api[_ -]?key",
  "secret",
  "token",
]
```

## `[timeline]`

```toml
[timeline]
window_minutes = 1                # wall-clock aligned (:00/:01/:02/...)
cold_lookback_minutes = 30        # on first run, at most backfill this far
recent_context_blocks = 720       # ~12h of 1-min blocks; consulted by tooling
```

Timeline is always-on and acts as a **verbatim-preserving normalizer** — it de-duplicates snapshots and strips UI chrome but preserves the user's typed text, URLs, titles, and proper nouns unchanged. Real compression happens in the reducer.

`window_minutes` is effectively locked in once blocks exist — changing it later produces new-sized blocks going forward, but old blocks keep their original boundaries (they're keyed by `(start_time, end_time)`). The default 1-min size pairs with the reducer's flush tick (default 5-min) so each flush consumes ~5 blocks. A larger timeline window cuts LLM calls per hour but risks the model sliding from normalization into summarization.

## `[session]`

```toml
[session]
gap_minutes = 5                 # hard cut: idle > 5 min ends the session
soft_cut_minutes = 3            # soft cut: single unrelated app > 3 min
max_session_hours = 2           # forced cut at 2h
tick_seconds = 30               # check_cuts() interval
flush_minutes = 5               # incremental reducer tick inside an active session (min 5)
```

See [session.md](session.md) for what each rule means and how to tune it.

**Flush ticks.** While a session is still active, every `flush_minutes` the reducer wakes up and compresses any new closed timeline blocks into a partial entry in today's `event-YYYY-MM-DD.md`. This makes long sessions visible in near-real-time instead of waiting for the final cut. Minimum effective value is 5 (clamped) to keep LLM cost bounded — at the default 1-min timeline window, a 5-min flush consumes ~5 blocks. The classifier runs on its own separate cadence (see `[classifier] interval_minutes` below) and does not fire per flush.

## `[reducer]`

```toml
[reducer]
enabled = true                   # run S2 reducer on session end + daily safety net
daily_tick_hour = 23             # local-time hour for the daily safety-net tick
daily_tick_minute = 55
```

Setting `enabled = false` disables both the S2 reducer and the classifier. Sessions still close and persist to the `sessions` table, but no event-daily entries or classifier writes land — useful for capture-only debugging.

## `[classifier]`

```toml
[classifier]
interval_minutes = 30           # durable-fact extraction cadence inside active sessions (min 5)
```

While a session is active, the classifier wakes up every `interval_minutes` and extracts durable facts from event-daily entries written since its last pass. The terminal reduce (at session end) runs one more classifier pass over whatever trailing window the tick didn't reach, so nothing is lost between the final tick and the session close. Each pass advances the session's `classified_end` bookmark so entries are never double-classified.

Values `< 5` are clamped to 5 to keep LLM cost bounded. Pair with `[session] flush_minutes`: the reducer flushes at a higher frequency than the classifier, so a classifier tick always has fresh entries to look at.

For a text-only DeepSeek V4.1 deployment with thinking disabled, set
`max_input_tokens` to the served context window minus the reserved output and
safety margin. Set `tokenizer_dir` to the local directory containing that
deployment's `tokenizer.json` and `deepseek_v41_encoding.py`. Each classifier
request then gets a full input check, bounded lookups, and reserved closing rounds.

## `[writer]`

```toml
[writer]
soft_limit_tokens = 20000        # compact trigger on any single file above this
hard_limit_tokens = 50000        # emergency ceiling
dedup_window_hours = 24          # dedup search horizon before appending
cold_start_conservative_hours = 0 # 0 = off
max_tool_iterations = 12         # classifier tool-call loop hard cap
```

The old per-capture trigger knobs are gone — the writer is driven by session boundaries now. See [writer.md](writer.md) for the full trigger model.

## `[memory]`

```toml
[memory]
auto_dormant_days = 30           # files untouched this long are marked dormant in the index
```

Dormant files don't show in `list_memories` by default. Pass `include_dormant=true` from the MCP client to see them. They're never deleted automatically.

## `[search]`

```toml
[search]
default_top_k = 5
filter_superseded_by_default = true
```

Both apply to MCP `search` calls. Superseded entries are still searchable with `include_superseded=true`.

## `[mcp]`

```toml
[mcp]
auto_start = true                 # run an always-on MCP server inside the daemon
transport = "streamable-http"     # "streamable-http" | "sse" (deprecated) | "stdio"
host = "127.0.0.1"                # keep localhost-only
port = 8742
```

- `streamable-http` — default. Served at `http://<host>:<port>/mcp`.
- `sse` — legacy. Still works but deprecated.
- `stdio` — don't set this in the daemon config; stdio is for per-client spawns via `openchronicle mcp`.

## Environment overrides

- `OPENCHRONICLE_ROOT=/some/path` — move `~/.openchronicle/` entirely. Good for tests, throwaway envs, or separating work and personal memory.
- `OPENAI_API_KEY` (or whichever `api_key_env` you set) — picked up at runtime.

## Validating changes

The daemon reads config once on startup. After editing `config.toml`:

```bash
openchronicle stop && openchronicle start
openchronicle status
```

`status` prints the resolved model for each stage **and probes each stage's provider** with a tiny round-trip (`max_tokens=4`, ~5s timeout). Each row shows one of:

- `gpt-5.4-nano   ✓ 234 ms` — provider answered.
- `claude-haiku-4-5   ✗ AuthenticationError: …` — provider rejected the request. Typos in `model`, missing `api_key_env`, wrong `base_url`, or expired keys all show up here on the first `status` call instead of silently failing inside the writer hours later.

Probes for stages that share an identical `(model, base_url, api_key)` are deduplicated, so the common case (one model for all four stages) makes one network call. Run them in parallel and the whole status command stays under ~5s even if one provider is slow.

To skip the network round-trip — e.g. on a flight, in CI, or just to inspect the resolved config — set the mock env var:

```bash
OPENCHRONICLE_LLM_MOCK=1 openchronicle status
# rows show: ✓ mocked
```
