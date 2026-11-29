# Agent Browser for Safari

## Build and package

On a GitHub-hosted macOS runner with Xcode 16+:

```sh
xcodebuild -project safari-background/AgentBrowserSafari.xcodeproj -scheme AgentBrowserSafari \
  -configuration Release -destination 'platform=macOS' \
  -derivedDataPath "$RUNNER_TEMP/agent-browser-safari" CODE_SIGNING_ALLOWED=NO build
app="$RUNNER_TEMP/agent-browser-safari/Build/Products/Release/AgentBrowserSafari.app"
bundle="$app/Contents/PlugIns/AgentBrowserSafariExtension.appex/Contents/Resources"
cmp extension/shared/read-page.js "$bundle/read-page.js"
test -f "$bundle/manifest.json"
"$app/Contents/MacOS/AgentBrowserSafari" verify-gate
```

On Linux, run `node --test safari-background/*.test.js` and `python3 -m unittest discover -s safari-background -p bridge_test.py` for the mocked setup and adapter checks.

For live testing use a runner provisioned for signing both targets with the same Apple Development team: omit `CODE_SIGNING_ALLOWED=NO` and pass `DEVELOPMENT_TEAM=<team-id>`. Verify `codesign -d --entitlements :-` on the app and its `.appex`: both must be sandboxed and share `<team-id>.com.ronigooja.agentbrowser.safaribackground`. Verify the expanded group in both `Info.plist` files. Unsigned artifacts and unsigned-extension developer settings are not substitutes for the signed App Group. Registration and distribution/notarization are separate from compile/packaging checks.

For a downloadable development build, configure the GitHub environment `safari-signing` to allow deployments from the `main` branch only. Add environment secrets `SAFARI_SIGNING_P12_BASE64` (base64 of a password-protected `.p12` containing an authorized `VJW97R9ZWQ` Apple Development certificate and private key) and `SAFARI_SIGNING_P12_PASSWORD`. Manually run [Signed Safari companion](../.github/workflows/safari-signed.yml) from `main`. It uploads only the verified app ZIP, retained for seven days. This is not a notarized public release; use the unsigned workflow for checks that do not require credentials.

## Explicit setup

1. Place the signed app at `~/Applications/AgentBrowserSafari.app`, open it, and click **Open Safari Extension Settings**. Enable Agent Browser in the intended Safari profile. Private Browsing permission is optional and does not block setup.
2. Open a regular website in that profile, click Agent Browser in the toolbar, and follow the popup. Choose **Connect this profile** and wait for **Connected**. If Safari does not offer broad website access, do not grant it site by site. No profile ID or MCP setting is required; `AGENT_BROWSER_SAFARI_BINARY` is only for a non-default app location.
3. The popup can stay closed during requests. **Disconnect** clears the binding; Safari controls website and private-tab access. Switching profiles requires confirmation. Named profiles use Safari’s `SFExtensionProfileKey`; Personal uses a separate opt-in credential. A window is required to set up Personal, not to maintain the connection. Explicit zero-window opening operations require a named profile.

For an explicitly approved update, replace the existing signed app with the matching bundle; do not install a second copy. On the first update from protocol v3 or older, connect again in the popup; remove the obsolete `AGENT_BROWSER_SAFARI_PROFILE` setting at your convenience. Protocol versions use separate mailboxes. An ordinary disconnect does not establish a need to reinstall.

## Removal assistance

To clear the saved profile as well, choose **Disconnect** in the popup before uninstalling. In Safari Settings → Extensions, select Agent Browser and click **Uninstall**. If Safari says the extension is part of `AgentBrowserSafari`, follow its Finder prompt to move the companion app to Trash. Return to Safari and verify the extension is absent from every named profile where it was enabled.

If the companion remains after verified browser removal, `setup_extension` with `action: "cleanup_uninstall"` can move the default app to Trash after the user confirms removal and approves cleanup. Set `AGENT_BROWSER_SAFARI_TEAM_ID` to the Apple Team ID from the trusted signing configuration, not the app being removed. Cleanup verifies the host and nested extension and leaves App Group data, profile settings, and custom companion paths untouched. Clear obsolete MCP environment entries after cleanup.

