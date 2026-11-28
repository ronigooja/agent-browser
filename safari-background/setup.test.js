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
  vm.runInNewContext(source, {document, browser, setTimeout() {}, clearTimeout() {}});
  await flush();
  return {at: id => elements.get(id), messages, flush};
}

test("connect is shown only when ready, and Connected requires the native enabled result", async () => {
  const ui = await popup([{status: "identified"}, {status: "connecting"}, {status: "enabled", profile: "not-shown"},
    {status: "disabled"}]);
  assert.equal(ui.at("enable").hidden, false);
  ui.at("enable").click(false);
  assert.deepEqual(ui.messages, ["identify"]);
  ui.at("enable").click(); await ui.flush();
  assert.match(ui.at("state").textContent, /Not verified/);
  ui.at("check").click(); await ui.flush();
  assert.equal(ui.at("state").textContent, "Connected.");
  assert.doesNotMatch(ui.at("detail").textContent, /not-shown/);
  ui.at("disable").click(); await ui.flush();
  assert.equal(ui.at("state").textContent, "Disconnected");
});

test("replacement needs a separate confirmation for the same revision", async () => {
  const first = "first", second = "second";
  const ui = await popup([{status: "replacement_required", revision: first},
    {status: "replacement_required", revision: second}, {status: "connecting"}]);
  ui.at("confirmReplace").click();
  assert.deepEqual(ui.messages, ["identify"]);
  ui.at("replace").click();
  ui.at("check").click(); await ui.flush();
  ui.at("confirmReplace").click();
  assert.deepEqual(ui.messages, ["identify", "identify"]);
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
  assert.match(ui.at("state").textContent, /still off/);
});
