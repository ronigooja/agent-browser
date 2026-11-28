"use strict";

const state = document.getElementById("state");
const detail = document.getElementById("detail");
const grant = document.getElementById("grant");
const enable = document.getElementById("enable");
const check = document.getElementById("check");
const replace = document.getElementById("replace");
const confirmReplace = document.getElementById("confirmReplace");
const cancelReplace = document.getElementById("cancelReplace");
const disable = document.getElementById("disable");
const arm = document.getElementById("arm");

// Only "enabled" may be presented as "Connected". Profile identifiers and revisions are never displayed.
const MESSAGES = {
  identified: ["Ready to connect", "Allow Agent Browser to use this Safari profile for background requests."],
  disabled: ["Disconnected", "Click Connect this profile if you want to use Agent Browser here again."],
  replacement_required: ["Another Safari profile is selected", "Replacing it stops background requests from that profile. Confirm only if this profile should take over."],
  connecting: ["Not verified yet.", "Safari is still confirming the connection. This page checks again automatically for a short time. Click Check again if it does not finish."],
  selection_busy: ["Another Safari operation is in progress.", "Wait for it to finish. This page checks again automatically for a short time. Click Check again if it does not finish."],
  enabled: ["Connected.", "Background requests are verified for this Safari profile. Click Disconnect to turn them off."],
  qualification_armed: ["Zero-window qualification armed.", "Close all Safari windows without quitting Safari within 120 seconds. A separate caller will then attempt to open a fixed test page. Check window placement yourself."],
  site_access_required: ["Safari hasn’t granted website access", "Request access to all websites once through Safari. Start on an ordinary website in this profile, not the Start Page."],
  website_access_unconfirmed: ["Website access is still off", "Safari did not confirm access to all websites. Review this extension in Safari → Settings → Extensions, then check again. Do not grant sites one at a time."],
  private_access_enabled: ["Private-window access is on.", "Turn off private-window access for this extension in Safari’s extension settings, then click Check again."],
  private_access_unavailable: ["Private-window access could not be checked.", "Open this extension’s settings in Safari, make sure private-window access is off, then click Check again."],
  identity_unavailable: ["Safari did not identify this profile", "Use the toolbar button in a named, non-private Safari profile. If you are already in one, open the signed AgentBrowserSafari app and check again."],
  setup_unavailable: ["Setup is unavailable.", "Reload this setup page and click Check again. If it keeps failing, check that the extension is still enabled in Safari’s settings."],
  binding_unavailable: ["The Safari companion could not verify the connection", "Open the signed AgentBrowserSafari app and check its setup window. Check again here afterward."],
  stale_selection: ["The selected Safari profile changed.", "Reload this setup page in the profile you intend to use, then click Check again."],
  unknown: ["Setup could not finish.", "Click Check again. If it keeps failing, reload this setup page."],
};

const POLL_INTERVAL_MS = 3000;
const MAX_AUTO_CHECKS = 10;
const POLLING_STATUSES = ["connecting", "selection_busy"];

let status = null;
let canDisconnect = false;
let revision = null; // opaque, only sent back with replace; never displayed
let confirmedRevision = null;
let busy = false;
let confirming = false;
let pollTimer = null;
let autoChecks = 0;

function messageFor(current) {
  return MESSAGES[current] || MESSAGES.unknown;
}

function updateControls() {
  grant.hidden = !["site_access_required", "website_access_unconfirmed"].includes(status) || typeof browser.permissions?.request !== "function";
  grant.disabled = busy;
  enable.hidden = !["identified", "disabled"].includes(status);
  enable.disabled = busy;
  check.disabled = busy;
  replace.hidden = status !== "replacement_required" || confirming || !revision;
  replace.disabled = busy;
  confirmReplace.hidden = !confirming;
  cancelReplace.hidden = !confirming;
  confirmReplace.disabled = cancelReplace.disabled = busy || !revision;
  disable.hidden = !canDisconnect;
  disable.disabled = busy;
  arm.disabled = busy || status !== "enabled";
}

function show(result) {
  clearTimeout(pollTimer);
  status = result && result.status;
  canDisconnect = result?.canDisconnect === true || ["enabled", "connecting", "qualification_armed"].includes(status);
  revision = status === "replacement_required" && typeof result.revision === "string" ? result.revision : null;
  if (status !== "replacement_required" || revision !== confirmedRevision) confirming = false;

  let [title, text] = messageFor(status);
  if (status === "site_access_required" && typeof browser.permissions?.request !== "function") {
    [title, text] = MESSAGES.website_access_unconfirmed;
  }
  if (POLLING_STATUSES.includes(status)) {
    if (autoChecks < MAX_AUTO_CHECKS) {
      pollTimer = setTimeout(() => {
        autoChecks += 1;
        refresh(false);
      }, POLL_INTERVAL_MS);
    } else {
      text = "Still not verified after about 30 seconds. Click Check again. If it keeps waiting, click Disconnect, then Connect.";
    }
  }

  state.textContent = title;
  detail.textContent = text;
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
  if (event.isTrusted) refresh(true);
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
  if (event.isTrusted && status === "enabled") run("arm_qualification");
});

refresh(true);
