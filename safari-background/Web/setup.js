"use strict";

const state = document.getElementById("state");
const actions = document.getElementById("actions");
const options = document.getElementById("options");
const grant = document.getElementById("grant");
const enable = document.getElementById("enable");
const check = document.getElementById("check");
const replace = document.getElementById("replace");
const confirmReplace = document.getElementById("confirmReplace");
const cancelReplace = document.getElementById("cancelReplace");
const disable = document.getElementById("disable");
const arm = document.getElementById("arm");

// Only "enabled" may be presented as "Connected". Profile identifiers and revisions are never displayed.
const MESSAGES = new Map(Object.entries({
  identified: "Ready to connect",
  disabled: "Disconnected",
  replacement_required: "Another profile is selected",
  connecting: "Connecting…",
  selection_busy: "Safari is busy",
  enabled: "Connected",
  qualification_armed: "Test armed for 120 seconds",
  site_access_required: "Website access needed",
  website_access_unconfirmed: "Website access not granted",
  safari_profile_missing: "Safari did not provide a profile",
  safari_profile_not_uuid: "Safari returned an invalid profile",
  regular_window_required: "Open a Safari browsing window",
  default_binding_unavailable: "Saved default connection unavailable",
  native_connection_unavailable: "Cannot reach the Safari companion",
  setup_unavailable: "Setup unavailable",
  binding_unavailable: "Profile connection unavailable",
  stale_selection: "Selected profile changed",
}));

const POLL_INTERVAL_MS = 3000;
const MAX_AUTO_CHECKS = 10;
const POLLING_STATUSES = ["connecting", "selection_busy"];

let status = null;
let canDisconnect = false;
let canArm = true;
let revision = null; // opaque, only sent back with replace; never displayed
let confirmedRevision = null;
let busy = false;
let confirming = false;
let pollTimer = null;
let autoChecks = 0;

function updateControls() {
  grant.hidden = status !== "site_access_required" || typeof browser.permissions?.request !== "function";
  grant.disabled = busy;
  enable.hidden = !["identified", "disabled"].includes(status);
  enable.disabled = busy;
  check.disabled = busy;
  replace.hidden = status !== "replacement_required" || confirming || !revision;
  replace.disabled = busy;
  confirmReplace.hidden = !confirming;
  cancelReplace.hidden = !confirming;
  confirmReplace.disabled = cancelReplace.disabled = busy || !revision;
  check.hidden = status === null || ![grant, enable, replace, confirmReplace].every(button => button.hidden) ||
    ["enabled", "qualification_armed"].includes(status) || (POLLING_STATUSES.includes(status) && autoChecks < MAX_AUTO_CHECKS);
  actions.hidden = [grant, enable, check, replace, confirmReplace, cancelReplace].every(button => button.hidden);
  disable.hidden = !canDisconnect;
  disable.disabled = busy;
  arm.hidden = status !== "enabled" || !canArm;
  arm.disabled = busy;
  options.hidden = disable.hidden && arm.hidden;
  state.textContent = busy ? "Checking connection…" : confirming ? "Replace the connected profile?" :
    (MESSAGES.get(status) ?? "Checking connection…");
}

function show(result) {
  clearTimeout(pollTimer);
  status = MESSAGES.has(result?.status) ? result.status : "setup_unavailable";
  canDisconnect = result?.canDisconnect === true || ["enabled", "connecting", "qualification_armed"].includes(status);
  canArm = result?.canArm !== false;
  revision = status === "replacement_required" && typeof result.revision === "string" ? result.revision : null;
  if (status !== "replacement_required" || revision !== confirmedRevision) confirming = false;

  if (status === "site_access_required" && typeof browser.permissions?.request !== "function") {
    status = "website_access_unconfirmed";
  }
  if (POLLING_STATUSES.includes(status) && autoChecks < MAX_AUTO_CHECKS) {
    pollTimer = setTimeout(() => {
      autoChecks += 1;
      refresh(false);
    }, POLL_INTERVAL_MS);
  }
  updateControls();
}

async function refresh(manual) {
  if (busy) return;
  busy = true;
  if (manual) {
    autoChecks = 0;
    clearTimeout(pollTimer);
  }
  updateControls();
  try {
    show(await browser.runtime.sendMessage("identify"));
  } catch (_) {
    show({status: "setup_unavailable"});
  } finally {
    busy = false;
    updateControls();
    if (manual) {
      check.textContent = "Checked";
      setTimeout(() => { check.textContent = "Check again"; }, 1200);
    }
  }
}

// command is a string for identify/enable/disable/arm_qualification,
// or {command: "replace", revision} for the explicitly confirmed replacement.
async function run(command) {
  if (busy) return;
  clearTimeout(pollTimer);
  autoChecks = 0;
  confirming = false;
  busy = true;
  updateControls();
  try {
    show(await browser.runtime.sendMessage(command));
  } catch (_) {
    show({status: "setup_unavailable"});
  } finally {
    busy = false;
    updateControls();
  }
}

enable.addEventListener("click", event => {
  if (event.isTrusted && !enable.hidden) run("enable");
});

check.addEventListener("click", event => {
  if (event.isTrusted && !check.hidden) refresh(true);
});

replace.addEventListener("click", event => {
  if (!event.isTrusted || busy || status !== "replacement_required" || !revision) return;
  confirmedRevision = revision;
  confirming = true;
  updateControls();
});

cancelReplace.addEventListener("click", event => {
  if (!event.isTrusted) return;
  confirming = false;
  updateControls();
});

confirmReplace.addEventListener("click", event => {
  if (!event.isTrusted || !confirming || status !== "replacement_required" || revision !== confirmedRevision) return;
  run({command: "replace", revision});
});

grant.addEventListener("click", async event => {
  if (!event.isTrusted || busy || grant.hidden) return;
  busy = true;
  updateControls();
  try {
    // Call from the popup's trusted click; messaging the background loses the gesture.
    await browser.permissions.request({origins: ["http://*/*", "https://*/*"]});
  } catch (_) { /* Safari can decline or not offer the prompt. Recheck its actual grant. */ }
  try {
    const result = await browser.runtime.sendMessage("identify");
    show(result?.status === "site_access_required" ? {...result, status: "website_access_unconfirmed"} : result);
  } catch (_) { show({status: "setup_unavailable"}); }
  finally { busy = false; updateControls(); }
});

disable.addEventListener("click", event => {
  if (event.isTrusted && !disable.hidden) run("disable");
});

arm.addEventListener("click", event => {
  if (event.isTrusted && !arm.hidden) run("arm_qualification");
});

refresh(true);
