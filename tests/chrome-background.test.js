const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { webcrypto } = require("node:crypto");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../chrome-background/extension/background.js"), "utf8");
const shared = fs.readFileSync(path.join(__dirname, "../extension/shared/read-page.js"), "utf8");
const noop = { addListener() {} };
const protocol = 5;
const png = "data:image/png;base64,iVBORw0KGgo=";

function production(initialTabs = [{ id: 1, url: "https://other.test/" }]) {
  const url = "https://example.com/";
  const tabs = new Map(initialTabs.map((tab, i) => [tab.id, {
    url, incognito: false, windowId: 1, active: i === 0, highlighted: i === 0, ...tab,
  }]));
  const events = {};
  const listener = name => ({ addListener(fn) { events[name] = fn; } });
  const calls = { create: [], remove: [], execute: [], snapshot: [], capture: [], grant: [], uninstall: [], update: [], debugger: [] };
  let receive, disconnect, reply;
  let frame = { frameId: 0, documentId: "document-one", documentLifecycle: "active", errorOccurred: false, url };
  let probe = { status: "ok", final_url: url, text: "Visible text", title: "Example" };
  let duringInjection = () => {};
  let failClose = false;
  let allSites = true;
  let captureAllowed = false;
  let captureEnabled = true;
  let image = png;
  let clock = Date.now();
  let duringCapture = () => {};
  let timerId = 0;
  const timers = new Map();
  let windows = [{ id: 1, type: "normal", incognito: false, focused: true }];
  const hooks = {};
  const populate = window => ({ ...window, tabs: [...tabs.values()].filter(tab => tab.windowId === window.id).map(tab => ({ ...tab })) });
  let context;
  const chrome = {
    runtime: {
      connectNative() {
        return { onMessage: { addListener(fn) { receive = fn; } },
          onDisconnect: { addListener(fn) { disconnect = fn; } },
          postMessage(value) { reply = JSON.parse(JSON.stringify(value)); } };
      },
      onInstalled: noop, onStartup: noop,
      getManifest: () => ({ version: "9.9.9" }),
    },
    management: { uninstallSelf: async options => {
      calls.uninstall.push({ options: { ...options }, reply });
      await hooks.uninstall?.();
    } },
    action: { onClicked: listener("toolbarClick") },
    alarms: { onAlarm: listener("alarm"), create: () => {} },
    permissions: { onRemoved: listener("permissionsRemoved"), contains: async ({ origins }) => {
      if (origins.join(",") === "<all_urls>") return captureAllowed;
      assert.equal(origins.join(","), "http://*/*,https://*/*");
      return allSites;
    }, request: async ({ origins }) => {
      calls.grant.push(origins.join(","));
      captureAllowed = true;
      return true;
    } },
    storage: { local: { get: async () => ({ captureEnabled }) }, onChanged: listener("storageChanged") },
    tabs: {
      query: async options => { assert.equal(options.windowType, "normal"); return [...tabs.values()].map(tab => ({ ...tab })); },
      get: async id => {
        if (!tabs.has(id)) throw Error("gone");
        const tab = { ...tabs.get(id) };
        hooks.getTab?.();
        return tab;
      },
      create: async options => {
        calls.create.push({ ...options });
        if (options.active) for (const tab of tabs.values()) if (tab.windowId === options.windowId) tab.active = tab.highlighted = false;
        const tab = { id: 42, windowId: options.windowId, incognito: false, url: options.url,
          active: options.active, highlighted: options.active };
        tabs.set(tab.id, tab);
        const created = { ...tab };
        hooks.createTab?.();
        return created;
      },
      update: async (id, options) => {
        calls.update.push({ id, ...options });
        const tab = tabs.get(id);
        if (!tab) throw Error("gone");
        if (options.active) for (const item of tabs.values()) if (item.windowId === tab.windowId) item.active = item.highlighted = false;
        Object.assign(tab, options);
        if (options.active) tab.highlighted = true;
        return {...tab};
      },
      remove: async id => {
        calls.remove.push(id);
        if (failClose) throw Error("uncertain");
        hooks.removeTab?.();
        tabs.delete(id);
        events.remove(id);
      },
      captureVisibleTab: async (windowId, options) => {
        calls.capture.push({ windowId, ...options });
        duringCapture();
        return image;
      },
      onRemoved: listener("remove"), onReplaced: listener("replace"), onActivated: listener("activate"),
      onHighlighted: listener("highlight"), onAttached: listener("attach"), onDetached: listener("detach"),
      onMoved: listener("move"), onUpdated: listener("update"),
    },
    windows: {
      get: async (id, options) => {
        hooks.getWindow?.();
        const window = windows.find(window => window.id === id);
        return window && options?.populate ? populate(window) : window;
      },
      getAll: async options => {
        assert.equal(options.populate, true);
        calls.snapshot.push(options);
        const result = windows.filter(window => (options.windowTypes ?? ["normal", "popup"]).includes(window.type)).map(populate);
        hooks.snapshot?.(calls.snapshot.length);
        return result;
      },
      getLastFocused: async () => windows[0],
      update: async (id, options) => {
        calls.update.push({ id, ...options });
        const window = windows.find(item => item.id === id);
        if (!window) throw Error("gone");
        if (options.focused) for (const item of windows) item.focused = false;
        Object.assign(window, options);
        return {...window};
      },
      create: async options => {
        calls.create.push({ ...options });
        const window = { id: 2, type: options.type, incognito: options.incognito, focused: options.focused };
        windows.push(window);
        tabs.set(43, { id: 43, windowId: window.id, incognito: false, url: options.url, active: true, highlighted: true });
        events.activate({ tabId: 43, windowId: window.id });
        events.highlight({ tabIds: [43], windowId: window.id });
        const created = populate(window);
        hooks.createWindow?.(window, created);
        return created;
      },
      onFocusChanged: listener("focus"), onRemoved: listener("windowRemoved"),
    },
    webNavigation: {
      getFrame: async options => { assert.equal(options.frameId, 0); return frame; },
      onHistoryStateUpdated: { addListener(fn) { events.history = fn; } },
      onCommitted: { addListener(fn) { events.committed = fn; } },
    },
    debugger: {
      attach: async (target, version) => { calls.debugger.push({ method: "attach", target: { ...target }, version }); },
      sendCommand: async (target, command, params) => {
        calls.debugger.push({ method: "sendCommand", target: { ...target }, command, params: { ...params } });
        await hooks.debuggerCommand?.(params);
      },
      detach: async target => { calls.debugger.push({ method: "detach", target: { ...target } }); },
    },
    scripting: {
      executeScript: async ({ func, ...options }) => {
        assert.ok(func === context.readPage || func === context.agentBrowserPageOperation);
        calls.execute.push(JSON.parse(JSON.stringify(options)));
        const documentId = frame.documentId;
        duringInjection();
        const result = options.args[0]?.kind === "capture_geometry" && !options.args[0].selector
          ? { crop: { x: 0, y: 0, width: 200, height: 100, viewport_width: 200, viewport_height: 100 }, ...probe } : probe;
        return [{ documentId, frameId: 0, result }];
      },
    },
  };
  context = vm.createContext({ chrome, URL, crypto: webcrypto, Date: { now: () => clock },
    setTimeout(fn, delay) { const id = ++timerId; timers.set(id, { fn, expires: clock + delay }); return id; },
    clearTimeout(id) { timers.delete(id); }, importScripts(name) {
    assert.equal(name, "read-page.js");
    vm.runInContext(shared, context);
  } });
  vm.runInContext(script, context);
  return {
    url, tabs, calls, events, hooks,
    frame(next) { frame = { ...frame, ...next }; },
    probe(next) { probe = { ...probe, ...next }; },
    duringInjection(fn) { duringInjection = fn; },
    duringCapture(fn) { duringCapture = fn; },
    captureAllowed(next = true) { captureAllowed = next; },
    captureEnabled(next) { captureEnabled = next; events.storageChanged({ captureEnabled: { newValue: next } }, "local"); },
    image(next) { image = next; },
    advance(ms) {
      clock += ms;
      for (const [id, timer] of timers) if (clock >= timer.expires) { timers.delete(id); timer.fn(); }
    },
    failClose() { failClose = true; },
    setAllSites(value) { allSites = value; },
    windows(value) { windows = value; },
    reconnect() { disconnect(); events.alarm({ name: "reconnect-native-host" }); },
    async raw(message) { await receive(message); return reply; },
    async request(operation, payload = {}, expires = clock + 1000) {
      reply = undefined;
      await receive({ v: protocol, id: "request", operation, payload, expires });
      assert.equal(reply.id, "request");
      assert.equal(reply.v, protocol);
      const { status, ...data } = reply;
      delete data.v;
      delete data.id;
      return { status, ...data };
    },
  };
}

