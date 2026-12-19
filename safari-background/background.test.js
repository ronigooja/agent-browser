"use strict";

const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {randomUUID} = require("node:crypto");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const {test} = require("node:test");

const url = "https://example.com/";
const documentId = randomUUID();
const binding = randomUUID();
const listener = {addListener() {}};
const existing = {id: 1, windowId: 7, incognito: false, active: true, url};
const viewportCrop = {x: 0, y: 0, width: 800, height: 600, viewport_width: 800, viewport_height: 600};

async function harness({windows = [], grant = true, privateAccess = false, ignoreDocumentTarget = false,
  getAll, nativeMessage, checkPrivate, pageResult, readResult, captureImage, operationChangedDocument = false,
  captureEvent, redirect, createdRedirect, qualificationEvent, qualificationThrows = false, checkGrant, focusPageSignal = "valid", initiallySelected = true,
  personal = false, delayedWindowCreated = false, refuseFocus = false, blankReads = 0, committedAddress, resultTimerLag = 0} = {}) {
  let reads = 0, blankTarget;
  // Safari reports a blank address for a new tab until its navigation commits.
  const blanking = rows => !blankTarget ? rows : rows.map(row => ({...row, tabs: row.tabs.map(tab => tab.id !== blankTarget.id ? tab :
    {...tab, url: ++reads > blankReads ? blankTarget.final : ""})}));
  let scripts = 0, creates = 0, closes = 0, focuses = 0, captures = 0;
  const windowCreates = [];
  let frameId = documentId;
  let now = Date.now();
  const updates = [];
  const events = () => {
    const callbacks = [];
    return {addListener(callback) { callbacks.push(callback); }, fire(...args) {
      let response;
      for (const callback of callbacks) response = callback(...args);
      return response;
    }};
  };
  const onRemoved = events(), onActivated = events(), onFocusChanged = events(), onCommitted = events(), onCreated = events(), onTabCreated = events();
  const onUpdated = events(), onReplaced = events(), onDetached = events(), onAttached = events();
  const requestStart = events(), requestRedirect = events(), requestDone = events(), requestError = events();
  let deferredCreated, populatedSnapshots = 0;
  let beforeFrame;
  const profile = personal ? "00000000-0000-0000-0000-000000000001" : randomUUID();
  const storage = {};
  const window = () => windows[0];
  const browser = {
    runtime: {id: "extension", getURL: name => `safari-extension://test/${name}`, onMessage: events(),
      sendNativeMessage: async (_app, message) => {
        const reply = await nativeMessage?.(message);
        if (message.phase === "pull" && reply?.status === "claimed") return {revision: binding, ...reply};
        return reply ?? (message.phase === "identify" ? {status: "identified", profile} :
          message.phase === "selection_clear" ? {status: "disabled"} : undefined);
      }},
    extension: {inIncognitoContext: false, isAllowedIncognitoAccess: checkPrivate || (async () => privateAccess)},
    permissions: {contains: checkGrant || (async () => grant)},
    storage: {local: {get: async () => ({enabledProfile: initiallySelected ? profile : undefined,
      ...(personal ? {defaultCapability: randomUUID()} : {}), ...storage}), set: async data => Object.assign(storage, data),
      remove: async key => { delete storage[key]; }}},
    tabs: {onCreated: onTabCreated, onRemoved, onActivated, onUpdated, onReplaced, onDetached, onAttached,
      get: async id => window()?.tabs.find(tab => tab.id === id),
      create: async ({url: target, active, windowId}) => {
        creates++;
        const chosen = windows.find(row => row.id === windowId);
        const tab = {...existing, id: 2, windowId, active, url: createdRedirect ?? target};
        if (blankReads) blankTarget = {id: tab.id, final: committedAddress ?? target};
        // Safari returns value snapshots; a later create cannot mutate the prior one.
        windows = windows.map(row => row.id === windowId ? {...chosen, tabs: [...chosen.tabs.map(item => active ? {...item, active: false} : item), tab]} : row);
        if (active) onActivated.fire({tabId: tab.id});
        if (createdRedirect) {
          const event = {frameId: 0, tabId: tab.id, requestId: "initial", url: target};
          requestStart.fire(event);
          requestRedirect.fire({...event, statusCode: 302, redirectUrl: createdRedirect});
          onCommitted.fire({...event, url: createdRedirect, documentId: frameId});
          requestDone.fire(event);
        }
        return tab;
      },
      update: async (id, properties) => {
        updates.push(properties);
        const changed = properties.url && redirect ? {...properties, url: redirect} : properties;
        windows = [{...window(), tabs: window().tabs.map(tab => tab.id === id ? {...tab, ...changed} :
          changed.active ? {...tab, active: false} : tab)}];
        if (properties.url) { frameId = randomUUID(); onCommitted.fire({tabId: id, frameId: 0, documentId: frameId}); }
        if (properties.active) onActivated.fire({tabId: id});
      },
      remove: async id => { closes++; onRemoved.fire(id); },
      captureVisibleTab: async (windowId, options) => {
        assert.equal(windowId, window().id);
        assert.equal(options.format, "png");
        captures++;
        if (captureEvent === "activation") onActivated.fire({tabId: 2});
        if (captureEvent === "focus") onFocusChanged.fire(-1);
        if (captureEvent === "update") onUpdated.fire(1, {url: `${url}#transient`});
        if (captureEvent === "attach") onAttached.fire(1);
        if (captureEvent === "document") frameId = randomUUID();
        return captureImage;
      }},
    windows: {getAll: async options => {
       if (deferredCreated && options?.populate && ++populatedSnapshots === 2) {
         onCreated.fire(deferredCreated);
         deferredCreated = undefined;
       }
      const rows = getAll ? await getAll(options) : windows;
      const target = browser.runtime.getURL("focus-window.html");
      const tab = options?.populate && rows?.[0]?.tabs?.[0];
      if (focusPageSignal && windowCreates.at(-1)?.url === target && tab?.url === target) {
        const sender = {id: browser.runtime.id, url: target, frameId: 0, tab};
        if (focusPageSignal === "subframe") sender.frameId = 1;
        if (focusPageSignal === "other_tab") sender.tab = {...tab, id: tab.id + 1};
        if (focusPageSignal === "other_window") sender.tab = {...tab, windowId: tab.windowId + 1};
        browser.runtime.onMessage.fire("focus_window_loaded", sender, () => {});
      }
      return rows;
    }, get: async (id, options) => { const row = windows.find(item => item.id === id); return row && options?.populate ? blanking([row])[0] : row; }, getCurrent: async () => window(), onFocusChanged, onCreated,
      create: async properties => {
        windowCreates.push(properties);
        if (qualificationThrows) throw Error("reply lost");
        const created = {id: 10, type: "normal", incognito: false, focused: properties.focused,
           tabs: [{...existing, windowId: 10, url: qualificationEvent === "redirect" ? `${url}different` : (createdRedirect ?? properties.url),
            ...(qualificationEvent === "inactive" ? {active: false} : {}),
            ...(qualificationEvent === "pending" ? {pendingUrl: url} : {})}]};
        windows = [created];
        onTabCreated.fire(created.tabs[0]);
        if (createdRedirect) {
          const event = {frameId: 0, tabId: created.tabs[0].id, requestId: "initial", url: properties.url};
          requestStart.fire(event);
          requestRedirect.fire({...event, statusCode: 302, redirectUrl: createdRedirect});
          onCommitted.fire({...event, url: createdRedirect, documentId: frameId});
          requestDone.fire(event);
        }
         if (delayedWindowCreated) deferredCreated = created;
         else onCreated.fire(qualificationEvent === "other_window" ? {id: 11} : created);
        if (qualificationEvent === "focus") onFocusChanged.fire(10);
        return created;
      },
      update: async () => { focuses++; if (refuseFocus) return; windows = [{...window(), focused: true}]; onFocusChanged.fire(); }},
    webNavigation: {onBeforeNavigate: listener, onCommitted,
      getFrame: async ({tabId}) => {
        beforeFrame?.();
        return {url: windows.flatMap(row => row.tabs).find(tab => tab.id === tabId)?.url, documentId: frameId,
          parentFrameId: -1, errorOccurred: false};
      }},
    ...(createdRedirect ? {webRequest: {onBeforeRequest: requestStart, onBeforeRedirect: requestRedirect,
      onCompleted: requestDone, onErrorOccurred: requestError}} : {}),
    scripting: {executeScript: async ({target, func, args}) => {
      scripts++;
      if (target.documentIds[0] !== frameId && !ignoreDocumentTarget) return [];
      const currentFrame = frameId;
      const result = func.name === "noDataMarker" ? true :
        func.name === "windowGeometry" ? {screenX: 100, screenY: 50, outerHeight: 900, innerHeight: 800, innerWidth: 1000} :
        args?.[0].kind ?
          (pageResult?.(args[0]) ?? {status: "ok", final_url: args[0].expectedURL,
             ...(args[0].kind === "capture_geometry" ? {crop: viewportCrop} : {})}) :
          readResult?.(args[0]) ?? {status: "ok", final_url: args?.[0]?.expectedURL ?? url, text: "fixture"};
      if (operationChangedDocument && args?.[0].kind) {
        frameId = randomUUID();
        onCommitted.fire({tabId: target.tabId, frameId: 0});
      }
      return [{documentId: currentFrame, frameId: 0, result}];
    }},
  };
  const delays = [], warnings = [], timers = new Map();
  let timerID = 0;
  const context = vm.createContext({browser, crypto: {randomUUID}, URL, Date: {now: () => now}, performance: {now: () => now},
    console: {warn: (...args) => warnings.push(args)},
    setTimeout(callback, delay) {
      delays.push(delay);
      const id = ++timerID;
      if ([8, 40, 100, 150].includes(delay)) { now += delay + (delay === 8 ? resultTimerLag : 0); Promise.resolve().then(callback); }
      else timers.set(id, {callback, delay});
      return id;
    }, clearTimeout(id) { timers.delete(id); }});
  vm.runInContext(readFileSync(join(__dirname, "../extension/shared/read-page.js"), "utf8"), context);
  vm.runInContext('if (typeof agentBrowserPageOperation !== "function") { globalThis.agentBrowserPageOperation = function agentBrowserPageOperation() {}; }', context);
  vm.runInContext(readFileSync(join(__dirname, "Web/background.js"), "utf8"), context);
  await vm.runInContext("ready", context);
  const execute = vm.runInContext("execute", context);
  return {call: (operation, payload) => execute({operation, payload, expires: now + 10000}),
     restorePersonal: (target, handback = async () => ({status: "personal_handback_verified"}), authorize) => {
       vm.runInContext(`bindingRevision = ${JSON.stringify(binding)}`, context);
       return execute({operation: "personal_open_target_restore", payload: {url: target}, expires: now + 10000}, undefined,
          authorize ?? (async () => ({status: "front_window_authorized", expires: now + 250})), handback);
     },
     replaceDocument: (tabId = window().tabs[0].id, emitCommit = true) => {
       frameId = randomUUID();
       if (emitCommit) onCommitted.fire({tabId, frameId: 0, documentId: frameId});
     },
     beforeFrame: callback => { beforeFrame = callback; },
     replaceTab: () => { onReplaced.fire(window().tabs[0].id, window().tabs[0].id); },
     replaceWindows: rows => { windows = rows; },
     setTabAddress: (id, address, pendingUrl) => {
       windows = windows.map(w => ({...w, tabs: w.tabs.map(tab => tab.id === id ? {...tab, url: address, pendingUrl} : tab)}));
     },
    renumberWindows: () => { windows = windows.map(w => ({...w, id: w.id + 50,
      tabs: w.tabs.map(t => ({...t, id: t.id + 50, windowId: w.id + 50}))})); },
    poll: () => vm.runInContext("poll(enabledProfile)", context),
    closeWindows: () => { windows = []; },
    fireFocus: id => onFocusChanged.fire(id),
     bound: (result, operation) => vm.runInContext("bound", context)({v: 5, id: "a".repeat(32), ...result}, operation),
     nextPollDelay: () => { vm.runInContext("timer = undefined; schedule()", context); return delays.at(-1); },
     runTick: () => {
       const id = vm.runInContext("timer", context);
       const {callback, delay} = timers.get(id);
       timers.delete(id);
       now += delay;
       return callback();
     },
     schedule: () => vm.runInContext("schedule(0)", context), pendingTicks: () => [...timers.values()].map(({delay}) => delay),
     delays, warnings, now: () => now,
     advance: ms => { now += ms; },
    changeProfile: () => vm.runInContext("configure(crypto.randomUUID())", context),
    disable: () => vm.runInContext('setup("disable")', context),
    popup: (command, sender = {id: browser.runtime.id, url: browser.runtime.getURL("setup.html")}) =>
      new Promise(resolve => { if (!browser.runtime.onMessage.fire(command, sender, resolve)) resolve(null); }),
    profile, instance: vm.runInContext("instance", context),
    counters: () => ({scripts, creates, closes, focuses, captures}), updates, windowCreates};
}

