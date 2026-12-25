from __future__ import annotations

import json

import pytest

from openchronicle.prompts import load
from openchronicle.writer import strata_records as sr
from openchronicle.writer.llama_cpp import OutputTooLong, Route, RouteError

PROPS = {"build_info": "Strata 0.1.81", "default_generation_settings": {"n_ctx": 65536}}
RAW = 'before "测试" ' + r"C:\Qwen\notes" + "\nend of text"
END = "<<<OC_END>>>"
E = "<<<OC_ENTRY>>>"
S = "<<<OC_SUMMARY>>>"
T = "<<<OC_TASK>>>"


def original(stage, raw=RAW):
    name = "timeline_block.md" if stage == "timeline" else "session_reduce.md"
    return load(name).format(
        events_text=raw,
        start_time="23:00",
        end_time="23:01",
        capture_count=1,
        blocks_text=raw,
        block_count=1,
        event_daily_name="test",
        preceding_text="",
    )


def setup(stage):
    return dict(
        response_format={"type": "json_object"},
        messages=[dict(role="user", content=original(stage))],
    )


@pytest.mark.parametrize("stage", ["timeline", "reducer"])
def test_scope_and_output(stage):
    body = setup(stage)
    assert not sr.prepare(stage, body, {}, False)
    assert not sr.prepare("classifier", body, PROPS, False)
    assert not sr.prepare(stage, dict(body, tools=[{}]), PROPS, False)
    assert not sr.prepare(stage, dict(body, response_format=None), PROPS, False)
    assert not sr.prepare(
        stage, dict(body, messages=[dict(role="user", content="unrelated")]), PROPS, False
    )
    spec = sr.prepare(stage, body, PROPS, False)
    assert spec and RAW in spec.prompt
    if stage == "timeline":
        assert json.loads(
            spec.encode(E + "\n[Notes] " + RAW + "\n" + E + "\n[Browser] ok\n" + END)
        ) == {"entries": ["[Notes] " + RAW, "[Browser] ok"]}
    else:
        assert json.loads(spec.encode(S + "信息" + T + "[23:00-23:01, Notes] " + RAW + END)) == {
            "summary": "信息",
            "sub_tasks": ["[23:00-23:01, Notes] " + RAW],
        }


@pytest.mark.parametrize(
    "text",
    [
        "",
        E + END,
        E + "[A] X",
        E + "[A] x" + END + "junk",
        E + "[A] x" + END + END,
        E + "[A] x" + END + "junk" + E + "[B] y" + END,
        E + "[A] x" + END + END + E + "[B] y" + END,
        E + END + E + "[B] y" + END,
        E + "[A] x" + END + "\n" + E + "[B] y",
        E + "[A] x" + T + "text" + END,
        E + "broken" + END,
    ],
)
def test_bad(text):
    with pytest.raises(sr.BadRecords):
        sr.prepare("timeline", setup("timeline"), PROPS, False).encode(text)


def test_per_entry_end_markers_and_outer_fence():
    tl = sr.prepare("timeline", setup("timeline"), PROPS, False)
    paired = f"{E}\n[Notes] {RAW}\n{END}\n\n{E}\n[Browser] ok\n{END}"
    assert json.loads(tl.encode(paired)) == {"entries": ["[Notes] " + RAW, "[Browser] ok"]}
    fenced = f"```text\n{E}\n[Notes] {RAW}\n{END}\n```"
    assert json.loads(tl.encode(fenced)) == {"entries": ["[Notes] " + RAW]}

    red = sr.prepare("reducer", setup("reducer"), PROPS, False)
    paired_red = (
        f"{S}\n信息\n{END}\n"
        f"{T}\n[23:00-23:01, Notes] {RAW}\n{END}\n\n"
        f"{T}\n[23:01-23:02, Browser] ok\n{END}"
    )
    assert json.loads(red.encode(paired_red)) == {
        "summary": "信息",
        "sub_tasks": ["[23:00-23:01, Notes] " + RAW, "[23:01-23:02, Browser] ok"],
    }


def test_collision():
    body = setup("timeline")
    body["messages"][0]["content"] = original("timeline", E + RAW)
    x = sr.prepare("timeline", body, PROPS, False)
    assert x.tag == "OCX" and E + RAW in x.prompt


@pytest.mark.parametrize("success,finish", [(True, "stop"), (False, "stop"), (False, "length")])
def test_completion(monkeypatch, ac_root, success, finish):
    req = []
    pre = []

    def call(self, path, data=None, **kw):
        if path == "/props":
            return PROPS
        if path == "/apply-template":
            assert "response_format" not in data
            pre.append(data["messages"][0]["content"])
            return {"prompt": "test"}
        if path == "/tokenize":
            return {"tokens": [1, 2, 3]}
        assert pre[-1] == data["messages"][0]["content"]
        req.append(path)
        return dict(
            model=self.model,
            choices=[
                dict(
                    finish_reason=finish,
                    message=dict(
                        role="assistant",
                        content=(
                            E + "[App] " + RAW + END if len(req) == 2 and success else "invalid"
                        ),
                    ),
                )
            ],
            usage=dict(prompt_tokens=3, completion_tokens=4),
        )

    monkeypatch.setattr(Route, "request", call)
    route = Route("http://127.0.0.1:9999", "fake", 100, 512)

    def go():
        return route.complete(
            "timeline", setup("timeline")["messages"], None, "auto", True, 0, lambda: None
        )

    if success:
        assert json.loads(go().choices[0].message.content) == {"entries": ["[App] " + RAW]}
    else:
        with pytest.raises(OutputTooLong if finish == "length" else RouteError):
            go()
    assert len(req) == (1 if finish == "length" else 2)