## Internal adapter contract

Load `safari-background/bridge.py` and call `request(operation, payload, timeout)` like the Chrome adapter. Timeouts are seconds, >0 and ≤300. The internal subprocess `AgentBrowserSafari ipc` takes one UTF-8 JSON object followed by EOF and returns one object. Input `{v:5,id,operation,payload,expires}` uses a 32-character lowercase hex ID and a Unix-millisecond deadline. A host request holds the binding stable until it exits; no caller can supply a profile. The adapter strips `v` and `id` from the response.

- `status {}` checks transport and the broad website grant. Private-tab operations separately check Safari’s Private Browsing permission. Background lookup/open never selects a private tab; private targets require confirmation through `session_tab` or `browser_tabs`.
- `find {url,include_private?}` returns origin/path candidates; the caller matches and decides whether to reuse them.
- `window_snapshot {}` returns `{windows:[{ref,focused,ready}],can_create_window:false}`. A ref is short-lived and single-use. `open {url,window_ref}` revalidates the selected regular window and only creates an inactive tab, returning `{tab,created,ownership}`. This never creates a window. An empty list is not proof of global zero windows.
- `list {}` returns up to 32 `{ref,url,title,active,window_id}` rows for HTTP(S) tabs in the authorized regular profile. `truncated:true` indicates inventory results omitted due to count, reference, or transport bounds.
- `read {ref,expected_url,selector?,wait_for_selector?,include_links?}` uses the packaged `extension/shared/read-page.js` with one top-frame document UUID and exact canonical URL. Before extracting any content in an instance, it checks that an unrelated UUID cannot execute a no-data marker and that a matching UUID can. For every extraction it requires the matching UUID and frame in the result and rechecks the URL, document UUID and navigation generation before release. No frame-only fallback. Safari does not report Chromium's `documentLifecycle`; unsupported or inconclusive evidence returns `read_unavailable` or `target_changed`. Human-verification and login states are returned as statuses, never solved by the extension.
- `page {ref,expected_url,kind,...}` injects the packaged `agentBrowserPageOperation` into the same verified isolated top document. Only fixed operations and bounded arguments are accepted; inputs are not trusted OS events. After dispatch, a possible mutation without consistent postchecks returns `action_unconfirmed`.
- `run_background_js {source}` runs explicit user-approved JavaScript in the selected extension background, not in a target web document. See the [privileged diagnostic constraints](../README.md). The IPC treats it as a possible mutation and does not replay it.
- `tab {ref,expected_url,kind,url?}` supports `navigate`, `activate`, and explicit `close`, all distinct from ownership-token cleanup. Tab writes relinquish ownership. Navigation sends a URL-only update and requires an exact committed destination and unchanged tab selection/window focus; it does not expose redirected content. Activation and close are explicit, not fallbacks. Safari does not offer an atomic compare-and-update tab API, so these operations check the current document as close to dispatch as possible and verify the available postconditions.
- `front_open {url}` explicitly creates and focuses an active tab in one eligible existing window and returns `{tab,created}` without ownership. It never launches Safari or creates a window.
- `front_open_restore {}` is a separate opt-in placement probe, not a URL-opening fallback. It requires a fresh heartbeat from the matching signed extension selected in the intended named profile, an already-running Safari, a bound original front process, and a stable logged-in console. Only an empty **unfiltered extension window snapshot** qualifies; it does not establish globally zero Safari windows or profile placement. The sole destination is a fixed, bundled extension page that requires no HTTP server. Caller URLs are rejected. The page is not in the HTTP(S) tab inventory, and the operation provides no identifier, read, navigation, ownership, or cleanup. See [outcomes](#optional-foreground-window-placement-probe).
- `personal_open_target_restore {url}` is the internal direct-open path for a new windowless Personal public read. It creates one regular window at the requested HTTP(S) URL without a placeholder, then verifies focus handback before releasing the new tab to the read flow. If the tab or handback cannot be verified, it does not reopen the URL. See [public reads](../README.md).
- `capture {ref,expected_url,selector?}` requires Safari already in the foreground, with the target as the sole active tab of its focused regular window. It checks selection, document, and the shared page gate before and after capture. A selector requires matching geometry before and after; the reply includes `crop` in CSS viewport coordinates for the caller to crop the viewport PNG. It never activates Safari, scrolls, or switches tabs. On success, the viewport PNG is an `image` data URL or `{image_ref,image_length}` for chunk transfer. The data URL limit is 12 MiB.
- `capture_chunk {image_ref,offset}` consumes the next part of the captured image, starting at offset 0; it returns `{data,next_offset}` with up to 48,000 ASCII characters. One image is retained per background instance and selected profile for at most 60 seconds. A new viewport capture discards the prior buffer. Stop at `image_length`; do not retry a chunk whose delivery is uncertain.
- `close {ref,ownership}` accepts only an inactive, still-owned, originally created tab from this background instance and window. Selection or activation can relinquish ownership. Cleanup consumes the token once; do not automatically repeat `open_unconfirmed` or `cleanup_unconfirmed`. Mutations that visibly activate Safari during the host's observation window are reported unconfirmed. Absence of an activation event is not proof of no transient UI change.
- `qualify_window {}` is an experimental, separately armed fixture operation. It is off by default and is never used by `open`, `front_open`, or reads. The only destination is `https://example.com/#agent-browser-zero-window`. See [the qualification procedure](#optional-zero-window-qualification) for outcomes and prerequisites.

The subprocess does not launch Safari and reports `profile_required`, `extension_required`, `disconnected`, `busy`, `timeout`, or operation-specific errors instead of guessing. Request/result JSON is capped at 64 KiB; native state has bounded size and one lease per profile. A UID-owned private App Group directory, non-symlink file opens, atomic replacement, locks, expiry and single claim/result protect the local protocol. It is not a defense against the same OS user, a compromised extension, or an administrator. A killed requester can leave data in the private mailbox until a later poll/new lease; the handler rejects expired work and never replays an ambiguous mutation. The live instance nonce and ownership refs exist only in memory. No user data is logged by the native handler.

## Live acceptance

Use a disposable named profile and check the default/no-UUID context separately. On a consented workstation after the signed hosted build, keep a regular Safari window open, leave Terminal frontmost, and from the checkout root run:

```sh
PYTHONPATH=safari-background python3 - <<'PY'
from bridge import request

url = "https://example.com/"
print(request("status", {}, 4))
print(request("find", {"url": url}, 4))
PY
```

For a separately consented new-tab test, use an HTTP(S) URL not already open. Require `created: true`, unchanged selection and foreground, use the returned `ref` and exact `url` in `read`, and pass the returned `ownership` only to `close`. Repeat status/find with Safari idle, then with all windows closed without quitting. A stopped browser must remain stopped. Test two named profiles for isolation, the default scenario for missing metadata, grant revocation and per-site Ask/Deny overrides for absence of prompts, an actual navigation/redirect during read, ref invalidation after restart, and owned close without foreground or selection changes. Safari can generate permission UI internally in some tab/scripting APIs; this build requests no per-site permissions, gates operations on broad access and will not extract when the browser withholds the frame URL. The target release's UI and permission-change races must still be checked live. Do not deploy on a release/configuration that presents site prompts during a request.

The MV2 background polls one second after each native exchange, reduced to 50 ms while a large image is buffered. A suspended context cannot be woken by the adapter; no MV3 fallback is attempted. Document targeting requires the [Safari 18.4+ scripting APIs](https://github.com/mdn/browser-compat-data/blob/main/webextensions/api/scripting.json).

### Optional zero-window qualification

The internal `qualify_window_diagnose {}` operation samples only the native host's read-only process, foreground, Quartz and Accessibility gates. It does not use a profile, inspect or consume an arm, touch the mailbox, contact the extension or dispatch a browser request. `qualification_ready` describes only that native snapshot, not permission or approval to dispatch. `qualification_blocked` reports the failing native gate; detailed snapshot reasons are `quartz_snapshot_unavailable`, `quartz_owner_unverified`, `accessibility_timeout_configuration_failed`, `accessibility_query_failed` and `accessibility_result_invalid`. An AX query failure does not establish its cause: Accessibility trust is process-specific and does not override the signed host's sandbox. No permissions are requested; a shell AX result is not equivalent evidence.

With separate operator consent for possible focus changes or placement in a different profile, use the signed production extension in two distinguishable disposable named profiles:

1. In the intended named profile, verify the popup shows **Connected**, then choose **Arm test (120 s)** under **Options**. Changing the binding or restarting the background instance invalidates the arm. The caller cannot arm it.
2. Close all Safari windows without quitting, bring a different app with a window to the foreground, and independently record the window/focus preconditions. Within the arm lifetime, call `setup_extension` once with `browser: "safari"`, `action: "qualify_window"`, and `approved: true`. The native host requires a fresh heartbeat and an already running Safari, watches the foreground app, and requires a console-session Quartz `.optionAll` snapshot positively showing the foreground app. If the snapshot includes Safari-owned surfaces, the host accepts them only when it already has Accessibility trust and a read-only, app-wide `AXWindows` query returns an empty array. No permissions are requested; failed screen-capture preflight or incomplete evidence blocks qualification. The lease lasts at most four seconds; the extension independently requires an empty unfiltered WebExtension window snapshot immediately before the single create call. These are separate snapshots, not an atomic global guarantee.
3. `qualification_blocked` means the create call was not dispatched and returns only a fixed `reason`: `arm_missing_or_invalid`, `safari_not_running`, `foreground_unverified`, `screen_capture_unavailable`, `window_snapshot_unavailable`, `accessibility_untrusted`, `safari_windows_present`, `lease_expired`, `permissions_unverified`, or `mailbox_unavailable`. `unconfirmed` means the outcome could not be proved; a window may have been created. `candidate_observed` reports a fixture candidate, not proof of profile placement or absence of transient activation. None of these outcomes include identifiers, content, or cleanup rights. Do not retry or fall back automatically.
4. For a candidate or an uncertain result, independently check native Safari profile placement and focus before claiming success. Leave any fixture for the user to inspect or close manually. Repeat only with renewed consent and a fresh arm. Verify stopped, wrong-profile, existing-window and expired-arm controls, and compare immediate and idle behavior. No live qualification is established by the mocked tests.

### Optional foreground window placement probe

Obtain separate approval for a possible foreground window in a different profile, then explicitly request `front_open_restore {}` once. This does not consume the zero-window qualification arm. The host binds the original front process (PID, launch date, bundle ID), Safari process and console. The signed native handler requests one authorization from the waiting host, which rechecks those bindings and foreground history. The extension rechecks expiry, selection and window events before dispatch. These are observations rather than atomic guarantees. The host does not launch Safari, send Apple Events, request additional privileges or weaken the sandbox.

- `safari_window_candidate` includes `verification_required: true` and `focus`: `restored` (original process was observed frontmost again), `already_safari` (Safari started and stayed frontmost), `user_changed` (foreground or activation history diverged), or `unconfirmed` (restoration could not be attempted or verified). Only after the extension confirms the exact bundled URL can the host ask the bound Safari process to activate, and only while the original app and console still match with no intervening activation. Restoration requires exactly one observed activation of the bound Safari process, no console change, and Safari still frontmost. Each direction makes at most one [activation request](https://developer.apple.com/documentation/appkit/nsrunningapplication/activate(options:)) without force options. A request being sent is not evidence of a focus change.
- `safari_window_blocked` includes a fixed `reason`: `safari_not_running`, `foreground_unverified`, `console_unverified`, `extension_not_fresh`, `mailbox_unavailable`, `lease_expired`, `permissions_unverified`, `window_snapshot_unavailable`, or `extension_windows_present`. No create was dispatched.
- `safari_window_unconfirmed` means a window may have been created. Do not retry or fall back. Independently inspect placement and focus after a candidate or uncertain outcome; only the user may inspect or close the fixture as part of this operation. The actual window and activation behavior require signed Safari live acceptance.
