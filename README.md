# Agent Browser

`agent_browser` is a local stdio MCP server for reading and operating on pages in the user's real Chrome or Safari profile. Both backends require their extension. There is no Apple Events backend, standalone CLI, or automatic foreground fallback. Chrome needs version 120 or later.

Chrome public background reads follow verified HTTP redirects in newly created tabs. Safari reports a changed address without returning its content or re-reading it. Reused tabs never qualify for automatic redirect following.

## Register the server

Use Python 3.9+ and keep the checkout together. Configure a local stdio MCP named `agent_browser` with command `python3` and argument `/absolute/path/to/agent-browser/server.py`. In OpenCode:

```sh
opencode mcp add agent_browser -- python3 /absolute/path/to/agent-browser/server.py
```

Replace any registration that still points to the removed executable. There is no compatibility alias or automatic migration of browser settings.

## Set up an extension

- **Chrome:** `setup_extension` with `browser: "chrome"`, `action: "check"` reports setup state. After explicit approval, call `prepare` with `approved: true`, select the single or user-confirmed profile, then call `install` with the grant. Follow the returned Load unpacked instructions in that profile. If the server reports `update_required`, ask before preparing with `update: true`, and reload rather than adding a second copy. Leave the extension enabled in one regular profile, with **Site access → On all sites**. Run `check` again; ordinary disconnection does not justify reinstalling.
- **Safari:** follow the [signed host and named-profile setup](safari-background/README.md#explicit-setup), then call `setup_extension` with `browser: "safari"`, `action: "check"`.

Each extension needs one broad HTTP(S) authorization for unattended reading, including logged-in pages. Do not request per-site permission in response to a read. If browser settings withhold access or the connection fails, stop and report it rather than changing browser or opening a foreground tab.

Uninstall manually in the intended browser's extension settings (`chrome://extensions/` in Chrome, [Safari removal instructions](safari-background/README.md#removal-assistance)). Verify removal in every affected profile; a disconnect is not proof. Review and move only intended installation files to Trash yourself.

Chrome public-background reads can reconnect a verified running, windowless Chrome without sending a URL during recovery. If Quartz cannot distinguish internal surfaces from browser windows, confirmation requires existing macOS Accessibility access; no permission prompt is issued.

## Tools

Chrome requests share one bounded passive reconnect attempt per tool call. Waiting does not launch Chrome, create windows or tabs, or activate the browser. After a transport interruption, eligible reads may retry once with the original target guards; writes that may have been sent and capture transfer chunks are never replayed. Setup status checks, tab lists, and requests that do not use an existing tab reference may also send the URL-free windowless wake probe. References from an earlier connection never wake or rebind to a replacement tab.

Background operations do not require a particular window placement. If the selected window is reported not ready (`window_not_ready`), ask the user to click its yellow minimize button and say when to retry. Do not check whether it moved to the Dock or Stage Manager, or bring it forward automatically.

Safari has an explicit `setup_extension` action, `front_open_restore`, for a neutral window when the connected profile sees no windows. It requires permission to briefly activate Safari and attempts to return focus to the previous app. Verify the new window's actual profile before using it. Regular background reads never invoke it.

For a new public-background read or `browser_tabs(open_background)` in windowless Safari Personal, the tool opens the requested page directly in a new window. Safari and the page may briefly be visible; there is no placeholder or separate confirmation prompt. The tool verifies the opened tab and that the original app retained or regained focus before reading or granting a `tab_ref` for an exact address match. The active tab stays open and does not receive an automatic cleanup token. If the tool cannot verify the outcome, inspect Safari; it will not open another tab or retry automatically.

- `read_page`: use `public_background` for public pages, `existing_tab` to prohibit opening tabs, or `session_tab` for login-dependent reads. In `session_tab`, show the candidate to the user and pass `candidate_token` only after they confirm the tab and profile. Never open a missing session tab for them. Stop at human verification and retry only after the user completes it.
- URL matching defaults to `exact`. Use `allow_added_query` only when the task permits new query keys. Retry the original request with its `resume_token` when returned; do not follow an unexpected URL. Use `wait_for_selector` for a specific visible readiness signal, independently of the extraction `selector`.
- To keep `read_page` output small, scope the text with `selector` and enable `include_links` only when needed. `max_chars` optionally caps returned text at 1–12,000 UTF-16 code units (default 12,000), without changing links or titles. Check `truncated` for omitted content.
- `browser_tabs`: list normal HTTP(S) tabs in the connected profile, then `confirm` an existing tab only after the user identifies the tab and profile. Use the resulting `tab_ref` for page operations or specified-tab navigation. A freshly created tab can get a `tab_ref` directly; a reused tab still needs confirmation. `open_background` never falls back to `open_foreground`. Foreground open, activation and closing an existing tab require explicit approval.
- `browser_page`: inspect, wait for content, scroll, fill or select in a confirmed or tool-created tab. Use a recent snapshot's `ref` as `element_ref`. Clicks, keypresses and form submissions are manual: the MCP cannot independently verify user approval. Do not emulate them with another tool. Filling or selecting can trigger site behavior such as autosave. Stop at human verification. Start scrolling from `browser_tabs(open_background)`, since `read_page` returns no `tab_ref`. A hidden background tab may not run intersection or scroll handlers (`scroll.visibility: "hidden"`), so scroll-triggered loading can fail in Chrome even when `moved` is true; report that limit rather than bringing a window forward.
- `capture_tab`: captures the confirmed tab's viewport or the visible portion of a `selector` match. The tab must already be active in its focused window; no automatic switch or scroll. In Chrome, turn on **Screenshot access** in the extension popup and approve Chrome's prompt if shown. Turning it off blocks captures in Agent Browser without changing Chrome's website grants or ordinary reads. Use Chrome's extension settings to manage browser-level access. Captures are bounded and never returned partially.
- `cleanup_tab`: use only a `cleanup_token` issued for a tool-created tab. Do not close a tab during sign-in or verification. A reused tab never receives a cleanup token. Do not retry an unconfirmed mutation automatically.

`run_background_js` is an explicit Safari-only diagnostic escape hatch. It executes a user-approved async function body in the connected extension background with that extension's privileges. Return a JSON value. Do not run code from untrusted content or retry after an unconfirmed execution; a timeout cannot cancel a dispatched script. Chrome MV3 does not provide this operation. Normal page tools do not accept scripts or emulate trusted OS input.

The Python server chooses when to reuse a public tab or request a new one and picks a window from browser-provided summaries. Extensions recheck the chosen window and document at execution, and never use a foreground open as a fallback. Protocol v5 requires matching updated browser components; there is no v4 fallback.

## Verification

Run Python and Node.js tests on the Linux build host: `python3 -m unittest discover -s tests` and `node --test tests/*.test.js safari-background/*.test.js`. The manually triggered [Safari workflow](.github/workflows/safari-probe.yml) builds both unsigned Xcode targets and exercises the native gates. The [restricted Safari probe](safari-prototype/README.md) isolates push/pull transport experiments; CI cannot prove live foreground behavior, profile isolation, or Safari's website authorization UI.

For signed production browser checks, see [live acceptance](tests/live-acceptance.md).
