"""Tool routing, target authorization, and bounded reads over browser backends."""

from dataclasses import dataclass
from threading import Lock
import secrets
import time

from ai_solver import AISolver
from browser_policy import (BROWSERS, MODES, POLICIES, QUERY_RETRY, READ_TEXT_LIMIT, clipped, page_output,
                             result, sanitized_url, token_valid, url_key, url_mismatch, with_root_path)


REQUEST_TIMEOUT = 5
CONTENT_TIMEOUT = 8
MAX_ADDRESS_HOPS = 8
# The server handles one request at a time, so a passive challenge must not hold it for minutes.
PASSIVE_TIMEOUT = 20
SETTLE_TIME = 1.5
TAB_LIMIT = 128
BLOCKERS = {
    "extension_required": "Use setup_extension to set up the selected browser extension.",
    "extension_pending": "Finish the browser extension setup with setup_extension; do not reinstall.",
    "extension_disconnected": "Check the extension in the intended browser/profile with setup_extension. Do not reinstall or fall back to a foreground open.",
    "extension_ambiguous": "More than one browser extension context is connected. Ask the user to identify the intended context; do not read or open a page.",
    "permission_required": "Ask the user to enable website access for all sites once in the browser's extension settings, then check the connection. Do not request a per-site grant.",
    "no_regular_window": "No eligible regular window was available in the connected browser profile. No foreground fallback was attempted.",
    "no_unique_focused_window": "The browser could not identify a unique regular window for a background tab. Focus the intended regular window and retry the original URL. No foreground fallback was attempted.",
    "window_snapshot_unavailable": "The browser could not verify the window and tab state needed for this request. Check the intended regular window and retry the original URL. No foreground fallback was attempted.",
    "window_not_ready": "The browser could not verify a complete, consistent window and tab state for this background operation. Check the browser's windows and tabs, then retry. No foreground fallback was attempted.",
    "profile_required": "Open the Agent Browser toolbar popup on a regular website in the intended Safari profile and choose Connect this profile.",
    "binding_unavailable": "Open the signed AgentBrowserSafari app to check the connection. No browser operation was sent.",
    "private_access_enabled_or_unverified": "This Safari extension version does not support enabling Private Browsing access. Check for a matching signed update. No page was accessed.",
    "busy": "Another request is already using this browser context. No new operation was sent.",
    "read_unavailable": "The browser could not verify or access the selected document. No page content was returned.",
    "open_unconfirmed": "The browser could not confirm whether a tab opened. Inspect the browser before trying again; never fall back to a foreground open.",
    "response_too_large": "The browser response exceeded the transport limit. No page content was returned.",
    "timeout": "The browser operation timed out. Inspect the browser before retrying; a tab might have opened.",
    "browser_error": "Could not verify a valid response from the selected browser.",
    "backend_unavailable": "The production extension transport for the selected browser is unavailable. No browser operation was attempted.",
}
INFERRED_OPEN_NOTE = ("The open request was not replayed. Tab creation was inferred from an exact-URL match after "
                      "the browser could not confirm the open. No cleanup token is available; cleanup is not automatic.")
UNCONFIRMED_OPEN_ADVICE = "A tab may have been created. Use browser_tabs with action list instead of retrying."
SAFARI_RESTORE_BLOCKERS = frozenset(("extension_required", "extension_pending", "extension_disconnected",
                                   "extension_ambiguous", "permission_required", "profile_required",
                                   "binding_unavailable", "private_access_enabled_or_unverified", "busy",
                                    "backend_unavailable"))
CHROME_READ_GUARDS = frozenset(("initial_navigation_unavailable", "initial_navigation_unverified",
                                "tab_url_changed", "tab_unavailable", "frame_url_changed", "frame_unavailable",
                                "document_identity_changed", "tab_state_changed", "injection_document_unverified",
                                "injected_url_changed", "injection_result_unverified"))
CHROME_NAVIGATION_EVENTS = ("onBeforeNavigate", "onCommitted", "onHistoryStateUpdated", "onReferenceFragmentUpdated")
PAGE_MESSAGES = {
    "login_required": "Complete sign-in in the browser yourself. Then open the intended page and use session_tab.",
    "verification_required": "Complete human verification in the browser yourself, then retry the same read.",
    "passive_challenge": "A passive challenge is still present. Wait for it in the browser and retry later.",
    "page_loading": "The page is still loading. Retry after it finishes.",
    "no_content": "The page has no visible text. This does not establish a login requirement.",
    "no_match": "No element matches the requested selector.",
    "invalid_selector": "The CSS selector is invalid.",
    "invalid_wait_selector": "The wait_for_selector CSS selector is invalid.",
    "content_not_ready": "The requested visible content did not appear before the wait ended. This does not establish a login requirement.",
}


