"""TOML config loader with defaults and per-stage LLM resolution."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import paths

PRIVACY_INDICATOR_STYLES = frozenset(
    {"off", "border", "shield", "pill", "quiet-shield", "banner"}
)
PRIVACY_INDICATOR_PLACEMENTS = frozenset(
    {"bottom-left-flush", "bottom-left-inset", "bottom-right-work-area"}
)
PRIVACY_REASON_DISPLAY_MODES = frozenset({"overlay", "diagnostics", "hybrid"})
PRIVACY_REASON_DETAIL_MODES = frozenset({"category", "exact", "tiered"})
PRIVACY_REASON_TRIGGERS = frozenset({"always", "hover", "click"})
SCREENSHOT_PRIVACY_MODES = frozenset(
    {"off", "skip-monitor", "mask-window", "exclude-window"}
)
DEFAULT_PROTECT_UNKNOWN_TITLE_BUNDLE_IDS = (
    "com.microsoft.edgemac",
    "com.google.Chrome",
    "org.mozilla.firefox",
)


def _str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(item) for item in value if item is not None]
    return []


@dataclass
class ModelConfig:
    model: str = "gpt-5.4-nano"
    base_url: str = ""
    api_key: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    max_tokens: int | None = None
    llama_cpp: bool = False
    max_input_tokens: int | None = None


@dataclass
class CaptureConfig:
    content_privacy_enabled: bool = field(default=False, kw_only=True)
    content_privacy_timeout_seconds: float = field(default=30.0, kw_only=True)
    content_privacy_endpoint: str = field(default="", kw_only=True)
    content_privacy_retention_hours: int = field(default=24, kw_only=True)
    privacy_indicator_style: str = "pill"
    privacy_indicator_placement: str = field(default="bottom-left-flush", kw_only=True)
    privacy_reason_display: str = "hybrid"
    privacy_reason_detail: str = "exact"
    privacy_reason_trigger: str = "hover"
    # Event-driven capture knobs
    event_driven: bool = True  # consume mac-ax-watcher events
    heartbeat_minutes: int = 10  # periodic capture even without events
    debounce_seconds: float = 3.0  # for AXValueChanged bursts
    min_capture_gap_seconds: float = 2.0  # between consecutive captures
    dedup_interval_seconds: float = 1.0  # per-event-type dedup window
    same_window_dedup_seconds: float = 5.0  # skip repeat non-focus capture in same window within this window
    # Legacy timer knob (kept for back-compat; also treated as a floor on heartbeat)
    interval_minutes: int = 10
    # Tiered buffer retention:
    #   * whole JSON is deleted once older than `buffer_retention_hours`
    #     AND already absorbed by a timeline block
    #   * screenshot payloads are stripped from JSONs older than
    #     `screenshot_retention_hours` — they dominate file size and nothing
    #     downstream currently consumes it
    #   * `buffer_max_mb` is a hard ceiling; when exceeded the oldest
    #     already-absorbed files are deleted first (0 disables the cap)
    buffer_retention_hours: int = 168
    screenshot_retention_hours: int = 24
    buffer_max_mb: int = 2000
    include_screenshot: bool = True
    screenshot_monitor: str = "primary"  # "primary" | "all" | "separate"
    screenshot_privacy_mode: str = "skip-monitor"  # see SCREENSHOT_PRIVACY_MODES
    screenshot_privacy_fail_closed: bool = True
    screenshot_max_width: int = 1920
    screenshot_jpeg_quality: int = 80
    ax_depth: int = 100
    ax_timeout_seconds: int = 3
    # Privacy denylist. App/bundle entries are exact case-insensitive matches;
    # pattern entries are case-insensitive regular expressions.
    deny_app_names: list[str] = field(default_factory=list)
    deny_bundle_ids: list[str] = field(default_factory=list)
    protect_unknown_title_bundle_ids: list[str] = field(
        default_factory=lambda: list(DEFAULT_PROTECT_UNKNOWN_TITLE_BUNDLE_IDS),
        kw_only=True,
    )
    deny_window_title_patterns: list[str] = field(default_factory=list)
    deny_url_patterns: list[str] = field(default_factory=list)
    deny_text_patterns: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if (type(self.content_privacy_retention_hours) is not int
                or not 1 <= self.content_privacy_retention_hours <= 720):
            raise ValueError("content_privacy_retention_hours must be an integer from 1 to 720")
        indicator_style = str(self.privacy_indicator_style or "pill").strip().lower()
        self.privacy_indicator_style = (
            indicator_style
            if indicator_style in PRIVACY_INDICATOR_STYLES
            else "pill"
        )
        indicator_placement = str(
            self.privacy_indicator_placement or "bottom-left-flush"
        ).strip().lower()
        self.privacy_indicator_placement = (
            indicator_placement
            if indicator_placement in PRIVACY_INDICATOR_PLACEMENTS
            else "bottom-left-flush"
        )
        reason_display = str(self.privacy_reason_display or "hybrid").strip().lower()
        self.privacy_reason_display = (
            reason_display if reason_display in PRIVACY_REASON_DISPLAY_MODES else "hybrid"
        )
        reason_detail = str(self.privacy_reason_detail or "exact").strip().lower()
        self.privacy_reason_detail = (
            reason_detail if reason_detail in PRIVACY_REASON_DETAIL_MODES else "exact"
        )
        reason_trigger = str(self.privacy_reason_trigger or "hover").strip().lower()
        self.privacy_reason_trigger = (
            reason_trigger if reason_trigger in PRIVACY_REASON_TRIGGERS else "hover"
        )
        mode = str(self.screenshot_monitor or "primary").strip().lower()
        self.screenshot_monitor = mode if mode in {"primary", "all", "separate"} else "primary"
        privacy_mode = str(self.screenshot_privacy_mode or "skip-monitor").strip().lower()
        self.screenshot_privacy_mode = (
            privacy_mode
            if privacy_mode in SCREENSHOT_PRIVACY_MODES
            else "skip-monitor"
        )
        self.deny_app_names = _str_list(self.deny_app_names)
        self.deny_bundle_ids = _str_list(self.deny_bundle_ids)
        self.protect_unknown_title_bundle_ids = _str_list(
            self.protect_unknown_title_bundle_ids
        )
        self.deny_window_title_patterns = _str_list(self.deny_window_title_patterns)
        self.deny_url_patterns = _str_list(self.deny_url_patterns)
        self.deny_text_patterns = _str_list(self.deny_text_patterns)


@dataclass
class TimelineConfig:
    # Wall-clock window length for each aggregator block. 1-min blocks
    # keep timeline entries close to verbatim — the reducer (which runs
    # every flush_minutes ≥5m) is the stage that does real compression.
    window_minutes: int = 1
    cold_lookback_minutes: int = 30
    # Wall-clock horizon of blocks kept warm for tooling / context.
    # 720 × 1-min ≈ 12h.
    recent_context_blocks: int = 720


@dataclass
class WriterConfig:
    soft_limit_tokens: int = 20_000
    hard_limit_tokens: int = 50_000
    dedup_window_hours: int = 24
    cold_start_conservative_hours: int = 0
    max_tool_iterations: int = 12
    output_language: str = "default"

    def __post_init__(self) -> None:
        from .prompts import OUTPUT_LANGUAGES

        if self.output_language not in OUTPUT_LANGUAGES:
            raise ValueError("writer.output_language must be default or zh-CN")


def validate_backlog_retry_interval(minutes: int) -> int:
    """Zero keeps the normal one-minute retry cadence, including during backlog."""
    if type(minutes) is not int or minutes < 0:
        raise ValueError("session.backlog_retry_interval_minutes must be a non-negative integer")
    return minutes


@dataclass
class SessionConfig:
    # Hard cut: no capture-worthy events for this many minutes
    gap_minutes: int = 5
    # Soft cut: single unrelated app focused for this many minutes
    soft_cut_minutes: int = 3
    # Forced cut once a session crosses this many hours
    max_session_hours: int = 2
    # Wall-clock interval between check_cuts() ticks
    tick_seconds: int = 30
    # With the shared llama.cpp slot, pace ended-session retries while
    # the timeline is over 30 minutes behind. Zero uses normal cadence.
    backlog_retry_interval_minutes: int = 0
    # Incremental flush inside an active session: every flush_minutes, the
    # reducer runs over any newly-closed timeline blocks since the last flush
    # and appends a partial entry to event-YYYY-MM-DD.md. The terminal
    # reduce at session-end covers only the trailing window since the last
    # flush. Minimum effective interval is 5 minutes — anything smaller is
    # clamped up, to keep LLM cost bounded. (Timeline blocks themselves are
    # 1-min wide, so a 5-min flush consumes ~5 blocks.)
    flush_minutes: int = 5

    def __post_init__(self) -> None:
        validate_backlog_retry_interval(self.backlog_retry_interval_minutes)


@dataclass
class ReducerConfig:
    # Enable S2 session reduction (on session end + daily safety net)
    enabled: bool = True
    # Local wall-clock time for the daily safety-net tick. 23:55 gives the
    # current open session a chance to close on its own but still catches
    # anything unfinished before the date rolls over.
    daily_tick_hour: int = 23
    daily_tick_minute: int = 55


@dataclass
class ClassifierConfig:
    # How often to fire the classifier inside an active session. The
    # terminal classifier still runs at session end over any trailing
    # window that this tick hasn't covered. Clamped to >= 5 minutes.
    interval_minutes: int = 30
    max_input_tokens: int | None = None
    tokenizer_dir: str = ""


@dataclass
class MemoryConfig:
    auto_dormant_days: int = 30


@dataclass
class SearchConfig:
    default_top_k: int = 5
    filter_superseded_by_default: bool = True


@dataclass
class MCPConfig:
    auto_start: bool = True               # run an in-daemon MCP server
    transport: str = "streamable-http"    # "streamable-http" | "sse" (deprecated 2026-04-01) | "stdio"
    host: str = "127.0.0.1"
    port: int = 8742


@dataclass
class Config:
    models: dict[str, ModelConfig] = field(default_factory=dict)
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    timeline: TimelineConfig = field(default_factory=TimelineConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    reducer: ReducerConfig = field(default_factory=ReducerConfig)
    classifier: ClassifierConfig = field(default_factory=ClassifierConfig)
    writer: WriterConfig = field(default_factory=WriterConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    mcp: MCPConfig = field(default_factory=MCPConfig)

    def model_for(self, stage: str) -> ModelConfig:
        """Return stage config (already inherited from default at build time)."""
        return self.models.get(stage) or self.models.get("default") or ModelConfig()


def resolve_api_key(cfg: ModelConfig) -> str | None:
    if cfg.api_key:
        return cfg.api_key
    if cfg.api_key_env:
        return os.environ.get(cfg.api_key_env)
    return None


def _as_dict(section: Any) -> dict:
    return section if isinstance(section, dict) else {}


def _build_models(raw: dict) -> dict[str, ModelConfig]:
    # Build default first so stage sections can inherit only its explicitly-set values.
    default_data = _as_dict(raw.get("default", {}))
    default_allowed = {k: v for k, v in default_data.items() if k in ModelConfig.__dataclass_fields__}
    default = ModelConfig(**default_allowed)
    models = {"default": default}
    for name, section in raw.items():
        if name == "default":
            continue
        data = _as_dict(section)
        allowed = {k: v for k, v in data.items() if k in ModelConfig.__dataclass_fields__}
        models[name] = ModelConfig(**{**default.__dict__, **allowed})
    return models


def _build_dataclass(cls, raw: dict):
    allowed = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
    return cls(**allowed)


def from_mapping(raw: dict) -> Config:
    """Build a resolved Config from an already-parsed TOML mapping."""
    return Config(
        models=_build_models(_as_dict(raw.get("models"))),
        capture=_build_dataclass(CaptureConfig, _as_dict(raw.get("capture"))),
        timeline=_build_dataclass(TimelineConfig, _as_dict(raw.get("timeline"))),
        session=_build_dataclass(SessionConfig, _as_dict(raw.get("session"))),
        reducer=_build_dataclass(ReducerConfig, _as_dict(raw.get("reducer"))),
        classifier=_build_dataclass(ClassifierConfig, _as_dict(raw.get("classifier"))),
        writer=_build_dataclass(WriterConfig, _as_dict(raw.get("writer"))),
        memory=_build_dataclass(MemoryConfig, _as_dict(raw.get("memory"))),
        search=_build_dataclass(SearchConfig, _as_dict(raw.get("search"))),
        mcp=_build_dataclass(MCPConfig, _as_dict(raw.get("mcp"))),
    )


def load(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    raw: dict = {}
    if path.exists():
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    return from_mapping(raw)


DEFAULT_CONFIG_TEMPLATE = """# OpenChronicle configuration
# All LLM stages go through litellm. Each stage inherits from [models.default].

