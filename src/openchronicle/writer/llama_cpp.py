"""Text inference against an explicitly selected, isolated llama.cpp route."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import TypeVar
from urllib.parse import urlsplit
import weakref

import httpx

from ..config import ModelConfig
from ..logger import get
from ..session.store import processing_lock
from . import strata_records
from .inference_perf import Performance

logger = get("openchronicle.writer")
_CONTEXT_MARGIN = 64
_INFERENCE_TIMEOUT = 720.0
_HAS_SLEEP_CLOCKS = sys.platform == "darwin" and all(
    hasattr(time, name) for name in ("CLOCK_MONOTONIC_RAW", "CLOCK_UPTIME_RAW")
)
_MIN_SLEEP = 0.25
_WAKE_POLL_INTERVAL = 0.5
_WAKE_NETWORK_TIMEOUT = 10.0
_KEEPALIVE_EXPIRY = 180.0
_HTTP_LIMITS = httpx.Limits(
    max_connections=8,
    max_keepalive_connections=4,
    keepalive_expiry=_KEEPALIVE_EXPIRY,
)
_PREFLIGHT_PATHS = frozenset({"/props", "/apply-template", "/tokenize"})
_PREFLIGHT_MAX_ATTEMPTS = 3
_PREFLIGHT_BACKOFFS = (0.5, 1.5)
_PROPS_CACHE_TTL = 45.0
_SYNC_CLIENTS_LOCK = threading.Lock()
_SYNC_CLIENTS: dict[str, httpx.Client] = {}
_PROPS_CACHE_LOCK = threading.Lock()
_PROPS_CACHE: weakref.WeakKeyDictionary[object, dict[str, tuple[float, float, dict]]] = weakref.WeakKeyDictionary()
_SCOPED_ROUND_HTTP: ContextVar[_RoundHTTP | None] = ContextVar("_SCOPED_ROUND_HTTP", default=None)
_T = TypeVar("_T")
_R = TypeVar("_R")


class RouteError(RuntimeError):
    """A configured llama.cpp route could not safely complete the request."""


class ContextLimit(RouteError):
    """The rendered input or generated output needs a smaller batch."""


class InputTooLong(ContextLimit):
    pass


class OutputTooLong(ContextLimit):
    pass


@dataclass(frozen=True)
class Route:
    origin: str
    model: str
    output_tokens: int
    input_cap: int | None

    @classmethod
    def from_config(cls, cfg: ModelConfig) -> Route:
        url = urlsplit(cfg.base_url.rstrip("/"))
        loopback = url.hostname in {"127.0.0.1", "::1", "localhost"}
        if (
            not url.hostname or url.username or url.password or url.query or url.fragment
            or url.path != "/v1" or not (url.scheme == "https" or url.scheme == "http" and loopback)
        ):
            raise RouteError("llama.cpp requires an HTTPS or loopback /v1 endpoint")
        if cfg.api_key or cfg.api_key_env:
            raise RouteError("llama.cpp route requires empty api_key and api_key_env")
        output = cfg.max_tokens
        cap = cfg.max_input_tokens
        if type(output) is not int or output < 1 or (cap is not None and (type(cap) is not int or cap < 1)):
            raise RouteError("llama.cpp requires positive token limits")
        model = cfg.model.removeprefix("openai/")
        return cls(f"{url.scheme}://{url.netloc}", model, output, cap)

    def context(self, *, timeout: float = 10.0, use_cache: bool = True, retry_preflight: bool = True) -> int:
        return self._slot_context(
            self.request("/props", timeout=timeout, use_cache=use_cache, retry_preflight=retry_preflight)
        )

    def _slot_context(self, props: dict) -> int:
        settings = props.get("default_generation_settings", {})
        if not isinstance(settings, dict):
            raise RouteError("llama.cpp returned invalid generation settings")
        count = settings.get("n_ctx")
        if type(count) is not int or count <= _CONTEXT_MARGIN:
            raise RouteError("llama.cpp did not report the active slot context")
        if props.get("model_alias") not in (None, self.model):
            raise RouteError("llama.cpp reported a different model alias")
        return count

    def probe(self, *, timeout: float) -> None:
        self.context(timeout=timeout, use_cache=False, retry_preflight=False)
        items = self.request(
            "/v1/models", timeout=timeout, use_cache=False, retry_preflight=False
        ).get("data", [])
        if not any(isinstance(item, dict) and item.get("id") == self.model for item in items):
            raise RouteError("llama.cpp model is missing from the catalogue")

    def request(
        self, path: str, data: dict | None = None, *, timeout: float = 10.0,
        wake_retry_check: Callable[[], None] | None = None,
        retry_check: Callable[[], None] | None = None,
        round_http: _RoundHTTP | None = None,
        perf: Performance | None = None,
        use_cache: bool = True,
        retry_preflight: bool = True,
    ) -> dict:
        if perf is not None:
            perf.begin(path)
        method = "GET" if data is None else "POST"
        use_async = wake_retry_check is not None and _HAS_SLEEP_CLOCKS
        check_before_retry = retry_check or wake_retry_check
        can_cache_props = use_cache and path == "/props" and data is None
        if can_cache_props:
            cache_owner = httpx.AsyncClient if use_async else _client(self.origin)
            cached = _get_cached_props(self.origin, cache_owner)
            if cached is not None:
                return cached

        can_retry = retry_preflight and path in _PREFLIGHT_PATHS
        max_attempts = _PREFLIGHT_MAX_ATTEMPTS if can_retry else 1
        connect_timeout = min(timeout, 8.0 if can_retry else 10.0)
        http_timeout = httpx.Timeout(timeout, connect=connect_timeout)

        for attempt in range(max_attempts):
            try:
                if use_async:
                    with nullcontext(round_http) if round_http else _RoundHTTP(self.origin) as session:
                        response = session.request(method, path, data, http_timeout, wake_retry_check, perf)
                else:
                    client = _client(self.origin)
                    try:
                        response = client.request(
                            method, path, json=data, timeout=http_timeout,
                            extensions={"trace": perf.trace} if perf is not None else None,
                        )
                    except httpx.TransportError:
                        _reset_client(self.origin, client)
                        raise
                if perf is not None:
                    perf.response(response)
                response.raise_for_status()
                value = response.json()
                break
            except httpx.HTTPStatusError as exc:
                _invalidate_props_cache(self.origin)
                raise RouteError(f"llama.cpp {path} HTTP {exc.response.status_code}") from None
            except httpx.TransportError as exc:
                if can_retry and attempt + 1 < max_attempts:
                    if use_async and round_http is not None:
                        round_http.reset()
                    logger.info(
                        "llama.cpp %s transient %s; retrying (%d/%d)",
                        path, type(exc).__name__, attempt + 2, max_attempts,
                    )
                    if check_before_retry is not None:
                        check_before_retry()
                    backoff = _PREFLIGHT_BACKOFFS[min(attempt, len(_PREFLIGHT_BACKOFFS) - 1)]
                    if backoff > 0:
                        time.sleep(backoff)
                    if check_before_retry is not None:
                        check_before_retry()
                    continue
                _invalidate_props_cache(self.origin)
                if use_async and round_http is not None:
                    round_http.reset()
                if perf is not None:
                    perf.outcome = "timeout" if isinstance(exc, httpx.TimeoutException) else "request_error"
                raise RouteError(f"llama.cpp {path} failed ({type(exc).__name__})") from None
            except (httpx.HTTPError, ValueError) as exc:
                _invalidate_props_cache(self.origin)
                if use_async and round_http is not None:
                    round_http.reset()
                if perf is not None:
                    perf.outcome = "timeout" if isinstance(exc, httpx.TimeoutException) else "request_error"
                raise RouteError(f"llama.cpp {path} failed ({type(exc).__name__})") from None
        if not isinstance(value, dict):
            _invalidate_props_cache(self.origin)
            raise RouteError(f"llama.cpp {path} returned an invalid response")
        if can_cache_props:
            cache_owner = httpx.AsyncClient if use_async else _client(self.origin)
            _set_cached_props(self.origin, cache_owner, value)
        return value

    def complete(
        self, stage: str, messages: list[dict], tools: list[dict] | None,
        tool_choice: str | dict, json_mode: bool, reserve_tokens: int,
        check_scope: Callable[[], None],
    ) -> SimpleNamespace:
        for attempt in range(2):
            try:
                return self._complete_once(stage, messages, tools, tool_choice, json_mode,
                                           reserve_tokens, check_scope, retry=bool(attempt))
            except strata_records.BadRecords as exc:
                if attempt:
                    logger.warning("Strata %s record validation failed after retry (%s)", stage, exc)
                    raise RouteError(f"invalid Strata {stage} record format after retry") from None
                check_scope()
                logger.info("Strata %s record validation retry (%s)", stage, exc)
        raise AssertionError("unreachable")

    def _complete_once(
        self, stage: str, messages: list[dict], tools: list[dict] | None,
        tool_choice: str | dict, json_mode: bool, reserve_tokens: int,
        check_scope: Callable[[], None], *, retry: bool,
    ) -> SimpleNamespace:
        if any(m.get("content") is not None and not isinstance(m["content"], str) for m in messages):
            raise RouteError("llama.cpp route accepts text content only")
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.output_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if tools:
            payload.update(tools=tools, tool_choice=tool_choice, parallel_tool_calls=False)
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        # Session rows, timeline cursors and compaction flags already persist
        # work. Serialize inference across workers and CLI processes without
        # putting those prompts into the shared pa-agent queue or another spool.
        waiting = time.monotonic()
        scoped = _SCOPED_ROUND_HTTP.get()
        if stage == "classifier" and _HAS_SLEEP_CLOCKS:
            if scoped is not None and scoped.origin == self.origin:
                pool = nullcontext(scoped)
            else:
                pool = _RoundHTTP(self.origin)
        else:
            pool = nullcontext()
        with (
            processing_lock("llama.cpp inference " + self.origin),
            pool as session,
            Performance(stage, retry, waiting) as perf,
        ):
            request = partial(self.request, perf=perf, retry_check=check_scope)
            if session is not None:
                request = partial(request, wake_retry_check=check_scope, round_http=session)
            started = perf.started
            props = request("/props")
            window = self._slot_context(props)
            records = strata_records.prepare(stage, payload, props, retry)
            if records is not None:
                payload.pop("response_format")
                payload["messages"] = [{**messages[0], "content": records.prompt}]
            limit = window - self.output_tokens - _CONTEXT_MARGIN
            if self.input_cap is not None:
                limit = min(limit, self.input_cap)
            limit -= reserve_tokens
            if limit < 1:
                perf.outcome = "invalid_limit"
                raise RouteError("llama.cpp slot has insufficient context for the configured reserves")
            check_scope()
            prompt = request("/apply-template", payload).get("prompt")
            if not isinstance(prompt, str):
                raise RouteError("llama.cpp did not return a rendered prompt")
            check_scope()
            ids = request("/tokenize", {"content": prompt, "add_special": True, "parse_special": True}).get("tokens")
            if not isinstance(ids, list) or not ids:
                raise RouteError("llama.cpp did not return token IDs")
            count = len(ids)
            perf.checked_tokens = count
            if count > limit:
                perf.outcome = "input_limit"
                logger.info("llama.cpp split stage=%s input=%d limit=%d context=%d", stage, count, limit, window)
                raise InputTooLong(f"llama.cpp input has {count} tokens, limit {limit}")
            check_scope()
            value = request("/v1/chat/completions", payload, timeout=_INFERENCE_TIMEOUT)
            check_scope()
            perf.result(value)
            result = _response(value, self.model)
            usage = result.usage
            logger.info(
                "llama.cpp stage=%s model=%s route=%s context=%d input=%d served_input=%d output=%d finish=%s wait=%.2fs elapsed=%.2fs",
                stage, self.model, self.origin, window, count, usage.prompt_tokens,
                usage.completion_tokens, result.choices[0].finish_reason,
                started - waiting, time.monotonic() - started,
            )
            if usage.prompt_tokens != count:
                perf.outcome = "token_mismatch"
                raise RouteError("llama.cpp generation token count differs from the rendered preflight")
            if result.choices[0].finish_reason == "length":
                perf.outcome = "output_limit"
                raise OutputTooLong("llama.cpp reached the reserved output limit")
            if records is not None:
                perf.outcome = "invalid_records"
                choice = result.choices[0]
                if choice.finish_reason != "stop" or choice.message.tool_calls:
                    raise strata_records.BadRecords("unexpected non-text finish")
                choice.message.content = records.encode(choice.message.content or "")
                logger.info("Strata records validated stage=%s", stage)
            perf.outcome = "ok"
            return result


def _client(origin: str) -> httpx.Client:
    with _SYNC_CLIENTS_LOCK:
        client = _SYNC_CLIENTS.get(origin)
        if client is not None and not client.is_closed:
            return client
        if len(_SYNC_CLIENTS) >= 8:
            oldest_key, oldest_client = next(iter(_SYNC_CLIENTS.items()))
            _SYNC_CLIENTS.pop(oldest_key, None)
            try:
                oldest_client.close()
            except Exception:
                pass
        client = httpx.Client(
            base_url=origin,
            trust_env=False,
            follow_redirects=False,
            limits=_HTTP_LIMITS,
        )
        _SYNC_CLIENTS[origin] = client
        return client


def _reset_client(origin: str, expected: httpx.Client) -> None:
    to_close: httpx.Client | None = None
    with _SYNC_CLIENTS_LOCK:
        if _SYNC_CLIENTS.get(origin) is expected:
            to_close = _SYNC_CLIENTS.pop(origin)
    if to_close is not None:
        try:
            to_close.close()
        except Exception:
            pass


def _props_sleep_mark() -> float:
    return _sleep_offset() if _HAS_SLEEP_CLOCKS else 0.0


def _get_cached_props(origin: str, owner: object) -> dict | None:
    if _PROPS_CACHE_TTL <= 0:
        return None
    now = time.monotonic()
    sleep_mark = _props_sleep_mark()
    with _PROPS_CACHE_LOCK:
        per_origin = _PROPS_CACHE.get(owner)
        if per_origin is None:
            return None
        entry = per_origin.get(origin)
        if entry is None:
            return None
        cached_at, cached_sleep, payload = entry
        if now - cached_at >= _PROPS_CACHE_TTL or (
            _HAS_SLEEP_CLOCKS and sleep_mark - cached_sleep >= _MIN_SLEEP
        ):
            per_origin.pop(origin, None)
            return None
        return dict(payload)


def _set_cached_props(origin: str, owner: object, payload: dict) -> None:
    if _PROPS_CACHE_TTL <= 0:
        return
    with _PROPS_CACHE_LOCK:
        per_origin = _PROPS_CACHE.get(owner)
        if per_origin is None:
            per_origin = {}
            _PROPS_CACHE[owner] = per_origin
        if len(per_origin) >= 16:
            per_origin.clear()
        per_origin[origin] = (time.monotonic(), _props_sleep_mark(), dict(payload))


def _invalidate_props_cache(origin: str) -> None:
    with _PROPS_CACHE_LOCK:
        for per_origin in list(_PROPS_CACHE.values()):
            per_origin.pop(origin, None)


@contextmanager
def classifier_http_scope(cfg: ModelConfig) -> Iterator[None]:
    """Reuse one _RoundHTTP connection pool across turns in a classifier session."""
    if not (cfg.llama_cpp and _HAS_SLEEP_CLOCKS):
        yield
        return
    try:
        origin = Route.from_config(cfg).origin
    except RouteError:
        yield
        return
    with _RoundHTTP(origin) as session:
        token = _SCOPED_ROUND_HTTP.set(session)
        try:
            yield
        finally:
            _SCOPED_ROUND_HTTP.reset(token)


def _sleep_offset() -> float:
    # Darwin's raw monotonic clock includes sleep. The raw uptime clock stops
    # during sleep, so their difference is independent of wall-clock changes.
    return time.clock_gettime(time.CLOCK_MONOTONIC_RAW) - time.clock_gettime(time.CLOCK_UPTIME_RAW)


async def _wait_for_wake(before: float) -> None:
    while _sleep_offset() - before < _MIN_SLEEP:
        await asyncio.sleep(_WAKE_POLL_INTERVAL)


async def _request_until_wake(
    client: httpx.AsyncClient, method: str, path: str, data: dict | None, timeout: httpx.Timeout,
    perf: Performance | None = None,
) -> httpx.Response | None:
    before = _sleep_offset()
    request = asyncio.create_task(client.request(
        method, path, json=data, timeout=timeout,
        extensions={"trace": perf.async_trace} if perf is not None else None,
    ))
    wake = asyncio.create_task(_wait_for_wake(before))
    try:
        await asyncio.wait((request, wake), return_when=asyncio.FIRST_COMPLETED)
        if request.done():
            try:
                return request.result()
            except httpx.TransportError:
                if _sleep_offset() - before < _MIN_SLEEP:
                    raise
        else:
            wake.result()
        return None
    finally:
        request.cancel()
        wake.cancel()
        # Wait for the first request to release its connection before replaying it.
        await asyncio.gather(request, wake, return_exceptions=True)


async def _wait_for_service(client: httpx.AsyncClient) -> None:
    try:
        async with asyncio.timeout(_WAKE_NETWORK_TIMEOUT):
            while True:
                try:
                    response = await client.get("/health", timeout=2.0)
                    response.raise_for_status()
                    return
                except httpx.HTTPError:
                    await asyncio.sleep(_WAKE_POLL_INTERVAL)
    except TimeoutError:
        raise RouteError("llama.cpp is still unavailable after macOS wake") from None


class _RoundHTTP:
    """Keep one loop and TLS connection for preflight and inference in one classifier turn."""

    def __init__(self, origin: str):
        self.origin = origin
        self.client: httpx.AsyncClient | None = None
        self.clock: float | None = None

    def __enter__(self):
        self.runner = asyncio.Runner()
        self.runner.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            self.runner.run(self._close())
        finally:
            self.runner.close()

    async def _close(self):
        if self.client is not None:
            old, self.client = self.client, None
            await old.aclose()

    def reset(self) -> None:
        self.runner.run(self._close())

    def request(self, method, path, data, timeout, check_scope, perf=None):
        return self.runner.run(self._send(method, path, data, timeout, check_scope, perf))

    async def _send(self, method, path, data, timeout, check_scope, perf):
        for attempt in range(2):
            # A sleep can also fall between the three preflight calls.
            now = _sleep_offset()
            woke = self.clock is not None and now - self.clock >= _MIN_SLEEP
            if attempt or woke:
                await self._close()
            if self.client is None:
                self.client = httpx.AsyncClient(
                    base_url=self.origin,
                    trust_env=False,
                    follow_redirects=False,
                    limits=_HTTP_LIMITS,
                )
            if attempt or woke:
                await _wait_for_service(self.client)
                check_scope()
            self.clock = _sleep_offset()
            response = await _request_until_wake(self.client, method, path, data, timeout, perf)
            if response is not None:
                return response
            await self._close()
            if not attempt:
                if perf is not None:
                    perf.wake_retries += 1
                logger.info("llama.cpp classifier request interrupted by macOS sleep; retrying %s", path)
        raise RouteError(f"llama.cpp {path} interrupted by another macOS sleep")


def _response(value: dict, model: str) -> SimpleNamespace:
    try:
        choice, = value["choices"]
        usage = value["usage"]
        msg = choice["message"]
        finish = choice["finish_reason"]
        if (value["model"] != model or finish not in {"stop", "tool_calls", "length"}
                or any(type(usage[k]) is not int for k in ("prompt_tokens", "completion_tokens"))
                or msg.get("content") is not None and not isinstance(msg["content"], str)):
            raise ValueError
        calls = [
            SimpleNamespace(
                id=call.get("id") or f"call_{i}",
                function=SimpleNamespace(name=call["function"]["name"], arguments=call["function"]["arguments"]),
            )
            for i, call in enumerate(msg.get("tool_calls") or [])
        ]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise RouteError("llama.cpp returned an invalid completion") from None
    message = SimpleNamespace(content=msg.get("content"), tool_calls=calls)
    return SimpleNamespace(model=model, choices=[SimpleNamespace(message=message, finish_reason=finish)],
                           usage=SimpleNamespace(**usage))


def split_text(text: str) -> tuple[str, str] | None:
    """Split without dropping characters, near a line or word boundary if possible."""
    if len(text) < 2:
        return None
    middle = len(text) // 2
    cut = text.rfind("\n", middle // 2, middle + 1)
    if cut == -1:
        cut = text.rfind(" ", middle // 2, middle + 1)
    if 0 <= cut < len(text) - 1:
        middle = cut + 1
    return text[:middle], text[middle:]


def batches(
    items: list[_T], run: Callable[[list[_T]], _R], divide: Callable[[_T], tuple[_T, _T] | None],
) -> Iterator[_R]:
    """Try the whole batch first, preserving order and coverage when it must split."""
    try:
        result = run(items)
    except ContextLimit:
        if len(items) > 1:
            mid = len(items) // 2
            left, right = items[:mid], items[mid:]
        else:
            split = divide(items[0]) if items else None
            if split is None:
                raise
            left, right = [split[0]], [split[1]]
        yield from batches(left, run, divide)
        yield from batches(right, run, divide)
    else:
        yield result
