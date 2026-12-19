"use strict";

const app = "com.ronigooja.agentbrowser.safaribackground";
const instance = crypto.randomUUID();
const origins = ["http://*/*", "https://*/*"];
const uuid = /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i;
const defaultProfile = "00000000-0000-0000-0000-000000000001";
const requestID = /^[\da-f]{32}$/;
const limit = 65536;
const version = 5;
const qualificationURL = "https://example.com/#agent-browser-zero-window";
const qualificationLifetime = 120000;
const imageLimit = 12 * 1024 * 1024;
const imageChunkSize = 48000;
const imageLifetime = 60000;
const fastPollInterval = 50;
const pngPrefix = "data:image/png;base64,";
const refPlaceholder = "0".repeat(73);
const pageFields = new Map([
  ["info", []], ["html", ["selector", "raw"]], ["snapshot", ["selector", "offset"]], ["extract", ["selector", "offset"]],
  ["wait", ["selector", "condition", "text"]], ["click", ["selector", "elementRef"]],
  ["scroll", ["selector", "elementRef", "direction", "pixels"]], ["fill", ["selector", "elementRef", "text"]],
  ["select", ["selector", "elementRef", "value"]], ["press", ["selector", "elementRef", "key"]],
  ["submit", ["selector", "elementRef"]],
]);
const pageWrites = new Set(["click", "scroll", "fill", "select", "press", "submit"]);
const refs = new Map(), tabs = new Map();
const interval = 1000;
const busyPollDelay = 35;
const warmPollWindow = 2000;
const resultRetryDelay = 8;
const resultRetries = 3;
let enabledProfile;
let defaultCapability;
let bindingRevision;
let observeFocusPageLoad;
let timer;
let polling = false;
let lastClaimAt;
let selectionEpoch = 0;
let lastActivation = 0;
let tabActivationEpoch = 0;
let readPinQualified = false;
let bufferedImage;
let qualificationArm;
let windowCreationEpoch = 0;
let lastCreatedWindow;
let positiveWindowFocusEpoch = 0;
const windowRefs = new Map();
let windowSnapshotEpoch = 0;
const personalOpenOperation = "personal_open_target_restore";
const frontWindowOperations = new Set(["front_open_restore", personalOpenOperation]);

const native = (phase, extra = {}) => browser.runtime.sendNativeMessage(app, {v: version, phase, instance, ...extra});
const routed = (profile, phase, extra = {}) => native(phase, profile === defaultProfile ? {
  ...extra, defaultContext: true, ...(defaultCapability ? {defaultCapability} : {}),
} : extra);
const expired = expires => Date.now() >= expires;
const isID = id => Number.isSafeInteger(id) && id >= 0;
const regular = tab => tab?.incognito === false && isID(tab.id) && isID(tab.windowId);
const normal = window => window?.type === "normal" && window.incognito === false && isID(window.id);

async function canConnectFromCurrentWindow() {
  try {
    const window = await browser.windows.getCurrent();
    return normal(window) || (browserWindow(window, true) && await privateAllowed());
  } catch (_) { return false; }
}

