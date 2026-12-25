"""Fit a text-only classifier request to its configured DeepSeek input budget."""

from __future__ import annotations

import copy
import importlib.util
import json
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..config import ClassifierConfig

READ_TOOLS = frozenset({"read_memory", "search_memory"})
_TIMELINE = "\n\n## Timeline blocks covering this session\n"
_PRECEDING_DAY = "\n\n## Preceding day (context, dedup anchor)\n"
_RETRIEVAL_NOTE = "\n\nIf you need earlier history or adjacent entity files"
_OMITTED = "\n[部分内容因输入预算已省略]\n"


class ClassifierBudgetError(RuntimeError):
    """Required input could not be prepared within the configured limit."""


def load(cfg: ClassifierConfig) -> ClassifierBudget | None:
    if cfg.max_input_tokens is None:
        return None
    if type(cfg.max_input_tokens) is not int or cfg.max_input_tokens < 1 or not cfg.tokenizer_dir:
        raise ClassifierBudgetError("classifier requires a positive input limit and tokenizer directory")
    return _load(cfg.max_input_tokens, Path(cfg.tokenizer_dir).expanduser().resolve())


@lru_cache(maxsize=4)
def _load(limit: int, directory: Path) -> ClassifierBudget:
    from tokenizers import Tokenizer

    try:
        tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        tokenizer.no_truncation()
        tokenizer.no_padding()
        spec = importlib.util.spec_from_file_location(
            "_openchronicle_deepseek_v41_encoding", directory / "deepseek_v41_encoding.py",
        )
        if spec is None or spec.loader is None:
            raise FileNotFoundError
        renderer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(renderer)
        return ClassifierBudget(limit, tokenizer, renderer)
    except Exception:
        raise ClassifierBudgetError("classifier tokenizer assets could not be loaded") from None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def bound_lookup(name: str, args: dict) -> dict:
    key = "tail_n" if name == "read_memory" else "top_k"
    requested = args.get(key, 4)
    return {**args, key: min(requested, 4) if type(requested) is int and requested > 0 else 4}


def _rows(value: dict) -> list:
    return value.get("entries") or value.get("results") or value.get("source_refs") or []


def _receipt(value: dict) -> dict:
    return {
        "partial": True,
        "source_refs": [
            {k: row[k] for k in ("id", "path", "timestamp", "superseded_by") if k in row}
            for row in _rows(value)[:4]
        ],
    }