def blocker(browser, reply):
    status = reply.get("status")
    if status == "ambiguous":
        status = "extension_ambiguous"
    if not isinstance(status, str) or status not in BLOCKERS:
        status = "browser_error"
    fields = {}
    if status == "backend_unavailable":
        fields["reason"] = ("safari_production_host_unavailable" if browser == "safari"
                            else "chrome_transport_unavailable")
    if browser == "chrome" and status == "extension_disconnected" and reply.get("update_required") is True:
        return result(status, browser, "The Chrome extension needs an update. Use setup_extension to stage the update, then reload the extension in Chrome.", update_required=True)
    if browser == "safari" and status == "extension_disconnected" and reply.get("update_required") is True:
        return result(status, browser, "The Safari companion and extension need a matching signed production bundle update. Check setup_extension for available setup guidance.", update_required=True)
    if browser == "safari" and status == "permission_required":
        return result(status, browser, "Open the Agent Browser toolbar popup on a regular website in the connected Safari profile. Follow its website-access guidance, then check the connection. Do not request per-site grants.")
    return result(status, browser, BLOCKERS[status], **fields)


def mismatch(browser, reason, observed=None, **diagnostics):
    fields = {"mismatch_reason": reason, **diagnostics}
    if safe_url := sanitized_url(observed):
        fields["observed_url"] = safe_url
    if reason in QUERY_RETRY:
        fields["retry_url_policy"] = "allow_added_query"
    message = ("The candidate token is unknown, expired, or does not match this browser, session, URL, or policy. List tabs or select a candidate with read_page again."
               if reason == "candidate_unavailable" else
               "The target tab or document URL did not match. No page content was returned.")
    return result("target_changed", browser, message, **fields)


def safari_observed_address(reason, observed):
    return result("target_changed", "safari", "Safari reported a different address. No page content was returned.",
                  mismatch_reason=reason, observed_url=sanitized_url(observed))


def read_mismatch(browser, page, reason, observed, expected):
    if browser != "chrome":
        return mismatch(browser, reason, observed)
    guard = page.get("read_guard")
    diagnostics = {"read_guard": guard} if isinstance(guard, str) and guard in CHROME_READ_GUARDS else {}
    events = page.get("navigation_events")
    if guard == "tab_state_changed" and isinstance(events, list):
        names = [name for name in CHROME_NAVIGATION_EVENTS if name in events]
        if names:
            diagnostics["navigation_events"] = names
    try:
        actual, wanted = url_key(observed), url_key(expected)
        diagnostics["url_differences"] = [name for name, left, right in (
            ("origin", actual[:3], wanted[:3]), ("path", actual[3], wanted[3]),
            ("query", actual[4], wanted[4]), ("fragment", actual[5], wanted[5])) if left != right]
    except ValueError:
        pass
    output = mismatch(browser, reason, observed, **diagnostics)
    if guard == "initial_navigation_unverified":
        # The page changed its own address after loading. This tab's first navigation can no longer be
        # verified, so retrying with another URL policy cannot succeed; do not suggest it.
        output.pop("retry_url_policy", None)
        output["message"] = ("The page changed its own address after loading, so the new tab's first navigation "
                             "could not be verified. No page content was returned. Retrying with another URL policy "
                             "will not help; report this to the user.")
    return output