[models.default]
model = "gpt-5.4-nano"
api_key_env = "OPENAI_API_KEY"
# base_url = ""
# api_key = ""          # overrides api_key_env if set

[models.compact]
# Accuracy-sensitive — match or exceed the default.

[models.timeline]
# 1-minute activity normalisation (verbatim-preserving). The reducer,
# which runs every flush_minutes ≥ 5m, is the stage that does real
# compression — timeline only cleans up, de-duplicates, and separates
# independent conversations. A small model is fine: the prompt is short
# and the output is a bounded JSON list.

[models.reducer]
# Session-level S2 reduce-from-blocks. Prompt is short (blocks are already
# compressed) but output quality matters — consider a stronger model here.

[models.classifier]
# Extracts classifiable long-term facts from the day's event-daily entries
# into user-/project-/topic-/tool-/person-/org- files via tool calls.
# Accuracy-sensitive — pick a capable model.

[capture]
event_driven = true           # capture on window/app/typing events via mac-ax-watcher
heartbeat_minutes = 10        # periodic capture even when nothing happens
debounce_seconds = 3.0        # for AXValueChanged bursts
min_capture_gap_seconds = 2.0 # minimum gap between consecutive captures
dedup_interval_seconds = 1.0  # per-event-type dedup window
same_window_dedup_seconds = 5.0  # don't re-capture the same bundle+window unless 5s have passed (or it's a focus change)
buffer_retention_hours = 168           # 7 days; stale absorbed captures past this are deleted
screenshot_retention_hours = 24        # after 24h, strip screenshot payloads but keep AX+text
buffer_max_mb = 2000                   # hard ceiling; oldest absorbed files evicted first (0 to disable)
include_screenshot = true
content_privacy_enabled = false # local model required; omits uninspected screenshots
content_privacy_timeout_seconds = 30.0
content_privacy_retention_hours = 24 # encrypted pending queue; 1–720 hours
screenshot_monitor = "primary"          # "primary" (legacy single monitor), "all" (one virtual desktop image), or "separate" (screenshots[] per monitor)
screenshot_privacy_mode = "skip-monitor" # off, skip-monitor, mask-window, or exclude-window
screenshot_privacy_fail_closed = true    # if window/display inventory fails, abort the capture tick
privacy_indicator_style = "pill"       # off, border, shield, pill, quiet-shield, or banner
privacy_indicator_placement = "bottom-left-flush" # bottom-left-flush, bottom-left-inset, or bottom-right-work-area
privacy_reason_display = "hybrid"      # overlay, diagnostics, or hybrid
privacy_reason_detail = "exact"        # category, exact, or tiered
privacy_reason_trigger = "hover"       # always, hover, or click
screenshot_max_width = 1920
screenshot_jpeg_quality = 80
ax_depth = 100                # Electron apps (Claude Desktop, VS Code, Slack) have deep DOM; 8 only reaches the chrome
ax_timeout_seconds = 3
# Privacy denylist. App/bundle entries are exact case-insensitive matches;
# pattern entries are case-insensitive regexes. A match skips JSON write,
# screenshot capture, FTS indexing, timeline ingestion, and model processing.
deny_app_names = []
deny_bundle_ids = []
protect_unknown_title_bundle_ids = [
  "com.microsoft.edgemac",
  "com.google.Chrome",
  "org.mozilla.firefox",
]
deny_window_title_patterns = []
deny_url_patterns = []
deny_text_patterns = []