function httpURL(value) {
  if (typeof value !== "string" || value.length > 4096 || !/^https?:\/\//i.test(value) || /[\\\s\x00-\x1f\x7f]/u.test(value)) return null;
  if (/^https?:\/\/[^/?#]*@/i.test(value)) return null;
  try {
    const url = new URL(value);
    return url.username || url.password || url.href.length > 4096 ? null : url;
  } catch (_) { return null; }
}

const normalized = value => typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 1;

function validPayload(operation, data) {
  if (!data || typeof data !== "object" || Array.isArray(data)) return false;
  const only = (...keys) => Object.keys(data).every(key => keys.includes(key));
  const ref = value => typeof value === "string" && value.length === 73 && value.split(".").every(part => uuid.test(part));
  const selector = value => typeof value === "string" && value.length > 0 && value.length <= 2000;
  const pinned = () => ref(data.ref) && !!httpURL(data.expected_url);
  if (operation === "status" || operation === "list" || operation === "window_snapshot" || operation === "qualify_window" || operation === "front_open_restore") return only();
  if (operation === "run_background_js") return only("source") && typeof data.source === "string" &&
    !!data.source.trim() && data.source.length <= 8000 && !data.source.includes("\0");
  if (operation === "find") return only("url", "include_private") && !!httpURL(data.url) &&
    (!("include_private" in data) || data.include_private === true);
  if (operation === "open") return only("url", "window_ref") && !!httpURL(data.url) && ref(data.window_ref);
  if (operation === "front_open" || operation === personalOpenOperation) return only("url") && !!httpURL(data.url);
  const solving = () => !("solving" in data) || data.solving === true;
  if (operation === "tab") return pinned() && only("ref", "expected_url", "kind", "url", "solving") &&
    ["navigate", "activate", "close"].includes(data.kind) && (data.kind === "navigate" ? !!httpURL(data.url) : !("url" in data)) &&
    (!("solving" in data) || (data.solving === true && data.kind === "activate"));
  if (operation === "capture") return pinned() && only("ref", "expected_url", "selector", "solving") &&
    (!("selector" in data) || selector(data.selector)) && solving();
  if (operation === "capture_chunk") return only("image_ref", "offset") &&
    typeof data.image_ref === "string" && data.image_ref.length === 32 && requestID.test(data.image_ref) &&
    isID(data.offset) && data.offset < imageLimit;
  if (operation === "click_at") return pinned() && only("ref", "expected_url", "x", "y", "to_x", "to_y") &&
    normalized(data.x) && normalized(data.y) &&
    ((!("to_x" in data) && !("to_y" in data)) || (normalized(data.to_x) && normalized(data.to_y)));
  if (operation === "page") {
    const fields = pageFields.get(data.kind);
    const sizes = {selector: 1000, elementRef: 256, text: 4000, key: 32, value: 1000, direction: 8, condition: 8};
    return !!fields && pinned() && only("ref", "expected_url", "kind", "solving", ...fields) && solving() &&
      !("selector" in data && "elementRef" in data) &&
      Object.entries(sizes).every(([key, max]) => !(key in data) || (typeof data[key] === "string" &&
        data[key].length <= max && !data[key].includes("\0") && (["text", "value"].includes(key) || !!data[key].trim()))) &&
      (!("pixels" in data) || (Number.isSafeInteger(data.pixels) && Math.abs(data.pixels) <= 10000)) &&
      (!("offset" in data) || (Number.isSafeInteger(data.offset) && data.offset >= 0 && data.offset <= 10000)) &&
      (!("raw" in data) || typeof data.raw === "boolean");
  }
  if (operation === "close") return only("ref", "ownership") && ref(data.ref) && typeof data.ownership === "string" && uuid.test(data.ownership);
  return operation === "read" && only("ref", "expected_url", "selector", "wait_for_selector", "include_links") &&
    ref(data.ref) && !!httpURL(data.expected_url) &&
    (!("selector" in data) || selector(data.selector)) && (!("wait_for_selector" in data) || selector(data.wait_for_selector)) &&
    (!("include_links" in data) || typeof data.include_links === "boolean");
}

async function setupStatus() {
  if (!enabledProfile) return "disconnected";
  return permissionsStatus();
}

async function permissionsStatus() {
  return siteAccessStatus();
}

async function privateAllowed() {
  try {
    return await browser.extension?.isAllowedIncognitoAccess?.() === true;
  } catch (_) { return false; }
}

async function siteAccessStatus() {
  try {
    if (await browser.permissions?.contains?.({origins}) === true) return "ok";
  } catch (_) { /* Safari did not verify the grant. */ }
  return "site_access_required";
}

// Why a reference was dropped, by fixed code only, so a later "ref_unknown" can be explained. Bounded.
const forgotten = new Map();
function forget(id, why = "other") {
  const entry = tabs.get(id);
  if (entry) {
    refs.delete(entry.ref);
    forgotten.set(entry.ref, why);
    if (forgotten.size > 64) forgotten.delete(forgotten.keys().next().value);
  }
  tabs.delete(id);
}

const removed = browser.tabs?.onRemoved;
const tabCreated = browser.tabs?.onCreated;
const activated = browser.tabs?.onActivated;
const windowFocusChanged = browser.windows?.onFocusChanged;
const windowCreated = browser.windows?.onCreated;
const beforeNavigate = browser.webNavigation?.onBeforeNavigate;
const committed = browser.webNavigation?.onCommitted;
let observePersonalTabCreation, observePersonalTabLoss, observePersonalNavigation;
tabCreated?.addListener(tab => observePersonalTabCreation?.(tab));
removed?.addListener(id => {
  observePersonalTabLoss?.(id);
  const entry = tabs.get(id);
  if (entry) entry.removed = true;
  forget(id, "tab_removed");
});
activated?.addListener(({tabId}) => {
  lastActivation++;
  tabActivationEpoch++;
  const entry = tabs.get(tabId);
  if (entry) delete entry.ownership; // The user may have adopted this tab.
});
windowFocusChanged?.addListener(id => { lastActivation++; if (id !== -1) positiveWindowFocusEpoch++; });
windowCreated?.addListener(window => { windowCreationEpoch++; lastCreatedWindow = window?.id; });
function tabIdentityChanged(id, why) { observePersonalTabLoss?.(id); forget(id, why); }
browser.tabs?.onReplaced?.addListener((replacement, old) => { tabIdentityChanged(old, "tab_replaced"); tabIdentityChanged(replacement, "tab_replaced"); });
browser.tabs?.onDetached?.addListener(id => tabIdentityChanged(id, "tab_detached"));
browser.tabs?.onAttached?.addListener(id => tabIdentityChanged(id, "tab_attached"));
for (const name of ["onBeforeNavigate", "onCommitted", "onHistoryStateUpdated", "onReferenceFragmentUpdated"]) {
  browser.webNavigation?.[name]?.addListener(({tabId, frameId, documentId}) => {
    const entry = tabs.get(tabId);
    if (frameId === 0) {
      observePersonalNavigation?.(tabId);
      if (name === "onCommitted" && entry?.personalReadDocument && documentId && documentId !== entry.personalReadDocument) forget(tabId, "document_replaced");
      else if (entry) entry.navigation++;
    }
  });
}
browser.tabs?.onUpdated?.addListener((tabId, changes) => {
  const entry = tabs.get(tabId);
  if (changes.url !== undefined || changes.status === "loading") {
    observePersonalNavigation?.(tabId);
    if (entry) entry.navigation++;
  }
});

const titleOf = tab => typeof tab.title === "string" ? tab.title.slice(0, 500) : "";

const browserWindow = (window, incognito) => window?.type === "normal" && window.incognito === incognito && isID(window.id);
const windowTab = (tab, window) => tab?.incognito === window.incognito && isID(tab.id) && tab.windowId === window.id;

function describe(tab, url) {
  let entry = tabs.get(tab.id);
  if (entry && (entry.window !== tab.windowId || entry.incognito !== tab.incognito)) { forget(tab.id, "tab_window_changed"); entry = undefined; }
  if (!entry) {
    if (tabs.size >= 256) return null;
    entry = {id: tab.id, window: tab.windowId, incognito: tab.incognito, ref: `${instance}.${crypto.randomUUID()}`, navigation: 0};
    tabs.set(tab.id, entry);
    refs.set(entry.ref, entry);
  }
  return {ref: entry.ref, url: url.href, title: titleOf(tab), ...(entry.incognito ? {private: true} : {})};
}

async function inventory(includePrivate = false) {
  const windows = await browser.windows.getAll({populate: true});
  if (!Array.isArray(windows) || windows.length > 32) return null;
  const allowPrivate = includePrivate && await privateAllowed();
  const eligible = windows.filter(window => normal(window) || (allowPrivate && browserWindow(window, true)));
  if (eligible.some(window => !Array.isArray(window.tabs)) ||
      eligible.reduce((n, window) => n + window.tabs.length, 0) > 256) return null;
  return eligible;
}

async function currentTab(entry) {
  if (refs.get(entry.ref) !== entry || (entry.incognito && !await privateAllowed())) return null;
  // Check the known window and current tab in the same snapshot.
  const window = await browser.windows.get(entry.window, {populate: true}).catch(() => null);
  if (refs.get(entry.ref) !== entry || !browserWindow(window, entry.incognito) || window.id !== entry.window || !Array.isArray(window.tabs)) return null;
  const tab = window.tabs.find(tab => windowTab(tab, window) && tab.id === entry.id);
  return tab ? {...tab, windowFocused: window.focused,
    windowActiveCount: window.tabs.filter(item => item.active === true).length} : null;
}

const observed = tab => httpURL(tab?.pendingUrl ?? tab?.url);
// `reason` is a fixed diagnostic code only; never a URL, title or page content.
const changed = (url, reason) => ({status: "target_changed", ...(url ? {final_url: url.href} : {}), ...(reason ? {reason} : {})});
function boundary(tab, expected, committedOnly = false) {
  if (committedOnly && tab && (tab.pendingUrl !== undefined ||
      (!tab.discarded && (tab.url === undefined || tab.url === "" || tab.url === "about:blank")))) {
    return {status: "page_loading"};
  }
  const url = observed(tab);
  if (url?.href !== expected) return changed(url, tab ? "tab_address_differs" : "tab_not_found");
  if (tab.pendingUrl !== undefined || tab.discarded === true || tab.status === "loading" || httpURL(tab.url)?.href !== expected) {
    return {status: "page_loading", final_url: expected};
  }
  return null;
}

async function topDocument(id) {
  try { return await browser.webNavigation?.getFrame?.({tabId: id, frameId: 0}); }
  catch (_) { return null; }
}

function trustedDocument(frame, expected) {
  // Safari reports documentId, but not documentLifecycle. Demand an error-free top frame,
  // exact URL and an actual UUID, then verify navigation and the result's document ID.
  return frame?.url === expected && frame.parentFrameId === -1 && frame.errorOccurred === false &&
    typeof frame.documentId === "string" && uuid.test(frame.documentId);
}

function noDataMarker() { return true; }

function originAllowed(expected) {
  const target = httpURL(expected);
  return browser.permissions.contains({origins: [`${target.protocol}//${target.hostname}/*`]});
}

const readStatuses = new Set(["ok", "verification_required", "passive_challenge", "login_required", "page_loading",
  "content_not_ready", "invalid_wait_selector", "invalid_selector", "no_match", "no_content"]);

async function pinDocument({ref, expected_url}, expires, committedOnly = false) {
  const selection = selectionEpoch;
  const expected = httpURL(expected_url).href;
  const unavailable = {status: "read_unavailable", final_url: expected};
  if (!browser.scripting?.executeScript || !beforeNavigate?.addListener || !committed?.addListener || !removed?.addListener) return unavailable;
  const entry = refs.get(ref);
  if (!entry) return changed(undefined, forgotten.get(ref) ?? (ref.startsWith(instance + ".") ? "ref_unknown" : "extension_reloaded"));
  const navigation = entry.navigation;
  const mismatch = boundary(await currentTab(entry), expected, committedOnly);
  if (mismatch) return mismatch;
  const frame = await topDocument(entry.id);
  if (frame?.url && frame.url !== expected) return changed(httpURL(frame.url), "frame_address_differs");
  if (!trustedDocument(frame, expected)) return unavailable;
  if (entry.personalReadDocument && entry.personalReadDocument !== frame.documentId) return changed(undefined, "document_not_original");
  if (await originAllowed(expected) !== true) return unavailable;
  if (expired(expires)) return {status: "timeout"};

  // Qualify this background instance before its first extraction. Every extraction
  // still requires a matching injection result and both pre/post document checks.
  const script = (documentId, func, args) => browser.scripting.executeScript({
    target: {tabId: entry.id, documentIds: [documentId]}, world: "ISOLATED", func, ...(args ? {args} : {}),
  });
  if (!readPinQualified) {
    const negative = await script(crypto.randomUUID(), noDataMarker).catch(() => null);
    if (negative !== null && (!Array.isArray(negative) || negative.length !== 0)) return unavailable;
    const positive = await script(frame.documentId, noDataMarker).catch(() => null);
    if (selection !== selectionEpoch || !Array.isArray(positive) || positive.length !== 1 || positive[0].documentId !== frame.documentId ||
        positive[0].frameId !== 0 || positive[0].result !== true) return unavailable;
    readPinQualified = true;
  }
  if (await setupStatus() !== "ok") return unavailable;
  const current = await currentTab(entry);
  const currentMismatch = boundary(current, expected, committedOnly);
  if (currentMismatch) return currentMismatch;
  const pin = await topDocument(entry.id);
  if (selection !== selectionEpoch) return changed(undefined, "selection_changed");
  if (refs.get(ref) !== entry) return changed(undefined, "ref_replaced");
  // A commit after the window snapshot can leave the frame as the first source of
  // the new address. Report it without extracting; a later read must pin it anew.
  if (committedOnly && !entry.personalReadDocument && pin?.url !== expected) {
    const address = httpURL(pin?.url);
    if (address && trustedDocument(pin, address.href)) return changed(address, "frame_address_differs");
  }
  if (entry.navigation !== navigation) return changed(undefined, "navigation_during_pin");
  if (!trustedDocument(pin, expected)) return changed(undefined, "document_untrusted_on_recheck");
  if (pin.documentId !== frame.documentId) return changed(undefined, "document_id_changed");
  if (expired(expires)) return {status: "timeout"};
  return {entry, tab: current, expected, frame, selection, navigation, expires, script, committedOnly};
}

const stillPinned = ({entry, selection, navigation, expires}) => selection === selectionEpoch &&
  refs.get(entry.ref) === entry && entry.navigation === navigation && !expired(expires);

async function checkPin(pin) {
  const {entry, expected, frame, expires} = pin;
  if (await setupStatus() !== "ok" || await originAllowed(expected) !== true || pin.selection !== selectionEpoch) {
    return {status: "read_unavailable", final_url: expected};
  }
  const tab = await currentTab(entry);
  const mismatch = boundary(tab, expected, pin.committedOnly);
  if (mismatch) return mismatch;
  const post = await topDocument(entry.id);
  if (expired(expires)) return {status: "timeout"};
  if (!stillPinned(pin)) return changed(httpURL(post?.url), "pin_lost_after");
  if (!trustedDocument(post, expected)) return changed(httpURL(post?.url), "document_untrusted_after");
  if (post.documentId !== frame.documentId) return changed(httpURL(post?.url), "document_id_changed_after");
  return {tab};
}

function pinnedResult(results, frame) {
  return Array.isArray(results) && results.length === 1 && results[0]?.documentId === frame.documentId &&
    results[0].frameId === 0 ? results[0].result : null;
}

const pageStatuses = new Set([...readStatuses, "target_changed", "stale_element", "action_unavailable", "action_unconfirmed"]);
const actionUnconfirmed = {status: "action_unconfirmed"};
// Fixed diagnostic code only; never include URLs, titles or page content.
function unconfirmedBecause(reason) { return {status: "action_unconfirmed", reason}; }

async function page(data, expires) {
  const {ref, expected_url, ...options} = data;
  const pin = await pinDocument(data, expires);
  if (pin.status) return pin;
  return runPage(pin, options);
}

async function runPage(pin, options) {
  const {script, frame, expected, entry} = pin;
  const unavailable = {status: "read_unavailable", final_url: expected};
  if (typeof agentBrowserPageOperation !== "function") return unavailable;
  if (!stillPinned(pin)) return changed(undefined, "pin_lost_before_run");
  const mutation = pageWrites.has(options.kind);
  // An interaction might adopt a previously owned tab even when its outcome cannot be proved.
  if (mutation) delete entry.ownership;
  try {
    const results = await script(frame.documentId, agentBrowserPageOperation, [{...options, expectedURL: expected}]);
    const post = await checkPin(pin);
    if (post.status) return mutation ? actionUnconfirmed : post;
    const result = pinnedResult(results, frame);
    if (!pageStatuses.has(result?.status)) return mutation ? actionUnconfirmed : unavailable;
    if (result.status === "target_changed" || result.final_url !== expected) {
      return mutation ? actionUnconfirmed : changed(httpURL(result.final_url), "page_reported_change");
    }
    return result;
  } catch (_) { return mutation ? actionUnconfirmed : unavailable; }
}

const wireSize = value => JSON.stringify(value).replace(/[\/<>&\x7f-\uffff]/g, "\\u0000").length;
// Reserve room for the native envelope; Swift writes the ASCII PNG without escaping slashes.
const inlineImageFits = (image, metadata) => image.length <= imageChunkSize && wireSize(metadata) + image.length + 128 <= limit;

async function listTabs(expires) {
  const selection = selectionEpoch;
  const windows = await inventory(true);
  if (!windows) return {status: "window_snapshot_unavailable"};
  if (await setupStatus() !== "ok" || selection !== selectionEpoch) return {status: "disconnected"};
  if (expired(expires)) return {status: "timeout"};
  const result = [], seen = new Set();
  let truncated = false;
  for (const window of windows) {
    for (const tab of window.tabs) {
      const url = httpURL(tab.url);
      if (!windowTab(tab, window) || !url || tab.pendingUrl !== undefined ||
          tab.status === "loading" || tab.discarded === true || typeof tab.active !== "boolean" || seen.has(tab.id)) continue;
      seen.add(tab.id);
      if (result.length === 32) { truncated = true; continue; }
      const item = {ref: refPlaceholder, url: url.href, title: titleOf(tab), active: tab.active, window_id: window.id,
        ...(window.incognito ? {private: true} : {})};
      if (wireSize([...result, item]) > limit - 256) { truncated = true; continue; }
      const description = describe(tab, url);
      if (!description) { truncated = true; continue; }
      item.ref = description.ref;
      result.push(item);
    }
  }
  return {status: "ok", tabs: result, ...(truncated ? {truncated: true} : {})};
}

async function tabOperation(data, expires) {
  const pin = await pinDocument(data, expires);
  if (pin.status) return pin;
  const gate = await runPage(pin, {kind: "info", ...(data.solving === true ? {solving: true} : {})});
  if (gate.status !== "ok") return gate;
  const before = await checkPin(pin);
  if (before.status) return before;
  if (!stillPinned(pin)) return changed();
  const {entry, expected} = pin;
  const {kind} = data;
  const activation = lastActivation;
  if (kind === "navigate" && (!activated?.addListener || !windowFocusChanged?.addListener ||
      typeof before.tab.active !== "boolean" || typeof before.tab.windowFocused !== "boolean")) return {status: "action_unavailable"};
  delete entry.ownership;
  try {
    if (kind === "navigate") {
      // The API has no compare-and-update. Keep the pin adjacent to a URL-only
      // update, and do not request tab selection or foreground activation.
      const target = httpURL(data.url).href;
      // An explicit navigation may replace the Personal document pin. The mailbox
      // serializes operations; never leave this reference unpinned after the update.
      const personal = !!entry.personalReadDocument;
      if (personal) delete entry.personalReadDocument;
      try {
        await browser.tabs.update(entry.id, {url: target});
        while (!expired(expires) && selectionEpoch === pin.selection && refs.get(entry.ref) === entry && lastActivation === activation) {
          const tab = await currentTab(entry);
          if (!tab || tab.active !== before.tab.active || tab.windowFocused !== before.tab.windowFocused ||
              (observed(tab)?.href !== target && observed(tab)?.href !== expected)) return actionUnconfirmed;
          if (!boundary(tab, target)) {
            const destination = await pinDocument({ref: entry.ref, expected_url: target}, expires);
            if (!destination.status && lastActivation === activation && stillPinned(destination) &&
                (expected !== target || destination.frame.documentId !== pin.frame.documentId) &&
                destination.tab.active === before.tab.active && destination.tab.windowFocused === before.tab.windowFocused) {
              if (personal) entry.personalReadDocument = destination.frame.documentId;
              return {status: "ok", tab: describe(destination.tab, httpURL(target))};
            }
          }
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        return actionUnconfirmed;
      } finally {
        if (personal && !entry.personalReadDocument && tabs.get(entry.id) === entry) forget(entry.id, "navigation_unpinned");
      }
    }
    if (kind === "activate") {
      await browser.tabs.update(entry.id, {active: true});
      const selected = await checkPin(pin);
      if (selected.tab?.active !== true || !stillPinned(pin)) return unconfirmedBecause("activate_tab_not_active");
      await browser.windows.update(entry.window, {focused: true});
      const after = await checkPin(pin);
      // Window focus inside Safari is not system focus; the native host requests and verifies the latter.
      if (after.tab?.active !== true || !stillPinned(pin)) return unconfirmedBecause("activate_after_focus_changed");
      return {status: "ok", tab: describe(after.tab, httpURL(expected))};
    }
    await browser.tabs.remove(entry.id);
    if (pin.selection !== selectionEpoch || expired(expires) || entry.navigation !== pin.navigation) return actionUnconfirmed;
    // A removal event provides positive evidence even if closing the last tab
    // also closes the containing regular window.
    if (!entry.removed) return actionUnconfirmed;
    return {status: "ok"};
  } catch (_) { return actionUnconfirmed; }
}

const cropFields = ["x", "y", "width", "height", "viewport_width", "viewport_height"];
function captureCrop(crop) {
  if (!crop || typeof crop !== "object" || Array.isArray(crop) ||
      !cropFields.every(key => Number.isFinite(crop[key]) && crop[key] >= 0 && crop[key] <= 65536)) return null;
  const {x, y, width, height, viewport_width, viewport_height} = crop;
  if (width <= 0 || height <= 0 || x + width > viewport_width || y + height > viewport_height) return null;
  return {x, y, width, height, viewport_width, viewport_height};
}

const captureFocused = tab => tab.active === true && tab.windowFocused === true && tab.windowActiveCount === 1;

async function capture(data, expires) {
  const {selector} = data;
  if (!browser.tabs?.captureVisibleTab || !activated?.addListener || !windowFocusChanged?.addListener ||
      !browser.tabs?.onUpdated?.addListener || !browser.tabs?.onReplaced?.addListener ||
      !browser.tabs?.onDetached?.addListener || !browser.tabs?.onAttached?.addListener) return {status: "action_unavailable"};
  const activation = lastActivation;
  const pin = await pinDocument(data, expires);
  if (pin.status) return pin;
  const stale = tab => {
    if (expired(expires)) return {status: "timeout"};
    if (lastActivation !== activation || !stillPinned(pin) || (tab && !captureFocused(tab))) return changed();
    return null;
  };
  if (!captureFocused(pin.tab)) return {status: "action_unavailable"};
  const initialMismatch = stale();
  if (initialMismatch) return initialMismatch;
  const options = {kind: "capture_geometry", ...(selector === undefined ? {} : {selector}),
    ...(data.solving === true ? {solving: true} : {})};
  const gate = await runPage(pin, options);
  const gateMismatch = stale();
  if (gateMismatch) return gateMismatch;
  if (gate.status !== "ok") return gate;
  const crop = captureCrop(gate.crop);
  if (!crop) return {status: "read_unavailable"};
  try {
    const before = await checkPin(pin);
    if (before.status) return before;
    const beforeMismatch = stale(before.tab);
    if (beforeMismatch) return beforeMismatch;
    bufferedImage = undefined; // Keep no prior buffer while Safari allocates the next viewport PNG.
    const image = await browser.tabs.captureVisibleTab(pin.entry.window, {format: "png"});
    const after = await checkPin(pin);
    if (after.status) return after;
    const afterMismatch = stale(after.tab);
    if (afterMismatch) return afterMismatch;
    const finalGate = await runPage(pin, options);
    const finalGateMismatch = stale();
    if (finalGateMismatch) return finalGateMismatch;
    if (finalGate.status !== "ok") {
      // Never publish the first capture if the post-gate detects a challenge or changed geometry.
      return ["no_match", "no_content", "content_not_ready"].includes(finalGate.status) ? changed() : finalGate;
    }
    const finalCrop = captureCrop(finalGate.crop);
    if (!finalCrop || !cropFields.every(key => crop[key] === finalCrop[key])) return changed();
    const final = await checkPin(pin);
    if (final.status) return final;
    const finalMismatch = stale(final.tab);
    if (finalMismatch) return finalMismatch;
    if (typeof image !== "string") return {status: "read_unavailable"};
    if (image.length > imageLimit) return {status: "response_too_large"};
    if ((image.length - pngPrefix.length) % 4 !== 0 ||
        !/^data:image\/png;base64,[A-Za-z0-9+/]+={0,2}(?![\s\S])/.test(image)) return {status: "read_unavailable"};
    const result = {status: "ok", final_url: pin.expected, ...(selector === undefined ? {} : {crop})};
    if (inlineImageFits(image, result)) return {...result, image};
    const image_ref = crypto.randomUUID().replace(/-/g, "");
    bufferedImage = {ref: image_ref, profile: enabledProfile, tab: pin.entry, image, offset: 0, expires: Date.now() + imageLifetime};
    return {...result, image_ref, image_length: image.length};
  } catch (_) { return {status: "read_unavailable"}; }
}

function liveImage() {
  if (bufferedImage && (bufferedImage.profile !== enabledProfile || expired(bufferedImage.expires))) bufferedImage = undefined;
  return bufferedImage;
}

async function captureChunk({image_ref, offset}) {
  const buffer = liveImage();
  if (!buffer || buffer.ref !== image_ref || buffer.offset !== offset) return {status: "read_unavailable"};
  if (buffer.tab.incognito && (!await currentTab(buffer.tab) || liveImage() !== buffer || buffer.offset !== offset)) {
    if (bufferedImage === buffer) bufferedImage = undefined;
    return {status: "read_unavailable"};
  }
  const next_offset = Math.min(offset + imageChunkSize, buffer.image.length);
  const data = buffer.image.slice(offset, next_offset);
  buffer.offset = next_offset;
  if (next_offset === buffer.image.length) bufferedImage = undefined;
  return {status: "ok", data, next_offset};
}

async function read(data, expires) {
  const {selector, wait_for_selector, include_links} = data;
  // Do not report a pending destination as a page Safari has reached.
  const pin = await pinDocument(data, expires, true);
  if (pin.status) return pin;
  const {script, frame, expected} = pin;
  const results = await script(frame.documentId, readPage, [{expectedURL: expected,
    ...(selector !== undefined ? {selector} : {}), ...(wait_for_selector !== undefined ? {waitForSelector: wait_for_selector} : {}),
    includeLinks: include_links === true}]).catch(() => null);
  const post = await checkPin(pin);
  if (post.status) return post;
  const result = pinnedResult(results, frame);
  if (!result) return {status: "read_unavailable", final_url: expected};
  if (!readStatuses.has(result?.status) || (result.status === "ok" && result.final_url !== expected)) return changed();
  return {...result, final_url: expected};
}

function windowGeometry() {
  return {screenX: window.screenX, screenY: window.screenY, outerHeight: window.outerHeight,
    innerHeight: window.innerHeight, innerWidth: window.innerWidth};
}

// Compute the absolute screen point (Quartz global points) for a normalized viewport
// coordinate. The native host posts the trusted CGEvent; this returns the coordinates.
async function clickAt(data, expires) {
  const pin = await pinDocument(data, expires);
  if (pin.status) return pin;
  const {script, frame, expected} = pin;
  if (!stillPinned(pin)) return changed(undefined, "pin_lost_before_run");
  let results;
  try { results = await script(frame.documentId, windowGeometry); }
  catch (_) { return {status: "action_unavailable"}; }
  const post = await checkPin(pin);
  if (post.status) return post;
  const geometry = pinnedResult(results, frame);
  if (!stillPinned(pin)) return changed(undefined, "pin_lost_after");
  if (!geometry || !Number.isFinite(geometry.screenX) || !Number.isFinite(geometry.screenY) ||
      !Number.isFinite(geometry.outerHeight) || !Number.isFinite(geometry.innerHeight) ||
      !Number.isFinite(geometry.innerWidth) || geometry.innerWidth <= 0 || geometry.innerHeight <= 0) {
    return {status: "action_unavailable"};
  }
  const x = geometry.screenX + data.x * geometry.innerWidth;
  const y = geometry.screenY + (geometry.outerHeight - geometry.innerHeight) + data.y * geometry.innerHeight;
  if (!Number.isFinite(x) || !Number.isFinite(y)) return {status: "action_unavailable"};
  const reply = {status: "ok", final_url: expected, x, y};
  if ("to_x" in data && "to_y" in data) {
    const toX = geometry.screenX + data.to_x * geometry.innerWidth;
    const toY = geometry.screenY + (geometry.outerHeight - geometry.innerHeight) + data.to_y * geometry.innerHeight;
    if (!Number.isFinite(toX) || !Number.isFinite(toY)) return {status: "action_unavailable"};
    reply.to_x = toX;
    reply.to_y = toY;
  }
  return reply;
}

async function find({url, include_private}, expires) {
  const selection = selectionEpoch;
  const target = httpURL(url);
  const windows = await inventory(include_private === true);
  if (!windows) return {status: "window_snapshot_unavailable"};
  if (selection !== selectionEpoch) return {status: "disconnected"};
  if (expired(expires)) return {status: "timeout"};
  const found = [];
  for (const window of windows) {
    for (const tab of window.tabs) {
      if (!windowTab(tab, window)) continue;
      const actual = observed(tab);
      if (!actual || actual.origin !== target.origin || actual.pathname !== target.pathname) continue;
      const description = describe(tab, actual);
      if (!description) return {status: "response_too_large"};
      found.push(description);
    }
  }
  return {status: "ok", tabs: found};
}

const unavailableTab = window => window.tabs.some(tab => !windowTab(tab, window) ||
  typeof (tab.pendingUrl ?? tab.url) !== "string" || !(tab.pendingUrl ?? tab.url));
const windowReady = window => typeof window.focused === "boolean" && !unavailableTab(window) &&
  window.tabs.filter(tab => tab.active === true).length === 1;

async function windowSnapshot(expires) {
  windowRefs.clear();
  const epoch = ++windowSnapshotEpoch;
  const selection = selectionEpoch, activation = lastActivation, creation = windowCreationEpoch;
  const windows = await inventory();
  if (!windows || windows.some(window => typeof window.focused !== "boolean") ||
      new Set(windows.map(window => window.id)).size !== windows.length) return {status: "window_snapshot_unavailable"};
  if (await setupStatus() !== "ok" || selection !== selectionEpoch) return {status: "disconnected"};
  if (expired(expires)) return {status: "timeout"};
  if (epoch !== windowSnapshotEpoch || activation !== lastActivation || creation !== windowCreationEpoch) return {status: "window_snapshot_unavailable"};
  const incomplete = windows.some(window => unavailableTab(window));
  const result = windows.map(window => {
    const ref = `${instance}.${crypto.randomUUID()}`;
    const ready = !incomplete && windowReady(window);
    windowRefs.set(ref, {window, selection, activation, creation, expires: Date.now() + 10000});
    return {ref, focused: window.focused, ready};
  });
  return {status: "ok", windows: result, can_create_window: false};
}

async function open({url, window_ref}, expires) {
  const proof = windowRefs.get(window_ref);
  windowRefs.clear(); // A snapshot authorizes at most one attempt, even on failure.
  windowSnapshotEpoch++;
  if (!proof || expired(proof.expires) || proof.selection !== selectionEpoch || proof.activation !== lastActivation ||
      proof.creation !== windowCreationEpoch || !windowReady(proof.window)) return {status: "window_snapshot_unavailable"};
  const selection = proof.selection, target = httpURL(url);
  const observedActivation = lastActivation;
  const windows = await inventory();
  if (!windows || windows.some(unavailableTab)) return {status: "window_snapshot_unavailable"};
  const window = windows.find(item => item.id === proof.window.id);
  if (!window || !windowReady(window) || window.focused !== proof.window.focused || window.tabs.length !== proof.window.tabs.length ||
      window.tabs.some(tab => !proof.window.tabs.some(previous => previous.id === tab.id && previous.active === tab.active &&
        previous.url === tab.url && previous.pendingUrl === tab.pendingUrl)) ||
      observedActivation !== lastActivation || proof.creation !== windowCreationEpoch ||
      !removed?.addListener || !activated?.addListener ||
      !windowFocusChanged?.addListener || tabs.size >= 256) {
    return {status: "window_snapshot_unavailable"};
  }
  const selected = window.tabs.filter(tab => regular(tab) && tab.windowId === window.id && tab.active === true);
  if (selected.length !== 1 || await setupStatus() !== "ok" || selection !== selectionEpoch ||
      observedActivation !== lastActivation || proof.creation !== windowCreationEpoch || expired(proof.expires)) return {status: "window_snapshot_unavailable"};
  if (expired(expires)) return {status: "timeout"};
  const activation = lastActivation;
  try {
    const tab = await browser.tabs.create({windowId: window.id, active: false, url: target.href});
    if (expired(expires) || !regular(tab) || tab.windowId !== window.id || tab.active !== false ||
        tab.id === selected[0].id || window.tabs.some(existing => existing.id === tab.id) || tabs.has(tab.id)) return {status: "open_unconfirmed"};
    const snapshot = await browser.windows.get(window.id, {populate: true});
    if (!normal(snapshot) || snapshot.id !== window.id || !Array.isArray(snapshot.tabs) ||
        snapshot.focused !== window.focused) return {status: "open_unconfirmed"};
    const current = snapshot.tabs.find(item => item.id === tab.id);
    const active = snapshot.tabs.filter(item => item.active === true);
    if (await setupStatus() !== "ok" || lastActivation !== activation || proof.creation !== windowCreationEpoch || selection !== selectionEpoch || expired(expires) || !regular(current) || current.windowId !== window.id || current.active !== false ||
        active.length !== 1 || active[0].id !== selected[0].id) return {status: "open_unconfirmed"};
    const description = describe(current, httpURL(current.url) ?? target);
    if (!description) return {status: "open_unconfirmed"};
    const ownership = crypto.randomUUID();
    const entry = refs.get(description.ref);
    entry.ownership = {token: ownership, window: window.id};
    return {status: "ok", tab: description, created: true, ownership};
  } catch (_) { return {status: "open_unconfirmed"}; }
}

async function closeOwned({ref, ownership}, expires) {
  if (!ref.startsWith(instance + ".")) return {status: "cleanup_instance_changed"};
  const entry = refs.get(ref);
  if (!entry) return {status: "cleanup_tab_not_found"};
  if (entry.ownership?.token !== ownership) return {status: "cleanup_unconfirmed"};
  const original = entry.ownership;
  delete entry.ownership; // Consume before any async action; never replay an ambiguous removal.
  if (await setupStatus() !== "ok") return {status: "cleanup_unconfirmed"};
  const activation = lastActivation;
  const tab = await currentTab(entry);
  if (!tab || tab.windowId !== original.window || tab.active !== false ||
      refs.get(ref) !== entry || lastActivation !== activation || expired(expires)) return {status: "cleanup_unconfirmed"};
  try {
    await browser.tabs.remove(tab.id);
    forget(tab.id, "closed_by_tool");
    return {status: lastActivation === activation ? "closed" : "cleanup_unconfirmed"};
  } catch (_) { return {status: "cleanup_unconfirmed"}; }
}

async function frontOpen({url}, expires) {
  const selection = selectionEpoch;
  const target = httpURL(url);
  const windows = await inventory();
  if (!windows) return {status: "window_snapshot_unavailable"};
  if (!windows.length) return {status: "no_regular_window"};
  const matching = windows.flatMap(window => window.tabs.filter(tab => windowTab(tab, window))).filter(tab => observed(tab)?.href === target.href);
  if (matching.length > 1) return {status: "tab_ambiguous"};
  if (matching.length === 1) {
    if (await setupStatus() !== "ok" || selection !== selectionEpoch) return {status: "disconnected"};
    if (expired(expires)) return {status: "timeout"};
    const tab = describe(matching[0], target);
    return tab ? {status: "ok", tab, created: false} : {status: "window_snapshot_unavailable"};
  }
  const focused = windows.filter(window => window.focused === true);
  const window = windows.length === 1 ? windows[0] : focused.length === 1 ? focused[0] : null;
  if (!window || !browser.windows?.update || !removed?.addListener || tabs.size >= 256) return {status: "window_snapshot_unavailable"};
  if (await setupStatus() !== "ok" || selection !== selectionEpoch) return {status: "disconnected"};
  if (expired(expires)) return {status: "timeout"};
  try {
    const tab = await browser.tabs.create({windowId: window.id, active: true, url: target.href});
    if (selection !== selectionEpoch || expired(expires)) return unconfirmedBecause("epoch_or_expired_after_create");
    if (!regular(tab) || tab.windowId !== window.id || window.tabs.some(previous => previous.id === tab.id) || tabs.has(tab.id)) return unconfirmedBecause("created_tab_unexpected");
    if (tab.active !== true) return unconfirmedBecause("created_tab_inactive");
    const description = describe(tab, observed(tab) ?? target);
    const entry = refs.get(description?.ref);
    if (!entry) return unconfirmedBecause("created_tab_unreferenced");
    // A new tab reports a blank address until its navigation commits. Wait briefly for the exact target; any
    // other known address, or a tab that is no longer active, stops at once.
    const settleUntil = Math.min(expires, Date.now() + 1400);
    let created = await currentTab(entry);
    while (created?.active === true && observed(created)?.href !== target.href && Date.now() + 100 < settleUntil &&
           selection === selectionEpoch && (created.url === undefined || created.url === "" || created.url === "about:blank" ||
           observed(created)?.href === undefined)) {
      await new Promise(resolve => setTimeout(resolve, 100));
      created = await currentTab(entry);
    }
    if (selection !== selectionEpoch || expired(expires)) return unconfirmedBecause("epoch_or_expired_before_focus");
    if (created?.active !== true) return unconfirmedBecause("created_tab_not_active_on_reread");
    if (observed(created)?.href !== target.href) return unconfirmedBecause("created_tab_url_differs");
    await browser.windows.update(window.id, {focused: true});
    const after = await currentTab(entry);
    if (await setupStatus() !== "ok" || selection !== selectionEpoch || refs.get(entry.ref) !== entry || expired(expires)) return unconfirmedBecause("epoch_or_expired_after_focus");
    if (after?.active !== true) return unconfirmedBecause("after_focus_tab_inactive");
    // windows.update only focuses Safari's own window; it cannot make Safari the frontmost app. The native host
    // makes that request next and still refuses to confirm unless Safari really is frontmost.
    if (observed(after)?.href !== target.href) return unconfirmedBecause("after_focus_url_differs");
    return {status: "ok", tab: describe(after, target), created: true};
  } catch (_) { return unconfirmedBecause("exception"); }
}

async function frontOpenRestore(expires, authorize, trace, personalURL, handback) {
  const personal = personalURL !== undefined;
  const targetURL = personal ? personalURL : browser.runtime.getURL("focus-window.html");
  const unavailable = {status: "safari_window_unconfirmed"};
  const blocked = reason => ({status: "safari_window_blocked", reason});
  const noAuthorization = personal ? "dispatch_authorization_unavailable" : "foreground_unverified";
  if (!authorize) return blocked(noAuthorization);
  if (personal !== (enabledProfile === defaultProfile) || (personal && (!defaultCapability || !bindingRevision))) {
    return blocked("permissions_unverified");
  }
  if (!windowCreated?.addListener || !windowFocusChanged?.addListener ||
      typeof browser.windows?.getAll !== "function" || typeof browser.windows?.create !== "function" ||
      (personal && (!handback || !tabCreated?.addListener || !removed?.addListener || !activated?.addListener ||
        !beforeNavigate?.addListener || !committed?.addListener || !browser.webNavigation?.getFrame))) {
    return blocked("window_snapshot_unavailable");
  }
  const selection = selectionEpoch;
  const selectionBlock = () => expired(expires) ? "lease_expired" : selection !== selectionEpoch ? "permissions_unverified" : null;
  let reason = selectionBlock();
  if (reason) return blocked(reason);
  try { if (await setupStatus() !== "ok") return blocked("permissions_unverified"); }
  catch (_) { return blocked("permissions_unverified"); }
  const activation = lastActivation, creation = windowCreationEpoch;
  const snapshotBlock = async () => {
    // Snapshot the whole extension's view, without windowTypes or eligibility filtering.
    let windows;
    try { windows = await browser.windows.getAll({populate: false}); }
    catch (_) { return "window_snapshot_unavailable"; }
    if (!Array.isArray(windows)) return "window_snapshot_unavailable";
    return windows.length ? "extension_windows_present" : null;
  };
  const stabilityBlock = () => selectionBlock() ?? (windowCreationEpoch !== creation ? "extension_windows_present" :
    lastActivation !== activation ? (personal ? "safari_tab_activation_changed" : "foreground_unverified") : null);
  reason = (await snapshotBlock()) ?? stabilityBlock();
  if (reason) return blocked(reason);
  let authorization;
  try { authorization = await authorize(); }
  catch (_) { return blocked(noAuthorization); }
  if (authorization?.status !== "front_window_authorized" || !Number.isSafeInteger(authorization.expires)) {
    if (personal && authorization?.status === "busy") return blocked("dispatch_authorization_busy");
    if (personal && authorization?.status === "result_rejected") return blocked("dispatch_authorization_rejected");
    if (personal && authorization?.status === "front_window_authorization_timeout") return blocked("dispatch_authorization_timeout");
    return blocked(noAuthorization);
  }
  reason = (await snapshotBlock()) ?? stabilityBlock();
  if (reason) return blocked(reason);
  if (expired(authorization.expires)) return blocked("lease_expired");
  if (personal) return openPersonalTarget(targetURL, expires, creation, selectionBlock, handback, trace);

  // The named-profile setup probe can open only its fixed, bundled page.
  const loads = [];
  const observe = tab => { if (loads.length < 4) loads.push({id: tab.id, windowId: tab.windowId}); };
  observeFocusPageLoad = observe;
  let stage = "create_rejected";
  try {
    const created = await browser.windows.create({url: targetURL, type: "normal", focused: true, incognito: false});
    const createdAt = performance.now();
    // Only re-read a still-matching candidate whose committed URL has not been reported yet.
    // A known different URL or pending destination is never eligible for another read.
    const settleUntil = Math.min(expires, Date.now() + 800);
    const recheckDelay = 150;
    let firstTabID, firstActivation;
    // Keep the low 14 bits as the existing failed check. The next two bits
    // categorize a mismatched URL (missing, empty, other); bits 16–17 count re-reads.
    // Bits 18–19 classify why an unavailable URL was not re-read: pending, time, count.
    const urlTrace = value => value === undefined ? 1 << 14 : value === "" ? 2 << 14 : 3 << 14;
    const pendingMismatch = 1 << 18, timeBudget = 2 << 18, countBudget = 3 << 18;
    const observeRejectedURL = async (tab, details) => {
      if (!trace || details === pendingMismatch || (tab.url !== undefined && tab.url !== "")) return 0;
      const until = Math.min(expires, Date.now() + 1000);
      const stable = () => !selectionBlock() && lastActivation === firstActivation &&
        windowCreationEpoch === creation + 1 && lastCreatedWindow === created.id && Date.now() < until;
      // This observation cannot promote a rejected result or authorize restoration.
      for (let sample = 1; sample <= 8 && Date.now() + 100 < until; sample++) {
        await new Promise(resolve => setTimeout(resolve, 100));
        if (!stable()) return 2 << 20;
        try {
          const windows = await browser.windows.getAll({populate: true});
          const window = Array.isArray(windows) && windows.length === 1 ? windows[0] : null;
          const current = Array.isArray(window?.tabs) && window.tabs.length === 1 ? window.tabs[0] : null;
          if (await setupStatus() !== "ok" || !stable() || !normal(window) || window.id !== created.id ||
              window.focused !== true || !regular(current) || current.id !== firstTabID ||
              current.windowId !== created.id || current.active !== true ||
              (current.pendingUrl !== undefined && current.pendingUrl !== targetURL)) return 2 << 20;
          const elapsed = Math.min(100, Math.max(0, Math.round((performance.now() - createdAt) / 10)));
          if (current.url === targetURL) return (1 << 20) | (elapsed << 22);
          if (current.url !== undefined && current.url !== "") return 2 << 20;
        } catch (_) { return 2 << 20; }
      }
      return 3 << 20;
    };
    for (let attempt = 0; ; attempt++) {
      stage = "snapshot_rejected";
      const after = await browser.windows.getAll({populate: true});
      stage = "postcheck_error";
      const candidate = Array.isArray(after) && after.length === 1 ? after[0] : null;
      const tab = Array.isArray(candidate?.tabs) && candidate.tabs.length === 1 ? candidate.tabs[0] : null;
      let checks = 0;
      const failed = (value, bit) => { if (value) checks |= bit; return value; };
      const failure = (bit, details = 0) => trace ? {...unavailable, trace_stage: "postcheck_failed",
        trace_checks: bit | details | (attempt << 16)} : unavailable;
      if (failed(await setupStatus() !== "ok", 1) || failed(selectionBlock(), 2) || failed(windowCreationEpoch !== creation + 1, 4) ||
          failed(!normal(created), 8) || failed(created.focused !== true, 16) || failed(!normal(candidate), 32) || failed(candidate.focused !== true, 64) ||
          failed(candidate.id !== created.id, 128) || failed(lastCreatedWindow !== created.id, 256) || failed(!regular(tab), 512) || failed(tab.windowId !== candidate.id, 1024) ||
          failed(tab.active !== true, 2048)) return failure(checks);
       if (attempt === 0) { firstTabID = tab.id; firstActivation = lastActivation; }
       if (tab.id !== firstTabID || lastActivation !== firstActivation) return unavailable;
      if (attempt > 0 && Date.now() >= settleUntil) return failure(4096, timeBudget |
        (tab.url === targetURL ? 0 : urlTrace(tab.url)) | await observeRejectedURL(tab, timeBudget));
      if (tab.url !== targetURL) {
        const missing = tab.url === undefined || tab.url === "";
        const stop = !missing ? 0 :
          tab.pendingUrl !== undefined && tab.pendingUrl !== targetURL ? pendingMismatch :
          attempt >= 3 ? countBudget : Date.now() + recheckDelay >= settleUntil ? timeBudget : 0;
        if (missing && !stop) {
          await new Promise(resolve => setTimeout(resolve, recheckDelay));
          if (selectionBlock() || lastActivation !== firstActivation) return unavailable;
          if (Date.now() >= settleUntil) return failure(4096, urlTrace(tab.url) | timeBudget | await observeRejectedURL(tab, timeBudget));
          continue;
        }
        return failure(4096, urlTrace(tab.url) | stop | await observeRejectedURL(tab, stop));
      }
      if (tab.pendingUrl !== undefined && tab.pendingUrl !== targetURL) return failure(8192);
      if (!loads.some(load => load.id === tab.id && load.windowId === candidate.id)) {
        if (attempt < 3 && Date.now() + recheckDelay < settleUntil) {
          await new Promise(resolve => setTimeout(resolve, recheckDelay));
          if (selectionBlock() || lastActivation !== firstActivation) return unavailable;
          if (Date.now() < settleUntil) continue;
        }
        return trace ? {...unavailable, trace_stage: "page_load_unconfirmed"} : unavailable;
      }
      return trace ? {status: "safari_window_candidate", trace_stage: "packaged_candidate", trace_checks: attempt << 16} : {status: "safari_window_candidate"};
    }
  } catch (_) { return trace ? {...unavailable, trace_stage: stage} : unavailable; }
  finally { if (observeFocusPageLoad === observe) observeFocusPageLoad = undefined; }
}

async function openPersonalTarget(target, expires, creation, selectionBlock, handback, trace) {
  const uncertain = stage => ({status: "safari_window_unconfirmed", ...(trace ? {trace_stage: stage} : {})});
  let stage = "create_rejected", createdTab, sawCreation = false, identityLost = false, createdWindow;
  const lostIDs = new Set();
  observePersonalTabCreation = tab => {
    if (sawCreation || !regular(tab)) identityLost = true;
    else createdTab = tab;
    sawCreation = true;
  };
  observePersonalTabLoss = id => { if (lostIDs.size < 8) lostIDs.add(id); else identityLost = true; };
  const candidate = async (afterHandback = false) => {
    const windows = await browser.windows.getAll({populate: true});
    if (!Array.isArray(windows) || windows.length > 1) return {lost: true};
    const window = windows[0];
    if (!window) return {};
    if (!normal(window) || (!afterHandback && window.id !== createdWindow.id) || !Array.isArray(window.tabs) || window.tabs.length > 1) return {lost: true};
    return {window, tab: window.tabs[0]};
  };
  try {
    createdWindow = await browser.windows.create({url: target, type: "normal", focused: true, incognito: false});
    stage = "postcheck_error";
    if (!normal(createdWindow) || (Array.isArray(createdWindow.tabs) && createdWindow.tabs.length > 1)) return uncertain("postcheck_failed");
    const returned = createdWindow.tabs?.[0];
    if (returned && !windowTab(returned, createdWindow)) return uncertain("postcheck_failed");
    const identifiable = id => !selectionBlock() && !identityLost && !lostIDs.has(id) && !tabs.has(id) &&
      windowCreationEpoch === creation + 1 && lastCreatedWindow === createdWindow.id &&
      (!createdTab || (createdTab.id === id && createdTab.windowId === createdWindow.id));
    const settleUntil = Math.min(expires, Date.now() + 1400);
    let id = returned?.id, proof;
    for (;;) {
      if (selectionBlock() || identityLost || windowCreationEpoch > creation + 1 ||
          (windowCreationEpoch === creation + 1 && lastCreatedWindow !== createdWindow.id)) return uncertain("postcheck_failed");
      id ??= createdTab?.id;
      const {window, tab, lost} = await candidate();
      if (lost || (tab && (!windowTab(tab, window) || (isID(id) && tab.id !== id)))) return uncertain("postcheck_failed");
      if (isID(id) && tab?.id === id && tab.active === true && window.focused === true && identifiable(id)) {
        const activation = tabActivationEpoch;
        const actual = httpURL(tab.url)?.href;
        const frame = await topDocument(id);
        // Confirm the exact created document and handback even if its URL changed.
        // The caller may report that address, but must not read it as the requested page.
        if (actual && trustedDocument(frame, actual) && (tab.pendingUrl === undefined || httpURL(tab.pendingUrl)?.href === actual) &&
            await setupStatus() === "ok" && identifiable(id) && tabActivationEpoch === activation) {
          proof = {activation, url: actual, documentId: frame.documentId};
          break;
        }
      }
      if (Date.now() + 100 >= settleUntil) return uncertain("postcheck_failed");
      await new Promise(resolve => setTimeout(resolve, 100));
    }

    // The same Safari-generated top-document UUID corroborates a silent ID renumbering.
    // A replacement, navigation or extension restart cannot be recovered by URL alone.
    const navigated = new Set();
    observePersonalNavigation = tabId => { if (navigated.size < 8) navigated.add(tabId); else identityLost = true; };
    const approved = await handback();
    if (approved?.status !== "personal_handback_verified") return uncertain("postcheck_failed");
    const {window, tab} = await candidate(true);
    if (!window || !windowTab(tab, window) || tab.active !== true || httpURL(tab.url)?.href !== proof.url ||
        (tab.pendingUrl !== undefined && httpURL(tab.pendingUrl)?.href !== proof.url)) return uncertain("postcheck_failed");
    const frame = await topDocument(tab.id);
    if (await setupStatus() !== "ok" || !identifiable(id) || tabs.has(tab.id) || lostIDs.has(tab.id) ||
        navigated.has(id) || navigated.has(tab.id) || tabActivationEpoch !== proof.activation ||
        !trustedDocument(frame, proof.url) || frame.documentId !== proof.documentId) {
      return uncertain("postcheck_failed");
    }
    const description = describe(tab, httpURL(proof.url));
    if (!description) return uncertain("postcheck_failed");
    const entry = refs.get(description.ref);
    entry.personalReadDocument = proof.documentId;
    windowRefs.clear();
    windowSnapshotEpoch++;
    // The sole tab is active: do not give it a background cleanup token.
    return {status: "safari_window_candidate", tab: description, created: true,
      ...(trace ? {trace_stage: "packaged_candidate", trace_checks: 0} : {})};
  } catch (_) { return uncertain(stage); }
  finally {
    observePersonalTabCreation = observePersonalTabLoss = observePersonalNavigation = undefined;
  }
}

async function qualifyWindow(expires, armID) {
  const arm = qualificationArm;
  const unavailable = {status: "unconfirmed"};
  const blocked = reason => ({status: "qualification_blocked", reason});
  if (typeof armID !== "string" || armID.length !== 36 || !uuid.test(armID)) return unavailable;
  if (!arm || arm.id !== armID) return blocked("arm_missing_or_invalid");
  qualificationArm = undefined; // No second attempt even if checking or dispatch throws.
  const armBlock = () => expired(expires) ? "lease_expired" : arm.profile !== enabledProfile ||
    arm.selection !== selectionEpoch || performance.now() >= arm.ends ? "arm_missing_or_invalid" : null;
  let reason = armBlock();
  if (reason) return blocked(reason);
  if (!windowCreated?.addListener || !windowFocusChanged?.addListener || typeof browser.windows?.create !== "function") {
    return blocked("window_snapshot_unavailable");
  }
  try {
    if (await setupStatus() !== "ok" || await originAllowed(qualificationURL) !== true) return blocked("permissions_unverified");
  } catch (_) { return blocked("permissions_unverified"); }
  reason = armBlock();
  if (reason) return blocked(reason);
  const focus = positiveWindowFocusEpoch, activation = lastActivation, creation = windowCreationEpoch;
  // Use the raw snapshot: private, popup and unknown windows all disqualify a trial.
  let before;
  try { before = await browser.windows.getAll({populate: false}); }
  catch (_) { return blocked("window_snapshot_unavailable"); }
  reason = armBlock();
  if (reason) return blocked(reason);
  if (!Array.isArray(before)) return blocked("window_snapshot_unavailable");
  if (before.length !== 0 || windowCreationEpoch !== creation) return blocked("safari_windows_present");
  if (lastActivation !== activation) return blocked("foreground_unverified");

  // After invoking create, even a rejection does not prove that Safari did nothing.
  try {
    const created = await browser.windows.create({url: qualificationURL, type: "normal", focused: false, incognito: false});
    const after = await browser.windows.getAll({populate: true});
    const candidate = Array.isArray(after) && after.length === 1 ? after[0] : null;
    const tab = Array.isArray(candidate?.tabs) && candidate.tabs.length === 1 ? candidate.tabs[0] : null;
    // This is evidence of a candidate only, not a native profile-placement assertion.
    if (await setupStatus() !== "ok" || armBlock() || positiveWindowFocusEpoch !== focus || windowCreationEpoch !== creation + 1 ||
        !normal(created) || created.focused !== false || !normal(candidate) || candidate.focused !== false ||
        candidate.id !== created.id || lastCreatedWindow !== created.id || !regular(tab) || tab.windowId !== candidate.id ||
        tab.url !== qualificationURL || (tab.pendingUrl !== undefined && tab.pendingUrl !== qualificationURL)) return unavailable;
    return {status: "candidate_observed"};
  } catch (_) { return unavailable; }
}

async function runBackgroundJS(source) {
  let run;
  try {
    const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
    run = new AsyncFunction('"use strict";\n' + source);
  } catch (error) {
    return {status: error?.name === "SyntaxError" ? "javascript_syntax_error" : "javascript_unavailable"};
  }
  try {
    const value = await run();
    const encoded = JSON.stringify(value === undefined ? null : value);
    if (typeof encoded !== "string") return {status: "javascript_result_unavailable"};
    if (wireSize(encoded) > 24000) return {status: "response_too_large"};
    return {status: "ok", value: JSON.parse(encoded)};
  } catch (_) { return {status: "javascript_failed"}; }
}

function uncertainStatus(operation, payload) {
  if (frontWindowOperations.has(operation)) return "safari_window_unconfirmed";
  if (operation === "qualify_window") return "unconfirmed";
  if (operation === "open") return "open_unconfirmed";
  if (operation === "close") return "cleanup_unconfirmed";
  if (operation === "tab" || operation === "front_open" || operation === "run_background_js" || operation === "click_at" || (operation === "page" && pageWrites.has(payload?.kind))) return "action_unconfirmed";
  return null;
}

async function execute(request, armID, authorize, handback) {
  const {operation, payload, expires} = request;
  if (!validPayload(operation, payload) || !Number.isSafeInteger(expires)) return {status: "invalid_request"};
  if (operation === "qualify_window") return qualifyWindow(expires, armID);
  if (frontWindowOperations.has(operation)) return frontOpenRestore(expires, authorize, request.trace_front_window === true,
    operation === personalOpenOperation ? httpURL(payload.url).href : undefined, handback);
  if (expired(expires)) return {status: "timeout"};
  const selection = selectionEpoch;
  const status = await setupStatus();
  if (selection !== selectionEpoch) return {status: "disconnected"};
  if (status !== "ok") { bufferedImage = undefined; return {status}; }
  if (expired(expires)) return {status: "timeout"};
  if (operation === "status") return {status: "ok"};
  if (operation === "run_background_js") return runBackgroundJS(payload.source);
  if (operation === "window_snapshot") return windowSnapshot(expires);
  if (operation === "list") return listTabs(expires);
  if (operation === "page") return page(payload, expires);
  if (operation === "tab") return tabOperation(payload, expires);
  if (operation === "capture") return capture(payload, expires);
  if (operation === "capture_chunk") return captureChunk(payload);
  if (operation === "click_at") return clickAt(payload, expires);
  if (operation === "front_open") return frontOpen(payload, expires);
  if (operation === "read") return read(payload, expires);
  if (operation === "close") return closeOwned(payload, expires);
  if (operation === "open") return open(payload, expires);
  return find(payload, expires);
}

function bound(answer, operation) {
  // Swift's framing does not escape slashes; PNG/base64 ASCII needs no JSON escaping.
  if (operation === "capture_chunk" && typeof answer.data === "string" && answer.data.length <= imageChunkSize) return answer;
  if (operation === "capture" && typeof answer.image === "string") {
    const {image, v, id, ...result} = answer;
    if (inlineImageFits(image, result)) return answer;
  }
  const size = () => wireSize(answer);
  if (size() <= limit) return answer;
  if (typeof answer.text === "string") {
    answer.truncated = true;
    while (answer.links?.length && size() > limit) answer.links.pop();
    while (answer.text.length && size() > limit) answer.text = answer.text.slice(0, Math.floor(answer.text.length * 0.75));
    if (answer.text && size() <= limit) return answer;
  }
  return {v: version, id: answer.id, status: (operation === "open" || operation === "front_open" || operation === personalOpenOperation) && answer.created ?
    uncertainStatus(operation) : "response_too_large"};
}

async function commitResult(profile, payload, expires) {
  const selection = selectionEpoch, capability = defaultCapability;
  for (let attempt = 0; ; attempt++) {
    let acknowledgment;
    try { acknowledgment = await routed(profile, "result", payload); }
    catch (_) { /* A transport failure is not proof that nothing committed. */ }
    if (acknowledgment?.status === "accepted") return;
    if (acknowledgment?.status !== "busy") {
      console.warn("result_not_accepted");
      return;
    }
    // A native busy reply means the lock was not acquired and nothing committed.
    // The granted request expiry is also the native lease expiry, including for special leases.
    if (attempt === resultRetries || !Number.isSafeInteger(expires) || expired(expires - resultRetryDelay)) break;
    await new Promise(resolve => setTimeout(resolve, resultRetryDelay));
    if (expired(expires) || selection !== selectionEpoch || capability !== defaultCapability) break;
  }
  console.warn("result_busy_exhausted");
}

async function poll(profile) {
  const selection = selectionEpoch;
  const setupReady = await siteAccessStatus() === "ok";
  if (profile === defaultProfile && !defaultCapability) {
    bufferedImage = undefined;
    return;
  }
  if (profile !== enabledProfile || selection !== selectionEpoch) return;
  const grant = await routed(profile, "pull", {selectedProfile: profile, frontWindow: 4, setupReady});
  if (selection !== selectionEpoch) return;
  if (grant?.status === "busy") return busyPollDelay;
  if (grant?.status === "wrong_profile") { configure(undefined); return; }
  if (!["empty", "claimed"].includes(grant?.status) || typeof grant.revision !== "string" || !uuid.test(grant.revision)) return;
  const revision = grant.revision.toLowerCase();
  if (bindingRevision && bindingRevision !== revision) resetSelection("binding_revision_changed");
  bindingRevision = revision;
  const claimedSelection = selectionEpoch;
  const request = grant?.request;
  if (grant?.status !== "claimed" || typeof grant.profile !== "string" || grant.profile.toLowerCase() !== profile ||
      typeof grant.instance !== "string" || grant.instance.toLowerCase() !== instance ||
      request?.v !== version || typeof request.id !== "string" || !requestID.test(request.id)) return;
  const exact = (value, keys) => Object.keys(value).length === keys.length && keys.every(key => Object.hasOwn(value, key));
  if (request.operation === "qualify_window" &&
      (!exact(grant, ["status", "revision", "profile", "instance", "request", "arm"]) || typeof grant.arm !== "string" ||
       grant.arm.length !== 36 || !uuid.test(grant.arm) || request.id.length !== 32 ||
       !exact(request, ["v", "id", "operation", "payload", "expires"]))) return;
  if (frontWindowOperations.has(request.operation) &&
      (!exact(grant, ["status", "revision", "profile", "instance", "request"]) || request.id.length !== 32 ||
       !(exact(request, ["v", "id", "operation", "payload", "expires"]) ||
         (request.trace_front_window === true && exact(request, ["v", "id", "operation", "payload", "expires", "trace_front_window"]))))) return;
  lastClaimAt = performance.now();
  let result;
  try { result = await execute(request, typeof grant.arm === "string" ? grant.arm.toLowerCase() : undefined,
    () => routed(profile, "check_front_window", {selectedProfile: profile, id: request.id}),
    () => routed(profile, "check_personal_handback", {selectedProfile: profile, id: request.id})); }
  catch (_) { result = {status: uncertainStatus(request.operation, request.payload) ?? "browser_error"}; }
  if (claimedSelection !== selectionEpoch && !(request.operation === "qualify_window" && result.status === "qualification_blocked")) {
    result = {status: uncertainStatus(request.operation, request.payload) ?? "disconnected"};
    if (frontWindowOperations.has(request.operation) && request.trace_front_window === true) result.trace_stage = "selection_changed";
  }
  await commitResult(profile, {selectedProfile: profile, id: request.id,
    answer: bound({v: version, id: request.id, ...result}, request.operation)}, request.expires);
}

function schedule(delay = liveImage() || (lastClaimAt !== undefined && performance.now() - lastClaimAt < warmPollWindow) ?
  fastPollInterval : interval) {
  if (!enabledProfile || polling || timer !== undefined) return;
  timer = setTimeout(async () => {
    timer = undefined;
    if (!enabledProfile) return;
    polling = true;
    let nextDelay;
    try { nextDelay = await poll(enabledProfile); } catch (_) { /* A later tick never replays a claim. */ }
    finally { polling = false; schedule(nextDelay); }
  }, delay);
}

function resetSelection(why = "selection_reset") {
  lastClaimAt = undefined;
  // Every outstanding reference is dropped together; remember the fixed reason for the newest ones only.
  for (const ref of refs.keys()) {
    forgotten.set(ref, why);
    if (forgotten.size > 64) forgotten.delete(forgotten.keys().next().value);
  }
  selectionEpoch++; windowSnapshotEpoch++; readPinQualified = false; bufferedImage = undefined; qualificationArm = undefined; refs.clear(); tabs.clear(); windowRefs.clear();
}

function configure(profile) {
  const selected = typeof profile === "string" && uuid.test(profile) ? profile.toLowerCase() : undefined;
  if (enabledProfile !== selected) {
    bindingRevision = undefined;
    resetSelection("profile_changed");
  }
  enabledProfile = selected;
  if (!enabledProfile && timer !== undefined) { clearTimeout(timer); timer = undefined; }
  schedule(0);
}

const ready = browser.storage.local.get(["enabledProfile", "defaultCapability"]).then(value => {
  if (typeof value.defaultCapability === "string" && uuid.test(value.defaultCapability)) defaultCapability = value.defaultCapability;
  configure(value.enabledProfile === defaultProfile && !defaultCapability ? undefined : value.enabledProfile);
});
ready.catch(() => {});
async function setup(command, revision) {
  // Local storage is a wake-up hint only. The native binding authorizes requests.
  try { await ready; } catch (_) { /* The popup can still recover a native binding. */ }
  const identity = await native("identify").catch(() => null);
  if (identity?.status === "protocol_mismatch") return {status: "binding_unavailable"};
  if (["safari_profile_missing", "safari_profile_not_uuid"].includes(identity?.status)) return {status: identity.status};
  if (identity?.status !== "identified") return {status: "native_connection_unavailable"};
  if (typeof identity.profile !== "string" || !uuid.test(identity.profile)) return {status: "safari_profile_not_uuid"};
  const profile = identity.profile.toLowerCase();
  if (profile === defaultProfile && !await canConnectFromCurrentWindow()) {
    return {status: "regular_window_required"};
  }
  if (command === "disable") {
    const result = await routed(profile, "selection_clear");
    if (result?.status === "disabled") {
      configure(undefined);
      if (profile === defaultProfile) defaultCapability = undefined;
      try { await browser.storage.local.remove(profile === defaultProfile ? ["enabledProfile", "defaultCapability"] : "enabledProfile"); }
      catch (_) { /* No native binding remains. */ }
    }
    return result ?? {status: "binding_unavailable"};
  }
  const permission = await siteAccessStatus();
  if (permission !== "ok") {
    if (command !== "identify") return {status: permission};
    const current = await routed(profile, "selection_status").catch(() => null);
    return {status: permission, canDisconnect: ["enabled", "connecting"].includes(current?.status)};
  }
  if (command === "arm_qualification") {
    if (profile === defaultProfile) return {status: "regular_window_required"};
    if (enabledProfile !== profile) return {status: "qualification_not_enabled"};
    const status = await permissionsStatus();
    if (status !== "ok") return {status};
    if (await originAllowed(qualificationURL) !== true) return {status: "site_access_required"};
    const selection = selectionEpoch, ends = performance.now() + qualificationLifetime;
    const result = await native("arm_qualification", {selectedProfile: profile});
    if (result?.status !== "qualification_armed" || result.profile?.toLowerCase() !== profile ||
        result.instance?.toLowerCase() !== instance || typeof result.arm !== "string" || !uuid.test(result.arm) ||
        selection !== selectionEpoch || enabledProfile !== profile) {
      return {status: result?.status === "qualification_already_armed" ? result.status : "setup_unavailable"};
    }
    qualificationArm = {profile, selection, ends, id: result.arm.toLowerCase()};
    return {status: "qualification_armed", profile};
  }
  const phase = command === "replace" ? "selection_replace" : command === "enable" ? "selection_connect" : "selection_status";
  if (profile === defaultProfile && command !== "identify" && !defaultCapability) {
    const capability = crypto.randomUUID();
    try { await browser.storage.local.set({defaultCapability: capability}); }
    catch (_) { return {status: "default_binding_unavailable"}; }
    defaultCapability = capability;
  }
  const result = await routed(profile, phase, command === "replace" ? {revision} : {});
  if (["connecting", "enabled"].includes(result?.status)) {
    configure(profile);
    try { await browser.storage.local.set({enabledProfile: profile}); } catch (_) { /* The active instance can still connect. */ }
  } else if (["identified", "replacement_required"].includes(result?.status) && enabledProfile === profile) {
    configure(undefined);
  }
  return result ? {...result, canArm: profile !== defaultProfile} : {status: "binding_unavailable"};
}

// Only the bundled popup controls setup. The bundled placement page can report its own load.
let setupQueue = Promise.resolve();
browser.runtime.onMessage.addListener((request, sender, respond) => {
  if (request === "focus_window_loaded") {
    if (sender.id === browser.runtime.id && sender.url === browser.runtime.getURL("focus-window.html") &&
        sender.frameId === 0 && regular(sender.tab)) observeFocusPageLoad?.(sender.tab);
    return false;
  }
  if (sender.id !== browser.runtime.id || sender.url !== browser.runtime.getURL("setup.html")) return false;
  const replace = request?.command === "replace" && Object.keys(request).length === 2 &&
    typeof request.revision === "string" && uuid.test(request.revision);
  if (!replace && !["identify", "enable", "disable", "arm_qualification"].includes(request)) return false;
  setupQueue = setupQueue.then(() => setup(replace ? "replace" : request, replace ? request.revision : undefined))
    .then(respond, () => respond({status: "setup_unavailable"}));
  return true;
});