const windowWithTab = () => [{id: 7, type: "normal", incognito: false, focused: true, tabs: [{...existing}]}];

test("setup waits for native readiness and never changes a profile without an explicit popup message", async () => {
  let selected = false, live = false, browser;
  const messages = [];
  browser = await harness({initiallySelected: false, nativeMessage: async message => {
    messages.push(message);
    if (message.phase === "selection_status") return {status: live ? "enabled" : selected ? "connecting" : "identified"};
    if (message.phase === "selection_connect") { selected = true; return {status: "connecting"}; }
    if (message.phase === "pull") { live = message.setupReady === true; return {status: "empty", revision: binding}; }
  }});
  assert.equal((await browser.popup("identify")).status, "identified");
  assert.equal(await browser.popup("enable", {id: "extension", url: "https://example.com/"}), null);
  assert.equal(await browser.popup({command: "replace", revision: binding, profile: browser.profile}), null);
  assert.equal(selected, false);
  assert.equal((await browser.popup("enable")).status, "connecting");
  assert.equal((await browser.popup("identify")).status, "connecting");
  await browser.poll();
  assert.equal((await browser.popup("identify")).status, "enabled");
  const connect = messages.find(message => message.phase === "selection_connect");
  assert.deepEqual(Object.keys(connect).sort(), ["instance", "phase", "v"]);
});

test("setup requires website access but never requires turning Private Browsing access off", async () => {
  const messages = [];
  const browser = await harness({grant: false, initiallySelected: false, nativeMessage: async message => { messages.push(message); }});
  assert.equal((await browser.popup("enable")).status, "site_access_required");
  assert.deepEqual(messages.map(message => message.phase), ["identify"]);
  const allowed = await harness({privateAccess: true, initiallySelected: false,
    nativeMessage: async message => message.phase === "selection_connect" ? {status: "connecting"} : undefined});
  assert.equal((await allowed.popup("enable")).status, "connecting");
});

test("setup distinguishes missing profile evidence from native messaging failure", async () => {
  for (const [identity, status] of [[{status: "safari_profile_missing"}, "safari_profile_missing"],
    [{status: "identified", profile: "bad"}, "safari_profile_not_uuid"], [new Error("offline"), "native_connection_unavailable"]]) {
    const browser = await harness({initiallySelected: false, nativeMessage: async message => {
      assert.equal(message.phase, "identify");
      if (identity instanceof Error) throw identity;
      return identity;
    }});
    assert.equal((await browser.popup("identify")).status, status);
  }
});

test("Personal uses a private binding credential only after opt-in in a regular window", async () => {
  const profile = "00000000-0000-0000-0000-000000000001";
  const messages = [];
  const nativeMessage = async message => {
    messages.push(message);
    if (message.phase === "identify") return {status: "identified", profile};
    if (message.phase === "selection_status") return {status: "identified"};
    if (message.phase === "selection_connect") return {status: "connecting"};
    if (message.phase === "pull") return {status: "empty", revision: binding};
  };
  const noWindow = await harness({initiallySelected: false, nativeMessage});
  assert.equal((await noWindow.popup("enable")).status, "regular_window_required");
  assert.deepEqual(messages.splice(0).map(x => x.phase), ["identify"]);

  const browser = await harness({initiallySelected: false, nativeMessage, windows: windowWithTab()});
  assert.equal((await browser.popup("identify")).status, "identified");
  assert.equal(messages.find(x => x.phase === "selection_status").defaultCapability, undefined);
  const enabled = await browser.popup("enable");
  assert.equal(enabled.status, "connecting");
  assert.equal(enabled.canArm, false);
  assert.equal(enabled.defaultCapability, undefined);
  await browser.poll();
  const connect = messages.find(x => x.phase === "selection_connect"), pull = messages.find(x => x.phase === "pull");
  assert.match(connect.defaultCapability, /^[0-9a-f-]{36}$/);
  assert.equal(pull.defaultCapability, connect.defaultCapability);
  assert.equal(pull.defaultContext, true);
  assert.equal(pull.frontWindow, 4);
  assert.equal((await browser.popup("arm_qualification")).status, "regular_window_required");
  assert.equal(messages.some(x => x.phase === "arm_qualification"), false);

  const privateWindows = windowWithTab();
  privateWindows[0].incognito = privateWindows[0].tabs[0].incognito = true;
  const privateOnly = await harness({initiallySelected: false, nativeMessage, windows: privateWindows, privateAccess: true});
  assert.equal((await privateOnly.popup("enable")).status, "connecting");
});

test("Personal stays connected after its last window closes without automatically opening one", async () => {
  const profile = "00000000-0000-0000-0000-000000000001";
  let request, answer, pulls = 0;
  const browser = await harness({initiallySelected: false, windows: windowWithTab(), nativeMessage: async message => {
    if (message.phase === "identify") return {status: "identified", profile};
    if (message.phase === "selection_connect") return {status: "connecting"};
    if (message.phase === "pull") {
      assert.ok(message.defaultCapability);
      pulls++;
      return request ? {status: "claimed", profile, instance: browser.instance, request} : {status: "empty", revision: binding};
    }
    if (message.phase === "result") answer = message.answer;
  }});
  assert.equal((await browser.popup("enable")).status, "connecting");
  await browser.poll();
  browser.closeWindows();
  for (const [operation, payload, status] of [["status", {}, "ok"], ["window_snapshot", {}, "ok"]]) {
    request = {v: 5, id: "e".repeat(32), operation, payload, expires: Date.now() + 10000};
    answer = undefined;
    await browser.poll();
    assert.equal(answer?.status, status);
  }
  assert.equal(pulls, 3);
  assert.equal(browser.counters().creates, 0);
  assert.equal(browser.windowCreates.length, 0);
});

async function qualificationHarness(options) {
  const arm = randomUUID();
  let attempts = 0, result, next;
  const browser = await harness({...options, nativeMessage: async message => {
    const profile = browser.profile, instance = browser.instance;
    if (message.phase === "identify") return {status: "identified", profile};
    if (message.phase === "arm_qualification") {
      attempts++;
      assert.equal(message.selectedProfile, profile);
      return {status: "qualification_armed", profile, instance, arm};
    }
    if (message.phase === "pull") return next;
    if (message.phase === "result") result = message.answer;
  }});
  return {...browser, attempts: () => attempts, request: async ({payload = {}, token = arm, profile = browser.profile,
    instance = browser.instance, expires = Date.now() + 200000, grantExtras, requestExtras} = {}) => {
    result = undefined;
    next = {status: "claimed", profile, instance, arm: token, ...grantExtras,
      request: {v: 5, id: "c".repeat(32), operation: "qualify_window", payload, expires, ...requestExtras}};
    await browser.poll();
    return result && JSON.parse(JSON.stringify(result));
  }};
}

