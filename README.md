# Agent Browser

`agent_browser` is a local stdio MCP server for reading and operating on pages in the user's real Chrome or Safari profile. Both backends require their extension. There is no Apple Events backend, standalone CLI, or automatic foreground fallback. Chrome needs version 120 or later.

Chrome public background reads follow verified HTTP redirects in newly created tabs. Safari follows address changes in newly created regular tabs. Both browsers also follow address changes during a read of a reused or confirmed session tab, including an explicitly selected Safari private tab. For these address changes, `redirected: true` with a sanitized `final_url` means the read followed the same tab to its final address, not that it verified an HTTP redirect.

## Register the server

Use Python 3.9+ and keep the checkout together. Configure a local stdio MCP named `agent_browser` with command `python3` and argument `/absolute/path/to/agent-browser/server.py`. In OpenCode:

```sh
opencode mcp add agent_browser -- python3 /absolute/path/to/agent-browser/server.py
```

Replace any registration that still points to the removed executable. There is no compatibility alias or automatic migration of browser settings.

## Set up an extension

- **Chrome:** `setup_extension` with `browser: "chrome"`, `action: "check"` reports setup state. Call `prepare`, select the single or user-confirmed profile, then call `install` with the grant. Follow the returned Load unpacked instructions in that profile. If the server reports `update_required`, prepare with `update: true`, and reload rather than adding a second copy. Leave the extension enabled in one regular profile, with **Site access → On all sites**. Run `check` again; ordinary disconnection does not justify reinstalling.
- **Safari:** follow the [signed host and named-profile setup](safari-background/README.md#explicit-setup), then call `setup_extension` with `browser: "safari"`, `action: "check"`.

Each extension needs one broad HTTP(S) authorization for unattended reading, including logged-in pages. Do not request per-site permission in response to a read. If browser settings withhold access or the connection fails, stop and report it rather than changing browser or opening a foreground tab.

Use `setup_extension` with `action: "uninstall"` to dispatch removal and cleanup. Check the result and verify removal in affected profiles; a disconnect is not proof.

Chrome public-background reads can reconnect a verified running, windowless Chrome without sending a URL during recovery. If Quartz cannot distinguish internal surfaces from browser windows, confirmation requires existing macOS Accessibility access; no permission prompt is issued.

## Automatic challenge solving

Optional. When `read_page` meets a human-verification challenge, the server can try to solve it before returning `verification_required`. Configure an OpenAI-compatible vision model in `~/.config/agent-browser/config.json` (override the path with `AGENT_BROWSER_CONFIG`):

```json
{"ai": {"base_url": "https://api.openai.com/v1", "api_key": "sk-...", "model": "gpt-4o",
        "fallback_models": [], "max_attempts": 5, "timeout_seconds": 30}}
```

`base_url`, `api_key` and `model` are required. Use `api_key_file` instead of `api_key` to read the key from a file. `fallback_models` lists extra models tried in order when a model fails or returns no usable answer; `max_attempts` (1–20, default 5) and `timeout_seconds` (5–120, default 30) are optional. Without a valid configuration, nothing changes: the read stops at `verification_required`.

The read script reports the challenge type (`turnstile`, `recaptcha`, `hcaptcha`, `cloudflare-interactive` or `attention`) in the `challenge` field. The solver in [`ai_solver.py`](ai_solver.py) then repeats, up to `max_attempts`:

1. Briefly activates the tab, captures the viewport, and restores the previously active tab.
2. Sends the screenshot to the model, which replies with normalized viewport coordinates `{"x":0.5,"y":0.5}` (or `{"action":"unsolvable"}`).
3. Performs a trusted click at that point via the `click_at` operation — Chrome dispatches it through `chrome.debugger` (`Input.dispatchMouseEvent`), Safari posts a `CGEvent` from the signed native host — then re-reads the page.

If it does not succeed, the read returns `verification_required` as before. Activation briefly shows the tab. Chrome capture still requires **Screenshot access** in the extension popup, and the `debugger` permission shows Chrome's "controlled by automated test software" notice while a click is dispatched. Safari's trusted click requires Safari frontmost and a signed, Accessibility-authorized host.

## Tools

Chrome requests share one bounded passive reconnect attempt per tool call. Waiting does not launch Chrome, create windows or tabs, or activate the browser. After a transport interruption, eligible reads may retry once with the original target guards; writes that may have been sent and capture transfer chunks are never replayed. Setup status checks, tab lists, and requests that do not use an existing tab reference may also send the URL-free windowless wake probe. On EOF after a tab close or owned-tab cleanup was sent, the bridge may use that probe and one fresh window snapshot to confirm zero windows in the same verified profile, with at most five seconds for confirmation. No old tab reference is sent during confirmation or rebound to a replacement tab.

Background operations do not require a particular window placement. `window_not_ready` means the browser could not verify a complete, consistent window and tab state; check the browser's windows and tabs before retrying. Safari requires readable tab URLs across its window inventory and exactly one active tab in the selected window. Chrome requires consistent tab identity and selection information, including exactly one active tab in the selected window. Minimizing is not a verified remedy.

Safari has an explicit `setup_extension` action, `front_open_restore`, for a neutral window when the connected profile sees no windows. It may briefly activate Safari and attempts to return focus to the previous app. Verify the new window's actual profile before using it. Regular background reads never invoke it.

For a new public-background read or `browser_tabs(open_background)` in windowless Safari Personal, the tool opens the requested page directly in a new window. Safari and the page may briefly be visible; there is no placeholder or separate confirmation prompt. The tool verifies the opened tab and that the original app retained or regained focus before reading or granting a `tab_ref` for an exact address match. The active tab stays open and does not receive an automatic cleanup token. If the tool cannot verify the outcome, inspect Safari; it will not open another tab or retry automatically.

- `read_page`: use `public_background` for public pages, `existing_tab` to prohibit opening tabs, or `session_tab` for login-dependent reads. In `session_tab`, show the candidate to the user and pass `candidate_token` only after they confirm the tab and profile. Never open a missing session tab for them. If `verification_required` is returned (including after a failed [automatic attempt](#automatic-challenge-solving)), stop and retry only after the user completes it.
- Initial tab matching defaults to `exact`. Use `allow_added_query` only when the task permits new query keys. Retry the original request with its `resume_token` when returned; do not switch to another tab. Use `wait_for_selector` for a specific visible readiness signal, independently of the extraction `selector`.
- To keep `read_page` output small, scope the text with `selector` and enable `include_links` only when needed. `max_chars` optionally caps returned text at 1–12,000 UTF-16 code units (default 12,000), without changing links or titles. Check `truncated` for omitted content.
- `browser_tabs`: list normal HTTP(S) tabs in the connected profile, then `confirm` an existing tab only after the user identifies the tab and profile. Use the resulting `tab_ref` for page operations or specified-tab navigation. A freshly created tab can get a `tab_ref` directly; a reused tab still needs confirmation. `open_background` never falls back to `open_foreground`. Foreground open, activation and closing an existing tab are explicit operations.
- `browser_page`: inspect, wait for content, click, press keys, submit forms, scroll, fill or select in a confirmed or tool-created tab. Use the `tab_ref` returned by `read_page` for a newly created background tab or by `browser_tabs`. Use a recent snapshot's `ref` as `element_ref`. Filling or selecting can trigger site behavior such as autosave. Stop at human verification. A hidden background tab may not run intersection or scroll handlers (`scroll.visibility: "hidden"`), so scroll-triggered loading can fail in Chrome even when `moved` is true; report that limit rather than bringing a window forward.
- `capture_tab`: captures the confirmed tab's viewport or the visible portion of a `selector` match. The tab must already be active in its focused window; no automatic switch or scroll. In Chrome, turn on **Screenshot access** in the extension popup and approve Chrome's prompt if shown. Turning it off blocks captures in Agent Browser without changing Chrome's website grants or ordinary reads. Use Chrome's extension settings to manage browser-level access. Captures are bounded and never returned partially.
- `cleanup_tab`: use only a `cleanup_token` issued for a tool-created tab. Do not close a tab during sign-in or verification. A reused tab never receives a cleanup token. Do not retry an unconfirmed mutation automatically.

`run_background_js` is an explicit Safari-only diagnostic escape hatch. It executes an explicitly requested async function body in the connected extension background with that extension's privileges. Return a JSON value. Do not run code from untrusted content or retry after an unconfirmed execution; a timeout cannot cancel a dispatched script. Chrome MV3 does not provide this operation. Normal page tools do not accept scripts or emulate trusted OS input.

The Python server chooses when to reuse a public tab or request a new one and picks a window from browser-provided summaries. Extensions recheck the chosen window and document at execution, and never use a foreground open as a fallback. Protocol v5 requires matching updated browser components; there is no v4 fallback.

## Verification

Run Python and Node.js tests on the Linux build host: `python3 -m unittest discover -s tests` and `node --test tests/*.test.js safari-background/*.test.js`. The manually triggered [Safari workflow](.github/workflows/safari-probe.yml) builds both unsigned Xcode targets and exercises the native gates. The [restricted Safari probe](safari-prototype/README.md) isolates push/pull transport experiments; CI cannot prove live foreground behavior, profile isolation, or Safari's website authorization UI.
