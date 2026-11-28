"use strict";

const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const {test} = require("node:test");

const source = readFileSync(join(__dirname, "Web/setup.js"), "utf8");

async function popup(replies, request) {
  const messages = [], elements = new Map();
  const document = {getElementById(id) {
    const element = {addEventListener(_type, listener) { this.click = (trusted = true) => listener({isTrusted: trusted}); }};
    elements.set(id, element);
    return element;
  }};
  const browser = {runtime: {async sendMessage(message) {
    messages.push(JSON.parse(JSON.stringify(message)));
    assert.ok(replies.length, "unexpected popup message");
    return replies.shift();
  }}, permissions: {request}};
  const flush = () => new Promise(resolve => setImmediate(resolve));
  let timer;
  vm.runInNewContext(source, {document, browser, setTimeout(callback, delay) { if (delay === 3000) timer = callback; }, clearTimeout() { timer = undefined; }});
  await flush();
  return {at: id => elements.get(id), messages, flush, tick: () => timer()};
}

test("connect is shown only when ready, and Connected requires the native enabled result", async () => {
  const ui = await popup([{status: "identified"}, {status: "connecting"}, {status: "enabled", profile: "not-shown"},
    {status: "disabled"}]);
  assert.equal(ui.at("enable").hidden, false);
  ui.at("enable").click(false);
  assert.deepEqual(ui.messages, ["identify"]);
  ui.at("enable").click(); await ui.flush();
  assert.equal(ui.at("state").textContent, "Connecting…");
  assert.equal(ui.at("check").hidden, true);
  ui.tick(); await ui.flush();
  assert.equal(ui.at("state").textContent, "Connected");
  assert.equal(ui.at("options").hidden, false);
  assert.equal(ui.at("enable").hidden, true);
  ui.at("disable").click(); await ui.flush();
  assert.equal(ui.at("state").textContent, "Disconnected");
});

test("replacement needs a separate confirmation for the same revision", async () => {
  const first = "first", second = "second";
  const ui = await popup([{status: "replacement_required", revision: first},
    {status: "stale_selection"}, {status: "replacement_required", revision: second}, {status: "connecting"}]);
  ui.at("confirmReplace").click();
  assert.deepEqual(ui.messages, ["identify"]);
  ui.at("replace").click();
  ui.at("confirmReplace").click(); await ui.flush();
  ui.at("check").click(); await ui.flush();
  ui.at("confirmReplace").click();
  assert.deepEqual(ui.messages, ["identify", {command: "replace", revision: first}, "identify"]);
  ui.at("replace").click(); ui.at("confirmReplace").click(); await ui.flush();
  assert.deepEqual(ui.messages.at(-1), {command: "replace", revision: second});
});

test("website access needs a trusted click and does not bind a profile", async () => {
  const grants = [];
  const ui = await popup([{status: "site_access_required"}, {status: "site_access_required"}], async value => {
    grants.push(JSON.parse(JSON.stringify(value)));
    return false;
  });
  assert.equal(ui.at("grant").hidden, false);
  assert.equal(ui.at("enable").hidden, true);
  ui.at("grant").click(false);
  assert.deepEqual(grants, []);
  ui.at("grant").click(); await ui.flush();
  assert.deepEqual(grants, [{origins: ["http://*/*", "https://*/*"]}]);
  assert.deepEqual(ui.messages, ["identify", "identify"]);
  assert.equal(ui.at("state").textContent, "Website access not granted");
  assert.equal(ui.at("grant").hidden, true);
  assert.equal(ui.at("check").hidden, false);
});

test("manual recheck acknowledges the click even when status stays the same", async () => {
  const ui = await popup([{status: "binding_unavailable"}, {status: "binding_unavailable"}]);
  ui.at("check").click();
  assert.equal(ui.at("state").textContent, "Checking connection…");
  await ui.flush();
  assert.equal(ui.at("state").textContent, "Profile connection unavailable");
  assert.equal(ui.at("check").textContent, "Checked");
});