[timeline]
window_minutes = 1             # length of each aggregator block (verbatim-preserving normalizer)
cold_lookback_minutes = 30
recent_context_blocks = 720    # ~12h of 1-min blocks

[writer]
output_language = "default" # use "zh-CN" for new Simplified Chinese prose
soft_limit_tokens = 20000
hard_limit_tokens = 50000
dedup_window_hours = 24
cold_start_conservative_hours = 0

[session]
backlog_retry_interval_minutes = 0  # non-negative integer, 0 keeps normal retry cadence
gap_minutes = 5            # hard cut: idle > 5 min ends the session
soft_cut_minutes = 3       # soft cut: single unrelated app > 3 min
max_session_hours = 2      # forced cut at 2h
tick_seconds = 30          # check_cuts() interval
flush_minutes = 5          # incremental reduce tick inside active sessions (min 5)

[reducer]
enabled = true             # run S2 reducer on session end + daily safety net
daily_tick_hour = 23       # local-time hour for the daily safety-net tick
daily_tick_minute = 55     # local-time minute for the daily safety-net tick

[classifier]
interval_minutes = 30      # durable-fact extraction cadence inside active sessions (min 5)

[memory]
auto_dormant_days = 30

[search]
default_top_k = 5
filter_superseded_by_default = true

[mcp]
auto_start = true                 # run an always-on MCP server inside the daemon
transport = "streamable-http"     # "streamable-http" | "sse" (deprecated 2026-04-01) | "stdio"
host = "127.0.0.1"                # bind address; keep localhost-only by default
port = 8742
"""


def write_default_if_missing(path: Path | None = None) -> bool:
    path = path or paths.config_file()
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(DEFAULT_CONFIG_TEMPLATE)
    return True