test("setup and page operations refuse missing all-site access without opening a tab", async () => {
  const browser = production();
  browser.setAllSites(false);
  assert.equal((await browser.request("status")).status, "permission_required");
  assert.equal((await browser.request("open", { url: browser.url, window_ref: null })).status, "permission_required");
  assert.deepEqual(browser.calls.create, []);
  browser.setAllSites(true);
  assert.equal((await browser.request("status")).status, "ok");
});

test("click_at dispatches trusted input at normalized viewport coordinates", async () => {
  const browser = production();
  const { tab: { ref } } = await open(browser);
  browser.probe({ crop: { viewport_width: 1000, viewport_height: 800 } });
  const payload = { ref, expected_url: browser.url, x: 0.5, y: 0.5 };
  assert.deepEqual(await browser.request("click_at", payload), { status: "ok", final_url: browser.url });
  assert.deepEqual(browser.calls.execute.at(-1).args, [{ kind: "capture_geometry", expectedURL: browser.url, solving: true }]);
  assert.deepEqual(browser.calls.debugger, [
    { method: "attach", target: { tabId: 42 }, version: "1.3" },
    { method: "sendCommand", target: { tabId: 42 }, command: "Input.dispatchMouseEvent",
      params: { type: "mousePressed", x: 500, y: 400, button: "left", clickCount: 1 } },
    { method: "sendCommand", target: { tabId: 42 }, command: "Input.dispatchMouseEvent",
      params: { type: "mouseReleased", x: 500, y: 400, button: "left", clickCount: 1 } },
    { method: "detach", target: { tabId: 42 } },
  ]);
  for (const invalid of [{ x: -0.1 }, { y: 1.1 }, { x: NaN }, { x: "0.5" }, { solving: true }]) {
    assert.equal((await browser.request("click_at", { ...payload, ...invalid })).status, "invalid_request");
  }
});