const qualificationReply = (status, reason) => ({v: 5, id: "c".repeat(32), status, ...(reason ? {reason} : {})});
const qualificationBlock = reason => qualificationReply("qualification_blocked", reason);

async function frontWindowHarness(options = {}) {
  const id = "e".repeat(32);
  let next, result, authorizations = 0;
  const browser = await harness({...options, nativeMessage: async message => {
    if (message.phase === "pull") { const grant = next; next = undefined; return grant; }
    if (message.phase === "check_front_window") {
      assert.deepEqual(JSON.parse(JSON.stringify(message)), {v: 5, phase: "check_front_window", instance: browser.instance,
        selectedProfile: browser.profile, id});
      authorizations++;
      return options.authorize ? options.authorize(browser) : {status: "front_window_authorized", expires: Date.now() + 250};
    }
    if (message.phase === "result") result = JSON.parse(JSON.stringify(message.answer));
  }});
  return {...browser, authorizations: () => authorizations, request: async ({payload = {}, profile = browser.profile,
    instance = browser.instance, expires = Date.now() + 4000, extras, requestExtras} = {}) => {
    result = undefined;
    next = {status: "claimed", profile, instance, ...extras,
      request: {v: 5, id, operation: "front_open_restore", payload, expires, ...requestExtras}};
    await browser.poll();
    if (!result) return undefined;
    assert.equal(result.id, id);
    assert.equal(result.v, 5);
    const {v, id: _id, ...reply} = result;
    return reply;
  }};
}

test("front window requires the explicit authenticated operation and creates only the packaged page", async () => {
  const browser = await frontWindowHarness();
  assert.equal((await browser.call("open", {url})).status, "invalid_request");
  assert.equal((await browser.call("front_open", {url})).status, "no_regular_window");
  assert.equal((await browser.call("front_open_restore", {})).status, "safari_window_blocked");
  assert.deepEqual(await browser.request({payload: {url}}), {status: "invalid_request"});
  assert.equal(await browser.request({profile: randomUUID()}), undefined);
  assert.equal(await browser.request({instance: randomUUID()}), undefined);
  assert.equal(await browser.request({extras: {arm: randomUUID()}}), undefined);
  assert.equal(browser.authorizations(), 0);
  assert.equal(browser.windowCreates.length, 0);
  assert.deepEqual(await browser.request(), {status: "safari_window_candidate"});
  assert.equal(browser.authorizations(), 1);
  assert.deepEqual({...browser.windowCreates[0]}, {url: "safari-extension://test/focus-window.html", type: "normal", focused: true, incognito: false});
  assert.deepEqual(browser.counters(), {scripts: 0, creates: 0, closes: 0, focuses: 0, captures: 0});
  assert.deepEqual(browser.updates, []);
});

test("front window checks an unfiltered snapshot and does not create after a refusal or stale authorization", async () => {
  const cases = [
    [{windows: [{id: 7, incognito: true}]}, "extension_windows_present", 0],
    [{windows: [{type: "popup"}]}, "extension_windows_present", 0],
    [{getAll: async options => { assert.deepEqual({...options}, {populate: false}); return null; }}, "window_snapshot_unavailable", 0],
    [{grant: false}, "permissions_unverified", 0],
    [{authorize: async () => ({status: "result_rejected"})}, "foreground_unverified", 1],
    [{authorize: async () => ({status: "front_window_authorized", expires: Date.now() - 250})}, "lease_expired", 1],
    [{authorize: async browser => { browser.advance(5000); return {status: "front_window_authorized", expires: Date.now() + 250}; }}, "lease_expired", 1],
    [{authorize: async browser => { browser.fireFocus(7); return {status: "front_window_authorized", expires: Date.now() + 250}; }}, "foreground_unverified", 1],
  ];
  for (const [options, reason, calls] of cases) {
    const browser = await frontWindowHarness(options);
    assert.deepEqual(await browser.request(), {status: "safari_window_blocked", reason});
    assert.equal(browser.authorizations(), calls);
    assert.equal(browser.windowCreates.length, 0);
  }
});

test("front window ambiguity exposes no handles and the poll never replays create", async () => {
  for (const options of [{qualificationThrows: true}, {qualificationEvent: "other_window"}, {qualificationEvent: "redirect"}]) {
    const browser = await frontWindowHarness(options);
    assert.deepEqual(await browser.request(), {status: "safari_window_unconfirmed"});
    await browser.poll();
    assert.equal(browser.windowCreates.length, 1);
    assert.deepEqual(browser.counters(), {scripts: 0, creates: 0, closes: 0, focuses: 0, captures: 0});
  }
});

test("front window trace is opt-in, strictly framed, and reports only bounded checks", async () => {
  const browser = await frontWindowHarness();
  assert.equal(await browser.request({requestExtras: {trace_front_window: false}}), undefined);
  assert.equal(await browser.request({requestExtras: {trace_front_window: true, extra: true}}), undefined);
  assert.deepEqual(await browser.request({requestExtras: {trace_front_window: true}}),
    {status: "safari_window_candidate", trace_stage: "packaged_candidate", trace_checks: 0});
  assert.equal(browser.windowCreates[0].url, "safari-extension://test/focus-window.html");
  const rejected = await frontWindowHarness({qualificationThrows: true});
  assert.deepEqual(await rejected.request({requestExtras: {trace_front_window: true}}),
    {status: "safari_window_unconfirmed", trace_stage: "create_rejected"});
  const failed = await frontWindowHarness({qualificationEvent: "other_window"});
  assert.deepEqual(await failed.request({requestExtras: {trace_front_window: true}}),
    {status: "safari_window_unconfirmed", trace_stage: "postcheck_failed", trace_checks: 256});
  for (const [qualificationEvent, bit] of [["inactive", 2048], ["redirect", 4096 | (3 << 14)], ["pending", 8192]]) {
    const failedTab = await frontWindowHarness({qualificationEvent});
    assert.deepEqual(await failedTab.request({requestExtras: {trace_front_window: true}}),
      {status: "safari_window_unconfirmed", trace_stage: "postcheck_failed", trace_checks: bit});
    assert.equal(failedTab.windowCreates.length, 1);
  }
  const snapshot = await frontWindowHarness({getAll: async options => {
    if (options.populate) throw Error("snapshot rejected");
    return [];
  }});
  assert.deepEqual(await snapshot.request({requestExtras: {trace_front_window: true}}),
    {status: "safari_window_unconfirmed", trace_stage: "snapshot_rejected"});
  const blocked = await frontWindowHarness({grant: false});
  assert.deepEqual(await blocked.request({requestExtras: {trace_front_window: true}}),
    {status: "safari_window_blocked", reason: "permissions_unverified"});
});

test("an exact packaged URL without a matching top-level load is not a candidate", async () => {
  for (const focusPageSignal of [false, "subframe", "other_tab", "other_window"]) {
    const browser = await frontWindowHarness({focusPageSignal});
    assert.deepEqual(await browser.request({requestExtras: {trace_front_window: true}}),
      {status: "safari_window_unconfirmed", trace_stage: "page_load_unconfirmed"});
    assert.equal(browser.windowCreates.length, 1);
    assert.deepEqual(browser.updates, []);
  }
});

test("front window only settles a missing URL on the same tab within the bounded read budget", async () => {
  const fixture = "safari-extension://test/focus-window.html";
  for (const [urls, expected, samples, bits, replacement, pending, snapshotDelay] of [
    [[undefined, fixture], "safari_window_candidate", 2, 1 << 16],
    [["", fixture], "safari_window_candidate", 2, 1 << 16],
    [["", "", "", fixture], "safari_window_candidate", 4, 3 << 16],
    [[undefined], "safari_window_unconfirmed", 12, 4096 | (1 << 14) | (3 << 16) | (3 << 18) | (3 << 20)],
    [[""], "safari_window_unconfirmed", 12, 4096 | (2 << 14) | (3 << 16) | (3 << 18) | (3 << 20)],
    [[url, fixture], "safari_window_unconfirmed", 1, 4096 | (3 << 14)],
    [["about:blank", fixture], "safari_window_unconfirmed", 1, 4096 | (3 << 14)],
    [[undefined, fixture], "safari_window_unconfirmed", 2, undefined, true],
    [[undefined, fixture], "safari_window_unconfirmed", 1, 4096 | (1 << 14) | (1 << 18), false, url],
    [["", fixture], "safari_window_unconfirmed", 2, 4096 | (2 << 14) | (2 << 18) | (1 << 20) | (100 << 22), false, undefined, 650],
  ]) {
    let reads = 0;
    const browser = await frontWindowHarness({getAll: async ({populate}) => {
      if (!populate) return [];
      if (snapshotDelay) browser.advance(snapshotDelay);
      const committed = urls[Math.min(reads, urls.length - 1)];
      const id = replacement && reads > 0 ? 2 : existing.id;
      reads++;
      return [{id: 10, type: "normal", incognito: false, focused: true,
        tabs: [{...existing, id, windowId: 10, url: committed, pendingUrl: pending}]}];
    }});
    const reply = await browser.request({requestExtras: {trace_front_window: true}});
    assert.equal(reply.status, expected);
    assert.equal(reply.trace_checks, bits);
    assert.equal(reads, samples);
    assert.equal(browser.windowCreates.length, 1);
    assert.deepEqual(browser.updates, []);
  }
});

