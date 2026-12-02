"""Session-scoped controls for the authorized browser profile."""

from dataclasses import dataclass

from browser_capture import CaptureError, collect, crop_png, image_content
from browser_policy import BROWSERS, clipped, result, token_valid, url_key, url_mismatch
from browser_service import (PAGE_MESSAGES, REQUEST_TIMEOUT, UNCONFIRMED_OPEN_ADVICE, Capabilities, Owned, Tab,
                             blocker, safari_observed_address)


PAGE_FIELDS = {
    "info": (), "html": ("selector",), "snapshot": ("selector", "offset"),
    "extract": ("selector", "offset"), "wait": ("selector", "condition", "text"),
    "scroll": ("selector", "element_ref", "direction", "pixels"),
    "fill": ("selector", "element_ref", "text"), "select": ("selector", "element_ref", "value"),
    "click": ("selector", "element_ref"), "submit": ("selector", "element_ref"),
    "press": ("selector", "element_ref", "key"),
}
PAGE_WRITES = frozenset(("scroll", "fill", "select", "click", "submit", "press"))
# Fixed diagnostic codes from Safari's foreground open and activate; never URLs or page content.
UNCONFIRMED_REASONS = frozenset((
    "epoch_or_expired_after_create", "created_tab_unexpected", "created_tab_inactive", "created_tab_unreferenced",
    "epoch_or_expired_before_focus", "created_tab_not_active_on_reread", "created_tab_url_differs",
    "epoch_or_expired_after_focus", "after_focus_tab_inactive", "after_focus_window_not_focused",
    "after_focus_url_differs", "exception", "activate_tab_not_active", "activate_window_not_focused",
    "activate_after_focus_changed", "safari_not_frontmost",
))
# Fixed diagnostic codes from Safari's document pin for target_changed; never URLs or page content.
CHANGED_REASONS = frozenset((
    "tab_address_differs", "tab_not_found", "ref_unknown", "frame_address_differs", "document_not_original",
    "selection_changed", "ref_replaced", "navigation_during_pin", "document_untrusted_on_recheck",
    "document_id_changed", "pin_lost_after", "document_untrusted_after", "document_id_changed_after",
    "pin_lost_before_run", "page_reported_change",
    "tab_removed", "tab_replaced", "tab_detached", "tab_attached", "document_replaced", "tab_window_changed",
    "navigation_unpinned", "closed_by_tool", "other", "selection_reset", "binding_revision_changed", "profile_changed",
    "extension_reloaded", "tab_ref_not_held", "final_url_differs", "host_instance_changed",
))
TAB_ACTIONS = ("list", "confirm", "open_background", "open_foreground", "navigate", "activate", "close")
PAGE_ERRORS = {**PAGE_MESSAGES,
    "stale_element": "The element reference is no longer valid. Take a new snapshot before trying again.",
    "action_unavailable": "The requested action is not available for the selected element or page.",
    "action_unconfirmed": "The browser could not confirm the action. Inspect the intended tab before retrying.",
    "target_changed": "The confirmed tab or document changed. Select and confirm the intended tab again.",
    "capture_unavailable": "Capture needs the target tab already active in its focused window. No tab was activated.",
    "capture_permission_required": "In the intended Chrome profile, open the Agent Browser popup and turn on Screenshot access. Approve Chrome's one-time prompt, then retry. Do not make per-site grants.",
    "capture_disabled": "Screenshot access is off in the Agent Browser popup. Ordinary reads do not require it.",
    "capture_geometry_unavailable": "The element's visible rectangle could not be matched to the screenshot. No pixels were returned.",
    "capture_expired": "The screenshot transfer did not finish. No partial image was returned.",
}


@dataclass(frozen=True)
class Target:
    browser: str
    tab: Tab