test("click_at slides with a drag between start and end coordinates", async () => {
  const browser = production();
  const { tab: { ref } } = await open(browser);
  browser.probe({ crop: { viewport_width: 1000, viewport_height: 800 } });
  const payload = { ref, expected_url: browser.url, x: 0.2, y: 0.5, to_x: 0.8, to_y: 0.5 };
  assert.deepEqual(await browser.request("click_at", payload), { status: "ok", final_url: browser.url });
  const drags = browser.calls.debugger.filter(call => call.command === "Input.dispatchMouseEvent");
  assert.equal(drags[0].params.type, "mousePressed");
  assert.deepEqual({ x: drags[0].params.x, y: drags[0].params.y }, { x: 200, y: 400 });
  const moves = drags.filter(call => call.params.type === "mouseMoved");
  assert.equal(moves.length, 8);
  assert.ok(moves.every(call => call.params.buttons === 1 && call.params.button === "left"));
  assert.deepEqual({ x: moves.at(-1).params.x, y: moves.at(-1).params.y }, { x: 800, y: 400 });
  const release = drags.at(-1).params;
  assert.equal(release.type, "mouseReleased");
  assert.deepEqual({ x: release.x, y: release.y }, { x: 800, y: 400 });
  for (const invalid of [{ to_x: 0.8 }, { to_y: 0.5 }, { to_x: -0.1, to_y: 0.5 }, { to_x: 0.8, to_y: "0.5" }]) {
    const base = { ref, expected_url: browser.url, x: 0.2, y: 0.5 };
    assert.equal((await browser.request("click_at", { ...base, ...invalid })).status, "invalid_request");
  }
});

test("click_at detaches after a debugger failure", async () => {
  const browser = production();
  const { tab: { ref } } = await open(browser);
  browser.hooks.debuggerCommand = () => { throw Error("dispatch failed"); };
  assert.equal((await browser.request("click_at", { ref, expected_url: browser.url, x: 0, y: 1 })).status, "action_unavailable");
  assert.equal(browser.calls.debugger.at(-1).method, "detach");
});

async function open(browser) {
  const snapshot = await browser.request("window_snapshot");
  if (snapshot.status !== "ok") return snapshot;
  return browser.request("open", { url: browser.url, window_ref: snapshot.windows[0]?.ref ?? null });
}

test("window snapshots expose only regular windows and open uses exactly the selected reference once", async () => {
  const browser = production([{ id: 1 }, { id: 2, windowId: 2, active: true, highlighted: true }]);
  browser.windows([{ id: 1, type: "normal", incognito: false, focused: true },
    { id: 2, type: "normal", incognito: false, focused: false },
    { id: 3, type: "popup", incognito: false, focused: false }]);
  const snapshot = await browser.request("window_snapshot");
  assert.equal(snapshot.status, "ok");
  assert.equal(snapshot.can_create_window, false);
  assert.deepEqual(snapshot.windows.map(({ focused, ready }) => ({ focused, ready })),
    [{ focused: true, ready: true }, { focused: false, ready: true }]);
  assert.equal(snapshot.last_focused_ref, snapshot.windows[0].ref);
  const ref = snapshot.windows[1].ref;
  assert.ok(ref.length > 0 && ref.length <= 128);
  assert.equal((await browser.request("open", { url: browser.url, window_ref: ref })).status, "ok");
  assert.equal(browser.calls.create[0].windowId, 2);
  assert.equal((await browser.request("open", { url: browser.url, window_ref: ref })).status, "window_snapshot_unavailable");
  assert.equal(browser.calls.create.length, 1);
});

test("window references expire, invalidate on replacement and cannot authorize null with existing windows", async () => {
  const browser = production();
  assert.equal((await browser.request("open", { url: browser.url })).status, "invalid_request");
  assert.equal((await browser.request("open", { url: browser.url, window_ref: "x".repeat(129) })).status, "invalid_request");
  let snapshot = await browser.request("window_snapshot");
  assert.equal((await browser.request("open", { url: browser.url, window_ref: null })).status, "window_snapshot_unavailable");
  snapshot = await browser.request("window_snapshot");
  browser.events.windowRemoved(1);
  assert.equal((await browser.request("open", { url: browser.url, window_ref: snapshot.windows[0].ref })).status, "window_snapshot_unavailable");
  snapshot = await browser.request("window_snapshot");
  browser.advance(10000);
  assert.equal((await browser.request("open", { url: browser.url, window_ref: snapshot.windows[0].ref })).status, "window_snapshot_unavailable");
  browser.windows([]);
  snapshot = await browser.request("window_snapshot");
  assert.equal(snapshot.can_create_window, true);
  browser.windows([{ id: 2, type: "popup", incognito: false, focused: true }]);
  assert.equal((await browser.request("open", { url: browser.url, window_ref: null })).status, "window_snapshot_unavailable");
  for (const type of ["panel", "app", "devtools"]) {
    browser.windows([{ id: 2, type, incognito: false, focused: true }]);
    assert.deepEqual(await browser.request("window_snapshot"), { status: "ok", windows: [], can_create_window: false });
  }
  assert.deepEqual(browser.calls.create, []);
});

async function captureTab(browser, extra = {}) {
  const { tabs } = await browser.request("list");
  return { ref: tabs[0].ref, expected_url: browser.url, ...extra };
}

test("optional capture permission requires a toolbar gesture and never changes read permission", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  const capture = await captureTab(browser);
  const missing = await browser.request("capture", capture);
  assert.equal(missing.status, "capture_permission_required");
  assert.match(missing.message, /toolbar.*popup/);
  assert.deepEqual(browser.calls.grant, []);
  assert.deepEqual(browser.calls.capture, []);
  assert.equal((await browser.request("status")).status, "ok");
  assert.equal((await browser.request("read", capture)).status, "ok");
  browser.captureAllowed();
  assert.deepEqual(await browser.request("capture", capture), { status: "ok", final_url: browser.url, image: png });
  assert.equal((await browser.request("capture", capture)).status, "ok");
  assert.deepEqual(browser.calls.grant, []);
  assert.deepEqual(browser.calls.update, []);
});

