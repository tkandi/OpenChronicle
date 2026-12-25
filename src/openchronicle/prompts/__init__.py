"""Packaged prompts with an explicit, per-config language selection."""

from __future__ import annotations

from importlib.resources import files

OUTPUT_LANGUAGES = ("default", "zh-CN")


def load(name: str, *, language: str = "default") -> str:
    """Choose a complete template without altering quoted source material."""
    if language not in OUTPUT_LANGUAGES:
        raise ValueError("Unsupported prompt language")
    directory = files("openchronicle.prompts")
    if language == "zh-CN":
        directory = directory.joinpath("zh-CN")
    return directory.joinpath(name).read_text(encoding="utf-8")