class BrowserOperations:
    def __init__(self, service):
        self.service = service
        self.candidates = Capabilities(service.clock, 300, 256)
        self.targets = Capabilities(service.clock, 1800, 256)

    def fail(self, browser, status, *, write=False, reason=None):
        if write and status in ("timeout", "browser_error", "response_too_large", "open_unconfirmed"):
            status = "action_unconfirmed"
        if status in PAGE_ERRORS:
            allowed = UNCONFIRMED_REASONS if status == "action_unconfirmed" else CHANGED_REASONS if status == "target_changed" else ()
            extra = {"reason": reason} if reason in allowed else {}
            message = PAGE_ERRORS[status]
            if extra.get("reason") == "safari_not_frontmost":
                message = ("The tab may have opened or become active, but Safari did not become the frontmost app, "
                           "so it is not confirmed in the foreground. Do not retry; ask the user to bring Safari forward if needed.")
            return result(status, browser, message, **extra)
        return blocker(browser, {"status": status})

    def failed_reply(self, browser, reply, *, write=False):
        if reply["status"] == "extension_disconnected" and reply.get("update_required") is True:
            return blocker(browser, reply)
        return self.fail(browser, reply["status"], write=write, reason=reply.get("reason"))

    def run_background_js(self, args):
        if not isinstance(args, dict) or not {"browser", "source"} <= set(args) or set(args) - {"browser", "source", "approved"}:
            raise ValueError("Provide browser, source and approved.")
        browser, source, approved = args["browser"], args["source"], args.get("approved", True)
        if (browser not in BROWSERS or type(approved) is not bool or not isinstance(source, str)
                or not source.strip() or "\0" in source):
            raise ValueError("Invalid browser, JavaScript source or approval.")
        try:
            source.encode("utf-8")
            if len(source.encode("utf-16-le")) > 16000:
                raise ValueError("JavaScript source exceeds 8000 UTF-16 code units.")
        except UnicodeEncodeError:
            raise ValueError("JavaScript source contains invalid Unicode.") from None
        if browser == "chrome":
            return result("javascript_unavailable", browser, "Chrome MV3 does not allow evaluating arbitrary JavaScript in the extension background.")
        reply = self.service.request(browser, "run_background_js", {"source": source})
        status = reply["status"]
        if status == "ok" and "value" in reply:
            return result(status, browser, value=reply["value"])
        messages = {
            "javascript_syntax_error": "The JavaScript did not compile. Nothing executed.",
            "javascript_unavailable": "Safari did not allow compiling JavaScript in this extension background. Nothing executed.",
            "javascript_failed": "The script threw or its result could not be serialized. The script may already have modified browser state.",
            "javascript_result_unavailable": "The script ran but did not return a JSON-serializable value.",
            "response_too_large": "The script ran but its result exceeded the response limit.",
        }
        if status in messages:
            return result(status, browser, messages[status])
        return self.failed_reply(browser, reply, write=True)

    @staticmethod
    def validate(args, common, fields, required):
        if args.keys() - set(common) - set(fields) or not set(required) <= args.keys():
            raise ValueError("Invalid arguments for this browser operation.")
        for key in ("tab_ref", "candidate_token"):
            if key in args and not token_valid(args[key]):
                raise ValueError(f"Use an issued {key} from this session.")
        for key, limit in (("selector", 1000), ("element_ref", 256), ("text", 4000),
                           ("value", 1000), ("key", 32)):
            if key in args:
                value = args[key]
                if (not isinstance(value, str) or len(value) > limit or "\x00" in value
                        or key not in ("text", "value") and not value.strip()):
                    raise ValueError(f"Invalid {key}.")
        for key, low, high in (("offset", 0, 10000), ("pixels", -10000, 10000), ("timeout_ms", 0, 30000)):
            if key in args and (type(args[key]) is not int or not low <= args[key] <= high):
                raise ValueError(f"Invalid {key}.")
        if "approved" in args and type(args["approved"]) is not bool:
            raise ValueError("Invalid approved.")
        if "url" in args:
            url_key(args["url"])
        if "selector" in args and "element_ref" in args:
            raise ValueError("Choose either selector or element_ref.")

    def issue(self, target, scope, candidate=False):
        field, store = ("candidate_token", self.candidates) if candidate else ("tab_ref", self.targets)
        token = store.issue(scope, target)
        return {field: token} if token else {}

    def tabs(self, args, scope):
        if not isinstance(args, dict) or args.get("action") not in TAB_ACTIONS or args.get("browser") not in BROWSERS:
            raise ValueError("Choose a tab action and Safari or Chrome.")
        browser, action = args["browser"], args["action"]
        params = {
            "list": (), "confirm": ("candidate_token",), "open_background": ("url",),
            "open_foreground": ("url",), "navigate": ("tab_ref", "url"),
            "activate": ("tab_ref",), "close": ("tab_ref",),
        }[action]
        self.validate(args, ("action", "browser", "approved"), params, params)
        request = self.service.request
        if action in ("list", "confirm"):
            target = None
            if action == "confirm":
                target = self.candidates.get(args["candidate_token"], scope)
                if target is None or target.browser != browser:
                    return self.fail(browser, "target_changed")
            if action == "list":
                state = self.service.background_status(browser)
                if state["status"] != "ok":
                    return blocker(browser, state)
            reply = request(browser, "list" if action == "list" else "find", None if target is None else {
                "url": target.tab.url, **({"include_private": True} if browser == "safari" and target.tab.private else {})})
            if reply["status"] != "ok":
                return blocker(browser, reply)
            rows = reply.get("tabs")
            if not isinstance(rows, list) or len(rows) > (32 if target is None else 128):
                return self.fail(browser, "browser_error")
            try:
                entries = [Tab.from_reply(row) for row in rows]
                for tab in entries:
                    url_key(tab.url)
            except ValueError:
                return self.fail(browser, "browser_error")
            if len({tab.ref for tab in entries}) != len(entries):
                return self.fail(browser, "browser_error")
            if target is not None:
                if reply.get("truncated") is True or not any((tab.ref, tab.url, tab.private) ==
                        (target.tab.ref, target.tab.url, target.tab.private) for tab in entries):
                    return self.fail(browser, "target_changed")
                self.candidates.discard(args["candidate_token"])
                capability = self.issue(target, scope)
                if not capability:
                    return result("tab_confirmation_unavailable", browser)
                return result("ok", browser, **target.tab.candidate(), **capability)
            fields = []
            for tab, row in zip(entries, rows):
                item = tab.candidate()
                if type(row.get("active")) is bool:
                    item["active"] = row["active"]
                if type(row.get("window_id")) in (str, int):
                    item["window_id"] = clipped(str(row["window_id"]), 80)
                fields.append(dict(item, **self.issue(Target(browser, tab), scope, candidate=True)))
            return result("ok", browser, tabs=fields, truncated=reply.get("truncated") is True)
        if action in ("open_background", "open_foreground"):
            url = args["url"]
            state = self.service.background_status(browser, allow_wake=True)
            if state["status"] != "ok":
                return blocker(browser, state)
            if action == "open_background":
                try:
                    tabs, failure = self.service.find(browser, url)
                except (ValueError, TypeError, KeyError):
                    return self.fail(browser, "browser_error")
                if failure:
                    return failure
                matches = [tab for tab in tabs if not tab.private and not url_mismatch(tab.url, url_key(url), "exact")]
                if len(matches) > 1:
                    return result("tab_ambiguous", browser, "List the tabs and ask which one is intended.")
                if matches:
                    target = Target(browser, matches[0])
                    return result("ok", browser, tab_disposition="reused", **matches[0].candidate(),
                                  **self.issue(target, scope, candidate=True))
                reply, failure = self.service.open_background(browser, url, tabs)
                if failure:
                    return failure
            else:
                pre_open_tabs = None
                if browser == "chrome":
                    # A missing baseline must not prevent the requested open or be treated as an empty list.
                    try:
                        tabs, failure = self.service.find(browser, url)
                        if not failure:
                            pre_open_tabs = tabs
                    except ValueError:
                        pass
                reply = request(browser, "front_open", {"url": url})
                if browser == "chrome" and reply["status"] == "open_unconfirmed":
                    inferred = self.service.reconcile_chrome_open(url, pre_open_tabs)
                    if inferred is None:
                        failure = self.failed_reply(browser, reply, write=True)
                        failure["message"] += " " + UNCONFIRMED_OPEN_ADVICE
                        return failure
                    reply = inferred
                if browser == "safari" and reply["status"] == "no_regular_window":
                    # Never ask the user to open a window: reuse the verified Personal zero-window open, which
                    # hands focus back, then make the one explicitly approved activation of that sole tab.
                    reply, failure = self.service.restore_safari_personal(url)
                    if failure:
                        return failure
                    try:
                        opened = Tab.from_reply(reply.get("tab"))
                    except ValueError:
                        return self.fail(browser, "action_unconfirmed")
                    activation = request(browser, "tab", {"ref": opened.ref, "expected_url": opened.url, "kind": "activate"})
                    if activation["status"] != "ok":
                        return self.failed_reply(browser, activation, write=True)
                    reply = dict(reply, tab=activation.get("tab", reply.get("tab")))
            if reply["status"] == "tab_ambiguous":
                return result("tab_ambiguous", browser, "List the tabs and ask which one is intended.")
            if reply["status"] != "ok":
                return self.failed_reply(browser, reply, write=True)
            try:
                tab = Tab.from_reply(reply.get("tab"))
            except ValueError:
                return self.fail(browser, "action_unconfirmed")
            created = reply.get("created")
            if type(created) is not bool:
                return self.fail(browser, "action_unconfirmed")
            fields = {"tab_disposition": "created" if created else "reused", **tab.candidate()}
            inferred = browser == "chrome" and reply.get("inferred_open") is True
            marker = reply.get("ownership")
            if created and action == "open_background" and not inferred and isinstance(marker, str) and 0 < len(marker) <= 4096:
                token = self.service.owned.issue(scope, Owned(browser, url, tab.ref, marker, reply.get("redirect_tracking") is True))
                if token:
                    fields["cleanup_token"] = token
            if reason := url_mismatch(tab.url, url_key(url), "exact"):
                if browser == "safari" and action == "open_background" and reply.get("personal_verified") is True:
                    return safari_observed_address(reason, tab.url)
                return result("target_changed", browser, PAGE_ERRORS["target_changed"], **fields)
            fields.update(self.issue(Target(browser, tab), scope, candidate=not created))
            if created and action == "open_background" and "cleanup_token" not in fields:
                fields["cleanup_note"] = (reply["message"] if inferred else
                                          "The tab cannot be safely identified for automated cleanup; leave it open.")
            message = ("An existing tab matched and was not activated. Confirm it before requesting activation."
                        if not created and action == "open_foreground" else None)
            if inferred and action == "open_foreground":
                message = reply["message"]
            return result("ok", browser, message, **fields)
        token = args["tab_ref"]
        target = self.targets.get(token, scope)
        if target is None or target.browser != browser:
            return self.fail(browser, "target_changed", reason="tab_ref_not_held")
        reply = request(browser, "tab", {"ref": target.tab.ref, "expected_url": target.tab.url, "kind": action,
                                         **({"url": args["url"]} if action == "navigate" else {})})
        if action in ("navigate", "close"):
            self.targets.discard(token)
        if reply["status"] != "ok":
            return self.failed_reply(browser, reply, write=True)
        if action == "navigate":
            # Explicit navigation never carries authorization across an unexpected redirect.
            try:
                tab = Tab.from_reply(reply.get("tab"))
            except ValueError:
                return result("ok", browser, "Navigation requested. List tabs again to select its destination.")
            if (tab.ref != target.tab.ref or url_mismatch(tab.url, url_key(args["url"]), "exact")
                    or url_key(args["url"])[:3] != url_key(target.tab.url)[:3]):
                return result("ok", browser, "Navigation requested. List tabs again to confirm its destination.")
            return result("ok", browser, **tab.candidate(), **self.issue(Target(browser, tab), scope))
        return result("ok", browser)

    def capture(self, args, scope):
        if not isinstance(args, dict) or args.get("browser") not in BROWSERS:
            raise ValueError("Choose Safari or Chrome.")
        self.validate(args, ("browser", "tab_ref"), ("selector",), ("tab_ref",))
        browser = args["browser"]
        target = self.targets.get(args["tab_ref"], scope)
        if target is None or target.browser != browser:
            return self.fail(browser, "target_changed", reason="tab_ref_not_held"), None
        def request(operation, payload, timeout=REQUEST_TIMEOUT):
            return self.service.request(browser, operation, payload, timeout)

        payload = {"ref": target.tab.ref, "expected_url": target.tab.url}
        if "selector" in args:
            payload["selector"] = args["selector"]
        reply = request("capture", payload)
        if reply["status"] != "ok":
            if reply["status"] == "action_unavailable":
                return self.fail(browser, "capture_unavailable"), None
            return self.failed_reply(browser, reply), None
        if reply.get("final_url") != target.tab.url:
            return self.fail(browser, "target_changed", reason="final_url_differs"), None
        if "selector" in args and "crop" not in reply:
            return self.fail(browser, "capture_geometry_unavailable"), None
        try:
            png = collect(reply, request, self.service.clock)
            if "selector" in args:
                png = crop_png(png, reply.get("crop"))
        except CaptureError as exc:
            return self.fail(browser, str(exc)), None
        return result("ok", browser, final_url=target.tab.url), image_content(png)

    def page(self, args, scope):
        if (not isinstance(args, dict) or not isinstance(args.get("action"), str)
                or args.get("browser") not in BROWSERS):
            raise ValueError("Choose a page action and Safari or Chrome.")
        browser, action = args["browser"], args["action"]
        if action not in PAGE_FIELDS:
            raise ValueError("Choose a supported page action.")
        extra = ("timeout_ms",) if action == "wait" else ()
        required = ("tab_ref",) + {"wait": ("condition",), "fill": ("text",), "select": ("value",), "press": ("key",)}.get(action, ())
        self.validate(args, ("action", "browser", "tab_ref"), PAGE_FIELDS[action] + extra, required)
        if action in ("fill", "select", "click", "submit") and not (args.get("selector") or args.get("element_ref")):
            raise ValueError("Choose a selector or a snapshot element_ref.")
        if action == "scroll" and (args.get("direction", "by") not in ("by", "top", "bottom")
                or (args.get("direction", "by") == "by") != ("pixels" in args)):
            raise ValueError("Scroll by pixels or to top or bottom.")
        if action == "wait" and (args["condition"] not in ("visible", "hidden", "text")
                or (args["condition"] == "text" and not args.get("text"))
                or (args["condition"] != "text" and (not args.get("selector") or "text" in args))):
            raise ValueError("Wait for a selector to be visible or hidden, or for literal text.")
        target = self.targets.get(args["tab_ref"], scope)
        if target is None or target.browser != browser:
            return self.fail(browser, "target_changed", reason="tab_ref_not_held")
        payload = {"ref": target.tab.ref, "expected_url": target.tab.url, "kind": action}
        payload.update({"elementRef" if key == "element_ref" else key: args[key]
                        for key in PAGE_FIELDS[action] if key in args})
        if action == "scroll":
            payload.setdefault("direction", "by")
        deadline = self.service.clock() + args.get("timeout_ms", 8000) / 1000
        timeout = min(REQUEST_TIMEOUT, args["timeout_ms"] / 1000) if args.get("timeout_ms", 0) else REQUEST_TIMEOUT
        while True:
            reply = self.service.request(browser, "page", payload, timeout)
            status = reply["status"]
            if status == "ok":
                if reply.get("final_url") != target.tab.url:
                    return self.fail(browser, "action_unconfirmed" if action in PAGE_WRITES else "target_changed",
                                     reason="final_url_differs")
                fields = ("title", "ready_state", "challenge", "text", "links", "html", "elements", "truncated",
                          "next_offset", "matched", "performed", "action")
                scroll = reply.get("scroll")
                details = {}
                if (action == "scroll" and isinstance(scroll, dict) and set(scroll) == {"before", "after", "moved", "visibility"}
                        and all(value is None or (type(value) in (int, float) and -1e9 <= value <= 1e9)
                                for value in (scroll["before"], scroll["after"]))
                        and scroll["visibility"] in ("visible", "hidden", "unknown")):
                    before, after = scroll["before"], scroll["after"]
                    moved = None if before is None or after is None else before != after
                    details["scroll"] = dict(scroll, moved=moved)
                return result("ok", browser, final_url=target.tab.url,
                              **{key: reply[key] for key in fields if key in reply}, **details)
            remaining = deadline - self.service.clock()
            if action != "wait" or status not in ("content_not_ready", "page_loading") or remaining <= 0:
                return self.failed_reply(browser, reply, write=action in PAGE_WRITES)
            self.service.sleep(min(0.25, remaining))
            remaining = deadline - self.service.clock()
            if remaining <= 0:
                return self.fail(browser, status)
            timeout = min(REQUEST_TIMEOUT, remaining)
