"""Prompt selection stays local to a configuration. Exercise both wire formats."""

from string import Formatter

import pytest

from openchronicle.config import Config, from_mapping
from openchronicle.config_editor import ConfigEditorError, validate_mapping
from openchronicle.mcp.server import _get_schema
from openchronicle.prompts import load
from openchronicle.writer import strata_records


@pytest.mark.parametrize("name", ["classifier", "compact", "schema", "session_reduce", "timeline_block"])
def test_language_is_explicit_and_keeps_template_fields(name):
    file = name + ".md"
    baseline = load(file)
    selected = load(file, language="zh-CN")
    assert baseline == load(file, language="default")
    assert "Simplified Chinese" in selected and "Simplified Chinese" not in baseline
    assert load(file) == baseline
    if name in {"session_reduce", "timeline_block"}:
        def fields(template):
            return [field for _, field, *_ in Formatter().parse(template) if field is not None]
        assert fields(baseline) == fields(selected)


def test_language_is_per_config_including_schema():
    zh = from_mapping({"writer": {"output_language": "zh-CN"}})
    validate_mapping({"writer": {"output_language": "zh-CN"}})
    assert Config().writer.output_language == "default"
    assert _get_schema(zh)["schema"] == load("schema.md", language="zh-CN")
    assert _get_schema(Config()) == _get_schema()
    assert _get_schema(zh) != _get_schema()


@pytest.mark.parametrize("value", ["fr", "../", "zh", False, 1, []])
def test_invalid_language_rejected_by_both_config_paths(value):
    with pytest.raises(ValueError):
        from_mapping({"writer": {"output_language": value}})
    with pytest.raises(ConfigEditorError):
        validate_mapping({"writer": {"output_language": value}})
    with pytest.raises(ValueError):
        load("schema.md", language=value)


@pytest.mark.parametrize("stage,file,marker", [
    ("timeline", "timeline_block.md", "Involving:"),
    ("reducer", "session_reduce.md", "Observed regularity:"),
])
@pytest.mark.parametrize("lang", ["default", "zh-CN"])
def test_strata_preserves_raw_bilingual_evidence_in_each_mode(stage, file, marker, lang):
    raw = 'Quoted 原句 "File.swift" https://example.org/api?id=7 /tmp/Example.py'
    text = load(file, language=lang).format(
        events_text=raw, blocks_text=raw, preceding_text="", event_daily_name="event.md",
        start_time="09:00", end_time="09:01", capture_count=1, block_count=1,
    )
    assert raw in text and marker in text
    packet = {"messages": [{"role": "user", "content": text}],
              "response_format": {"type": "json_object"}}
    assert strata_records.prepare(stage, packet, {}, False) is None
    parsed = strata_records.prepare(stage, packet, {"build_info": "Strata synthetic"}, False)
    assert parsed is not None and raw in parsed.prompt and marker in parsed.prompt
    assert ("Simplified Chinese" in parsed.prompt) == (lang == "zh-CN")