def select_window(browser, snapshot):
    """Return an opaque window ref (None for authorized Chrome creation) or a blocker."""
    unavailable = "window_snapshot_unavailable"
    if snapshot["status"] != "ok":
        return None, unavailable if snapshot["status"] == "browser_error" else snapshot["status"]
    windows = snapshot.get("windows")
    can_create = snapshot.get("can_create_window")
    if not isinstance(windows, list) or type(can_create) is not bool:
        return None, unavailable
    ready_by_ref = {}
    focused = []
    for window in windows:
        ref = window.get("ref") if isinstance(window, dict) else None
        if (not isinstance(ref, str) or not 0 < len(ref) <= 128 or ref in ready_by_ref
                or type(window.get("focused")) is not bool or type(window.get("ready")) is not bool):
            return None, unavailable
        ready_by_ref[ref] = window["ready"]
        if window["focused"]:
            focused.append(ref)
    last_focused = snapshot.get("last_focused_ref")
    if "last_focused_ref" in snapshot and (not isinstance(last_focused, str) or last_focused not in ready_by_ref):
        return None, unavailable
    if not ready_by_ref:
        return None, None if browser == "chrome" and can_create else "no_regular_window"
    if len(focused) == 1:
        ref = focused[0]
    elif browser == "chrome" and last_focused is not None:
        ref = last_focused
    elif len(ready_by_ref) == 1:
        ref = next(iter(ready_by_ref))
    else:
        return None, "no_unique_focused_window"
    return (ref, None) if ready_by_ref[ref] else (None, "window_not_ready")


class Capabilities:
    def __init__(self, clock, ttl, limit):
        self.clock, self.ttl, self.limit = clock, ttl, limit
        self.entries = {}
        self.lock = Lock()

    def _prune(self):
        now = self.clock()
        self.entries = {token: item for token, item in self.entries.items() if item[1] > now}

    def issue(self, scope, value):
        with self.lock:
            self._prune()
            if len(self.entries) >= self.limit:
                return None
            token = secrets.token_urlsafe(9)
            self.entries[token] = (scope, self.clock() + self.ttl, value)
            return token

    def get(self, token, scope):
        with self.lock:
            self._prune()
            entry = self.entries.get(token)
            return entry[2] if entry and entry[0] == scope else None

    def discard(self, token):
        with self.lock:
            self.entries.pop(token, None)

    def revoke_scope(self, scope):
        with self.lock:
            self.entries = {token: item for token, item in self.entries.items() if item[0] != scope}


@dataclass(frozen=True)
class Tab:
    ref: str
    url: str
    title: str
    private: bool = False

    @classmethod
    def from_reply(cls, tab):
        if (not isinstance(tab, dict) or not isinstance(tab.get("ref"), str) or not 0 < len(tab["ref"]) <= 1024
                or not isinstance(tab.get("url"), str) or not isinstance(tab.get("title"), str)
                or type(tab.get("private", False)) is not bool):
            raise ValueError("Invalid tab metadata")
        return cls(tab["ref"], tab["url"], clipped(tab["title"], 500), tab.get("private", False))

    def candidate(self):
        return {"title": self.title, "url": sanitized_url(self.url), **({"private": True} if self.private else {})}


@dataclass(frozen=True)
class Owned:
    browser: str
    request_url: str
    ref: str
    marker: str
    redirect_tracking: bool = False