test("capture is bound to the active tab in its focused normal window and its top document", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  browser.captureAllowed();
  const capture = await captureTab(browser, { selector: "main" });
  const crop = { x: 4, y: 5, width: 22, height: 31, viewport_width: 200, viewport_height: 100 };
  browser.probe({ crop });
  assert.deepEqual(await browser.request("capture", capture), { status: "ok", final_url: browser.url, image: png, crop });
  const injection = { target: { tabId: 1, documentIds: ["document-one"] }, world: "ISOLATED",
    args: [{ kind: "capture_geometry", expectedURL: browser.url, selector: "main" }] };
  assert.deepEqual(browser.calls.execute, [injection, injection]);
  assert.deepEqual(browser.calls.capture, [{ windowId: 1, format: "png" }]);
  browser.tabs.get(1).active = false;
  assert.equal((await browser.request("capture", capture)).status, "capture_unavailable");
  browser.tabs.get(1).active = true;
  browser.windows([{ id: 1, type: "normal", incognito: false, focused: false }]);
  assert.equal((await browser.request("capture", capture)).status, "capture_unavailable");
  assert.equal(browser.calls.capture.length, 1);
  assert.deepEqual(browser.calls.update, []);
});

test("navigation, focus and activation races discard pixels, including a switch away and back", async () => {
  for (const change of [
    b => b.frame({ documentId: "changed-document" }),
    b => b.events.history({ tabId: 1, frameId: 0 }),
    b => { b.events.focus(2); b.events.focus(1); },
    b => { b.events.activate({ tabId: 2, windowId: 1 }); b.events.activate({ tabId: 1, windowId: 1 }); },
  ]) {
    const browser = production([{ id: 1, title: "Example" }]);
    browser.captureAllowed();
    const capture = await captureTab(browser);
    browser.duringCapture(() => change(browser));
    assert.deepEqual(await browser.request("capture", capture), { status: "target_changed" });
  }
});

test("human verification and unstable crop geometry stop pixel delivery", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  browser.captureAllowed();
  const capture = await captureTab(browser, { selector: "main" });
  browser.probe({ status: "verification_required" });
  assert.deepEqual(await browser.request("capture", capture), { status: "verification_required", final_url: browser.url });
  assert.deepEqual(browser.calls.capture, []);
  const crop = { x: 4, y: 5, width: 22, height: 31, viewport_width: 200, viewport_height: 100 };
  browser.probe({ status: "ok", crop });
  browser.duringCapture(() => browser.probe({ crop: { ...crop, x: 42 } }));
  assert.equal((await browser.request("capture", capture)).status, "capture_unavailable");
  browser.duringCapture(() => browser.probe({ status: "verification_required" }));
  assert.deepEqual(await browser.request("capture", capture), { status: "verification_required", final_url: browser.url });
});

test("large screenshots stream in ordered, bounded chunks and cannot be replayed after teardown", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  browser.captureAllowed();
  const capture = await captureTab(browser);
  const image = png.slice(0, -1) + "a".repeat(100001);
  browser.image(image);
  const begin = await browser.request("capture", capture);
  assert.equal(begin.status, "ok");
  assert.equal(begin.image, undefined);
  assert.equal(begin.image_length, image.length);
  const image_ref = begin.image_ref;
  assert.equal((await browser.request("capture_chunk", { image_ref, offset: 1 })).status, "capture_transfer_unavailable");
  let restored = "";
  while (restored.length < image.length) {
    const offset = restored.length;
    const chunk = await browser.request("capture_chunk", { image_ref, offset });
    assert.equal(chunk.status, "ok");
    assert.ok(chunk.data.length <= 48000);
    restored += chunk.data;
    assert.equal(chunk.next_offset, restored.length);
    assert.equal((await browser.request("capture_chunk", { image_ref, offset })).status, "capture_transfer_unavailable");
  }
  assert.equal(restored, image);
  const expires = (await browser.request("capture", capture)).image_ref;
  assert.notEqual(expires, image_ref);
  browser.advance(30001);
  assert.equal((await browser.request("capture_chunk", { image_ref: expires, offset: 0 })).status, "capture_transfer_unavailable");
  const revoked = (await browser.request("capture", capture)).image_ref;
  browser.captureAllowed(false);
  browser.events.permissionsRemoved();
  assert.equal((await browser.request("capture_chunk", { image_ref: revoked, offset: 0 })).status, "capture_permission_required");
  browser.captureAllowed();
  const disconnected = (await browser.request("capture", capture)).image_ref;
  browser.reconnect();
  assert.equal((await browser.request("capture_chunk", { image_ref: disconnected, offset: 0 })).status, "capture_transfer_unavailable");
  browser.image(png + "a".repeat(12 * 1024 * 1024));
  assert.equal((await browser.request("capture", await captureTab(browser))).status, "response_too_large");
});

test("self-uninstall calls the official API once and does not claim persistent removal", async () => {
  const browser = production();
  browser.setAllSites(false);
  assert.equal((await browser.request("uninstall", { extra: true })).status, "invalid_request");
  assert.equal((await browser.request("uninstall")).status, "uninstall_unverified");
  assert.equal((await browser.request("uninstall")).status, "uninstall_unverified");
  assert.deepEqual(browser.calls.uninstall, [{ options: { showConfirmDialog: false }, reply: undefined }]);
});