test("qualification requires the exact bundled popup and grant, and yields only a one-shot fixture candidate", async () => {
  const browser = await qualificationHarness();
  assert.deepEqual(await browser.request(), qualificationBlock("arm_missing_or_invalid"));
  assert.equal(await browser.popup("arm_qualification", {id: "extension", url: "https://example.com/"}), null);
  assert.equal(browser.attempts(), 0);
  assert.equal((await browser.popup("arm_qualification")).status, "qualification_armed");
  assert.equal((await browser.call("qualify_window", {})).status, "unconfirmed");
  assert.equal((await browser.request({payload: {url}})).status, "invalid_request");
  assert.deepEqual(await browser.request({token: randomUUID()}), qualificationBlock("arm_missing_or_invalid"));
  assert.equal(await browser.request({token: "fake"}), undefined);
  assert.equal(await browser.request({grantExtras: {reason: "safari_windows_present"}}), undefined);
  assert.equal(await browser.request({requestExtras: {reason: "safari_windows_present"}}), undefined);
  assert.equal(await browser.request({instance: randomUUID()}), undefined);
  assert.equal(await browser.request({profile: randomUUID()}), undefined);
  assert.equal(browser.windowCreates.length, 0);
  assert.deepEqual(await browser.request(), qualificationReply("candidate_observed"));
  assert.deepEqual({...browser.windowCreates[0]}, {
    url: "https://example.com/#agent-browser-zero-window", type: "normal", focused: false, incognito: false,
  });
  assert.deepEqual(await browser.request(), qualificationBlock("arm_missing_or_invalid"));
  assert.equal(browser.windowCreates.length, 1);
});

test("qualification fails closed for any existing window, stale arm, or selection change", async () => {
  for (const mode of ["private window", "expired", "selection changed"]) {
    const browser = await qualificationHarness(mode === "private window" ? {windows: [{id: 7, incognito: true}]} : {});
    assert.equal((await browser.popup("arm_qualification")).status, "qualification_armed");
    if (mode === "expired") browser.advance(120000);
    if (mode === "selection changed") browser.changeProfile();
    const reply = await browser.request();
    assert.deepEqual(reply, mode === "selection changed" ? undefined :
      qualificationBlock(mode === "expired" ? "arm_missing_or_invalid" : "safari_windows_present"));
    assert.equal(browser.windowCreates.length, 0);
  }
});

test("the native qualification diagnostic cannot dispatch through the extension or consume its arm", async () => {
  const browser = await qualificationHarness();
  assert.equal((await browser.popup("arm_qualification")).status, "qualification_armed");
  assert.equal((await browser.call("qualify_window_diagnose", {})).status, "invalid_request");
  assert.deepEqual(await browser.request({requestExtras: {operation: "qualify_window_diagnose"}}), qualificationReply("invalid_request"));
  assert.equal(browser.windowCreates.length, 0);
  assert.deepEqual(await browser.request(), qualificationReply("candidate_observed"));
});

test("qualification reports failures before create without reusing the arm", async () => {
  let grant = true;
  for (const [options, request, reason] of [
    [{}, {expires: Date.now() - 1000}, "lease_expired"],
    [{checkGrant: async () => grant}, {}, "permissions_unverified"],
    [{getAll: async () => null}, {}, "window_snapshot_unavailable"],
    [{getAll: async () => { throw Error("snapshot lost"); }}, {}, "window_snapshot_unavailable"],
  ]) {
    grant = true;
    const browser = await qualificationHarness(options);
    assert.equal((await browser.popup("arm_qualification")).status, "qualification_armed");
    grant = false;
    assert.deepEqual(await browser.request(request), qualificationBlock(reason));
    assert.deepEqual(await browser.request(), qualificationBlock("arm_missing_or_invalid"));
    assert.equal(browser.windowCreates.length, 0);
  }
});

test("qualification rechecks the lease and focus after an asynchronous window snapshot", async () => {
  for (const reason of ["lease_expired", "foreground_unverified"]) {
    const browser = await qualificationHarness({getAll: async () => {
      if (reason === "lease_expired") browser.advance(5000);
      else browser.fireFocus(7);
      return [];
    }});
    assert.equal((await browser.popup("arm_qualification")).status, "qualification_armed");
    assert.deepEqual(await browser.request({expires: Date.now() + 4000}), qualificationBlock(reason));
    assert.equal(browser.windowCreates.length, 0);
  }
});

test("qualification never retries or exposes a reference when create, focus or placement evidence is ambiguous", async () => {
  for (const options of [{qualificationThrows: true}, {qualificationEvent: "focus"},
    {qualificationEvent: "other_window"}, {qualificationEvent: "redirect"}]) {
    const browser = await qualificationHarness(options);
    await browser.popup("arm_qualification");
    assert.deepEqual(await browser.request(), qualificationReply("unconfirmed"));
    assert.deepEqual(await browser.request(), qualificationBlock("arm_missing_or_invalid"));
    assert.equal(browser.windowCreates.length, 1);
    assert.equal(browser.counters().creates, 0);
    assert.equal(browser.counters().focuses, 0);
  }
});

test("blocks absent broad grant, not Private Browsing permission", async () => {
  const missing = await harness({grant: false});
  assert.equal((await missing.call("window_snapshot", {})).status, "site_access_required");
  assert.equal(missing.counters().creates, 0);
  const privateBrowser = await harness({privateAccess: true});
  assert.equal((await privateBrowser.call("status", {})).status, "ok");
});

test("a document target ignored by Safari stops extraction before the data probe", async () => {
  const browser = await harness({windows: windowWithTab(), ignoreDocumentTarget: true});
  const found = await browser.call("find", {url});
  const read = await browser.call("read", {ref: found.tabs[0].ref, expected_url: url});
  assert.equal(read.status, "read_unavailable");
  assert.equal(browser.counters().scripts, 1);
});

test("a matching guarded document can be read", async () => {
  const browser = await harness({windows: windowWithTab()});
  const found = await browser.call("find", {url});
  const read = await browser.call("read", {ref: found.tabs[0].ref, expected_url: url});
  assert.equal(read.status, "ok");
  assert.equal(read.text, "fixture");
  assert.equal(browser.counters().scripts, 3);
});

test("regular and explicitly selected private refs can pin a document after its address changes", async () => {
  for (const incognito of [false, true]) {
    const browser = await harness({privateAccess: true, windows: [{id: existing.windowId, type: "normal",
      incognito, focused: true, tabs: [{...existing, incognito}]}]});
    if (incognito) assert.equal((await browser.call("find", {url})).tabs.length, 0);
    const {tabs: [tab]} = await browser.call("find", {url, ...(incognito ? {include_private: true} : {})});
    const destination = "https://another.test/final";
    browser.setTabAddress(existing.id, destination);
    browser.replaceDocument();
    const changed = await browser.call("read", {ref: tab.ref, expected_url: url});
    assert.equal(changed.status, "target_changed");
    assert.equal(changed.final_url, destination);
    assert.equal(browser.counters().scripts, 0);
    const read = await browser.call("read", {ref: tab.ref, expected_url: destination});
    assert.equal(read.status, "ok");
    assert.equal(read.text, "fixture");
  }
});

test("a commit between the window snapshot and final pre-read frame check reports the new address", async () => {
  for (const emitCommit of [true, false]) {
    const source = "http://127.0.0.1:8765/a.html", destination = "http://127.0.0.1:8765/b.html";
    const browser = await harness({windows: windowWithTab(), readResult: ({expectedURL, waitForSelector}) => {
      assert.equal(waitForSelector, "#late");
      return expectedURL === source ? {status: "content_not_ready"} :
        {status: "ok", final_url: destination, text: "Destination"};
    }});
    const snapshot = await browser.call("window_snapshot", {});
    const opened = await browser.call("open", {url: source, window_ref: snapshot.windows[0].ref});
    const {tabs: [tab]} = await browser.call("find", {url: source});
    assert.equal(tab.ref, opened.tab.ref);
    const read = expected_url => browser.call("read", {ref: tab.ref, expected_url, wait_for_selector: "#late"});
    assert.equal((await read(source)).status, "content_not_ready");
    const before = browser.counters().scripts;
    let frameChecks = 0;
    browser.beforeFrame(() => {
      if (++frameChecks !== 2) return;
      browser.setTabAddress(2, destination);
      browser.replaceDocument(2, emitCommit);
    });
    const changed = await read(source);
    assert.equal(changed.status, "target_changed");
    assert.equal(changed.final_url, destination);
    assert.equal(changed.text, undefined);
    assert.equal(browser.counters().scripts, before);
    const result = await read(destination);
    assert.equal(result.status, "ok");
    assert.equal(result.final_url, destination);
    assert.equal(result.text, "Destination");
  }
});

test("a replacement tab or a different window cannot satisfy a new address pin", async () => {
  for (const [id, windowId] of [[2, 7], [1, 8]]) {
    const browser = await harness({windows: windowWithTab()});
    const {tabs: [{ref}]} = await browser.call("find", {url});
    const destination = `${url}next`;
    browser.replaceWindows([{...windowWithTab()[0], id: windowId, tabs: [{...existing, id, windowId, url: destination}]}]);
    const result = await browser.call("read", {ref, expected_url: destination});
    assert.equal(result.status, "target_changed");
    assert.equal(result.reason, "tab_not_found");
    assert.equal(browser.counters().scripts, 0);
  }
});

test("read discards results if the document UUID changes at the same address during extraction", async () => {
  let browser;
  browser = await harness({windows: windowWithTab(), readResult: ({expectedURL}) => {
    browser.replaceDocument(existing.id, false);
    return {status: "ok", text: "Stale content", final_url: expectedURL};
  }});
  const {tabs: [{ref}]} = await browser.call("find", {url});
  const result = await browser.call("read", {ref, expected_url: url});
  assert.equal(result.status, "target_changed");
  assert.equal(result.reason, "document_id_changed_after");
  assert.equal(result.text, undefined);
});