class BrowserService:
    def __init__(self, backends, clock=time.monotonic, sleep=time.sleep, ai_solver=None):
        self.backends, self.clock, self.sleep = backends, clock, sleep
        self.candidates = Capabilities(clock, 300, 256)
        self.owned = Capabilities(clock, 3600, 256)
        self.resumes = Capabilities(clock, 3600, 256)
        self.ai_solver = ai_solver if ai_solver is not None else AISolver(clock, sleep)

    def request(self, browser, operation, payload=None, timeout=REQUEST_TIMEOUT, *, before_wake=False,
                reconcile_open=False):
        backend = self.backends.get(browser)
        if backend is None:
            return {"status": "backend_unavailable"}
        try:
            if before_wake and hasattr(backend, "initial_status"):
                reply = backend.initial_status(timeout)
            elif reconcile_open and hasattr(backend, "find_after_unconfirmed_open"):
                reply = backend.find_after_unconfirmed_open(payload, timeout)
            else:
                reply = backend.request(operation, payload or {}, timeout)
        except TimeoutError:
            return {"status": "timeout"}
        except (OSError, EOFError, ValueError, TypeError, KeyError, AttributeError):
            return {"status": "browser_error"}
        if not isinstance(reply, dict) or not isinstance(reply.get("status"), str):
            return {"status": "browser_error"}
        normalized = {"missing": "extension_required", "pending": "extension_pending", "site_access_required": "permission_required",
                      "disconnected": "extension_disconnected", "ambiguous": "extension_ambiguous"}.get(reply["status"])
        if normalized:
            return dict(reply, status=normalized)
        return reply

    def background_status(self, browser, *, allow_wake=True):
        wake = browser == "chrome" and allow_wake
        state = self.request(browser, "status", before_wake=wake)
        if wake and state["status"] == "extension_disconnected" and state.get("update_required") is not True:
            # Wake sends only a status probe, never a URL, and cannot create a window or tab.
            state = self.request(browser, "wake")
            if (state["status"] == "extension_disconnected" and state.get("update_required") is not True
                    and hasattr(self.backends[browser], "initial_status")):
                state = self.request(browser, "status")
        return state

    def find(self, browser, url, include_private=False, *, reconcile_open=False):
        reply = self.request(browser, "find", {"url": url, **({"include_private": True} if browser == "safari" and include_private else {})},
                             reconcile_open=reconcile_open)
        if reply["status"] == "tab_ambiguous":
            return [], result("tab_ambiguous", browser, "The browser could not identify a unique tab. No page content was returned.")
        if reply["status"] != "ok":
            return [], blocker(browser, reply)
        entries = reply.get("tabs")
        if not isinstance(entries, list):
            raise ValueError("Invalid tab list")
        if len(entries) > TAB_LIMIT or reply.get("truncated") is True:
            return [], result("tab_ambiguous", browser, "Too many possible tabs; no tab was selected.")
        tabs = [Tab.from_reply(tab) for tab in entries]
        if len({tab.ref for tab in tabs}) != len(tabs):
            raise ValueError("Non-unique tab refs")
        return tabs, None

    def open_background(self, browser, url, pre_open_tabs):
        snapshot = self.request(browser, "window_snapshot")
        window_ref, failure = select_window(browser, snapshot)
        if browser == "safari" and failure == "no_regular_window" and snapshot["status"] == "ok":
            return self.restore_safari_personal(url)
        if failure:
            return dict(snapshot, status=failure), None
        return self.open_in_window(browser, url, window_ref, pre_open_tabs)

    def open_in_window(self, browser, url, window_ref, pre_open_tabs):
        reply = self.request(browser, "open", {"url": url, "window_ref": window_ref})
        if reply["status"] == "ok" and reply.get("created") is not True:
            return {"status": "browser_error"}, None
        if browser != "chrome" or reply["status"] != "open_unconfirmed":
            return reply, None
        inferred = self.reconcile_chrome_open(url, pre_open_tabs)
        if inferred is not None:
            return inferred, None
        failure = blocker(browser, reply)
        failure["message"] += " " + UNCONFIRMED_OPEN_ADVICE
        return None, failure

    def reconcile_chrome_open(self, url, pre_open_tabs):
        # Never replay the open. A single read-only find can infer creation, not ownership.
        try:
            tabs, failure = self.find("chrome", url, reconcile_open=True)
        except ValueError:
            return None
        if not failure and pre_open_tabs is not None:
            old_refs = {tab.ref for tab in pre_open_tabs}
            expected = url_key(url)
            matches = [tab for tab in tabs if not tab.private and tab.ref not in old_refs
                       and not url_mismatch(tab.url, expected, "exact")]
            if len(matches) == 1:
                tab = matches[0]
                return {"status": "ok", "created": True, "inferred_open": True, "message": INFERRED_OPEN_NOTE,
                        "tab": {"ref": tab.ref, "url": tab.url, "title": tab.title}}
        return None

    def restore_safari_personal(self, url):
        """Open the target once; trust only a verified Personal open and handback."""
        reply = self.request("safari", "personal_open_target_restore", {"url": url}, 8)
        status = reply["status"]
        if (status == "ok" and reply.get("created") is True and reply.get("personal_verified") is True
                and reply.get("focus") in ("restored", "already_safari", "unchanged")):
            try:
                if not Tab.from_reply(reply.get("tab")).private:
                    # The sole active tab may close its window; never grant automatic cleanup.
                    return {key: value for key, value in reply.items() if key != "ownership"}, None
            except ValueError:
                pass
        if status == "safari_window_blocked":
            reason = reply.get("reason")
            if reason == "personal_profile_required":
                return None, result(status, "safari", "This restore is available only for Safari’s Personal profile. Open a regular window in the intended profile before retrying the original request.", reason=reason)
            return None, result(status, "safari", "Safari blocked opening the requested page in a new Personal window. No automatic retry was attempted.",
                                **({"reason": reason} if isinstance(reason, str) else {}))
        if status in SAFARI_RESTORE_BLOCKERS:
            return None, blocker("safari", reply)
        return None, result("safari_window_unconfirmed", "safari", "Safari may have opened the requested page, but the exact Personal tab or focus handback could not be verified. Inspect Safari; do not automatically retry or open another tab.")

    def cleanup_entry(self, args, scope):
        if not isinstance(args, dict) or set(args) != {"cleanup_token"} or not token_valid(args["cleanup_token"]):
            raise ValueError("Provide the cleanup_token returned by read_page.")
        return self.owned.get(args["cleanup_token"], scope)

    def cleanup(self, args, scope, *, lane=None):
        entry = self.cleanup_entry(args, scope)
        # Recheck authorization at execution time, and never close from a different lane.
        if entry is None or (lane is not None and entry.browser != lane):
            return result("cleanup_unavailable", message="The token is unknown, expired, or from another session. Leave the tab open.")
        self.owned.discard(args["cleanup_token"])
        reply = self.request(entry.browser, "close", {"ref": entry.ref, "ownership": entry.marker})
        messages = {
            "closed": None,
            "cleanup_instance_changed": "The original browser instance could not be verified; no tab was closed.",
            "cleanup_tab_not_found": "The original tab was not found in that instance; no tab was closed.",
            "cleanup_unconfirmed": "Could not confirm tab closure. Do not retry with a URL, index, or another identifier.",
        }
        status = reply["status"] if reply["status"] in messages else "cleanup_unconfirmed"
        return result(status, entry.browser, messages[status])

    def choose(self, browser, matches, url, policy, scope, authorize):
        choices = [tab.candidate() for tab in matches[:10]]
        if authorize:
            for tab, choice in zip(matches, choices):
                token = self.candidates.issue(scope, (browser, url, policy, tab.ref, tab.url, tab.private))
                if token:
                    choice["candidate_token"] = token
            if not any("candidate_token" in choice for choice in choices):
                return result("tab_confirmation_unavailable", browser, "Too many outstanding confirmations. No page content was returned.")
            if len(choices) == 1:
                return result("tab_confirmation_required", browser,
                              "Show the title and URL to the user. Use the candidate token only after they confirm this tab and browser profile.",
                              candidate=choices[0])
        return result("tab_ambiguous", browser, "More than one tab matches. Ask the user which tab is intended; do not guess.",
                      candidate_count=len(matches), candidates=choices)

    def read(self, args, scope, list_candidates=None, issue_target=None):
        allowed = {"browser", "url", "mode", "url_policy", "candidate_token", "resume_token",
                   "selector", "wait_for_selector", "include_links", "max_chars"}
        if not isinstance(args, dict) or args.keys() - allowed:
            raise ValueError("Invalid read_page arguments.")
        url = args.get("url")
        try:
            expected = url_key(url)
        except ValueError:
            raise ValueError("Use a valid absolute HTTP(S) URL without credentials or whitespace.") from None
        browser, mode, policy = args.get("browser"), args.get("mode", MODES[0]), args.get("url_policy", POLICIES[0])
        if mode not in MODES or policy not in POLICIES or type(args.get("include_links", False)) is not bool:
            raise ValueError("Invalid mode, url_policy, or include_links.")
        max_chars = args.get("max_chars", READ_TEXT_LIMIT)
        if type(max_chars) is not int or not 1 <= max_chars <= READ_TEXT_LIMIT:
            raise ValueError(f"max_chars must be an integer between 1 and {READ_TEXT_LIMIT}.")
        for name in ("selector", "wait_for_selector"):
            if name in args:
                value = args[name]
                if not isinstance(value, str) or not value.strip() or len(value) > 1000 or "\x00" in value:
                    raise ValueError(f"{name} must be a nonempty CSS selector of at most 1000 characters.")
        for field, required_mode in (("candidate_token", "session_tab"), ("resume_token", "public_background")):
            if field in args and (mode != required_mode or browser not in BROWSERS or not token_valid(args[field])):
                raise ValueError(f"Use {field} only with the original browser and {required_mode} mode.")
        if "browser" not in args:
            return result("browser_required", message=("Ask which browser holds the required login." if mode == "session_tab"
                                                        else "Ask only which browser to use: Safari or Chrome."), choices=list(BROWSERS))
        if browser not in BROWSERS:
            raise ValueError("Choose safari or chrome.")
        candidate_token, resume_token = args.get("candidate_token"), args.get("resume_token")
        candidate = self.candidates.get(candidate_token, scope) if candidate_token else None
        if candidate_token and candidate is None and list_candidates is not None:
            target = list_candidates.get(candidate_token, scope)
            if target is not None and target.browser == browser:
                candidate = (browser, url, policy, target.tab.ref, target.tab.url, target.tab.private)
        if candidate_token and (candidate is None or candidate[:3] != (browser, url, policy)):
            return mismatch(browser, "candidate_unavailable")
        resume = self.resumes.get(resume_token, scope) if resume_token else None
        owned = self.owned.get(resume[0], scope) if resume else None
        if resume_token and (owned is None or (owned.browser, owned.request_url, resume[1]) != (browser, url, policy)):
            return mismatch(browser, "resume_unavailable")

        fields = {}
        try:
            response = self.read_selected(args, scope, browser, mode, url, expected, policy, candidate, owned, fields, issue_target)
        except (ValueError, TypeError, KeyError, AttributeError):
            response = blocker(browser, {"status": "browser_error"})
        # Limit only the returned text, not the text used to detect when a page settles.
        if response["status"] == "ok" and max_chars < READ_TEXT_LIMIT:
            text = clipped(response["text"], max_chars)
            if text != response["text"]:
                response = dict(response, text=text, truncated=True)
        # A retry token never grants permission to close a tab, and resolves through live ownership.
        retry_policy = response.get("retry_url_policy")
        if not retry_policy and response["status"] in ("verification_required", "passive_challenge", "page_loading", "no_content", "content_not_ready"):
            retry_policy = policy
        cleanup = fields.get("cleanup_token") or (resume[0] if owned else None)
        if cleanup and retry_policy and retry_policy in POLICIES:
            retry = resume_token if resume and resume[1] == retry_policy else self.resumes.issue(scope, (cleanup, retry_policy))
            if retry:
                fields["resume_token"] = retry
        return dict(response, **fields)

    def read_selected(self, args, scope, browser, mode, url, expected, policy, candidate, owned, fields, issue_target=None):
        # A candidate or created-tab reference belongs to its old connection; do not wake for it.
        state = self.background_status(browser, allow_wake=owned is None and candidate is None)
        if state["status"] != "ok":
            return blocker(browser, state)
        redirect_tracking = bool(owned and owned.redirect_tracking)
        tabs, failure = ([], None) if redirect_tracking else self.find(browser, url, include_private=mode == "session_tab")
        if failure:
            return failure
        pre_open_tabs = tabs
        if mode != "session_tab":
            tabs = [tab for tab in tabs if not tab.private]
        created = owned is not None
        confirmed = candidate is not None
        inferred = False
        if redirect_tracking:
            # The original URL is now a navigation anchor, not necessarily the tab's address.
            tab = Tab(owned.ref, url, "")
        elif candidate or owned:
            pinned_ref = candidate[3] if candidate else owned.ref
            tab = next((tab for tab in tabs if tab.ref == pinned_ref), None)
            if tab is None:
                return mismatch(browser, "tab_not_found")
            if reason := url_mismatch(tab.url, expected, policy):
                return mismatch(browser, reason, tab.url)
            if candidate and (tab.url, tab.private) != candidate[4:]:
                return mismatch(browser, "candidate_url_changed", tab.url)
        else:
            matches = [tab for tab in tabs if not url_mismatch(tab.url, expected, policy)]
            if matches and (mode == "session_tab" or len(matches) > 1):
                return self.choose(browser, matches, url, policy, scope, mode == "session_tab")
            if matches:
                tab = matches[0]
            else:
                alternate = [tab for tab in tabs if url_mismatch(tab.url, expected, policy) in QUERY_RETRY]
                if len(alternate) == 1:
                    return mismatch(browser, url_mismatch(alternate[0].url, expected, policy), alternate[0].url)
                if len(alternate) > 1:
                    return self.choose(browser, alternate, url, policy, scope, False)
                if mode != "public_background":
                    return result("open_tab_required", browser, "Ask the user to open the exact URL in the intended browser/profile, then try again.")
                opened, failure = self.open_background(browser, url, pre_open_tabs)
                if failure:
                    return failure
                if opened["status"] != "ok":
                    return blocker(browser, opened)
                tab = Tab.from_reply(opened.get("tab"))
                if tab.private:
                    return mismatch(browser, "unexpected_private_tab")
                if any(existing.ref == tab.ref for existing in tabs):
                    return mismatch(browser, "created_tab_already_present")
                inferred = browser == "chrome" and opened.get("inferred_open") is True
                # Report inferred creation without enabling created-tab navigation behavior.
                created = not inferred
                redirect_tracking = created and browser == "chrome" and opened.get("redirect_tracking") is True
                fields["tab_disposition"] = "created"
                marker = opened.get("ownership")
                if created and isinstance(marker, str) and 0 < len(marker) <= 4096:
                    token = self.owned.issue(scope, Owned(browser, url, tab.ref, marker, redirect_tracking))
                    if token:
                        fields["cleanup_token"] = token
                if "cleanup_token" not in fields:
                    fields["cleanup_note"] = (opened["message"] if inferred else
                                              "The created tab cannot be safely closed automatically; leave it open.")
                if inferred:
                    policy = "exact"
                    confirmed = True  # Keep the reconciled ref and address pinned for this read.
                reason = url_mismatch(tab.url, expected, "exact" if browser == "safari" else policy)
                if reason and not redirect_tracking and not (browser == "safari" and sanitized_url(tab.url)):
                    return (safari_observed_address(reason, tab.url) if browser == "safari"
                            else mismatch(browser, reason, tab.url))
        response = self.read_tab(args, browser, url, expected, policy, tab, created, confirmed, redirect_tracking,
                                 inferred_open=inferred)
        if (issue_target and fields.get("tab_disposition") == "created" and created
                and response["status"] in ("ok", "verification_required", "passive_challenge", "page_loading", "no_content", "content_not_ready")):
            target_url = response.get("final_url", tab.url)
            url_key(target_url)
            fields.update(issue_target(browser, Tab(tab.ref, target_url, tab.title), scope))
        return response

    def read_tab(self, args, browser, url, expected, policy, tab, created, confirmed, redirect_tracking=False,
                 *, inferred_open=False):
        payload = {"ref": tab.ref, "expected_url": with_root_path(url) if redirect_tracking else tab.url}
        if redirect_tracking:
            payload["follow_redirects"] = True
        payload.update({key: args[key] for key in ("selector", "wait_for_selector", "include_links") if key in args})
        content_deadline = self.clock() + CONTENT_TIMEOUT
        passive_deadline = None
        settled = latest = None
        initial_nav_retry = True
        successful_read = False
        deadline = content_deadline
        safari_created = browser == "safari" and created
        follow_address = safari_created or (not created and not inferred_open)
        address_changed = bool(safari_created and url_mismatch(tab.url, expected, "exact"))
        address_hops = 0
        while True:
            page = self.request(browser, "read", payload, min(REQUEST_TIMEOUT, max(0.001, deadline - self.clock())))
            status = page["status"]
            observed = page.get("final_url", page.get("document_url"))
            safe_observed = sanitized_url(observed)
            verified_redirect = redirect_tracking and page.get("redirected") is True and safe_observed is not None
            if follow_address and status == "target_changed" and self.clock() < content_deadline:
                blank = observed in ("", "about:blank")
                # A navigation can race the pre-injection checks before the new URL is known.
                events = page.get("navigation_events")
                navigation_pending = observed is None and (
                    (browser == "safari" and page.get("reason") == "navigation_during_pin") or
                    (browser == "chrome" and page.get("read_guard") == "tab_state_changed" and
                     isinstance(events, list) and any(event in CHROME_NAVIGATION_EVENTS for event in events)))
                new_address = (safe_observed is not None and address_hops < MAX_ADDRESS_HOPS
                               and observed != payload["expected_url"])
                if new_address:
                    # The next read must independently pin the new document on the same ref.
                    payload["expected_url"] = observed
                    address_hops += 1
                    address_changed = True
                if blank or navigation_pending or new_address:
                    settled = latest = None
                    deadline = content_deadline
                    self.sleep(min(0.25, max(0, deadline - self.clock())))
                    continue
            if not verified_redirect and observed is not None and observed != payload["expected_url"]:
                reason = url_mismatch(observed, url_key(payload["expected_url"]) if follow_address else expected,
                                      "exact" if follow_address else policy)
                if reason and not (status == "target_changed" and created and observed in ("", "about:blank")):
                    return read_mismatch(browser, page, reason, observed, payload["expected_url"])
                if status != "target_changed":
                    return read_mismatch(browser, page, "document_url_changed", observed, payload["expected_url"])
            address_fields = ({"final_url": safe_observed, "redirected": True}
                              if safe_observed and (verified_redirect or address_changed) else {})
            if status == "target_changed":
                if (browser == "chrome" and created and redirect_tracking and not confirmed
                        and initial_nav_retry and not successful_read
                        and page.get("read_guard") == "tab_state_changed"
                        and page.get("navigation_events") == ["onBeforeNavigate", "onCommitted"]
                        and page.get("final_url") is None and page.get("document_url") is None
                        and self.clock() < content_deadline):
                    initial_nav_retry = False
                    self.sleep(min(0.25, max(0, content_deadline - self.clock())))
                    continue
                if follow_address or redirect_tracking or confirmed or self.clock() >= content_deadline:
                    return read_mismatch(browser, page, "document_url_changed", observed, payload["expected_url"])
                # Renew the exact document guard only on the same transport ref. A newly
                # created tab can temporarily have a blank document while loading.
                tabs, failure = self.find(browser, url)
                if failure:
                    return failure
                current = next((item for item in tabs if item.ref == tab.ref), None)
                if current is None:
                    return mismatch(browser, "tab_not_found")
                if reason := url_mismatch(current.url, expected, policy):
                    return mismatch(browser, reason, current.url)
                if current.url == payload["expected_url"] and not (created and observed in ("", "about:blank")):
                    return read_mismatch(browser, page, "document_url_changed", observed, payload["expected_url"])
                payload["expected_url"] = current.url
                deadline, interval = content_deadline, 0.25
            elif status == "ok":
                successful_read = True
                if not verified_redirect and url_mismatch(page.get("final_url"), url_key(payload["expected_url"]), "exact"):
                    return read_mismatch(browser, page, "document_url_changed", observed, payload["expected_url"])
                fields = page_output(page, args.get("include_links", False))
                if fields is None:
                    status = "no_content"
                    if not created:
                        return result(status, browser, PAGE_MESSAGES[status], **address_fields)
                    deadline, interval = content_deadline, 0.25
                else:
                    if address_changed:
                        fields.update(address_fields)
                    elif verified_redirect:
                        fields["redirected"] = True
                    final = result("ok", browser, **fields)
                    if not created or "wait_for_selector" in args:
                        return final
                    # A page this read just created may still be rendering. Without a selector to wait for,
                    # return once its visible text stops changing, or the last text at the content deadline.
                    now = self.clock()
                    if settled is None or settled[0] != fields.get("text"):
                        settled = (fields.get("text"), now)
                    elif now - settled[1] >= SETTLE_TIME:
                        return final
                    latest = final
                    deadline, interval = content_deadline, 0.5
            elif status == "passive_challenge":
                if passive_deadline is None:
                    passive_deadline = self.clock() + PASSIVE_TIMEOUT
                deadline, interval = passive_deadline, 1
            elif status == "page_loading" or (status == "no_content" and created) or (
                    status == "content_not_ready" and "wait_for_selector" in args):
                deadline, interval = content_deadline, 0.25
            elif (browser == "safari" and status == "timeout"
                    and passive_deadline is not None and deadline == passive_deadline):
                # A timed-out recheck does not invalidate the last verified challenge.
                status, interval = "passive_challenge", 1
            elif status in PAGE_MESSAGES:
                if status == "verification_required":
                    solved = self.ai_solver.resolve(self, browser, tab.ref, payload["expected_url"], page.get("challenge"))
                    if solved is not None:
                        return solved
                return result(status, browser, PAGE_MESSAGES[status], **address_fields)
            else:
                return blocker(browser, page)
            remaining = deadline - self.clock()
            if remaining <= 0:
                if latest is not None and status == "ok":
                    return latest
                if status == "target_changed":
                    return read_mismatch(browser, page, "document_url_changed", observed, payload["expected_url"])
                return result(status, browser, PAGE_MESSAGES[status], **address_fields)
            self.sleep(min(interval, remaining))
            if self.clock() >= deadline:
                if latest is not None and status == "ok":
                    return latest
                if status == "target_changed":
                    return read_mismatch(browser, page, "document_url_changed", observed, payload["expected_url"])
                return result(status, browser, PAGE_MESSAGES[status], **address_fields)