test("browser rejection of self-uninstall leaves the connection usable", async () => {
  const browser = production();
  browser.hooks.uninstall = () => { throw new Error("blocked"); };
  assert.equal((await browser.request("uninstall")).status, "uninstall_rejected");
  assert.equal((await browser.request("status")).status, "ok");
  assert.equal(browser.calls.uninstall.length, 1);
});

test("native disconnect during self-uninstall cannot produce a result or retry the write", async () => {
  const browser = production();
  browser.hooks.uninstall = () => browser.reconnect();
  const reply = await browser.raw({ v: protocol, id: "uninstall", operation: "uninstall", payload: {},
    expires: Date.now() + 1000 });
  assert.equal(reply, undefined);
  assert.equal(browser.calls.uninstall.length, 1);
});

test("list is bounded and validates regular tab metadata", async () => {
  const browser = production(Array.from({length: 35}, (_, id) => ({id: id + 1, url: `https://example.com/${id}`, title: `Tab ${id}`})));
  const result = await browser.request("list");
  assert.equal(result.status, "ok");
  assert.equal(result.tabs.length, 32);
  assert.equal(result.truncated, true);
  assert.equal(result.tabs[0].window_id, 1);
  assert.equal(result.tabs[0].active, true);
  assert.equal((await browser.request("list", {extra: true})).status, "invalid_request");
});

test("page pins its document and does not confirm a changed action", async () => {
  const browser = production([{id: 1, url: "https://example.com/", title: "Example"}]);
  const list = await browser.request("list");
  const payload = {ref: list.tabs[0].ref, expected_url: browser.url, kind: "snapshot"};
  assert.equal((await browser.request("page", payload)).status, "ok");
  assert.deepEqual(browser.calls.execute[0].target.documentIds, ["document-one"]);
  browser.duringInjection(() => browser.frame({documentId: "document-two"}));
  assert.equal((await browser.request("page", payload)).status, "read_unavailable");
  browser.duringInjection(() => browser.frame({documentId: "document-three"}));
  assert.equal((await browser.request("page", {...payload, kind: "click", selector: "button"})).status, "action_unconfirmed");
  assert.equal((await browser.request("page", {...payload, script: "alert(1)"})).status, "invalid_request");
});

test("page forwards click, press and submit to the page probe", async () => {
  const browser = production([{id: 1, url: "https://example.com/", title: "Example"}]);
  const ref = (await browser.request("list")).tabs[0].ref;
  for (const [kind, fields] of [["click", {selector: "button"}], ["press", {key: "Delete"}], ["submit", {selector: "form"}]]) {
    assert.equal((await browser.request("page", {ref, expected_url: browser.url, kind, ...fields})).status, "ok");
    const options = browser.calls.execute.at(-1).args[0];
    assert.equal(options.kind, kind);
    for (const [key, value] of Object.entries(fields)) assert.equal(options[key], value);
  }
});

test("explicit foreground open creates an active tab without cleanup ownership", async () => {
  const browser = production();
  const result = await browser.request("front_open", {url: browser.url});
  assert.equal(result.status, "ok");
  assert.equal(result.created, true);
  assert.equal(result.tab.url, browser.url);
  assert.equal(result.ownership, undefined);
  assert.equal(browser.calls.create[0].active, true);
  assert.equal((await browser.request("front_open", {url: browser.url, extra: true})).status, "invalid_request");
});

test("foreground open creates a focused normal window when none exist", async () => {
  const browser = production([]);
  browser.windows([]);
  const result = await browser.request("front_open", {url: browser.url});
  assert.equal(result.status, "ok");
  assert.equal(result.created, true);
  assert.equal(result.tab.url, browser.url);
  assert.deepEqual(browser.calls.create[0], {url: browser.url, type: "normal", incognito: false, focused: true});
});

test("foreground window creation rejects unconfirmed results", async () => {
  for (const change of [
    (browser, window, created) => { created.focused = false; },
    (browser, window, created) => { created.tabs[0].url = "https://elsewhere.test/"; },
    (browser, window, created) => { created.tabs.push({...created.tabs[0], id: 44}); },
    (browser, window) => { window.focused = false; },
    (browser) => { browser.tabs.get(43).url = "https://elsewhere.test/"; },
  ]) {
    const browser = production([]);
    browser.windows([]);
    browser.hooks.createWindow = (window, created) => change(browser, window, created);
    assert.equal((await browser.request("front_open", {url: browser.url})).status, "open_unconfirmed");
  }
});

test("foreground open does not create a window when only a non-normal window exists", async () => {
  const browser = production([]);
  browser.windows([{id: 1, type: "popup", incognito: false, focused: true}]);
  assert.equal((await browser.request("front_open", {url: browser.url})).status, "window_snapshot_unavailable");
  assert.equal(browser.calls.create.length, 0);
});

test("foreground open never confirms a redirected or uncertain created tab", async () => {
  const browser = production();
  browser.hooks.createTab = () => { browser.tabs.get(42).url = "https://elsewhere.test/"; };
  assert.equal((await browser.request("front_open", {url: browser.url})).status, "open_unconfirmed");
  assert.equal(browser.calls.create.length, 1);
});

