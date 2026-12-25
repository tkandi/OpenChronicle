const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.resolve(__dirname, "../src/openchronicle/_console/app.js"), "utf8");
function page() {
  const elements = {};
  let tick, resume;
  class Clock extends Date { static now() { return Clock.time * 1000; } }
  Clock.time = 1800000000;
  const context = vm.createContext({
    document: { addEventListener(name, handler) { if(name === "visibilitychange") resume = handler; }, getElementById: id => elements[id] ??= { dataset: {}, lastChild: {} } },
    Date: Clock, setInterval: fn => { tick = fn; },
  });
  // Run the production summary renderer and poll timer without login or network.
  const end = source.indexOf("function detailPairs");
  const poll = source.split("\n").find(line => line.startsWith("async function loadLocal("));
  const refresh = source.slice(source.lastIndexOf("\nfunction refreshHealth("));
  vm.runInContext([source.slice(0, end), poll, refresh].join("\n"), context);
  vm.runInContext("state.loggedIn=true; state.localBusy=true; loadService=()=>{};", context);
  return {
    render(pipeline) { context.renderSummary({ pipeline, time: Clock.time }); },
    resume(age) { Clock.time += age; resume(); },
    advance(age) { Clock.time += age; tick(); },
    elements,
  };
}
const blocked = { time: 1800000000, state: "blocked", pending_count: 9 };

test("only recent, well-formed snapshots show a live alarm", () => {
  const ui = page();
  for (const fields of [{time: 1800000001}, {time: 1799999820}, {time:"1800000000"},
                        {state: "other"}, {pending_count: -1}, {alerts: [null]}]) {
    ui.render({content_privacy_enabled: true, health: {...blocked, ...fields}});
    const badge = ui.elements["pipeline-health"];
    assert.match(badge.textContent, /待刷新/);
    assert.doesNotMatch(badge.className, /warning/);
  }
});

test("a failed poll cannot freeze an old alarm, and recovery still works", () => {
  const ui = page();
  ui.render({content_privacy_enabled: true, health: blocked});
  const badge = ui.elements["pipeline-health"];
  assert.match(badge.textContent, /不可用/);
  ui.advance(179.99);
  assert.match(badge.className, /warning/);
  ui.advance(0.01);
  assert.match(badge.textContent, /待刷新/);
  ui.render({content_privacy_enabled: true, health: {time: 1800000180, state: "ready"}, capture_queue: {count: 1}});
  assert.match(badge.textContent, /积压/);
  ui.render({content_privacy_enabled: true, health: {time: 1800000180, state: "ready"}});
  assert.match(badge.className, /good/);
});

test("disabled inspection leaves queue history visible without alarms", () => {
  const ui = page();
  ui.render({content_privacy_enabled: false, health: blocked, capture_queue: {count: 9, expired: 3}});
  const badge = ui.elements["pipeline-health"];
  assert.match(badge.textContent, /已关闭/);
  assert.doesNotMatch(badge.className, /warning/);
  assert.equal(ui.elements["queue-count"].textContent, "9");
  assert.match(ui.elements["queue-note"].textContent, /累计过期 3/);
});

test("resuming a background tab expires the badge even during a hung poll", () => {
  const ui = page();
  ui.render({content_privacy_enabled: true, health: blocked});
  ui.resume(181);
  assert.match(ui.elements["pipeline-health"].textContent, /待刷新/);
});

test("configured retention survives a missing or unreadable queue", () => {
  const ui = page();
  ui.render({content_privacy_enabled: false, capture_queue: {retention_hours: 168}});
  assert.match(ui.elements["queue-note"].textContent, /保留 168 小时/);
  ui.render({content_privacy_enabled: false, capture_queue: {unavailable: true, retention_hours: 168}});
  assert.match(ui.elements["queue-note"].textContent, /保留 168 小时/);
  assert.match(ui.elements["queue-note"].textContent, /不可用/);
  assert.equal(ui.elements["queue-count"].textContent, "—");
  assert.doesNotMatch(ui.elements["loss-ranges"].textContent, /尚无/);
});