def bound_llama_result(value: dict, parallel_calls: int) -> dict:
    """Bound auxiliary reads while keeping local references for follow-up calls."""
    cap = min(3_072, 6_144 // max(1, parallel_calls))
    if len(_json(value).encode()) <= cap:
        return value
    receipt = _receipt(value)
    references = receipt["source_refs"]
    remaining = cap - len(_json(receipt).encode())
    if not references or remaining < 0:
        return {"partial": True, "error": "Result exceeds budget; try a narrower lookup."}
    per_item = max(0, remaining // len(references) - 32)
    for ref, row in zip(references, _rows(value), strict=False):
        body = row.get("body", row.get("content", ""))
        if isinstance(body, str) and body and per_item >= 32:
            ref["excerpt"] = body.encode()[:per_item].decode(errors="ignore")
            if len(_json(receipt).encode()) > cap:
                ref.pop("excerpt")
    return receipt


def llama_read_receipts(messages: list[dict]) -> list[dict]:
    return [
        {**m, "content": _json(_receipt(json.loads(m["content"])))}
        if m["role"] == "tool" and m.get("name") in READ_TOOLS else m
        for m in messages
    ]


class ClassifierBudget:
    def __init__(self, limit, tokenizer, renderer):
        self.limit = limit
        self.tokenizer = tokenizer
        self.renderer = renderer

    def _ids(self, text: str) -> list[int]:
        return self.tokenizer.encode(text, add_special_tokens=False).ids

    def count(self, messages: list[dict], tools: list[dict] | None) -> int:
        # Apply the text-only path of the deployed V4.1 renderer. This uses
        # the served tool format and includes all tool calls and responses.
        conversation = copy.deepcopy(messages)
        for message in conversation:
            content = message.get("content")
            if content is not None and (
                not isinstance(content, str) or self.renderer.IMAGE_PLACEHOLDER in content
            ):
                raise ClassifierBudgetError("classifier tokenizer supports text messages")
            message["_image_indices"] = []
        if tools:
            system = next((m for m in conversation if m["role"] == "system"), None)
            if system is None:
                system = {"role": "system", "content": "", "_image_indices": []}
                conversation.insert(0, system)
            system["tools"] = tools
        try:
            rendered = self.renderer.encode_messages(
                conversation, thinking_mode="chat", reasoning_effort="high", image_order=[],
            )
        except (ValueError, TypeError, KeyError, AssertionError):
            raise ClassifierBudgetError("classifier prompt could not be rendered") from None
        return len(self._ids(rendered))

    def _excerpt(self, ids: list[int], keep: int) -> str:
        front = (keep + 1) // 2
        back = keep // 2
        return (
            self.tokenizer.decode(ids[:front], skip_special_tokens=False)
            + _OMITTED
            + (self.tokenizer.decode(ids[-back:], skip_special_tokens=False) if back else "")
        )

    def bound_result(self, value: dict, parallel_calls: int) -> dict:
        cap = min(2_048, 4_096 // max(1, parallel_calls))
        if len(self._ids(_json(value))) <= cap:
            return value
        compact = _receipt(value)
        refs = compact["source_refs"]
        if not refs or len(self._ids(_json(compact))) > cap:
            return {"partial": True, "error": "Result exceeds budget; use a narrower lookup."}
        room = max(0, cap - len(self._ids(_json(compact))))
        for ref, row in zip(refs, _rows(value), strict=False):
            source = row.get("body", row.get("content", ""))
            if not isinstance(source, str) or not source or room < 32:
                continue
            ids = self._ids(source)
            keep = max(0, room // len(refs) - 32)
            while keep:
                ref["excerpt"] = source if len(ids) <= keep else self._excerpt(ids, keep)
                if len(self._ids(_json(compact))) <= cap:
                    break
                keep //= 2
            else:
                ref.pop("excerpt", None)
        return compact

    def fit(self, messages: list[dict], tools: list[dict] | None) -> tuple[list[dict], int]:
        tokens = self.count(messages, tools)
        if tokens <= self.limit:
            return messages, tokens

        # Keep tool-call pairs intact, including all writes and acknowledgments.
        # Only the contents of older read-only responses become source pointers.
        packed = [message.copy() for message in messages]
        last_round = max((i for i, m in enumerate(packed) if m["role"] == "assistant"), default=0)
        reads = [m for m in packed if m["role"] == "tool" and m.get("name") in READ_TOOLS]
        for m in packed[:last_round]:
            if m["role"] == "tool" and m.get("name") in READ_TOOLS:
                m["content"] = _json(_receipt(json.loads(m["content"])))
        tokens = self.count(packed, tools)
        if tokens <= self.limit:
            return packed, tokens

        # Shorten auxiliary context before sacrificing the session summary.
        user = next((m for m in packed if m["role"] == "user"), None)
        if user is not None:
            for start, ends in (
                (_PRECEDING_DAY, (_RETRIEVAL_NOTE,)),
                (_TIMELINE, (_PRECEDING_DAY, _RETRIEVAL_NOTE)),
            ):
                fit = self._fit_section(user, start, ends, packed, tools)
                if fit is not None:
                    return packed, fit

        for m in reads:
            m["content"] = _json(_receipt(json.loads(m["content"])))
        tokens = self.count(packed, tools)
        if tokens > self.limit:
            raise ClassifierBudgetError("required classifier input exceeds its configured budget")
        return packed, tokens

    def _fit_section(self, user, start, ends, messages, tools):
        head, mark, body = user["content"].partition(start)
        positions = [body.find(end) for end in ends if end in body]
        if not mark or not positions:
            return None
        boundary = min(positions)
        ids = self._ids(body[:boundary])
        tail = body[boundary:]

        def render(keep):
            user["content"] = head + mark + self._excerpt(ids, keep) + tail
            return self.count(messages, tools)

        if render(0) > self.limit:
            return None
        low, high = 0, len(ids)
        while low < high:
            keep = (low + high + 1) // 2
            if render(keep) <= self.limit:
                low = keep
            else:
                high = keep - 1
        return render(low)