test("foreground open returns an existing candidate without touching it and refuses ambiguity", async () => {
  const browser = production([{id: 1, url: "https://example.com/", title: "Example"}]);
  const result = await browser.request("front_open", {url: browser.url});
  assert.equal(result.status, "ok");
  assert.equal(result.created, false);
  assert.equal(browser.calls.create.length, 0);
  assert.equal(browser.calls.execute.length, 0);
  const ambiguous = production([{id: 1, url: browser.url}, {id: 2, url: browser.url}]);
  assert.equal((await ambiguous.request("front_open", {url: browser.url})).status, "tab_ambiguous");
  assert.equal(ambiguous.calls.create.length, 0);
});

test("find returns same origin and path candidates with generation-scoped references and excludes private tabs", async () => {
  const browser = production([{ id: 1 }, { id: 2, url: "https://example.com/?added=1" },
    { id: 3, incognito: true }, { id: 4, url: "https://example.com/child" },
    { id: 5, pendingUrl: "https://other.test/" }]);
  assert.deepEqual(await browser.request("status"), { status: "ok", version: "9.9.9" });
  const found = await browser.request("find", { url: "https://EXAMPLE.COM:443" });
  assert.deepEqual(found.tabs.map(tab => tab.url), [browser.url, browser.url + "?added=1"]);
  assert.notEqual(found.tabs[0].ref, found.tabs[1].ref);
  browser.reconnect();
  assert.notEqual((await browser.request("find", { url: browser.url })).tabs[0].ref, found.tabs[0].ref);
});

test("created tabs preserve selection and focus and only one cleanup attempt is allowed", async () => {
  const browser = production();
  const opened = await open(browser);
  assert.equal(opened.created, true);
  assert.equal(browser.tabs.get(1).active, true);
  assert.equal(browser.tabs.get(42).active, false);
  assert.equal(browser.calls.snapshot.length, 3);
  assert.deepEqual(browser.calls.create, [{ windowId: 1, url: browser.url, active: false }]);
  const payload = { ref: opened.tab.ref, ownership: opened.ownership };
  browser.failClose();
  assert.equal((await browser.request("close", payload)).status, "cleanup_unconfirmed");
  assert.equal((await browser.request("close", payload)).status, "cleanup_unconfirmed");
  assert.deepEqual(browser.calls.remove, [42]);
  browser.reconnect();
  assert.equal((await browser.request("close", payload)).status, "cleanup_instance_changed");
  assert.deepEqual(browser.calls.remove, [42]);
});

test("cleanup ownership is irrevocably relinquished on tab selection or adoption", async () => {
  for (const adopt of [
    b => b.events.activate({ tabId: 42, windowId: 1 }),
    b => b.events.highlight({ tabIds: [1, 42], windowId: 1 }),
    b => b.events.detach(42, { oldWindowId: 1 }),
    b => b.events.attach(42, { newWindowId: 1 }),
    b => b.events.move(42, { windowId: 1 }),
    b => b.events.update(42, { pinned: true }),
    b => b.events.update(42, { groupId: 3 }),
  ]) {
    const browser = production();
    const opened = await open(browser);
    assert.equal(opened.status, "ok");
    adopt(browser); // The tab looks inactive and in the original window again by cleanup time.
    const payload = { ref: opened.tab.ref, ownership: opened.ownership };
    assert.equal((await browser.request("close", payload)).status, "cleanup_unconfirmed");
    assert.deepEqual(browser.calls.remove, []);
  }
});

test("cleanup refuses insufficient or changed final tab state even without an event", async () => {
  for (const override of [{ active: true }, { active: undefined }, { highlighted: true }, { windowId: 2 }, { incognito: true }]) {
    const browser = production();
    const opened = await open(browser);
    Object.assign(browser.tabs.get(42), override);
    const payload = { ref: opened.tab.ref, ownership: opened.ownership };
    assert.equal((await browser.request("close", payload)).status, "cleanup_unconfirmed");
    Object.assign(browser.tabs.get(42), { active: false, highlighted: false, windowId: 1, incognito: false });
    assert.equal((await browser.request("close", payload)).status, "cleanup_unconfirmed");
    assert.deepEqual(browser.calls.remove, []);
  }
});

test("cleanup detects adoption and identity races during asynchronous checks", async () => {
  for (const [hook, change, status, removals] of [
    ["getWindow", b => b.events.activate({ tabId: 42, windowId: 1 }), "cleanup_unconfirmed", []],
    ["getTab", b => b.events.detach(42, { oldWindowId: 1 }), "cleanup_unconfirmed", []],
    ["getTab", b => b.events.replace(42, 42), "cleanup_tab_not_found", []],
    ["removeTab", b => b.events.activate({ tabId: 42, windowId: 1 }), "cleanup_unconfirmed", [42]],
    ["removeTab", b => b.events.replace(99, 42), "cleanup_unconfirmed", [42]],
  ]) {
    const browser = production();
    const opened = await open(browser);
    browser.hooks[hook] = () => change(browser);
    assert.equal((await browser.request("close", { ref: opened.tab.ref, ownership: opened.ownership })).status, status);
    assert.deepEqual(browser.calls.remove, removals);
  }
});