test("Personal opens the exact requested URL once and returns the pinned tab after native handback", async () => {
  const target = "https://requested.test/path?story=1#main";
  const b = await harness({personal: true, delayedWindowCreated: true});
  let handbacks = 0;
  const candidate = await b.restorePersonal(target, async () => {
    handbacks++;
    assert.deepEqual({...b.windowCreates[0]}, {url: target, type: "normal", focused: true, incognito: false});
    assert.equal(b.counters().scripts, 0);
    b.fireFocus(-1);
    return {status: "personal_handback_verified"};
  });
  assert.equal(candidate.status, "safari_window_candidate");
  assert.equal(candidate.tab.url, target);
  assert.equal(candidate.created, true);
  assert.equal(candidate.ownership, undefined);
  const read = {ref: candidate.tab.ref, expected_url: target};
  assert.equal((await b.call("read", read)).status, "ok");
  const destination = "https://requested.test/next";
  b.setTabAddress(existing.id, destination);
  b.replaceDocument(existing.id, false);
  const unverified = await b.call("read", {...read, expected_url: destination});
  assert.equal(unverified.status, "target_changed");
  assert.equal(unverified.reason, "document_not_original");
  b.replaceDocument();
  const forgotten = await b.call("read", {...read, expected_url: destination});
  assert.equal(forgotten.status, "target_changed");
  assert.equal(forgotten.reason, "document_replaced");
  const found = await b.call("find", {url: destination});
  assert.notEqual(found.tabs[0].ref, candidate.tab.ref);
  assert.equal(handbacks, 1);
  assert.equal(b.windowCreates.length, 1);
  assert.equal(b.counters().creates, 0);
});

test("Explicit navigation replaces the Personal document pin only for a verified destination", async () => {
  const target = "https://requested.test/start", destination = "https://requested.test/next";
  const b = await harness({personal: true});
  const opened = await b.restorePersonal(target);
  const ref = opened.tab.ref;
  const navigated = await b.call("tab", {ref, expected_url: target, kind: "navigate", url: destination});
  assert.equal(navigated.status, "ok");
  assert.equal(navigated.tab.ref, ref);
  assert.equal(navigated.tab.url, destination);
  assert.deepEqual({...b.updates[0]}, {url: destination});
  assert.equal((await b.call("read", {ref, expected_url: target})).status, "target_changed");
  assert.equal((await b.call("read", {ref, expected_url: destination})).status, "ok");
  b.replaceDocument();
  assert.equal((await b.call("read", {ref, expected_url: destination})).status, "target_changed");
  assert.equal(b.windowCreates.length, 1);
});

test("Unconfirmed Personal navigation discards the old reference", async () => {
  const target = "https://requested.test/start", destination = "https://requested.test/next";
  const redirected = "https://unexpected.test/";
  const b = await harness({personal: true, redirect: redirected});
  const opened = await b.restorePersonal(target);
  const ref = opened.tab.ref;
  const navigated = await b.call("tab", {ref, expected_url: target, kind: "navigate", url: destination});
  assert.equal(navigated.status, "action_unconfirmed");
  assert.equal(navigated.tab, undefined);
  assert.equal((await b.call("read", {ref, expected_url: redirected})).status, "target_changed");
  assert.equal(b.updates.length, 1);
});

test("Personal rejects unverified navigation or identity changes rather than reopening", async () => {
  for (const qualificationEvent of ["other_window", "pending"]) {
    const b = await harness({personal: true, qualificationEvent});
    assert.equal((await b.restorePersonal("https://requested.test/")).status, "safari_window_unconfirmed");
    assert.equal(b.counters().creates, 0);
    assert.equal(b.windowCreates.length, 1);
  }
  for (const change of ["replaceDocument", "replaceTab", "changeProfile", "closeWindows", "denied"]) {
    const b = await harness({personal: true});
    const result = await b.restorePersonal("https://requested.test/", async () => {
      b[change]?.();
      return {status: change === "denied" ? "result_rejected" : "personal_handback_verified"};
    });
    assert.equal(result.status, "safari_window_unconfirmed", change);
    assert.equal(result.tab, undefined);
    assert.equal(b.windowCreates.length, 1);
  }
});

test("Personal rebinds silently renumbered IDs only when Safari reports the same document", async () => {
  const target = "https://requested.test/";
  for (const sameDocument of [true, false]) {
    const b = await harness({personal: true});
    const result = await b.restorePersonal(target, async () => {
      b.renumberWindows();
      if (!sameDocument) b.replaceDocument();
      return {status: "personal_handback_verified"};
    });
    assert.equal(result.status, sameDocument ? "safari_window_candidate" : "safari_window_unconfirmed");
    if (sameDocument) assert.equal((await b.call("read", {ref: result.tab.ref, expected_url: target})).status, "ok");
    assert.equal(b.windowCreates.length, 1);
  }
});

test("Personal verifies handback for a changed address without reading the destination", async () => {
  const source = "http://requested.test/start", final = "https://destination.test/final";
  const b = await harness({personal: true, createdRedirect: final});
  const candidate = await b.restorePersonal(source);
  assert.equal(candidate.status, "safari_window_candidate");
  assert.equal(candidate.redirect_tracking, undefined);
  assert.equal(candidate.tab.url, final);
  const result = await b.call("read", {ref: candidate.tab.ref, expected_url: source});
  assert.equal(result.status, "target_changed");
  assert.equal(result.final_url, final);
  assert.equal(result.text, undefined);
});

test("Personal requires the connected profile, the target payload and an unfiltered zero-window snapshot", async () => {
  const target = "https://requested.test/";
  const named = await harness();
  assert.equal((await named.restorePersonal(target)).reason, "permissions_unverified");
  const personal = await harness({personal: true, windows: [{type: "popup", incognito: true}]});
  assert.equal((await personal.call("personal_open_target_restore", {})).status, "invalid_request");
  assert.equal((await personal.call("personal_open_restore", {})).status, "invalid_request");
  assert.equal((await personal.call("personal_bootstrap_open", {url: target})).status, "invalid_request");
  assert.equal((await personal.restorePersonal(target)).reason, "extension_windows_present");
  assert.equal(named.windowCreates.length + personal.windowCreates.length, 0);
});

test("Personal reports an unavailable dispatch grant without opening a window", async () => {
  const b = await harness({personal: true});
  for (const [status, reason] of [
    ["busy", "dispatch_authorization_busy"],
    ["result_rejected", "dispatch_authorization_rejected"],
    ["front_window_authorization_timeout", "dispatch_authorization_timeout"],
    ["invalid_request", "dispatch_authorization_unavailable"],
  ]) {
    let calls = 0;
    const result = await b.restorePersonal("https://requested.test/", undefined, async () => { calls++; return {status}; });
    assert.equal(result.reason, reason);
    assert.equal(calls, 1);
  }
  assert.equal(b.windowCreates.length, 0);
});

test("Personal sends its candidate only after a handback on the same credentialed mailbox claim", async () => {
  const id = "a".repeat(32), target = "https://requested.test/", phases = [];
  let b, answer;
  b = await harness({personal: true, nativeMessage: message => {
    const {phase, instance} = message;
    phases.push(phase);
    assert.equal(message.defaultContext, true);
    assert.equal(typeof message.defaultCapability, "string");
    assert.equal(message.selectedProfile, b.profile);
    if (phase === "pull") return {status: "claimed", profile: b.profile, instance,
      request: {v: 5, id, operation: "personal_open_target_restore", payload: {url: target}, expires: Date.now() + 10000}};
    assert.equal(message.id, id);
    if (phase === "check_front_window") return {status: "front_window_authorized", expires: Date.now() + 10000};
    if (phase === "check_personal_handback") {
      assert.equal(b.windowCreates[0].url, target);
      return {status: "personal_handback_verified"};
    }
    answer = message.answer;
    return {status: "accepted"};
  }});
  await b.poll();
  assert.deepEqual(phases, ["pull", "check_front_window", "check_personal_handback", "result"]);
  assert.equal(answer.status, "safari_window_candidate");
  assert.ok(answer.tab.ref.startsWith(`${b.instance}.`));
});
test("explicit JavaScript runs asynchronously in the extension background", async () => {
  const harnessBrowser = await harness({windows: windowWithTab()});
  const script = source => harnessBrowser.call("run_background_js", {source});
  const answer = await script("return {count: (await browser.windows.getAll()).length};");
  assert.equal(answer.status, "ok");
  assert.equal(answer.value.count, 1);
  assert.equal((await script("return (;")).status, "javascript_syntax_error");
  assert.equal((await script("return 'a'.repeat(25000);")).status, "response_too_large");
  assert.equal((await script("throw Error('diagnostic');")).status, "javascript_failed");
  const unpermitted = await harness({windows: windowWithTab(), grant: false});
  assert.equal((await unpermitted.call("run_background_js", {source: "return 1;"})).status, "site_access_required");
});

test("reports a changed address without reading it in the tab Safari just created", async () => {
  const source = "http://source.test/old", final = "https://destination.test/new";
  const browser = await harness({windows: windowWithTab(), createdRedirect: final});
  const snapshot = await browser.call("window_snapshot", {});
  const opened = await browser.call("open", {url: source, window_ref: snapshot.windows[0].ref});
  assert.equal(opened.redirect_tracking, undefined);
  const observed = await browser.call("read", {ref: opened.tab.ref, expected_url: source});
  assert.equal(observed.status, "target_changed");
  assert.equal(observed.final_url, final);
  assert.equal(observed.text, undefined);
});

test("a verified blank tab can settle without reading an unexpected destination", async () => {
  const source = "http://source.test/old", final = "https://destination.test/new";
  const browser = await harness({windows: windowWithTab()});
  const snapshot = await browser.call("window_snapshot", {});
  const opened = await browser.call("open", {url: source, window_ref: snapshot.windows[0].ref});
  const read = () => browser.call("read", {ref: opened.tab.ref, expected_url: source});
  for (const [address, pending] of [[undefined], [""], ["about:blank"], ["about:blank", final]]) {
    browser.setTabAddress(2, address, pending);
    const reply = await read();
    assert.equal(reply.status, "page_loading");
    assert.equal(reply.final_url, undefined);
  }
  browser.setTabAddress(2, final);
  const changed = await read();
  assert.equal(changed.status, "target_changed");
  assert.equal(changed.final_url, final);
  browser.closeWindows();
  const vanished = await read();
  assert.equal(vanished.status, "target_changed");
  assert.equal(vanished.final_url, undefined);
  assert.equal(browser.counters().scripts, 0);
});

