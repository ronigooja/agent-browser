import os
import unittest
from unittest.mock import patch

os.environ["AGENT_BROWSER_CONFIG"] = "/nonexistent/agent-browser-test-config.json"

from browser_operations import BrowserOperations
from browser_service import INFERRED_OPEN_NOTE, REQUEST_TIMEOUT, UNCONFIRMED_OPEN_ADVICE, BrowserService


URL = "https://example.com/list"
NEXT = "https://example.com/detail"
TAB = {"ref": "instance:42", "title": "List", "url": URL, "active": False, "window_id": 1}


class Backend:
    def __init__(self):
        self.calls = []
        self.replies = {"list": {"status": "ok", "tabs": [TAB]}, "find": {"status": "ok", "tabs": [TAB]},
                        "status": {"status": "ok"}, "page": {"status": "ok", "final_url": URL}}

    def request(self, operation, payload, timeout):
        self.calls.append((operation, payload))
        reply = self.replies[operation]
        return reply.pop(0) if isinstance(reply, list) else reply


class ReconcileBackend(Backend):
    def find_after_unconfirmed_open(self, payload, timeout):
        self.calls.append(("reconcile_find", payload))
        self.reconcile_timeout = timeout
        return self.replies["reconcile_find"]


class BrowserOperationTest(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()
        self.other = Backend()
        self.scope = object()
        self.service = BrowserService({"chrome": self.backend, "safari": self.other})
        self.ops = BrowserOperations(self.service)

    def tabs(self, action, **fields):
        return self.ops.tabs(dict(action=action, browser="chrome", **fields), self.scope)

    def page(self, action, ref, **fields):
        return self.ops.page(dict(action=action, browser="chrome", tab_ref=ref, **fields), self.scope)

    def candidate(self):
        row = self.tabs("list")["tabs"][0]
        self.assertNotIn("tab_ref", row)
        self.assertNotIn("ref", row)
        return row["candidate_token"]

    def target(self):
        return self.tabs("confirm", candidate_token=self.candidate())["tab_ref"]

    def test_scope_and_confirm(self):
        candidate = self.candidate()
        self.assertEqual(self.page("fill", candidate, selector="input", text="Test")["status"], "target_changed")
        self.assertEqual(self.ops.tabs(dict(browser="chrome", action="confirm", candidate_token=candidate),
                                       object())["status"], "target_changed")
        target = self.tabs("confirm", candidate_token=candidate)["tab_ref"]
        self.assertEqual(self.tabs("confirm", candidate_token=candidate)["status"], "target_changed")
        self.assertEqual(self.page("snapshot", target)["status"], "ok")
        self.assertEqual(self.backend.calls[-1], ("page", {"kind": "snapshot", "ref": TAB["ref"], "expected_url": URL}))
        self.assertEqual(self.other.calls, [])

    def test_confirm_checks_exact_target_again(self):
        candidate = self.candidate()
        self.backend.replies["find"]["tabs"] = [dict(TAB, url=URL + "?q=1")]
        self.assertEqual(self.tabs("confirm", candidate_token=candidate)["status"], "target_changed")

    def test_open_owns_only_created_background_tabs(self):
        reused = self.tabs("open_background", url=URL)
        self.assertIn("candidate_token", reused)
        self.assertNotIn("cleanup_token", reused)
        self.assertNotIn("tab_ref", reused)
        self.assertEqual([action for action, _ in self.backend.calls], ["status", "find"])
        self.backend.replies["find"]["tabs"] = []
        self.backend.replies["window_snapshot"] = {"status": "ok", "can_create_window": False,
                                                    "windows": [{"ref": "window", "focused": True, "ready": True}]}
        self.backend.replies["open"] = {"status": "ok", "tab": TAB, "created": True, "ownership": "fake"}
        created = self.tabs("open_background", url=URL)
        self.assertEqual(self.backend.calls[-1], ("open", {"url": URL, "window_ref": "window"}))
        self.assertIn("tab_ref", created)
        self.assertIn("cleanup_token", created)
        self.backend.replies["close"] = {"status": "closed"}
        self.assertEqual(self.service.cleanup({"cleanup_token": created["cleanup_token"]}, self.scope)["status"], "closed")

    def test_chrome_unconfirmed_background_open_reconciles_like_read_page(self):
        old = dict(TAB, ref="known:tab", url=URL + "?old")
        for name, after in (
            ("one", {"status": "ok", "tabs": [dict(old, url=URL), TAB]}),
            ("known only", {"status": "ok", "tabs": [dict(old, url=URL)]}),
            ("ambiguous", {"status": "ok", "tabs": [TAB, dict(TAB, ref="other:tab")]}),
            ("disconnected", {"status": "disconnected"}),
        ):
            with self.subTest(name=name):
                self.backend.calls.clear()
                self.backend.replies.update({
                    "find": [{"status": "ok", "tabs": [old]}, after],
                    "window_snapshot": {"status": "ok", "can_create_window": True, "windows": []},
                    "open": {"status": "open_unconfirmed"},
                })
                output = self.tabs("open_background", url=URL)
                self.assertEqual([op for op, _ in self.backend.calls], ["status", "find", "window_snapshot", "open", "find"])
                self.assertNotIn("cleanup_token", output)
                if name == "one":
                    self.assertEqual((output["status"], output["tab_disposition"], output["url"]), ("ok", "created", URL))
                    self.assertIn("not replayed", output["cleanup_note"])
                    self.assertEqual(self.page("info", output["tab_ref"])["status"], "ok")
                    self.assertEqual(self.backend.calls[-1][1]["ref"], TAB["ref"])
                else:
                    self.assertEqual(output["status"], "open_unconfirmed")
                    self.assertIn("instead of retrying", output["message"])
                    self.assertNotIn("tab_ref", output)

    def test_chrome_unconfirmed_foreground_open_uses_one_bounded_find_without_replay(self):
        other = dict(TAB, ref="other:tab")
        wrong = dict(TAB, ref="wrong:tab", url=URL + "?extra=1")
        private = dict(TAB, ref="private:tab", private=True)
        empty = {"status": "ok", "tabs": []}
        for name, before, after in (
            ("one new", empty, {"status": "ok", "tabs": [TAB, wrong, private]}),
            ("one new alongside known", {"status": "ok", "tabs": [other]}, {"status": "ok", "tabs": [other, TAB]}),
            ("zero new", empty, {"status": "ok", "tabs": [wrong, private]}),
            ("two new", empty, {"status": "ok", "tabs": [TAB, other]}),
            ("known only", {"status": "ok", "tabs": [TAB]}, {"status": "ok", "tabs": [TAB]}),
            ("post-open find failure", empty, {"status": "timeout"}),
            ("post-open malformed snapshot", empty, {"status": "ok", "tabs": [TAB, TAB]}),
            ("pre-open find failure", {"status": "timeout"}, {"status": "ok", "tabs": [TAB]}),
            ("pre-open truncated snapshot", dict(empty, truncated=True), {"status": "ok", "tabs": [TAB]}),
        ):
            with self.subTest(name=name):
                backend = ReconcileBackend()
                self.service.backends["chrome"] = backend
                backend.replies.update(find=before, front_open={"status": "open_unconfirmed"}, reconcile_find=after)
                output = self.tabs("open_foreground", url=URL)
                self.assertEqual(backend.calls, [("status", {}), ("find", {"url": URL}),
                                                 ("front_open", {"url": URL}), ("reconcile_find", {"url": URL})])
                self.assertEqual(backend.reconcile_timeout, REQUEST_TIMEOUT)
                self.assertNotIn("cleanup_token", output)
                self.assertNotIn("candidate_token", output)
                if name.startswith("one new"):
                    self.assertEqual((output["status"], output["tab_disposition"], output["url"], output["title"]),
                                     ("ok", "created", URL, TAB["title"]))
                    self.assertEqual(output["message"], INFERRED_OPEN_NOTE)
                    self.assertEqual(self.page("info", output["tab_ref"])["status"], "ok")
                    self.assertEqual(backend.calls[-1][1]["ref"], TAB["ref"])
                else:
                    self.assertEqual(output["status"], "action_unconfirmed")
                    self.assertTrue(output["message"].endswith(UNCONFIRMED_OPEN_ADVICE))
                    self.assertNotIn("tab_ref", output)

    def test_safari_unconfirmed_opens_are_not_reconciled(self):
        self.other.replies["front_open"] = {"status": "open_unconfirmed"}
        args = dict(browser="safari", action="open_foreground", url=URL)
        self.assertEqual(self.ops.tabs(args, self.scope), {
            "status": "action_unconfirmed", "browser": "safari",
            "message": "The browser could not confirm the action. Inspect the intended tab before retrying.",
        })
        self.assertEqual([op for op, _ in self.other.calls], ["status", "front_open"])
        self.other.calls.clear()
        self.other.replies.update({"find": {"status": "ok", "tabs": []}, "open": {"status": "open_unconfirmed"},
                                   "window_snapshot": {"status": "ok", "can_create_window": False,
                                                       "windows": [{"ref": "window", "focused": True, "ready": True}]}})
        output = self.ops.tabs(dict(browser="safari", action="open_background", url=URL), self.scope)
        self.assertEqual(output["status"], "action_unconfirmed")
        self.assertEqual([op for op, _ in self.other.calls], ["status", "find", "window_snapshot", "open"])

    def test_approved_mutations_and_ambiguous_result_not_retried(self):
        ref = self.target()
        before = len(self.backend.calls)
        self.backend.replies["page"] = {"status": "timeout"}
        self.assertEqual(self.page("fill", ref, element_ref="element", text="Test")["status"], "action_unconfirmed")
        self.assertEqual(len(self.backend.calls), before + 1)
        self.assertEqual(self.backend.calls[-1][1]["elementRef"], "element")

    def test_chrome_foreground_open_allows_wake(self):
        self.backend.replies["front_open"] = {"status": "ok", "tab": TAB, "created": True}
        with patch.object(self.service, "background_status", wraps=self.service.background_status) as status:
            self.assertEqual(self.tabs("open_foreground", url=URL)["status"], "ok")
        status.assert_called_once_with("chrome", allow_wake=True)

    def test_safari_foreground_open_with_no_window_opens_personal_then_activates_once(self):
        opened = {"status": "ok", "created": True, "personal_verified": True, "focus": "restored",
                  "tab": dict(TAB, ref="safari:1", url=URL, active=True)}
        self.other.replies.update({"front_open": {"status": "no_regular_window"},
                                   "window_snapshot": {"status": "ok", "windows": []},
                                   "personal_open_target_restore": opened,
                                   "tab": {"status": "ok", "tab": dict(opened["tab"])}})
        output = self.ops.tabs(dict(browser="safari", action="open_foreground", url=URL), self.scope)
        self.assertEqual((output["status"], output["tab_disposition"]), ("ok", "created"))
        self.assertNotIn("cleanup_token", output)
        self.assertEqual([name for name, _ in self.other.calls if name in ("front_open", "tab", "personal_open_target_restore")],
                         ["front_open", "personal_open_target_restore", "tab"])
        self.assertEqual(self.other.calls[-1][1]["kind"], "activate")

    def test_safari_foreground_open_with_no_window_stops_when_activation_unconfirmed(self):
        opened = {"status": "ok", "created": True, "personal_verified": True, "focus": "restored",
                  "tab": dict(TAB, ref="safari:1", url=URL, active=True)}
        self.other.replies.update({"front_open": {"status": "no_regular_window"},
                                   "personal_open_target_restore": opened,
                                   "tab": {"status": "action_unconfirmed", "reason": "safari_not_frontmost"}})
        output = self.ops.tabs(dict(browser="safari", action="open_foreground", url=URL), self.scope)
        self.assertEqual((output["status"], output["reason"]), ("action_unconfirmed", "safari_not_frontmost"))
        self.assertEqual([name for name, _ in self.other.calls if name == "tab"], ["tab"])

    def test_target_changed_names_the_python_side_cause(self):
        stranger = "a" * 12
        self.assertEqual(self.page("snapshot", stranger)["reason"], "tab_ref_not_held")
        self.assertEqual(self.tabs("activate", tab_ref=stranger)["reason"], "tab_ref_not_held")
        ref = self.target()
        self.backend.replies["page"] = {"status": "ok", "final_url": URL + "?other"}
        self.assertEqual(self.page("snapshot", ref)["reason"], "final_url_differs")

    def test_target_changed_reports_only_allowlisted_reason(self):
        ref = self.target()
        for reason, expected in (("navigation_during_pin", True), ("https://secret.example/", False), (7, False)):
            with self.subTest(reason=reason):
                self.backend.replies["page"] = {"status": "target_changed", "reason": reason}
                output = self.page("snapshot", ref)
                self.assertEqual(output["status"], "target_changed")
                self.assertEqual(output.get("reason") == reason, expected)
                self.assertNotIn("secret", str(output))

    def test_unconfirmed_write_reports_only_allowlisted_reason(self):
        ref = self.target()
        for reason, expected in (("after_focus_window_not_focused", True), ("safari_not_frontmost", True),
                                 ("https://secret.example/", False), (7, False)):
            with self.subTest(reason=reason):
                self.other.replies["tab"] = {"status": "action_unconfirmed", "reason": reason}
                candidate = self.ops.tabs(dict(browser="safari", action="list"), self.scope)["tabs"][0]["candidate_token"]
                safari_ref = self.ops.tabs(dict(browser="safari", action="confirm", candidate_token=candidate),
                                           self.scope)["tab_ref"]
                output = self.ops.tabs(dict(browser="safari", action="activate", tab_ref=safari_ref), self.scope)
                self.assertEqual(output["status"], "action_unconfirmed")
                self.assertEqual(output.get("reason") == reason, expected)
                self.assertNotIn("secret", str(output))

    def test_page_click_press_submit_dispatch_without_approval(self):
        for browser, backend in (("chrome", self.backend), ("safari", self.other)):
            candidate = self.ops.tabs(dict(browser=browser, action="list"), self.scope)["tabs"][0]["candidate_token"]
            ref = self.ops.tabs(dict(browser=browser, action="confirm", candidate_token=candidate), self.scope)["tab_ref"]
            for action, fields in (("submit", {"selector": "form"}), ("click", {"element_ref": "button"}),
                                   ("press", {"key": "Enter"}),
                                   ("fill", {"selector": "input", "text": "Test"}),
                                   ("select", {"selector": "select", "value": "Large"})):
                with self.subTest(browser=browser, action=action):
                    args = dict(browser=browser, tab_ref=ref, action=action, **fields)
                    self.assertEqual(self.ops.page(args, self.scope)["status"], "ok")
                    sent = {("elementRef" if k == "element_ref" else k): v for k, v in fields.items()}
                    self.assertEqual(backend.calls[-1], ("page", dict(ref=TAB["ref"], expected_url=URL, kind=action, **sent)))

    def test_background_js_only_dispatches_explicitly_approved_safari_source(self):
        args = {"browser": "safari", "source": "return (await browser.windows.getAll()).length;", "approved": True}
        self.assertEqual(self.ops.run_background_js(dict(args, browser="chrome"))["status"], "javascript_unavailable")
        self.assertEqual((self.backend.calls, self.other.calls), ([], []))
        self.other.replies["run_background_js"] = {"status": "ok", "value": 1}
        args["approved"] = True
        self.assertEqual(self.ops.run_background_js(args), {"status": "ok", "browser": "safari", "value": 1})
        self.assertEqual(self.other.calls, [("run_background_js", {"source": args["source"]})])
        self.other.replies["run_background_js"] = {"status": "timeout"}
        self.assertEqual(self.ops.run_background_js(args)["status"], "action_unconfirmed")
        self.assertEqual(len(self.other.calls), 2)

    def test_navigation_rotates_reference_and_checks_destination(self):
        ref = self.target()
        self.backend.replies["tab"] = {"status": "ok", "tab": dict(TAB, url=NEXT)}
        new = self.tabs("navigate", url=NEXT, tab_ref=ref)["tab_ref"]
        self.assertNotEqual(ref, new)
        self.assertEqual(self.page("info", ref)["status"], "target_changed")
        self.backend.replies["page"] = {"status": "ok", "final_url": NEXT}
        self.assertEqual(self.page("info", new)["status"], "ok")

    def test_invalid_fields_never_reach_browser(self):
        ref = self.target()
        before = len(self.backend.calls)
        for action, fields in (("scroll", {"direction": "by"}), ("fill", {"selector": "input", "element_ref": "x", "text": "Test"}),
                               ("wait", {"condition": "invalid"}), ("eval", {"text": "1 + 1"})):
            with self.assertRaises(ValueError):
                self.page(action, ref, **fields)
        self.assertEqual(len(self.backend.calls), before)

    def test_scroll_returns_only_bounded_measurements_for_scroll_actions(self):
        ref = self.target()
        scroll = {"before": 0, "after": 120.5, "moved": False, "visibility": "hidden"}
        self.backend.replies["page"]["scroll"] = scroll
        self.assertEqual(self.page("scroll", ref, direction="bottom")["scroll"], dict(scroll, moved=True))
        self.assertNotIn("scroll", self.page("info", ref))
        for invalid in (dict(scroll, after=float("nan")), dict(scroll, before=True), dict(scroll, visibility="other"),
                        dict(scroll, extra="ignored")):
            self.backend.replies["page"]["scroll"] = invalid
            self.assertNotIn("scroll", self.page("scroll", ref, direction="bottom"))

    def test_cross_origin_navigation_requires_reconfirmation(self):
        ref = self.target()
        destination = "https://other.example/detail"
        self.backend.replies["tab"] = {"status": "ok", "tab": dict(TAB, url=destination)}
        result = self.tabs("navigate", url=destination, tab_ref=ref)
        self.assertEqual(result["status"], "ok")
        self.assertNotIn("tab_ref", result)
        self.assertEqual(self.page("info", ref)["status"], "target_changed")

    def test_update_requirement_is_preserved_for_page_operations(self):
        ref = self.target()
        self.backend.replies["page"] = {"status": "disconnected", "update_required": True}
        self.assertTrue(self.page("snapshot", ref)["update_required"])

    def test_capture_is_bound_and_returns_an_image_not_a_data_url(self):
        ref = self.target()
        self.backend.replies["capture"] = {"status": "capture_permission_required"}
        result, image = self.ops.capture(dict(browser="chrome", tab_ref=ref), self.scope)
        self.assertEqual(result["status"], "capture_permission_required")
        self.assertIsNone(image)
        safari = dict(browser="safari")
        candidate = self.ops.tabs(dict(safari, action="list"), self.scope)["tabs"][0]["candidate_token"]
        ref = self.ops.tabs(dict(safari, action="confirm", candidate_token=candidate), self.scope)["tab_ref"]
        data = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9ZkAAAAASUVORK5CYII="
        self.other.replies["capture"] = {"status": "ok", "final_url": URL, "image": "data:image/png;base64," + data}
        result, image = self.ops.capture(dict(safari, tab_ref=ref), self.scope)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(image, {"type": "image", "mimeType": "image/png", "data": data})
        self.other.replies["capture"]["crop"] = dict(x=0, y=0, width=1, height=1, viewport_width=1, viewport_height=1)
        with patch("browser_operations.crop_png", side_effect=lambda png, geometry: png) as crop:
            self.assertEqual(self.ops.capture(dict(safari, tab_ref=ref, selector="article"), self.scope)[0]["status"], "ok")
            self.assertEqual(self.other.calls[-1][1]["selector"], "article")
            self.assertEqual(crop.call_args.args[1], self.other.replies["capture"]["crop"])
        self.other.replies["capture"]["final_url"] = NEXT
        self.assertEqual(self.ops.capture(dict(safari, tab_ref=ref), self.scope)[0]["status"], "target_changed")