test("background open returns uncertainty without ownership or fallback on changed evidence", async () => {
  for (const race of [
    b => { b.tabs.get(42).active = true; b.tabs.get(1).active = false; },
    b => { b.tabs.get(42).highlighted = true; },
    b => { b.tabs.get(1).highlighted = false; },
    b => { b.tabs.get(42).windowId = 2; },
    b => b.events.activate({ tabId: 42, windowId: 1 }),
    b => b.events.replace(99, 42),
    b => b.events.focus(-1),
    b => { b.hooks.snapshot = count => { if (count === 3) b.events.activate({ tabId: 42, windowId: 1 }); }; },
    b => b.windows([{ id: 1, type: "normal", incognito: false, focused: false }]),
    b => { b.hooks.snapshot = count => { if (count === 3) throw Error("lost snapshot"); }; },
    b => { throw Error("unknown create outcome"); },
  ]) {
    const browser = production();
    browser.hooks.createTab = () => race(browser);
    assert.deepEqual(await open(browser), { status: "open_unconfirmed" });
    assert.deepEqual(browser.calls.create, [{ windowId: 1, url: browser.url, active: false }]);
    assert.deepEqual(browser.calls.remove, []);
  }
});

test("background open does not write when the pre-open selection or focus cannot be confirmed", async () => {
  for (const invalidate of [
    b => { b.tabs.get(1).active = false; },
    b => b.windows([{ id: 1, type: "normal", incognito: false }]),
    b => { b.hooks.snapshot = () => b.events.focus(1); },
  ]) {
    const browser = production();
    invalidate(browser);
    assert.deepEqual(await open(browser), { status: "window_snapshot_unavailable" });
    assert.deepEqual(browser.calls.create, []);
  }
});

test("zero-window open verifies the sole new window remains unfocused and grants no active-tab cleanup", async () => {
  const browser = production([]);
  browser.windows([]);
  const opened = await open(browser);
  assert.equal(opened.status, "ok");
  assert.equal(opened.created, true);
  assert.equal(opened.tab.url, browser.url);
  assert.equal("ownership" in opened, false);
  assert.equal(browser.tabs.get(43).active, true);
  assert.equal(browser.calls.snapshot.length, 3);
  assert.deepEqual(browser.calls.create, [{ url: browser.url, type: "normal", incognito: false, focused: false }]);
  assert.equal((await browser.request("close", { ref: opened.tab.ref, ownership: webcrypto.randomUUID() })).status, "cleanup_unconfirmed");
  assert.deepEqual(browser.calls.remove, []);
});

test("zero-window focus changes or inconclusive observations never trigger a fallback", async () => {
  for (const race of [
    (b, window) => { window.focused = true; },
    (b, window) => { b.events.focus(window.id); b.events.focus(-1); },
    b => { b.windows([]); },
    b => { b.tabs.set(44, { ...b.tabs.get(43), id: 44, active: false }); },
    () => { throw Error("unknown create outcome"); },
  ]) {
    const browser = production([]);
    browser.windows([]);
    browser.hooks.createWindow = window => race(browser, window);
    assert.deepEqual(await open(browser), { status: "open_unconfirmed" });
    assert.deepEqual(browser.calls.create, [{ url: browser.url, type: "normal", incognito: false, focused: false }]);
    assert.deepEqual(browser.calls.remove, []);
  }
});

test("an ineligible visible window is not treated as zero windows", async () => {
  const browser = production([]);
  browser.windows([{ id: 1, type: "popup", incognito: false, focused: true }]);
  assert.deepEqual(await open(browser), { status: "window_snapshot_unavailable" });
  assert.deepEqual(browser.calls.create, []);
});

test("close reports success once and never closes a replacement tab", async () => {
  const browser = production();
  const opened = await open(browser);
  const payload = { ref: opened.tab.ref, ownership: opened.ownership };
  assert.equal((await browser.request("close", payload)).status, "closed");
  assert.equal((await browser.request("close", payload)).status, "cleanup_tab_not_found");
  const newer = await open(browser);
  browser.events.replace(42, 42);
  assert.equal((await browser.request("close", { ref: newer.tab.ref, ownership: newer.ownership })).status, "cleanup_tab_not_found");
  assert.deepEqual(browser.calls.remove, [42]);
});

test("read pins the shared isolated function to the observed main document", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  const { tabs: [tab] } = await browser.request("find", { url: browser.url });
  const args = { ref: tab.ref, expected_url: browser.url, selector: "main", wait_for_selector: "#ready", include_links: true };
  assert.equal((await browser.request("read", args)).text, "Visible text");
  assert.deepEqual(browser.calls.execute, [{ target: { tabId: 1, documentIds: ["document-one"] }, world: "ISOLATED",
    args: [{ expectedURL: browser.url, selector: "main", waitForSelector: "#ready", includeLinks: true }] }]);
  browser.duringInjection(() => browser.frame({ documentId: "document-two" }));
  assert.deepEqual(await browser.request("read", args), { status: "target_changed", final_url: browser.url, read_guard: "document_identity_changed" });
  // A same-document history update leaves the URL and document identity unchanged, so it does not block a read.
  browser.duringInjection(() => browser.events.history({ tabId: 1, frameId: 0 }));
  assert.equal((await browser.request("read", args)).text, "Visible text");
  // A committed navigation still invalidates the read.
  browser.duringInjection(() => browser.events.committed({ tabId: 1, frameId: 0 }));
  assert.deepEqual(await browser.request("read", args), { status: "target_changed", final_url: browser.url, read_guard: "tab_state_changed",
    navigation_events: ["onCommitted"] });
  // A history update does not hide a document or URL change that happens with it.
  browser.duringInjection(() => { browser.events.history({ tabId: 1, frameId: 0 }); browser.frame({ documentId: "document-three" }); });
  assert.equal((await browser.request("read", args)).read_guard, "document_identity_changed");
  browser.frame({ documentId: undefined });
  assert.equal((await browser.request("read", args)).status, "read_unavailable");
  assert.equal(browser.calls.execute.length, 5);
});