test("does not create a window and only closes a newly owned inactive tab once", async () => {
  const empty = await harness();
  assert.equal((await empty.call("window_snapshot", {})).windows.length, 0);
  assert.equal(empty.counters().creates, 0);
  const browser = await harness({windows: windowWithTab()});
  const snapshot = await browser.call("window_snapshot", {});
  const opened = await browser.call("open", {url, window_ref: snapshot.windows[0].ref});
  assert.equal(opened.created, true);
  const payload = {ref: opened.tab.ref, ownership: opened.ownership};
  assert.equal((await browser.call("close", payload)).status, "closed");
  assert.equal((await browser.call("close", payload)).status, "cleanup_tab_not_found");
  assert.equal(browser.counters().closes, 1);
});

test("window snapshot exposes only sanitized regular windows and open uses the selected ref once", async () => {
  const windows = windowWithTab();
  windows.push({id: 8, type: "normal", incognito: false, focused: false,
    tabs: [{...existing, id: 3, windowId: 8}]});
  windows.push({id: 9, type: "normal", incognito: true, focused: false, tabs: []});
  const browser = await harness({windows, privateAccess: true});
  const snapshot = await browser.call("window_snapshot", {});
  assert.equal(snapshot.status, "ok");
  assert.equal(snapshot.can_create_window, false);
  assert.equal(snapshot.windows.length, 2);
  assert.deepEqual(Object.keys(snapshot.windows[0]).sort(), ["focused", "ready", "ref"]);
  assert.equal(snapshot.windows[1].ready, true);
  assert.ok(snapshot.windows.every(row => row.ref.length <= 128 && row.ref.length > 0));
  const ref = snapshot.windows[1].ref;
  const result = await browser.call("open", {url, window_ref: ref});
  assert.equal(result.status, "ok");
  assert.equal(result.created, true);
  assert.equal((await browser.call("open", {url, window_ref: ref})).status, "window_snapshot_unavailable");
  assert.equal(browser.counters().creates, 1);
});

test("window refs reject invalid, expired, superseded, focus-changed and unready snapshots", async () => {
  const browser = await harness({windows: windowWithTab()});
  assert.equal((await browser.call("open", {url, window_ref: null})).status, "invalid_request");
  assert.equal((await browser.call("open", {url, window_ref: `${randomUUID()}.${randomUUID()}`})).status, "window_snapshot_unavailable");
  let ref = (await browser.call("window_snapshot", {})).windows[0].ref;
  await browser.call("window_snapshot", {});
  assert.equal((await browser.call("open", {url, window_ref: ref})).status, "window_snapshot_unavailable");
  ref = (await browser.call("window_snapshot", {})).windows[0].ref;
  browser.advance(10000);
  assert.equal((await browser.call("open", {url, window_ref: ref})).status, "window_snapshot_unavailable");
  ref = (await browser.call("window_snapshot", {})).windows[0].ref;
  browser.fireFocus(7);
  assert.equal((await browser.call("open", {url, window_ref: ref})).status, "window_snapshot_unavailable");
  const rows = windowWithTab();
  delete rows[0].tabs[0].url;
  const unknown = await harness({windows: rows});
  const snapshot = await unknown.call("window_snapshot", {});
  assert.equal(snapshot.windows[0].ready, false);
  assert.equal((await unknown.call("open", {url, window_ref: snapshot.windows[0].ref})).status, "window_snapshot_unavailable");
  assert.equal(browser.counters().creates, 0);
  assert.equal(unknown.counters().creates, 0);
});

// Synthetic JS routing checks: native leases and live Safari profile isolation are separate gates.
test("rejects grants routed to another profile or instance", async () => {
  const messages = [];
  let supplied;
  const browser = await harness({windows: windowWithTab(), nativeMessage: async message => {
    messages.push(message);
    return supplied;
  }});
  const request = {v: 5, id: "a".repeat(32), operation: "find", payload: {url}, expires: Date.now() + 10000};
  for (const [profile, instance] of [[randomUUID(), browser.instance], [browser.profile, randomUUID()]]) {
    supplied = {status: "claimed", profile, instance, request};
    await browser.poll();
  }
  assert.equal(messages.filter(message => message.phase === "result").length, 0);
  assert.equal(browser.counters().scripts, 0);
  supplied = {status: "claimed", profile: browser.profile, instance: browser.instance, request};
  await browser.poll();
  supplied = {...supplied, request: {...request, v: 1}};
  await browser.poll();
  const results = messages.filter(message => message.phase === "result");
  assert.equal(results.length, 1);
  assert.equal(results[0].answer.status, "ok");
});

test("lists up to 32 regular HTTP(S) tabs when private access is off", async () => {
  const windows = windowWithTab();
  windows[0].tabs.push({ ...existing, id: 40, incognito: true, url: "https://private.example/" },
    { ...existing, id: 41, url: "file:///local" }, { ...existing, id: 42, windowId: 8 },
    ...Array.from({length: 35}, (_, i) => ({...existing, id: i + 50, active: false})));
  windows.push({...windows[0], id: 8, incognito: true});
  const browser = await harness({windows});
  const result = await browser.call("list", {});
  assert.equal(result.status, "ok");
  assert.equal(result.truncated, true);
  assert.equal(result.tabs.length, 32);
  assert.equal(result.tabs[0].active, true);
  assert.equal(result.tabs[0].window_id, 7);
  assert.ok(result.tabs.every(tab => tab.url === url));
  assert.equal((await browser.call("list", {ref: result.tabs[0].ref})).status, "invalid_request");
});

test("private target discovery is opt-in; background open never reuses or creates a private tab", async () => {
  let access = true;
  const windows = windowWithTab();
  windows[0].incognito = windows[0].tabs[0].incognito = true;
  const browser = await harness({windows, checkPrivate: async () => access});
  assert.deepEqual(Array.from((await browser.call("find", {url})).tabs), []);
  assert.equal((await browser.call("open", {url})).status, "invalid_request");
  assert.equal((await browser.call("front_open", {url})).status, "no_regular_window");
  const [tab] = (await browser.call("find", {url, include_private: true})).tabs;
  assert.equal(tab.private, true);
  assert.equal((await browser.call("list", {})).tabs[0].ref, tab.ref);
  assert.equal((await browser.call("read", {ref: tab.ref, expected_url: url})).text, "fixture");
  access = false;
  assert.equal((await browser.call("read", {ref: tab.ref, expected_url: url})).status, "target_changed");
  assert.equal((await browser.call("list", {})).tabs.length, 0);
  assert.equal(browser.counters().creates, 0);
});

test("passes only bounded declarative page operations to the packaged probe", async () => {
  let received;
  const browser = await harness({windows: windowWithTab(), pageResult: data => {
    received = data;
    return {status: "login_required", final_url: data.expectedURL};
  }});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const payload = {ref, expected_url: url, kind: "click", selector: "button"};
  assert.equal((await browser.call("page", {...payload, code: "arbitrary"})).status, "invalid_request");
  assert.equal((await browser.call("page", {...payload, kind: "evaluate"})).status, "invalid_request");
  assert.equal((await browser.call("page", {...payload, expected_url: "https://example.com/?other"})).status, "target_changed");
  assert.equal(browser.counters().scripts, 0);
  assert.equal((await browser.call("page", payload)).status, "login_required");
  assert.equal(received.selector, "button");
  assert.equal(received.expectedURL, url);
  assert.equal(received.ref, undefined);
  for (const [kind, fields] of [["click", {selector: "button"}], ["press", {key: "Delete"}], ["submit", {selector: "form"}]]) {
    assert.equal((await browser.call("page", {ref, expected_url: url, kind, ...fields})).status, "login_required");
    assert.equal(received.kind, kind);
    for (const [key, value] of Object.entries(fields)) assert.equal(received[key], value);
  }
});

test("click_at maps normalized coordinates to absolute screen points", async () => {
  const browser = await harness({windows: windowWithTab()});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  assert.equal((await browser.call("click_at", {ref, expected_url: url, x: 1.5, y: 0.5})).status, "invalid_request");
  assert.equal((await browser.call("click_at", {ref, expected_url: url, x: 0.5, y: "0.5"})).status, "invalid_request");
  const result = await browser.call("click_at", {ref, expected_url: url, x: 0.5, y: 0.25});
  assert.equal(result.status, "ok");
  assert.equal(result.x, 100 + 0.5 * 1000);
  assert.equal(result.y, 50 + (900 - 800) + 0.25 * 800);
});

test("click_at slide maps both endpoints to absolute screen points", async () => {
  const browser = await harness({windows: windowWithTab()});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  assert.equal((await browser.call("click_at", {ref, expected_url: url, x: 0.5, y: 0.5, to_x: 0.8})).status, "invalid_request");
  assert.equal((await browser.call("click_at", {ref, expected_url: url, x: 0.5, y: 0.5, to_x: 0.8, to_y: "0.5"})).status, "invalid_request");
  const result = await browser.call("click_at", {ref, expected_url: url, x: 0.2, y: 0.5, to_x: 0.8, to_y: 0.25});
  assert.equal(result.status, "ok");
  assert.equal(result.x, 100 + 0.2 * 1000);
  assert.equal(result.y, 50 + (900 - 800) + 0.5 * 800);
  assert.equal(result.to_x, 100 + 0.8 * 1000);
  assert.equal(result.to_y, 50 + (900 - 800) + 0.25 * 800);
});

test("discards a replaced document's result, and does not claim a mutation failed", async () => {
  for (const [kind, status] of [["info", "target_changed"], ["click", "action_unconfirmed"]]) {
    const browser = await harness({windows: windowWithTab(), operationChangedDocument: true});
    const ref = (await browser.call("find", {url})).tabs[0].ref;
    assert.equal((await browser.call("page", {ref, expected_url: url, kind})).status, status);
  }
});

test("navigation sends URL only, and explicit activate and close require the current exact URL", async () => {
  const browser = await harness({windows: windowWithTab()});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const destination = "https://example.com/next";
  const navigate = await browser.call("tab", {ref, expected_url: url, kind: "navigate", url: destination});
  assert.equal(navigate.status, "ok");
  assert.equal(navigate.tab.ref, ref);
  assert.equal(navigate.tab.url, destination);
  assert.deepEqual(JSON.parse(JSON.stringify(browser.updates)), [{url: destination}]);
  assert.equal(browser.counters().focuses, 0);
  assert.equal((await browser.call("tab", {ref, expected_url: url, kind: "close"})).status, "target_changed");
  assert.equal(browser.counters().closes, 0);
  assert.equal((await browser.call("tab", {ref, expected_url: destination, kind: "activate"})).status, "ok");
  assert.equal(browser.counters().focuses, 1);
  assert.equal((await browser.call("tab", {ref, expected_url: destination, kind: "close"})).status, "ok");
  assert.equal(browser.counters().closes, 1);
});

test("foreground open is explicit, unowned and never creates a window", async () => {
  const empty = await harness();
  assert.equal((await empty.call("front_open", {url})).status, "no_regular_window");
  const browser = await harness({windows: windowWithTab()});
  const reused = await browser.call("front_open", {url});
  assert.equal(reused.created, false);
  assert.equal(browser.counters().focuses, 0);
  assert.equal(browser.counters().creates, 0);
  const result = await browser.call("front_open", {url: "https://example.org/"});
  assert.equal(result.status, "ok");
  assert.equal(result.created, true);
  assert.equal(result.ownership, undefined);
  assert.equal(browser.counters().focuses, 1);
});

test("a dropped tab reference reports why it was dropped, not a generic unknown", async () => {
  const browser = await harness({windows: windowWithTab()});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  browser.replaceTab();
  const result = await browser.call("page", {ref, expected_url: url, kind: "info"});
  assert.equal(result.status, "target_changed");
  assert.equal(result.reason, "tab_replaced");
  const never = await browser.call("page", {ref: ref.replace(/.$/, ref.endsWith("0") ? "1" : "0"), expected_url: url, kind: "info"});
  assert.equal(never.status, "target_changed");
  assert.equal(never.reason, "ref_unknown");
});

test("a reference from another extension instance reports a reload, a reset reports why", async () => {
  const browser = await harness({windows: windowWithTab()});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const foreign = "11111111-1111-4111-8111-111111111111.22222222-2222-4222-8222-222222222222";
  assert.equal((await browser.call("page", {ref: foreign, expected_url: url, kind: "info"})).reason, "extension_reloaded");
  browser.changeProfile();
  assert.equal((await browser.call("page", {ref, expected_url: url, kind: "info"})).reason, "profile_changed");
});

test("foreground open waits for a blank new tab to commit the exact address", async () => {
  const browser = await harness({windows: windowWithTab(), blankReads: 3});
  const result = await browser.call("front_open", {url: "https://example.org/"});
  assert.equal(result.status, "ok");
  assert.equal(result.created, true);
  assert.equal(browser.counters().focuses, 1);
});

test("foreground open stops at once on a different committed address", async () => {
  const browser = await harness({windows: windowWithTab(), blankReads: 1, committedAddress: "https://example.net/"});
  const result = await browser.call("front_open", {url: "https://example.org/"});
  assert.deepEqual(JSON.parse(JSON.stringify(result)), {status: "action_unconfirmed", reason: "created_tab_url_differs"});
  assert.equal(browser.counters().focuses, 0);
});

test("foreground open and activate leave system focus to the native host", async () => {
  // Safari's window focus API cannot raise the app itself; the host requests that and refuses to confirm without it.
  const browser = await harness({windows: windowWithTab().map(window => ({...window, focused: false})), refuseFocus: true});
  const opened = await browser.call("front_open", {url: "https://example.org/"});
  assert.equal(opened.status, "ok");
  assert.equal(opened.created, true);
  const ref = (await browser.call("list", {})).tabs.find(tab => tab.url === url).ref;
  const activated = await browser.call("tab", {ref, expected_url: url, kind: "activate"});
  assert.equal(activated.status, "ok");
});

test("unconfirmed foreground open reports only a fixed reason code", async () => {
  const browser = await harness({windows: windowWithTab(), blankReads: 1, committedAddress: "https://example.net/"});
  const opened = await browser.call("front_open", {url: "https://example.org/"});
  assert.deepEqual(JSON.parse(JSON.stringify(opened)), {status: "action_unconfirmed", reason: "created_tab_url_differs"});
  assert.doesNotMatch(JSON.stringify(opened), /example\.|https?:/);
});

test("navigation never returns a redirected target capability", async () => {
  const browser = await harness({windows: windowWithTab(), redirect: "https://example.org/"});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const result = await browser.call("tab", {ref, expected_url: url, kind: "navigate", url: "https://example.com/redirect"});
  assert.equal(result.status, "action_unconfirmed");
  assert.equal(result.tab, undefined);
  assert.equal(browser.updates.length, 1);
});

test("capture returns stable crop geometry and never activates or focuses", async () => {
  const png = "data:image/png;base64,AAAA";
  const crop = {x: 0.5, y: 20, width: 200, height: 49.5, viewport_width: 800, viewport_height: 600};
  const calls = [];
  const browser = await harness({windows: windowWithTab(), captureImage: png, pageResult: data => {
    calls.push(data);
    return {status: "ok", final_url: data.expectedURL, crop};
  }});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const payload = {ref, expected_url: url};
  const captured = await browser.call("capture", payload);
  assert.equal(captured.image, png);
  assert.equal(captured.crop, undefined);
  const selected = await browser.call("capture", {...payload, selector: "button"});
  assert.equal(selected.image, png);
  assert.deepEqual({...selected.crop}, crop);
  assert.deepEqual(calls.map(data => [data.kind, data.selector, data.expectedURL]),
    [["capture_geometry", undefined, url], ["capture_geometry", undefined, url],
      ["capture_geometry", "button", url], ["capture_geometry", "button", url]]);
  assert.equal(browser.updates.length, 0);
  assert.equal(browser.counters().focuses, 0);
});

test("capture refuses inactive, unfocused or ambiguous targets before retrieving pixels", async () => {
  for (const change of [windows => { windows[0].focused = false; }, windows => { windows[0].tabs[0].active = false; },
    windows => { windows[0].tabs.push({...existing, id: 2}); }]) {
    const windows = windowWithTab();
    change(windows);
    const browser = await harness({windows});
    const ref = (await browser.call("list", {})).tabs[0].ref;
    assert.equal((await browser.call("capture", {ref, expected_url: url})).status, "action_unavailable");
    assert.equal(browser.counters().captures, 0);
  }
});

test("capture discards pixels on tab selection, focus, navigation, attach, or document changes", async () => {
  for (const captureEvent of ["activation", "focus", "update", "attach", "document"]) {
    const browser = await harness({windows: windowWithTab(), captureImage: "data:image/png;base64,AAAA", captureEvent});
    const ref = (await browser.call("list", {})).tabs[0].ref;
    const result = await browser.call("capture", {ref, expected_url: url});
    assert.equal(result.status, "target_changed", captureEvent);
    assert.equal(result.image, undefined);
    assert.equal(result.image_ref, undefined);
  }
});

test("capture never returns pixels if selector geometry changes or either page gate blocks", async () => {
  for (const blocking of ["geometry", "verification_required", "login_required", "no_match", "invalid_selector"]) {
    const beforeGate = ["no_match", "invalid_selector"].includes(blocking);
    let probes = 0;
    const browser = await harness({windows: windowWithTab(), captureImage: "data:image/png;base64,AAAA", pageResult: data => {
      probes++;
      const status = beforeGate || (probes === 2 && blocking !== "geometry") ? blocking : "ok";
      return {status, final_url: data.expectedURL, crop: {x: probes, y: 20, width: 200, height: 100,
        viewport_width: 800, viewport_height: 600}};
    }});
    const ref = (await browser.call("list", {})).tabs[0].ref;
    const result = await browser.call("capture", {ref, expected_url: url, selector: "button"});
    assert.equal(result.status, blocking === "geometry" ? "target_changed" : blocking);
    assert.equal(result.image, undefined);
    assert.equal(result.image_ref, undefined);
    assert.equal(browser.counters().captures, Number(!beforeGate));
  }
});

test("large capture splits ASCII in one-use ordered chunks and fast-polls while buffered", async () => {
  const png = "data:image/png;base64," + "/".repeat(96000);
  const browser = await harness({windows: windowWithTab(), captureImage: png});
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const result = await browser.call("capture", {ref, expected_url: url});
  assert.equal(result.status, "ok");
  assert.equal(result.image, undefined);
  assert.equal(result.image_length, png.length);
  assert.match(result.image_ref, /^[\da-f]{32}$/);
  const image_ref = result.image_ref;
  const read = offset => browser.call("capture_chunk", {image_ref, offset});
  assert.equal(browser.nextPollDelay(), 50);
  assert.equal((await read(-1)).status, "invalid_request");
  assert.equal((await read(48000)).status, "read_unavailable");
  const chunks = [];
  for (let offset = 0; offset < result.image_length;) {
    const chunk = await read(offset);
    assert.equal(chunk.status, "ok");
    assert.equal(chunk.data.length, Math.min(48000, png.length - offset));
    assert.equal(chunk.next_offset, offset + chunk.data.length);
    assert.equal(browser.bound(chunk, "capture_chunk").status, "ok");
    assert.equal((await read(offset)).status, "read_unavailable");
    chunks.push(chunk.data);
    offset = chunk.next_offset;
  }
  assert.equal(chunks.join(""), png);
  assert.equal(browser.nextPollDelay(), 1000);
});