test("read does not inject into a private, changed, or pending target or accept arbitrary code", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  const { tabs: [tab] } = await browser.request("find", { url: browser.url });
  const args = { ref: tab.ref, expected_url: browser.url };
  assert.equal((await browser.request("read", { ...args, code: "document.cookie" })).status, "invalid_request");
  browser.tabs.get(1).pendingUrl = browser.url;
  assert.equal((await browser.request("read", args)).status, "page_loading");
  browser.tabs.get(1).pendingUrl = "https://other.test/";
  assert.deepEqual(await browser.request("read", args), { status: "target_changed", final_url: "https://other.test/", read_guard: "tab_url_changed" });
  browser.tabs.get(1).incognito = true;
  assert.deepEqual(await browser.request("read", args), { status: "target_changed", read_guard: "tab_unavailable" });
  assert.deepEqual(browser.calls.execute, []);
});

test("re-anchoring a read pins the new document on the original tab and window", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  browser.windows([{ id: 1, type: "normal", incognito: false, focused: true },
    { id: 2, type: "normal", incognito: false, focused: false }]);
  const { tabs: [tab] } = await browser.request("find", { url: browser.url });
  const args = { ref: tab.ref, expected_url: browser.url };
  const destination = "https://another.test/final?q=1#part";
  browser.tabs.get(1).url = "about:blank";
  assert.deepEqual(await browser.request("read", args), { status: "page_loading" });
  assert.deepEqual(browser.calls.execute, []);
  browser.tabs.get(1).url = browser.url;
  browser.duringInjection(() => {
    browser.tabs.get(1).url = destination;
    browser.frame({ url: destination, documentId: "new-document" });
    browser.events.committed({ tabId: 1, frameId: 0 });
  });
  assert.deepEqual(await browser.request("read", args),
    { status: "target_changed", final_url: destination, read_guard: "tab_url_changed" });
  browser.duringInjection(() => {});
  browser.probe({ final_url: destination, text: "New text" });
  const newArgs = { ...args, expected_url: destination };
  const read = await browser.request("read", newArgs);
  assert.equal(read.text, "New text");
  assert.equal(read.redirected, undefined);
  assert.deepEqual(browser.calls.execute.at(-1).target, { tabId: 1, documentIds: ["new-document"] });
  browser.tabs.get(1).windowId = 2;
  assert.deepEqual(await browser.request("read", newArgs), { status: "target_changed", read_guard: "tab_unavailable" });
  const { tabs: [moved] } = await browser.request("find", { url: destination });
  assert.notEqual(moved.ref, tab.ref);
  browser.events.detach(1);
  browser.events.attach(1);
  assert.deepEqual(await browser.request("read", { ...newArgs, ref: moved.ref }),
    { status: "target_changed", read_guard: "tab_unavailable" });
  assert.equal(browser.calls.execute.length, 2);
});

test("read remains framed with worst-case JSON escapes rather than dropping the connection", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  const { tabs: [tab] } = await browser.request("find", { url: browser.url });
  const args = { ref: tab.ref, expected_url: browser.url };
  for (const char of ["\u0000", "界", "<", "😄"]) {
    browser.probe({ text: char.repeat(12000), title: char.repeat(500), links: [{ url: browser.url, text: char.repeat(200) }] });
    const read = await browser.request("read", args);
    assert.equal(read.status, "ok");
    assert.equal(read.truncated, true);
    assert.ok(read.text.length > 0);
    assert.ok(JSON.stringify({ v: protocol, id: "request", ...read }).replace(/[<>&\x7f-\uffff]/g, "\\u0000").length <= 65536);
  }
});

test("unversioned and prior-version writes are rejected without browser activity", async () => {
  const browser = production();
  assert.deepEqual(await browser.raw({ url: browser.url, expires: Date.now() + 1000 }),
    { v: protocol, id: "", status: "protocol_mismatch" });
  for (const operation of ["open", "close"]) {
    assert.deepEqual(await browser.raw({ v: 1, id: "old", operation, payload: { url: browser.url }, expires: Date.now() + 1000 }),
      { v: protocol, id: "old", status: "protocol_mismatch" });
  }
  assert.deepEqual(browser.calls.create, []);
  assert.deepEqual(browser.calls.remove, []);
});

 test("capture preference disables captures and invalidates bytes without affecting reads", async () => {
  const browser = production([{ id: 1, title: "Example" }]);
  browser.captureAllowed();
  const capture = await captureTab(browser);
  browser.captureEnabled(false);
  assert.equal((await browser.request("capture", capture)).status, "capture_disabled");
  assert.equal((await browser.request("read", capture)).status, "ok");
  browser.captureEnabled(true);
  browser.duringCapture(() => { browser.captureEnabled(false); browser.captureEnabled(true); });
  assert.notEqual((await browser.request("capture", capture)).status, "ok");
  browser.duringCapture(() => {});
  browser.image(png.slice(0, -1) + "a".repeat(100001));
  const { image_ref } = await browser.request("capture", capture);
  browser.captureEnabled(false);
  assert.equal((await browser.request("capture_chunk", { image_ref, offset: 0 })).status, "capture_disabled");
  browser.captureEnabled(true);
  assert.equal((await browser.request("capture_chunk", { image_ref, offset: 0 })).status, "capture_transfer_unavailable");
});