test("large captures expire, cannot cross profiles or instances, and use one memory slot", async () => {
  const options = {windows: windowWithTab(), captureImage: "data:image/png;base64," + "A".repeat(48000)};
  const browser = await harness(options);
  const ref = (await browser.call("list", {})).tabs[0].ref;
  const capture = () => browser.call("capture", {ref, expected_url: url});
  const original = await capture();
  const other = await harness(options);
  assert.equal((await other.call("capture_chunk", {image_ref: original.image_ref, offset: 0})).status, "read_unavailable");
  const replacement = await capture();
  assert.equal((await browser.call("capture_chunk", {image_ref: original.image_ref, offset: 0})).status, "read_unavailable");
  browser.advance(60000);
  assert.equal((await browser.call("capture_chunk", {image_ref: replacement.image_ref, offset: 0})).status, "read_unavailable");
  assert.equal(browser.nextPollDelay(), 1000);
  const last = await capture();
  browser.changeProfile();
  assert.equal((await browser.call("capture_chunk", {image_ref: last.image_ref, offset: 0})).status, "read_unavailable");
});

test("capture rejects malformed and over-limit data URLs", async () => {
  for (const [captureImage, status] of [["data:image/png;base64,AAA\n", "read_unavailable"],
    ["data:image/png;base64," + "A".repeat(12 * 1024 * 1024), "response_too_large"]]) {
    const browser = await harness({windows: windowWithTab(), captureImage});
    const ref = (await browser.call("list", {})).tabs[0].ref;
    const result = await browser.call("capture", {ref, expected_url: url});
    assert.equal(result.status, status);
    assert.equal(result.image, undefined);
    assert.equal(result.image_ref, undefined);
  }
});

test("disable during a claimed operation suppresses the result data", async () => {
  let release, entered;
  const blocked = new Promise(resolve => { release = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  const messages = [];
  let browser;
  browser = await harness({getAll: async () => { entered(); return blocked; }, nativeMessage: async message => {
    messages.push(message);
    if (message.phase === "pull") return {status: "claimed", profile: browser.profile, instance: browser.instance,
      request: {v: 5, id: "b".repeat(32), operation: "find", payload: {url}, expires: Date.now() + 10000}};
  }});
  const pending = browser.poll();
  await started;
  await browser.disable();
  release(windowWithTab());
  await pending;
  const result = messages.find(message => message.phase === "result");
  assert.equal(result.answer.status, "disconnected");
  assert.equal(result.answer.tabs, undefined);
  assert.equal(browser.counters().creates, 0);
});

async function resultHarness(acknowledge, {lifetime = 5000, resultTimerLag} = {}) {
  const attempts = [], delivered = [];
  const browser = await harness({windows: windowWithTab(), resultTimerLag, nativeMessage: async message => {
    if (message.phase === "pull") return {status: "claimed", profile: browser.profile, instance: browser.instance,
      request: {v: 5, id: "b".repeat(32), operation: "front_open", payload: {url: "https://example.org/"},
        expires: browser.now() + lifetime}};
    if (message.phase === "result") {
      attempts.push(JSON.stringify(message));
      const reply = acknowledge(attempts.length);
      if (reply?.status === "accepted") delivered.push(message.answer);
      return reply;
    }
  }});
  return {browser, attempts, delivered};
}

test("a busy result commit resends the identical computed payload without replaying the browser operation", async () => {
  const {browser, attempts, delivered} = await resultHarness(attempt => ({status: attempt === 1 ? "busy" : "accepted"}));
  await browser.poll();
  assert.equal(browser.counters().creates, 1);
  assert.equal(attempts.length, 2);
  assert.equal(attempts[0], attempts[1]);
  assert.equal(delivered.length, 1);
  assert.equal(delivered[0].status, "ok");
  assert.equal(delivered[0].created, true);
  assert.deepEqual(browser.delays, [0, 8]);
  assert.deepEqual(browser.warnings, []);
});

test("four busy result acknowledgments exhaust retries and record only a fixed diagnostic", async () => {
  const {browser, attempts, delivered} = await resultHarness(() => ({status: "busy"}));
  await browser.poll();
  assert.equal(browser.counters().creates, 1);
  assert.equal(attempts.length, 4);
  assert.equal(new Set(attempts).size, 1);
  assert.deepEqual(delivered, []);
  assert.deepEqual(browser.delays, [0, 8, 8, 8]);
  assert.deepEqual(browser.warnings, [["result_busy_exhausted"]]);
});

test("a non-busy rejection, missing acknowledgment or transport failure is never retried", async () => {
  for (const reply of [{status: "result_rejected"}, undefined, new Error("transport failed")]) {
    const {browser, attempts} = await resultHarness(() => {
      if (reply instanceof Error) throw reply;
      return reply;
    });
    await browser.poll();
    assert.equal(attempts.length, 1);
    assert.deepEqual(browser.delays, [0]);
    assert.deepEqual(browser.warnings, [["result_not_accepted"]]);
  }
});

test("a busy result is not retried at or after the granted lease expiry", async () => {
  for (const {lifetime, resultTimerLag, delays} of [
    {lifetime: 8, resultTimerLag: 0, delays: [0]},
    {lifetime: 10, resultTimerLag: 2, delays: [0, 8]},
    {lifetime: 10, resultTimerLag: 3, delays: [0, 8]},
  ]) {
    const {browser, attempts} = await resultHarness(() => ({status: "busy"}), {lifetime, resultTimerLag});
    await browser.poll();
    assert.equal(attempts.length, 1);
    assert.deepEqual(browser.delays, delays);
    assert.deepEqual(browser.warnings, [["result_busy_exhausted"]]);
  }
});

async function pollHarness() {
  let reply, claims = 0, revision = binding;
  const browser = await harness({nativeMessage: message => {
    if (message.phase === "result") return {status: "accepted"};
    if (message.phase === "selection_connect") return {status: "connecting"};
    if (message.phase === "pull") {
      const grant = reply ?? {status: "empty", revision};
      reply = undefined;
      return grant;
    }
  }});
  return {browser, claim() {
    reply = {status: "claimed", revision, profile: browser.profile, instance: browser.instance,
      request: {v: 5, id: (++claims).toString(16).padStart(32, "0"), operation: "find",
        payload: {url}, expires: browser.now() + 5000}};
  }, rebind() { revision = randomUUID(); }};
}

test("polling is idle until a claim, stays warm for two seconds and refreshes on each claim", async () => {
  const {browser, claim} = await pollHarness();
  await browser.runTick();
  assert.deepEqual(browser.pendingTicks(), [1000]);

  claim();
  await browser.runTick();
  assert.deepEqual(browser.pendingTicks(), [50]);
  browser.advance(1850);
  await browser.runTick(); // 1900 ms since the first claim.
  assert.deepEqual(browser.pendingTicks(), [50]);
  claim();
  await browser.runTick(); // The second claim lands 1950 ms after the first.
  assert.deepEqual(browser.pendingTicks(), [50]);
  await browser.runTick(); // The first claim's window would have ended now.
  assert.deepEqual(browser.pendingTicks(), [50]);
  browser.advance(1850);
  await browser.runTick(); // 1950 ms since the second claim.
  assert.deepEqual(browser.pendingTicks(), [50]);
  await browser.runTick(); // Exactly 2000 ms since the second claim.
  assert.deepEqual(browser.pendingTicks(), [1000]);
});

test("disabling polling or changing the profile or binding resets the warm window", async () => {
  for (const change of ["disable", "profile", "binding"]) {
    const {browser, claim, rebind} = await pollHarness();
    claim();
    await browser.runTick();
    assert.deepEqual(browser.pendingTicks(), [50], change);
    if (change === "disable") {
      assert.equal((await browser.disable()).status, "disabled");
      assert.deepEqual(browser.pendingTicks(), []);
      assert.equal((await browser.popup("enable")).status, "connecting");
    } else if (change === "profile") browser.changeProfile();
    else rebind();
    await browser.runTick();
    assert.deepEqual(browser.pendingTicks(), [1000], change);
  }
});

test("pull busy schedules one short follow-up tick without overlapping claims", async () => {
  let release, entered, pulls = 0, results = 0;
  const pendingReply = new Promise(resolve => { release = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  const browser = await harness({windows: windowWithTab(), nativeMessage: message => {
    if (message.phase === "result") { results++; return {status: "accepted"}; }
    if (message.phase !== "pull") return undefined;
    if (++pulls === 1) { entered(); return pendingReply; }
    if (pulls === 3) return {status: "busy"};
    if (pulls > 3) return {status: "empty", revision: binding};
    return {status: "claimed", profile: browser.profile, instance: browser.instance,
      request: {v: 5, id: "b".repeat(32), operation: "front_open", payload: {url: "https://example.org/"},
        expires: browser.now() + 5000}};
  }});
  const pending = browser.runTick();
  await started;
  browser.schedule();
  assert.deepEqual(browser.pendingTicks(), []);
  release({status: "busy"});
  await pending;
  assert.equal(pulls, 1);
  assert.equal(results, 0);
  assert.equal(browser.counters().creates, 0);
  browser.schedule();
  assert.deepEqual(browser.pendingTicks(), [35]);
  await browser.runTick();
  assert.equal(pulls, 2);
  assert.equal(results, 1);
  assert.equal(browser.counters().creates, 1);
  assert.deepEqual(browser.pendingTicks(), [50]);
  await browser.runTick();
  assert.deepEqual(browser.pendingTicks(), [35]);
  await browser.runTick();
  assert.deepEqual(browser.pendingTicks(), [50]);
  assert.equal(results, 1);
});

test("disable during the initial permission check prevents dispatch", async () => {
  let release, entered, inventories = 0;
  const blocked = new Promise(resolve => { release = resolve; });
  const started = new Promise(resolve => { entered = resolve; });
  const browser = await harness({checkGrant: async () => { entered(); return blocked; },
    getAll: async () => { inventories++; return windowWithTab(); }});
  const pending = browser.call("find", {url});
  await started;
  await browser.disable();
  release(false);
  assert.equal((await pending).status, "disconnected");
  assert.equal(inventories, 0);
});
