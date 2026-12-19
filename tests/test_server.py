from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path

# Keep tests independent of a locally configured AI model.
os.environ["AGENT_BROWSER_CONFIG"] = "/nonexistent/agent-browser-test-config.json"
from queue import Queue
import sys
import tempfile
from threading import Barrier, Event, Thread
import time
import unittest
from unittest.mock import patch

from browser_backends import ChromeBackend, default_backends
from browser_policy import sanitized_url, url_key, url_mismatch
from browser_service import BrowserService, Tab, BLOCKERS, CONTENT_TIMEOUT, MAX_ADDRESS_HOPS
from server import MESSAGE_LIMIT, Server, serve


URL = "https://example.com/page?q=1&q=1#fragment"
ADDED = "https://example.com/page?q=1&q=1&extra=private#fragment"


def tab(ref="browser-instance:tab", url=URL, title="Example"):
    return {"ref": ref, "url": url, "title": title}


def window(ref="regular-window", *, focused=False, ready=True):
    return {"ref": ref, "focused": focused, "ready": ready}


def snapshot(*windows, can_create_window=False, **fields):
    return {"status": "ok", "windows": list(windows), "can_create_window": can_create_window, **fields}


class Fake:
    def __init__(self):
        self.calls = []
        self.state = "ok"
        self.update_required = False
        self.wake_state = "disconnected"
        self.tabs = [tab()]
        self.find_replies = []
        self.pages = []
        self.window_snapshot = snapshot(window())
        self.opened = None
        self.closed = "closed"
        self.profile_map = {"Default": "Work"}
        self.install_calls = []

    def request(self, operation, payload, timeout):
        self.calls.append((operation, dict(payload), timeout))
        if operation == "status":
            return {"status": self.state, **({"update_required": True} if self.update_required else {})}
        if operation == "wake":
            return {"status": self.wake_state}
        if operation == "uninstall":
            return {"status": "uninstall_unverified"}
        if operation in ("find", "list"):
            if operation == "find" and self.find_replies:
                return self.find_replies.pop(0)
            return {"status": "ok", "tabs": self.tabs}
        if operation == "window_snapshot":
            return self.window_snapshot
        if operation == "open":
            if self.opened["status"] == "ok":
                self.tabs = [self.opened["tab"]]
            return self.opened
        if operation == "read":
            return self.pages.pop(0) if self.pages else {
                "status": "ok", "text": "Visible page text", "final_url": payload["expected_url"]}
        if operation == "close":
            return {"status": self.closed}
        if operation == "qualify_window":
            return {"status": getattr(self, "qualification_status", "candidate_observed"), "cleanup_token": "not-a-grant",
                    **getattr(self, "qualification_fields", {})}
        if operation == "qualify_window_diagnose":
            return {"status": "qualification_blocked", "reason": getattr(self, "diagnostic_reason", "accessibility_query_failed")}
        if operation == "front_open_restore":
            return getattr(self, "front_restore_reply", {"status": "safari_window_candidate", "focus": "restored", "ref": "private"})
        if operation == "personal_open_target_restore":
            return self.personal_restore_reply
        if operation == "tab":
            return self.tab_reply
        if operation == "page":
            return {"status": "ok", "final_url": payload["expected_url"]}
        raise AssertionError(operation)

    def profiles(self):
        return self.profile_map.copy()

    def install(self, profile):
        self.install_calls.append(profile)
        self.state = "pending"

    def loading_instructions(self):
        return "Use Load unpacked. Select the entire folder."

    def created(self, url=URL, ownership="opaque-proof"):
        self.tabs = []
        self.opened = {"status": "ok", "created": True, "tab": tab(url=url), "ownership": ownership}


def calls_of(backend):
    """Operations with consecutive identical reads collapsed: a created page is re-read until its text settles."""
    calls = []
    for op, data, _ in backend.calls:
        if not (calls and calls[-1] == (op, data) and op == "read"):
            calls.append((op, data))
    return calls


class Clock:
    now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.chrome, self.safari, self.clock = Fake(), Fake(), Clock()
        self.service = BrowserService({"chrome": self.chrome, "safari": self.safari}, self.clock, self.clock.sleep)
        self.server = self.start()

    def start(self, protocol="2025-06-18"):
        server = Server(self.service)
        response = server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": protocol}})
        self.assertEqual(response["result"]["protocolVersion"], protocol)
        self.assertIsNone(server.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        return server

    def call(self, name, args, owner="test-session", server=None):
        server = server if server is not None else self.server
        params = {"name": name, "arguments": args}
        if owner is not None:
            params["_meta"] = {"ai.opencode/sessionID": owner}
        response = server.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params})
        self.assertNotIn("error", response, response)
        value = response["result"]
        answer = json.loads(value["content"][0]["text"])
        if "structuredContent" in value:
            self.assertEqual(value["structuredContent"], answer)
        return answer

    def read(self, browser="chrome", url=URL, owner="test-session", server=None, **args):
        if browser is not None:
            args["browser"] = browser
        return self.call("read_page", {"url": url, **args}, owner, server)

    def setup(self, action, browser="chrome", owner="test-session", **args):
        return self.call("setup_extension", {"action": action, "browser": browser, **args}, owner)

    def test_created_read_tab_ref_is_scoped_and_distinct_from_cleanup(self):
        self.chrome.created()
        answer = self.read()
        self.assertEqual(answer["status"], "ok")
        ref, cleanup = answer["tab_ref"], answer["cleanup_token"]
        self.assertNotEqual(ref, cleanup)
        self.assertEqual(self.call("browser_page", {"browser": "chrome", "action": "info", "tab_ref": ref})["status"], "ok")
        self.chrome.tab_reply = {"status": "ok"}
        args = {"browser": "chrome", "action": "close", "tab_ref": ref}
        self.assertEqual(self.call("browser_tabs", args, owner="other")["status"], "target_changed")
        self.assertEqual(self.call("cleanup_tab", {"cleanup_token": ref})["status"], "cleanup_unavailable")
        self.assertEqual(self.call("browser_tabs", dict(args, tab_ref=cleanup))["status"], "target_changed")
        self.assertEqual(self.call("browser_tabs", args)["status"], "ok")

    def test_created_read_retry_has_ref_but_reused_read_does_not(self):
        self.assertNotIn("tab_ref", self.read())
        self.chrome.created()
        self.chrome.pages = [{"status": "verification_required", "final_url": URL}]
        answer = self.read()
        self.assertEqual(answer["status"], "verification_required")
        self.assertIn("tab_ref", answer)
        self.assertIn("resume_token", answer)
        self.assertNotIn("tab_ref", self.read(resume_token=answer["resume_token"]))

    def test_list_candidate_session_read_revalidates_safari_tab(self):
        for private in (False, True):
            with self.subTest(private=private):
                self.safari.tabs = [dict(tab(), private=private)]
                listed = self.call("browser_tabs", {"browser": "safari", "action": "list"})
                token = listed["tabs"][0]["candidate_token"]
                self.safari.calls.clear()
                answer = self.read(browser="safari", mode="session_tab", candidate_token=token)
                self.assertEqual(answer["status"], "ok")
                self.assertEqual(self.safari.calls[1][0:2], ("find", {"url": URL, "include_private": True}))
                self.safari.tabs = [dict(tab(url=ADDED), private=private)]
                answer = self.read(browser="safari", mode="session_tab", candidate_token=token)
                self.assertEqual(answer["status"], "target_changed")
                self.safari.tabs = [dict(tab(), private=not private)]
                answer = self.read(browser="safari", mode="session_tab", candidate_token=token)
                self.assertEqual(answer["mismatch_reason"], "candidate_url_changed")
                self.safari.tabs = [dict(tab(), private=private)]
                answer = self.read(browser="safari", url=ADDED, mode="session_tab", candidate_token=token)
                self.assertEqual(answer["status"], "target_changed")

    def test_list_candidate_scope_browser_expiry_and_unknown(self):
        listed = self.call("browser_tabs", {"browser": "safari", "action": "list"})
        token = listed["tabs"][0]["candidate_token"]
        for kwargs in ({"browser": "chrome"}, {"browser": "safari", "owner": "other"}):
            with self.subTest(kwargs=kwargs):
                answer = self.read(mode="session_tab", candidate_token=token, **kwargs)
                self.assertEqual(answer["mismatch_reason"], "candidate_unavailable")
                self.assertIn("unknown, expired", answer["message"])
        self.clock.now += 301
        for candidate in (token, "a" * 12):
            answer = self.read(browser="safari", mode="session_tab", candidate_token=candidate)
            self.assertEqual(answer["mismatch_reason"], "candidate_unavailable")
            self.assertIn("unknown, expired", answer["message"])

    def test_existing_tab_never_reads_private_listed_tab(self):
        self.safari.tabs = [dict(tab(), private=True)]
        answer = self.read(browser="safari", mode="existing_tab")
        self.assertEqual(answer["status"], "open_tab_required")
        self.assertNotIn("read", [call[0] for call in self.safari.calls])

    def test_unconfirmed_chrome_open_reads_a_single_new_exact_match_without_ownership(self):
        self.chrome.tabs = []
        self.chrome.opened = {"status": "open_unconfirmed"}
        self.chrome.find_replies = [{"status": "ok", "tabs": rows} for rows in ([], [tab()])]
        answer = self.read()
        self.assertEqual((answer["status"], answer["tab_disposition"], answer["text"]),
                         ("ok", "created", "Visible page text"))
        self.assertIn("not replayed", answer["cleanup_note"])
        self.assertIn("No cleanup token", answer["cleanup_note"])
        self.assertNotIn("cleanup_token", answer)
        self.assertNotIn("resume_token", answer)
        self.assertEqual([op for op, _, _ in self.chrome.calls], ["status", "find", "window_snapshot", "open", "find", "read"])
        self.assertEqual(self.chrome.calls[-1][1], {"ref": tab()["ref"], "expected_url": URL})

    def test_unconfirmed_chrome_open_without_unique_new_exact_match_stays_unconfirmed(self):
        old = tab(url="https://example.com/page?q=2#fragment")
        for name, before, after in (
            ("empty", [], {"status": "ok", "tabs": []}),
            ("two", [], {"status": "ok", "tabs": [tab(), tab(ref="another:tab")]}),
            ("known ref now at exact URL", [old], {"status": "ok", "tabs": [tab()]}),
            ("disconnected", [], {"status": "disconnected"}),
            ("added query", [], {"status": "ok", "tabs": [tab(url=ADDED)]}),
            ("private", [], {"status": "ok", "tabs": [dict(tab(), private=True)]}),
            ("malformed", [], {"status": "ok", "tabs": [tab(ref="")]}),
            ("truncated", [], {"status": "ok", "tabs": [tab()], "truncated": True}),
        ):
            with self.subTest(name=name):
                self.chrome.calls.clear()
                self.chrome.opened = {"status": "open_unconfirmed"}
                self.chrome.find_replies = [{"status": "ok", "tabs": before}, after]
                answer = self.read(url_policy="allow_added_query")
                self.assertEqual(answer["status"], "open_unconfirmed")
                self.assertIn("instead of retrying", answer["message"])
                self.assertEqual([op for op, _, _ in self.chrome.calls], ["status", "find", "window_snapshot", "open", "find"])

    def test_reconciled_chrome_open_read_rejects_a_changed_document_even_with_added_query_policy(self):
        for page in ({"final_url": ADDED, "redirected": True},
                     {"read_guard": "tab_state_changed", "navigation_events": ["onBeforeNavigate", "onCommitted"]}):
            with self.subTest(page=page):
                self.chrome.calls.clear()
                self.chrome.opened = {"status": "open_unconfirmed"}
                self.chrome.find_replies = [{"status": "ok", "tabs": rows} for rows in ([], [tab()])]
                self.chrome.pages = [{"status": "target_changed", **page}]
                answer = self.read(url_policy="allow_added_query")
                self.assertEqual(answer["status"], "target_changed")
                self.assertIn("cleanup_note", answer)
                self.assertNotIn("cleanup_token", answer)
                self.assertNotIn("resume_token", answer)
                self.assertEqual([op for op, _, _ in self.chrome.calls], ["status", "find", "window_snapshot", "open", "find", "read"])

    def test_safari_unconfirmed_open_is_not_reconciled(self):
        self.safari.tabs = []
        self.safari.opened = {"status": "open_unconfirmed"}
        answer = self.read("safari")
        self.assertEqual(answer, {"status": "open_unconfirmed", "browser": "safari", "message": BLOCKERS["open_unconfirmed"]})
        self.assertEqual([op for op, _, _ in self.safari.calls], ["status", "find", "window_snapshot", "open"])

    def test_created_chrome_initial_navigation_retry(self):
        changed = {"status": "target_changed", "read_guard": "tab_state_changed",
                   "navigation_events": ["onBeforeNavigate", "onCommitted"]}
        self.chrome.created()
        self.chrome.opened["redirect_tracking"] = True
        self.chrome.pages = [changed, {"status": "ok", "text": "Ready", "final_url": URL}]
        answer = self.read(wait_for_selector="main")
        self.assertEqual(answer["status"], "ok")
        reads = [payload for op, payload, _ in self.chrome.calls if op == "read"]
        self.assertEqual(len(reads), 2)
        self.assertEqual(reads[0], reads[1])
        self.assertTrue(reads[0]["follow_redirects"])
        self.assertEqual(sum(op == "find" for op, _, _ in self.chrome.calls), 1)
        self.assertEqual(self.clock.now, 100.25)

    def test_initial_navigation_retry_is_narrow_and_one_shot(self):
        changed = {"status": "target_changed", "read_guard": "tab_state_changed",
                   "navigation_events": ["onBeforeNavigate", "onCommitted"]}
        cases = [
            ("second occurrence", "chrome", True, False, True, [changed, changed], 2),
            ("guard", "chrome", True, False, True, [{**changed, "read_guard": "other"}], 1),
            ("events", "chrome", True, False, True,
             [{**changed, "navigation_events": ["onBeforeNavigate", "onCommitted", "onCompleted"]}], 1),
            ("final URL", "chrome", True, False, True, [{**changed, "final_url": URL}], 1),
            ("document URL", "chrome", True, False, True, [{**changed, "document_url": URL}], 1),
            ("Safari", "safari", True, False, True, [changed], 1),
            ("confirmed", "chrome", True, True, True, [changed], 1),
            ("prior successful read", "chrome", True, False, True,
             [{"status": "ok", "text": "Loading", "final_url": URL}, changed], 2),
        ]
        for name, browser, created, confirmed, tracking, pages, count in cases:
            with self.subTest(name=name):
                backend, clock = Fake(), Clock()
                backend.pages = list(pages)
                service = BrowserService({browser: backend}, clock, clock.sleep)
                answer = service.read_tab({}, browser, URL, URL, "exact", Tab.from_reply(tab()),
                                          created, confirmed, tracking)
                self.assertEqual(answer["status"], "target_changed")
                self.assertEqual([op for op, _, _ in backend.calls], ["read"] * count)

    def test_initial_navigation_retry_skipped_after_deadline(self):
        changed = {"status": "target_changed", "read_guard": "tab_state_changed",
                   "navigation_events": ["onBeforeNavigate", "onCommitted"]}
        backend, clock = Fake(), Clock()
        backend.pages = [changed]
        request = backend.request

        def delayed_request(operation, payload, timeout):
            clock.now += CONTENT_TIMEOUT
            return request(operation, payload, timeout)

        backend.request = delayed_request
        service = BrowserService({"chrome": backend}, clock, clock.sleep)
        answer = service.read_tab({}, "chrome", URL, URL, "exact", Tab.from_reply(tab()), True, False, True)
        self.assertEqual(answer["status"], "target_changed")
        self.assertEqual([op for op, _, _ in backend.calls], ["read"])

    def test_public_reuse_and_browser_required(self):
        self.assertEqual(self.read(browser=None)["status"], "browser_required")
        self.assertEqual(self.chrome.calls, [])
        output = self.read()
        self.assertEqual(output["text"], "Visible page text")
        self.assertNotIn("cleanup_token", output)
        self.assertEqual([call[0] for call in self.chrome.calls], ["status", "find", "read"])
        self.assertEqual(self.safari.calls, [])

    def test_public_discovery_resolves_url_policy_before_considering_a_window(self):
        self.chrome.tabs = [tab(url=ADDED)]
        output = self.read()
        self.assertEqual((output["status"], output["mismatch_reason"]), ("target_changed", "query_added"))
        self.assertEqual([call[0] for call in self.chrome.calls], ["status", "find"])
        self.chrome.calls.clear()
        self.assertEqual(self.read(url_policy="allow_added_query")["final_url"], ADDED)
        self.assertEqual([call[0] for call in self.chrome.calls], ["status", "find", "read"])
        self.chrome.calls.clear()
        self.chrome.tabs.append(tab("another", url=ADDED))
        self.assertEqual(self.read(url_policy="allow_added_query")["status"], "tab_ambiguous")
        self.assertEqual([call[0] for call in self.chrome.calls], ["status", "find"])

    def test_background_selects_window_in_python(self):
        cases = (
            ("safari", snapshot(window("x" * 128)), "x" * 128),
            ("chrome", snapshot(window("sole")), "sole"),
            ("safari", snapshot(window("other"), window("focused", focused=True), last_focused_ref="other"), "focused"),
            ("chrome", snapshot(window("other"), window("focused", focused=True), last_focused_ref="other"), "focused"),
            ("chrome", snapshot(window("other"), window("last"), last_focused_ref="last"), "last"),
            ("chrome", snapshot(window("other", focused=True), window("last", focused=True), last_focused_ref="last"), "last"),
            ("chrome", snapshot(can_create_window=True), None),
        )
        for browser, windows, expected in cases:
            with self.subTest(browser=browser, windows=windows):
                backend = getattr(self, browser)
                backend.calls.clear()
                backend.created()
                backend.window_snapshot = windows
                output = self.read(browser)
                self.assertEqual((output["status"], output["tab_disposition"]), ("ok", "created"))
                self.assertEqual(calls_of(backend), [
                    ("status", {}), ("find", {"url": URL}), ("window_snapshot", {}),
                    ("open", {"url": URL, "window_ref": expected}),
                    ("read", {"ref": tab()["ref"], "expected_url": URL}),
                ])

    def test_background_refuses_when_no_eligible_window_is_selected(self):
        cases = (
            ("chrome", snapshot(), "no_regular_window"),
            ("safari", snapshot(window("a"), window("b"), last_focused_ref="a"), "no_unique_focused_window"),
            ("chrome", snapshot(window("a"), window("b"), can_create_window=True), "no_unique_focused_window"),
            ("safari", snapshot(window("a", focused=True), window("b", focused=True)), "no_unique_focused_window"),
            ("safari", snapshot(window(ready=False)), "window_not_ready"),
            ("chrome", snapshot(window("a", focused=True, ready=False), window("b"), last_focused_ref="b"),
             "window_not_ready"),
            ("chrome", snapshot(window("a", ready=False), window("b"), last_focused_ref="a"), "window_not_ready"),
        )
        for browser, windows, status in cases:
            with self.subTest(browser=browser, windows=windows):
                backend = getattr(self, browser)
                backend.calls.clear()
                backend.tabs = []
                backend.window_snapshot = windows
                output = self.read(browser)
                self.assertEqual(output["status"], status)
                self.assertIn("No foreground fallback was attempted", output["message"])
                self.assertEqual("complete, consistent window and tab state" in output["message"], status == "window_not_ready")
                self.assertNotIn("cleanup_token", output)
                self.assertEqual([operation for operation, _, _ in backend.calls], ["status", "find", "window_snapshot"])

    def test_background_tab_open_reports_incomplete_state_only_when_the_selected_window_is_not_ready(self):
        for browser in ("chrome", "safari"):
            backend = getattr(self, browser)
            for ready in (False, True):
                with self.subTest(browser=browser, ready=ready):
                    backend.calls.clear()
                    backend.created()
                    backend.window_snapshot = snapshot(window(ready=ready))
                    output = self.call("browser_tabs", {"browser": browser, "action": "open_background", "url": URL})
                    self.assertEqual(output["status"], "ok" if ready else "window_not_ready")
                    self.assertEqual("complete, consistent window and tab state" in output.get("message", ""), not ready)
                    ops = ["status", "find", "window_snapshot"]
                    self.assertEqual([op for op, _, _ in backend.calls], ops + (["open"] if ready else []))

    def test_background_read_does_not_treat_page_or_permission_blockers_as_window_state(self):
        for status in ("permission_required", "login_required", "verification_required", "content_not_ready"):
            with self.subTest(status=status):
                self.chrome.pages = [{"status": status}] * 34
                output = self.read(wait_for_selector="article")
                self.assertEqual(output["status"], status)
                self.assertNotIn("complete, consistent window and tab state", output["message"])

    def test_background_refuses_malformed_snapshots(self):
        self.chrome.tabs = []
        for windows in (None, {"status": "ok"}, {"status": "ok", "can_create_window": True, "windows": {}},
                        snapshot(can_create_window=1), snapshot(None), snapshot(window("")), snapshot(window("x" * 129)),
                        snapshot(window(focused=1)), snapshot(window(ready=0)), snapshot(window(), window()),
                        snapshot(window(), last_focused_ref=None), snapshot(window(), last_focused_ref="ineligible")):
            with self.subTest(windows=windows):
                self.chrome.calls.clear()
                self.chrome.window_snapshot = windows
                output = self.read()
                self.assertEqual(output["status"], "window_snapshot_unavailable")
                self.assertNotIn("complete, consistent window and tab state", output["message"])
                self.assertEqual(self.chrome.calls[-1][0], "window_snapshot")

    def test_chrome_unverified_first_navigation_never_suggests_a_retry_policy(self):
        self.chrome.created()
        self.chrome.opened["redirect_tracking"] = True
        self.chrome.pages = [{"status": "target_changed", "final_url": ADDED, "read_guard": "initial_navigation_unverified"}]
        output = self.read()
        self.assertEqual(output["status"], "target_changed")
        self.assertEqual(output["read_guard"], "initial_navigation_unverified")
        self.assertNotIn("retry_url_policy", output)
        self.assertIn("will not help", output["message"])
        self.chrome.tabs = []
        self.chrome.pages = [{"status": "target_changed", "final_url": ADDED, "read_guard": "frame_url_changed"}]
        self.assertEqual(self.read().get("retry_url_policy"), "allow_added_query")

    def test_chrome_read_mismatch_diagnostics_do_not_expose_query_or_fragment(self):
        self.chrome.created()
        self.chrome.opened["redirect_tracking"] = True
        self.chrome.pages = [{"status": "target_changed", "final_url": "https://example.com/page?q=secret#private",
                              "read_guard": "frame_url_changed"}]
        output = self.read()
        self.assertEqual((output["status"], output["read_guard"], output["url_differences"]),
                         ("target_changed", "frame_url_changed", ["query", "fragment"]))
        self.assertEqual(output["observed_url"], "https://example.com/page?REDACTED#REDACTED")
        self.assertNotIn("secret", str(output))
        self.assertNotIn("private", str(output))
        self.chrome.pages = [{"status": "target_changed", "final_url": URL, "read_guard": "document_identity_changed"}]
        output = self.read()
        self.assertEqual((output["read_guard"], output["url_differences"]), ("document_identity_changed", []))
        self.chrome.pages = [{"status": "target_changed", "final_url": URL, "read_guard": "untrusted secret"}]
        self.assertNotIn("read_guard", self.read())

    def test_chrome_navigation_events_are_allowlisted_and_only_for_tab_state_changes(self):
        page = {"status": "target_changed", "final_url": URL, "read_guard": "tab_state_changed",
                "navigation_events": ["secret", "onHistoryStateUpdated", "onCommitted", 7]}
        self.chrome.pages = [page]
        self.assertEqual(self.read()["navigation_events"], ["onCommitted", "onHistoryStateUpdated"])
        self.chrome.pages = [{**page, "read_guard": "frame_url_changed"}]
        self.assertNotIn("navigation_events", self.read())
        self.chrome.pages = [{**page, "navigation_events": ["secret"]}]
        self.assertNotIn("navigation_events", self.read())
        self.chrome.pages = [{**page, "navigation_events": "onCommitted"}]
        self.assertNotIn("navigation_events", self.read())

    def test_safari_public_read_restores_once_and_opens_only_in_verified_personal_window(self):
        for focus in ("restored", "already_safari", "unchanged"):
            with self.subTest(focus=focus):
                self.safari.calls.clear()
                self.safari.created()
                self.safari.window_snapshot = snapshot()
                self.safari.personal_restore_reply = dict(self.safari.opened, personal_verified=True, focus=focus)
                del self.safari.personal_restore_reply["ownership"]
                output = self.read("safari")
                self.assertEqual((output["status"], output["tab_disposition"]), ("ok", "created"))
                self.assertNotIn("cleanup_token", output)
                self.assertEqual(calls_of(self.safari), [
                    ("status", {}), ("find", {"url": URL}), ("window_snapshot", {}),
                    ("personal_open_target_restore", {"url": URL}),
                    ("read", {"ref": tab()["ref"], "expected_url": URL}),
                ])

    def test_safari_public_read_stops_on_unverified_or_blocked_personal_restore(self):
        candidate = {"status": "ok", "created": True, "personal_verified": True,
                     "focus": "restored", "tab": tab()}
        unconfirmed = (
            {"status": "safari_window_unconfirmed"}, {"status": "timeout"},
            {"status": "safari_window_candidate", "focus": "restored", "verification_required": True},
            dict(candidate, personal_verified=False), dict(candidate, personal_verified=1),
            dict(candidate, focus="user_changed"), dict(candidate, focus="unconfirmed"),
            {k: v for k, v in candidate.items() if k != "tab"},
            dict(candidate, tab={}), dict(candidate, tab=dict(tab(), private=True)), dict(candidate, created=1),
        )
        self.safari.created()
        self.safari.window_snapshot = snapshot()
        for reply, status in (*((reply, "safari_window_unconfirmed") for reply in unconfirmed),
                              ({"status": "safari_window_blocked", "reason": "personal_profile_required"}, "safari_window_blocked"),
                              ({"status": "profile_required"}, "profile_required")):
            with self.subTest(reply=reply):
                self.safari.calls.clear()
                self.safari.personal_restore_reply = reply
                output = self.read("safari")
                self.assertEqual(output["status"], status)
                if status == "safari_window_unconfirmed":
                    self.assertIn("may have opened", output["message"])
                if status == "safari_window_blocked":
                    self.assertEqual(output["reason"], "personal_profile_required")
                self.assertNotIn("cleanup_token", output)
                self.assertNotIn("resume_token", output)
                self.assertEqual([(op, data) for op, data, _ in self.safari.calls], [
                    ("status", {}), ("find", {"url": URL}), ("window_snapshot", {}), ("personal_open_target_restore", {"url": URL}),
                ])

    def test_safari_public_read_does_not_retry_and_preserves_native_block_reason(self):
        self.safari.created()
        self.safari.window_snapshot = snapshot()
        self.safari.personal_restore_reply = {"status": "safari_window_blocked", "reason": "foreground_unverified"}
        output = self.read("safari")
        self.assertEqual((output["status"], output["reason"]), ("safari_window_blocked", "foreground_unverified"))
        self.assertNotIn("cleanup_token", output)
        self.assertEqual([op for op, _, _ in self.safari.calls], ["status", "find", "window_snapshot", "personal_open_target_restore"])

    def test_safari_personal_read_extension_not_fresh_remains_generic(self):
        self.safari.created()
        self.safari.window_snapshot = snapshot()
        self.safari.personal_restore_reply = {"status": "safari_window_blocked", "reason": "extension_not_fresh"}
        output = self.read("safari")
        self.assertEqual((output["status"], output["reason"]), ("safari_window_blocked", "extension_not_fresh"))
        self.assertEqual(output["message"], "Safari blocked opening the requested page in a new Personal window. No automatic retry was attempted.")

    def test_safari_personal_restore_is_not_used_for_existing_session_or_resumed_reads(self):
        self.safari.tabs = self.chrome.tabs = []
        self.safari.window_snapshot = self.chrome.window_snapshot = snapshot()
        for mode in ("existing_tab", "session_tab"):
            self.assertEqual(self.read("safari", mode=mode)["status"], "open_tab_required")
        self.assertEqual(self.read("chrome")["status"], "no_regular_window")
        self.safari.window_snapshot = snapshot(window("a"), window("b"))
        self.assertEqual(self.read("safari")["status"], "no_unique_focused_window")
        self.safari.tabs = [tab()]
        self.assertEqual(self.read("safari")["status"], "ok")
        self.safari.created()
        self.safari.window_snapshot = snapshot(window())
        self.safari.pages = [{"status": "verification_required"}]
        opened = self.read("safari")
        self.safari.tabs = []
        self.safari.window_snapshot = snapshot()
        output = self.read("safari", resume_token=opened["resume_token"])
        self.assertEqual(output["mismatch_reason"], "tab_not_found")
        self.assertNotIn("personal_open_target_restore", [op for backend in (self.safari, self.chrome) for op, _, _ in backend.calls])

    def test_safari_windowless_background_tab_can_navigate_and_rotates_reference(self):
        self.safari.tabs = []
        self.safari.window_snapshot = snapshot()
        self.safari.personal_restore_reply = {"status": "ok", "created": True, "personal_verified": True,
                                               "focus": "restored", "tab": tab(), "ownership": "unexpected-marker"}
        args = {"browser": "safari", "action": "open_background", "url": URL}
        opened = self.call("browser_tabs", args)
        self.assertEqual((opened["status"], opened["tab_disposition"]), ("ok", "created"))
        self.assertNotIn("cleanup_token", opened)
        self.assertEqual(calls_of(self.safari), [("status", {}), ("find", {"url": URL}), ("window_snapshot", {}),
                                                 ("personal_open_target_restore", {"url": URL})])
        destination = "https://example.com/next"
        self.safari.tab_reply = {"status": "ok", "tab": tab(url=destination)}
        navigate = {"browser": "safari", "action": "navigate", "tab_ref": opened["tab_ref"], "url": destination}
        result = self.call("browser_tabs", navigate)
        self.assertEqual((result["status"], result["url"]), ("ok", destination))
        self.assertNotEqual(result["tab_ref"], opened["tab_ref"])
        self.assertEqual(self.safari.calls[-1][1], {"kind": "navigate", "ref": tab()["ref"], "expected_url": URL, "url": destination})
        self.assertEqual(self.call("browser_tabs", navigate)["status"], "target_changed")
        self.assertEqual([op for op, _, _ in self.safari.calls].count("tab"), 1)

    def test_safari_windowless_background_tab_withholds_reference_on_unverified_or_changed_target(self):
        self.safari.tabs = []
        self.safari.window_snapshot = snapshot()
        verified = {"status": "ok", "created": True, "personal_verified": True, "focus": "restored", "tab": tab()}
        for reply, status in (
            (dict(verified, focus="unconfirmed"), "safari_window_unconfirmed"),
            (dict(verified, tab=dict(tab(), private=True)), "safari_window_unconfirmed"),
            ({"status": "safari_window_blocked", "reason": "personal_profile_required"}, "safari_window_blocked"),
            ({"status": "safari_window_blocked", "reason": "extension_windows_present"}, "safari_window_blocked"),
            (dict(verified, tab=tab(url="https://example.com/other?secret=hidden")), "target_changed"),
        ):
            with self.subTest(status=status, reply=reply):
                self.safari.calls.clear()
                self.safari.personal_restore_reply = reply
                output = self.call("browser_tabs", {"browser": "safari", "action": "open_background", "url": URL})
                self.assertEqual(output["status"], status)
                self.assertTrue({"tab_ref", "cleanup_token", "candidate_token", "text"}.isdisjoint(output))
                if status == "target_changed":
                    self.assertEqual(output["observed_url"], "https://example.com/other?REDACTED")
                self.assertEqual([op for op, _, _ in self.safari.calls],
                                 ["status", "find", "window_snapshot", "personal_open_target_restore"])

    def test_safari_personal_restore_rejects_removed_opt_in(self):
        response = self.server.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "read_page", "arguments": {"url": URL, "browser": "safari", "allow_safari_window_restore": True},
        }})
        self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(self.safari.calls, [])

    def test_background_open_does_not_retry_stale_target(self):
        for browser, backend in (("safari", self.safari), ("chrome", self.chrome)):
            with self.subTest(browser=browser):
                backend.tabs = []
                backend.opened = {"status": "window_snapshot_unavailable"}
                output = self.read(browser)
                self.assertEqual(output["status"], "window_snapshot_unavailable")
                self.assertIn("No foreground fallback was attempted", output["message"])
                self.assertNotIn("cleanup_token", output)
                self.assertEqual([op for op, _, _ in backend.calls], ["status", "find", "window_snapshot", "open"])

    def test_background_rejects_open_success_without_explicit_creation(self):
        for created in (False, None, 1):
            with self.subTest(created=created):
                self.chrome.calls.clear()
                self.chrome.created()
                self.chrome.opened["created"] = created
                output = self.read()
                self.assertEqual(output["status"], "browser_error")
                self.assertNotIn("cleanup_token", output)
                self.assertEqual(self.chrome.calls[-1][0], "open")

    def test_public_chrome_recovers_without_sending_url_to_wake(self):
        self.chrome.state = "disconnected"
        self.chrome.wake_state = "ok"
        self.assertEqual(self.read()["status"], "ok")
        self.assertEqual(calls_of(self.chrome), [
            ("status", {}), ("wake", {}), ("find", {"url": URL}),
            ("read", {"ref": tab()["ref"], "expected_url": URL}),
        ])

    def test_chrome_recovery_applies_to_first_time_read_only_entries_but_not_safari(self):
        self.chrome.state = self.safari.state = "disconnected"
        self.chrome.wake_state = "ok"
        self.chrome.state = "ok"
        for call in (lambda: self.setup("check"), lambda: self.read(mode="existing_tab"),
                     lambda: self.read(mode="session_tab"),
                     lambda: self.call("browser_tabs", {"browser": "chrome", "action": "list"})):
            self.chrome.calls.clear()
            self.chrome.state = "disconnected"
            self.assertNotEqual(call()["status"], "extension_disconnected")
            self.assertEqual([op for op, _, _ in self.chrome.calls][:2], ["status", "wake"])
            self.assertFalse(any(data for op, data, _ in self.chrome.calls if op == "wake"))
        self.assertEqual(self.read(browser="safari")["status"], "extension_disconnected")
        self.assertEqual([op for op, _, _ in self.safari.calls], ["status"])

    def test_confirmed_chrome_candidate_does_not_wake_or_rebind_after_disconnect(self):
        choice = self.read(mode="session_tab")
        self.assertEqual(choice["status"], "tab_confirmation_required")
        token = choice["candidate"]["candidate_token"]
        self.chrome.calls.clear()
        self.chrome.state = "disconnected"
        self.chrome.wake_state = "ok"
        output = self.read(mode="session_tab", candidate_token=token)
        self.assertEqual(output["status"], "extension_disconnected")
        self.assertEqual([op for op, _, _ in self.chrome.calls], ["status"])

    def test_failed_chrome_wake_does_not_send_a_url(self):
        self.chrome.state = "disconnected"
        self.assertEqual(self.read()["status"], "extension_disconnected")
        self.assertEqual([(op, data) for op, data, _ in self.chrome.calls], [("status", {}), ("wake", {})])
        self.chrome.calls.clear()
        self.chrome.update_required = True
        self.assertTrue(self.read()["update_required"])
        self.assertEqual([(op, data) for op, data, _ in self.chrome.calls], [("status", {})])

    def test_login_confirmation_in_both_browsers(self):
        for browser, backend in (("safari", self.safari), ("chrome", self.chrome)):
            with self.subTest(browser=browser):
                backend.tabs.append(tab("second-ref", title="Identical URL in another tab"))
                output = self.read(browser, mode="session_tab")
                self.assertEqual(output["status"], "tab_ambiguous")
                candidate = output["candidates"][1]
                token = candidate["candidate_token"]
                self.assertNotIn("ref", candidate)
                self.assertNotIn("q=1", candidate["url"])
                self.assertNotIn("read", [call[0] for call in backend.calls])
                self.assertEqual(self.read(browser, owner="other", mode="session_tab", candidate_token=token)["mismatch_reason"], "candidate_unavailable")
                self.assertEqual(self.read(browser, server=self.start(), mode="session_tab", candidate_token=token)["mismatch_reason"], "candidate_unavailable")
                self.assertEqual(self.read(browser, mode="session_tab", candidate_token=token)["status"], "ok")
                self.assertEqual(backend.calls[-1][1], {"ref": "second-ref", "expected_url": URL})

    def test_confirmation_is_pinned_and_expires(self):
        choice = self.read(mode="session_tab")
        self.assertEqual(choice["status"], "tab_confirmation_required")
        token = choice["candidate"]["candidate_token"]
        self.chrome.tabs = [tab("replacement-ref")]
        self.assertEqual(self.read(mode="session_tab", candidate_token=token)["mismatch_reason"], "tab_not_found")
        self.clock.now += 301
        self.assertEqual(self.read(mode="session_tab", candidate_token=token)["mismatch_reason"], "candidate_unavailable")
        self.assertNotIn("read", [call[0] for call in self.chrome.calls])

    def test_existing_and_session_never_open(self):
        self.chrome.tabs = []
        for mode in ("existing_tab", "session_tab"):
            self.assertEqual(self.read(mode=mode)["status"], "open_tab_required")
        self.assertEqual([call[0] for call in self.chrome.calls], ["status", "find"] * 2)

    def test_resume_and_cleanup_scope_and_original_tab(self):
        self.chrome.created(ADDED)
        opened = self.read()
        self.assertEqual(opened["mismatch_reason"], "query_added")
        self.assertNotIn("private", opened["observed_url"])
        self.assertNotIn("read", [call[0] for call in self.chrome.calls])
        resume, cleanup = opened["resume_token"], opened["cleanup_token"]
        self.assertNotEqual(resume, cleanup)
        self.chrome.tabs = [tab("other-tab"), tab(url=ADDED)]
        retry = {"url_policy": "allow_added_query", "resume_token": resume}
        self.assertEqual(self.read(owner="different", **retry)["mismatch_reason"], "resume_unavailable")
        self.assertEqual(self.read(**retry)["final_url"], ADDED)
        self.assertEqual(self.chrome.calls[-1][1]["ref"], tab()["ref"])
        self.assertEqual(self.call("cleanup_tab", {"cleanup_token": resume})["status"], "cleanup_unavailable")
        self.assertEqual(self.call("cleanup_tab", {"cleanup_token": cleanup}, "different")["status"], "cleanup_unavailable")
        self.assertEqual(self.call("cleanup_tab", {"cleanup_token": cleanup})["status"], "closed")
        self.assertEqual(self.chrome.calls[-1][1], {"ref": tab()["ref"], "ownership": "opaque-proof"})
        self.assertEqual(self.read(**retry)["mismatch_reason"], "resume_unavailable")
        self.assertEqual(self.call("cleanup_tab", {"cleanup_token": cleanup})["status"], "cleanup_unavailable")

    def test_created_human_verification_reuses_original_ref(self):
        self.chrome.created()
        self.chrome.pages = [{"status": "verification_required", "text": "do not return"}]
        output = self.read()
        self.assertEqual(output["status"], "verification_required")
        self.assertNotIn("text", output)
        self.assertNotIn("close", [call[0] for call in self.chrome.calls])
        self.chrome.tabs.append(tab("other-ref"))
        self.assertEqual(self.read(resume_token=output["resume_token"])["status"], "ok")

    def test_configured_ai_solver_resolves_verification(self):
        class Solver:
            def __init__(self, answer):
                self.answer, self.calls = answer, []

            def resolve(self, service, browser, ref, expected_url, challenge):
                self.calls.append((browser, ref, expected_url, challenge))
                return self.answer

        solved = {"status": "ok", "browser": "chrome", "text": "solved", "title": "T", "final_url": URL, "truncated": False}
        self.service.ai_solver = Solver(solved)
        self.chrome.created()
        self.chrome.pages = [{"status": "verification_required", "challenge": "turnstile"}]
        output = self.read()
        self.assertEqual(output["status"], "ok")
        self.assertEqual(output["text"], "solved")
        self.assertEqual(self.service.ai_solver.calls[0][3], "turnstile")

        self.service.ai_solver = Solver(None)
        self.chrome.pages = [{"status": "verification_required", "challenge": "recaptcha"}]
        self.assertEqual(self.read(mode="existing_tab")["status"], "verification_required")
        self.assertEqual(len(self.service.ai_solver.calls), 1)

    def test_no_ownership_passes_no_token(self):
        self.chrome.created(ownership=None)
        output = self.read()
        self.assertEqual(output["status"], "ok")
        self.assertNotIn("cleanup_token", output)
        self.assertIn("cleanup_note", output)

    def test_uncertain_cleanup_is_not_replayed(self):
        self.chrome.created()
        output = self.read()
        self.chrome.closed = "timeout"
        token = {"cleanup_token": output["cleanup_token"]}
        self.assertEqual(self.call("cleanup_tab", token)["status"], "cleanup_unconfirmed")
        self.assertEqual(self.call("cleanup_tab", token)["status"], "cleanup_unavailable")
        self.assertEqual([call[0] for call in self.chrome.calls].count("close"), 1)

    def test_guard_rejects_changed_url_before_challenge_or_text(self):
        self.chrome.pages = [{"status": "ok", "text": "private", "title": "private title", "final_url": ADDED}]
        output = self.read()
        self.assertEqual(output["mismatch_reason"], "query_added")
        self.assertNotIn("text", output)
        self.assertNotIn("title", output)
        self.chrome.pages = [{"status": "login_required", "final_url": "https://example.com/login"}]
        self.assertEqual(self.read()["mismatch_reason"], "path_changed")

    def test_readiness_and_challenge_stop_without_content(self):
        self.chrome.pages = [{"status": "page_loading"}, {"status": "content_not_ready"},
                             {"status": "verification_required", "text": "private"},
                             {"status": "ok", "final_url": URL, "text": "do not request"}]
        output = self.read(wait_for_selector="main a", selector="main", include_links=True)
        self.assertEqual(output["status"], "verification_required")
        self.assertNotIn("text", output)
        self.assertEqual(len(self.chrome.pages), 1)
        self.assertEqual(self.chrome.calls[-1][1]["wait_for_selector"], "main a")
        self.assertEqual(self.chrome.calls[-1][1]["selector"], "main")
        self.chrome.pages = [{"status": "content_not_ready"}] * 50
        start = self.clock.now
        self.assertEqual(self.read(wait_for_selector="main a")["status"], "content_not_ready")
        self.assertEqual(self.clock.now - start, 8)

    def test_created_page_is_returned_after_its_text_stops_changing(self):
        shell, posts = "Profile\nTerms", "Profile\nA post\nAnother post"
        page = lambda text: {"status": "ok", "final_url": URL, "text": text}
        self.chrome.created()
        self.chrome.pages = [page(shell), page(shell), page(posts), page(posts), page(posts), page(posts), page(posts)]
        output = self.read()
        self.assertEqual((output["status"], output["text"]), ("ok", posts))
        # A page that never settles returns its last text at the content deadline.
        self.chrome.created()
        self.chrome.pages = [page(f"text {i}") for i in range(100)]
        start = self.clock.now
        output = self.read()
        self.assertEqual(output["status"], "ok")
        self.assertLessEqual(self.clock.now - start, 8)
        self.assertTrue(output["text"].startswith("text "))
        # An existing tab and an explicit wait selector are never delayed.
        self.chrome.tabs = [tab()]
        self.chrome.pages = [page(shell), page(posts)]
        self.assertEqual(self.read()["text"], shell)
        self.chrome.created()
        self.chrome.pages = [page(shell), page(posts)]
        self.assertEqual(self.read(wait_for_selector="main")["text"], shell)

    def test_passive_challenge_waits_on_same_guard_then_rechecks(self):
        self.chrome.pages = [{"status": "passive_challenge"}] * 12 + [{"status": "verification_required"}]
        start = self.clock.now
        self.assertEqual(self.read()["status"], "verification_required")
        self.assertEqual(self.clock.now - start, 12)
        self.assertEqual({call[1]["expected_url"] for call in self.chrome.calls if call[0] == "read"}, {URL})

    def test_passive_challenge_returns_after_a_short_bound_instead_of_holding_the_server(self):
        self.chrome.pages = [{"status": "passive_challenge"}] * 1000
        start = self.clock.now
        output = self.read()
        self.assertEqual(output["status"], "passive_challenge")
        self.assertLessEqual(self.clock.now - start, 21)

    def test_safari_passive_challenge_survives_timed_out_rechecks(self):
        self.safari.pages = ([{"status": "passive_challenge"}] * 3 +
                             [{"status": "timeout"}] * 30)
        start = self.clock.now
        self.assertEqual(self.read("safari")["status"], "passive_challenge")
        self.assertEqual(self.clock.now - start, 20)

        self.safari.pages = [{"status": "timeout"}]
        start = self.clock.now
        self.assertEqual(self.read("safari")["status"], "timeout")
        self.assertEqual(self.clock.now, start)

    def test_output_is_bounded_and_filters_links(self):
        self.chrome.pages = [{"status": "ok", "text": "😀" * 20000, "title": "a" * 501, "final_url": URL,
                              "private": "ignored", "links": [{"text": "bad", "url": "javascript:hello()"}] +
                              [{"text": "b" * 300, "url": URL}] * 50}]
        output = self.read(include_links=True)
        self.assertTrue(output["truncated"])
        self.assertEqual(len(output["text"]), 6000)
        self.assertEqual(len(output["title"]), 500)
        self.assertEqual(len(output["links"]), 25)
        self.assertNotIn("private", output)

    def test_read_text_limit_preserves_unicode_and_leaves_links_and_selector_unchanged(self):
        links = [{"text": "Example link", "url": URL}]
        for source, limit, expected, truncated in (("😀X", 1, "", True), ("😀X", 2, "😀", True),
                                                    ("😀X", 3, "😀X", False), ("  X", 1, " ", True),
                                                    ("😀X", 12000, "😀X", False)):
            with self.subTest(source=source, limit=limit):
                self.safari.pages = [{"status": "ok", "text": source, "title": "Title", "final_url": URL, "links": links}]
                output = self.read("safari", selector="main", include_links=True, max_chars=limit)
                self.assertEqual((output["status"], output["text"], output["truncated"]), ("ok", expected, truncated))
                self.assertEqual((output["links"], output["title"]), (links, "Title"))
                payload = self.safari.calls[-1][1]
                self.assertEqual((payload["selector"], payload["include_links"]), ("main", True))
                self.assertNotIn("max_chars", payload)
        self.safari.pages = [{"status": "ok", "text": "abc", "final_url": URL, "truncated": True, "links": links}]
        output = self.read("safari", max_chars=3)
        self.assertTrue(output["truncated"])
        self.assertNotIn("links", output)

    def test_read_text_limit_does_not_hide_changes_during_settling(self):
        self.chrome.created()
        self.chrome.pages = [{"status": "ok", "text": "A" + tail, "final_url": URL}
                             for tail in ("1", "2", "3", "4", "4", "4", "4")]
        output = self.read(max_chars=1)
        self.assertEqual((output["status"], output["text"], output["truncated"]), ("ok", "A", True))
        self.assertEqual(self.clock.now, 103)
        self.assertIn("cleanup_token", output)

    def test_read_text_limit_schema_and_validation(self):
        tools = self.server.dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        schema = next(tool["inputSchema"] for tool in tools if tool["name"] == "read_page")
        limit = schema["properties"]["max_chars"]
        self.assertEqual({k: limit[k] for k in ("type", "minimum", "maximum", "default")},
                         {"type": "integer", "minimum": 1, "maximum": 12000, "default": 12000})
        self.assertNotIn("max_chars", schema["required"])
        for invalid in (0, -1, 12001, 1.0, "1", None, True, False):
            with self.subTest(value=invalid):
                response = self.server.dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                    "name": "read_page", "arguments": {"browser": "chrome", "url": URL, "max_chars": invalid}}})
                self.assertEqual(response["error"]["code"], -32602)
                self.assertIn("max_chars", response["error"]["message"])
        self.assertEqual(self.chrome.calls, [])

    def test_uninstall_dispatches_removal_and_reports_check(self):
        self.chrome.state = "ok"
        with patch("browser_removal.cleanup", return_value={"moved": [], "errors": []}) as cleanup:
            reply = self.setup("uninstall", browser="chrome")
        self.assertEqual(reply["status"], "uninstalled")
        self.assertEqual(reply["next_action"], "check")
        cleanup.assert_called_once_with("chrome")
        self.assertIn("uninstall", [call[0] for call in self.chrome.calls])

    def test_chrome_uninstall_retries_profile_veto_until_cleanup_succeeds(self):
        veto = {"moved": [], "errors": ["Chrome still records Agent Browser in a profile; check removal before cleanup"]}
        moved = [{"from": "install", "to": "trash"}]
        with patch("browser_removal.cleanup", side_effect=[veto, veto, {"moved": moved, "errors": []}]) as cleanup:
            reply = self.setup("uninstall", browser="chrome")
        self.assertEqual((reply["status"], reply["moved"], reply["errors"]), ("uninstalled", moved, []))
        self.assertEqual(cleanup.call_count, 3)
        self.assertEqual(self.clock.now, 102)
        self.assertIn("extension", reply["steps"])

    def test_chrome_uninstall_veto_times_out(self):
        errors = ["Chrome still records Agent Browser in a profile; check removal before cleanup"]
        with patch("browser_removal.cleanup", return_value={"moved": [], "errors": errors}) as cleanup:
            reply = self.setup("uninstall", browser="chrome")
        self.assertEqual((reply["status"], reply["errors"], reply["next_action"]), ("uninstall_unconfirmed", errors, "check"))
        self.assertIn("still lists", reply["message"])
        self.assertEqual(self.clock.now, 120)
        self.assertEqual(cleanup.call_count, 21)

    def test_chrome_uninstall_does_not_retry_other_errors(self):
        errors = ["Cannot create private Trash destination"]
        with patch("browser_removal.cleanup", return_value={"moved": [], "errors": errors}) as cleanup:
            reply = self.setup("uninstall", browser="chrome")
        self.assertEqual((reply["status"], reply["errors"]), ("uninstall_attempted", errors))
        self.assertEqual(self.clock.now, 100)
        cleanup.assert_called_once_with("chrome")

    def test_safari_qualification_explicitly_approved_and_never_owns_the_fixture(self):
        candidate = self.setup("qualify_window", browser="safari", approved=True)
        self.assertEqual(candidate["status"], "candidate_observed")
        self.assertIs(candidate["dispatched"], True)
        self.assertNotIn("cleanup_token", candidate)
        self.assertEqual([(op, data) for op, data, _ in self.safari.calls], [("qualify_window", {})])
        self.safari.qualification_status = "timeout"
        self.assertEqual(self.setup("qualify_window", browser="safari", approved=True)["status"], "qualification_unconfirmed")
        self.assertEqual(len(self.safari.calls), 2)
        self.assertEqual(self.chrome.calls, [])

    def test_safari_qualification_reports_only_recognized_pre_dispatch_refusal(self):
        self.safari.qualification_status = "qualification_blocked"
        self.safari.qualification_fields = {"reason": "safari_windows_present"}
        reply = self.setup("qualify_window", browser="safari", approved=True)
        self.assertEqual(reply["status"], "qualification_blocked")
        self.assertEqual(reply["reason"], "safari_windows_present")
        self.assertIs(reply["dispatched"], False)
        self.safari.qualification_fields["reason"] = "untrusted free-form text"
        reply = self.setup("qualify_window", browser="safari", approved=True)
        self.assertEqual(reply["status"], "qualification_unconfirmed")
        self.assertIsNone(reply["dispatched"])
        self.assertNotIn("reason", reply)

    def test_safari_front_open_restore_is_opt_in_and_returns_no_capability(self):
        reply = self.setup("front_open_restore", browser="safari", approved=True)
        self.assertEqual(reply["status"], "safari_window_candidate")
        self.assertEqual(reply["focus"], "restored")
        self.assertIs(reply["verification_required"], True)
        self.assertNotIn("ref", reply)
        self.assertEqual([(op, data) for op, data, _ in self.safari.calls], [("front_open_restore", {})])
        self.safari.front_restore_reply = {"status": "timeout"}
        self.assertEqual(self.setup("front_open_restore", browser="safari", approved=True)["status"], "safari_window_unconfirmed")
        self.assertEqual(len(self.safari.calls), 2)
        self.safari.front_restore_reply = {"status": "safari_window_blocked", "reason": "extension_windows_present"}
        blocked = self.setup("front_open_restore", browser="safari", approved=True)
        self.assertEqual(blocked["reason"], "extension_windows_present")
        self.assertIs(blocked["dispatched"], False)

    def test_safari_front_open_restore_personal_profile_message(self):
        self.safari.front_restore_reply = {"status": "safari_window_blocked", "reason": "extension_not_fresh"}
        reply = self.setup("front_open_restore", browser="safari", approved=True)
        self.assertEqual((reply["status"], reply["reason"], reply["dispatched"]),
                         ("safari_window_blocked", "extension_not_fresh", False))
        self.assertIn("not available for the Personal profile", reply["message"])
        self.assertIn("read_page(public_background)", reply["message"])
        self.assertIn("browser_tabs(open_background)", reply["message"])
        self.assertIn("creates the window automatically", reply["message"])
        self.assertNotIn("reconnect", reply["message"].lower())

    def test_safari_window_diagnostic_never_sends_qualification(self):
        reasons = ("accessibility_query_failed", "quartz_snapshot_unavailable", "quartz_owner_unverified",
                   "accessibility_timeout_configuration_failed", "accessibility_result_invalid")
        for reason in reasons:
            with self.subTest(reason=reason):
                self.safari.diagnostic_reason = reason
                reply = self.setup("qualify_window_diagnose", browser="safari")
                self.assertEqual(reply["reason"], reason)
                self.assertIs(reply["dispatched"], False)
        self.assertEqual([(op, data) for op, data, _ in self.safari.calls], [("qualify_window_diagnose", {})] * len(reasons))

    def test_setup_consent_profile_connection(self):
        self.chrome.state = "extension_required"
        self.chrome.profile_map["Profile 2"] = "Personal"
        prepared = self.setup("prepare", approved=True)
        self.assertEqual(prepared["status"], "profile_required")
        grant = prepared["grant"]
        self.assertEqual(self.setup("install", owner="other", grant=grant)["status"], "grant_required")
        self.assertEqual(self.setup("install", grant=grant)["status"], "profile_required")
        self.assertEqual(self.setup("install", grant=grant, profile="Default")["status"], "extension_pending")
        self.assertIn("Select the entire folder", self.setup("check")["instructions"])
        self.assertEqual(self.setup("install", grant=grant, profile="Default")["status"], "grant_required")
        self.assertEqual(self.chrome.install_calls, ["Default"])
        self.chrome.state = "ok"
        self.assertEqual(self.setup("check")["status"], "extension_connected")

    def test_setup_rechecks_profiles_after_consent(self):
        self.chrome.state = "extension_required"
        grant = self.setup("prepare", approved=True)["grant"]
        self.chrome.profile_map = {"Profile 2": "Personal"}
        self.assertEqual(self.setup("install", grant=grant)["status"], "profiles_changed")
        self.assertEqual(self.setup("install", grant=grant)["status"], "grant_required")
        self.assertEqual(self.chrome.install_calls, [])

    def test_chrome_bridge_statuses_normalize_without_opening(self):
        states = {"extension_required": "extension_required", "missing": "extension_required",
                  "pending": "extension_pending", "disconnected": "extension_disconnected",
                  "ambiguous": "extension_ambiguous"}
        for native, expected in states.items():
            with self.subTest(native=native):
                self.chrome.state = native
                self.chrome.calls.clear()
                self.assertEqual(self.read()["status"], expected)
                self.assertEqual(self.setup("check")["status"], expected)
                ops = ["status", "wake"] if native == "disconnected" else ["status"]
                self.assertEqual([call[0] for call in self.chrome.calls], ops + ops)

    def test_old_protocol_update_requires_explicit_approval_and_single_use_grant(self):
        self.chrome.state, self.chrome.update_required = "disconnected", True
        self.assertTrue(self.read()["update_required"])
        self.assertEqual(self.setup("check")["next_action"], "prepare")
        self.assertNotIn("grant", self.setup("prepare", approved=True))
        prepared = self.setup("prepare", update=True, approved=True)
        self.assertEqual(prepared["status"], "install_ready")
        grant = prepared["grant"]
        self.assertEqual(self.setup("install", owner="other", grant=grant)["status"], "grant_required")
        staged = self.setup("install", grant=grant)
        self.assertEqual(staged["status"], "extension_pending")
        self.assertIn("Reload the existing", staged["instructions"])
        self.assertEqual(self.setup("install", grant=grant)["status"], "grant_required")
        self.chrome.state = "disconnected"  # Old native process may still answer until reload.
        self.assertEqual(self.setup("check")["status"], "extension_pending")
        self.assertNotIn("grant", self.setup("prepare", update=True, approved=True))
        self.chrome.state, self.chrome.update_required = "ok", False
        self.assertEqual(self.setup("check")["status"], "extension_connected")
        self.assertEqual(self.chrome.install_calls, ["Default"])

    def test_ordinary_disconnection_never_reinstalls_and_grant_intent_cannot_change(self):
        self.chrome.state = "disconnected"
        self.assertEqual(self.setup("check")["next_action"], "check")
        self.assertNotIn("grant", self.setup("prepare", update=True, approved=True))
        self.assertNotIn("grant", self.setup("prepare", approved=True))
        self.chrome.state, self.chrome.update_required = "disconnected", True
        update = self.setup("prepare", update=True, approved=True)["grant"]
        self.chrome.state, self.chrome.update_required = "extension_required", False
        self.assertEqual(self.setup("install", grant=update)["status"], "extension_required")
        install = self.setup("prepare", approved=True)["grant"]
        self.chrome.state, self.chrome.update_required = "disconnected", True
        self.assertEqual(self.setup("install", grant=install)["status"], "extension_disconnected")
        self.assertEqual(self.chrome.install_calls, [])

    def test_default_safari_fails_closed_and_production_setup_is_manual(self):
        with tempfile.TemporaryDirectory() as empty:
            server = Server(BrowserService(default_backends(Path(empty))))
            server.protocol, server.ready = "2025-06-18", True
            output = self.read("safari", server=server)
        self.assertEqual(output["reason"], "safari_production_host_unavailable")
        self.safari.state = "permission_required"
        output = self.setup("check", browser="safari")
        self.assertIn("website, not the Start Page", output["instructions"])
        self.assertNotIn("AGENT_BROWSER_SAFARI_PROFILE", output["instructions"])
        self.assertEqual(self.safari.install_calls, [])

    def test_safari_private_read_requires_session_confirmation(self):
        self.safari.tabs = [dict(tab(), private=True)]
        self.assertEqual(self.read("safari", mode="existing_tab")["status"], "open_tab_required")
        self.assertEqual(self.safari.calls[-1][1], {"url": URL})
        result = self.read("safari", mode="session_tab")
        self.assertEqual(result["status"], "tab_confirmation_required")
        self.assertIs(result["candidate"]["private"], True)
        self.assertEqual(self.safari.calls[-1][1], {"url": URL, "include_private": True})
        self.assertFalse(any(operation == "read" for operation, _, _ in self.safari.calls))
        token = result["candidate"]["candidate_token"]
        self.assertEqual(self.read("safari", mode="session_tab", candidate_token=token)["status"], "ok")

    def test_read_follows_only_a_verified_redirect_in_a_new_tab(self):
        final = "https://destination.test/new"
        for browser, backend in (("chrome", self.chrome),):
            for verified in (False, True):
                with self.subTest(browser=browser, verified=verified):
                    backend.tabs = []
                    backend.opened = {"status": "ok", "created": True, "redirect_tracking": True,
                                      "tab": tab(url=final), "ownership": "owned"}
                    backend.pages = [{"status": "ok", "final_url": final, "text": "Destination", "redirected": verified}] * 8
                    result = self.read(browser)
                    self.assertEqual(backend.calls[-1][1], {"ref": tab()["ref"], "expected_url": URL, "follow_redirects": True})
                    if verified:
                        self.assertEqual((result["status"], result["final_url"], result["redirected"]), ("ok", final, True))
                    else:
                        self.assertNotIn("text", result)

    def test_created_tab_uses_browser_root_path_without_claiming_a_redirect(self):
        for browser, backend in (("safari", self.safari), ("chrome", self.chrome)):
            for suffix in ("", "?a=1&a=2#section", "?#"):
                with self.subTest(browser=browser, suffix=suffix):
                    url, final = "https://example.org" + suffix, "https://example.org/" + suffix
                    backend.created(url=final)
                    backend.opened["redirect_tracking"] = True
                    backend.pages = [{"status": "ok", "final_url": final, "text": "Example Domain"}] * 8
                    result = self.read(browser, url=url)
                    redirect_args = {"follow_redirects": True} if browser == "chrome" else {}
                    self.assertEqual(backend.calls[-1][1], {"ref": tab()["ref"], "expected_url": final, **redirect_args})
                    self.assertEqual((result["status"], result["final_url"]), ("ok", final))
                    self.assertNotIn("redirected", result)

    def test_safari_follows_changed_address_on_created_ref(self):
        cases = (("https://destination.test/new?q=private#private", "https://destination.test/new?REDACTED#REDACTED"),
                 (ADDED, sanitized_url(ADDED)))
        for final, safe in cases:
            for changed_on_open in (False, True):
                with self.subTest(final=final, changed_on_open=changed_on_open):
                    self.safari.calls.clear()
                    self.safari.created(url=final if changed_on_open else URL)
                    self.safari.opened["redirect_tracking"] = True  # An older extension cannot opt in.
                    self.safari.pages = ([] if changed_on_open else [{"status": "target_changed", "final_url": final}]) + [
                        {"status": "ok", "final_url": final, "text": "Destination"}] * 8
                    output = self.read("safari", url_policy="allow_added_query")
                    self.assertEqual((output["status"], output["final_url"], output["redirected"]), ("ok", safe, True))
                    self.assertEqual(output["text"], "Destination")
                    reads = [payload for op, payload, _ in self.safari.calls if op == "read"]
                    self.assertEqual(reads[0]["expected_url"], final if changed_on_open else URL)
                    self.assertTrue(all(p["ref"] == tab()["ref"] and p["expected_url"] == final for p in reads[1:]))

    def test_safari_does_not_follow_an_unidentified_changed_document(self):
        for final in (None, "file:///private", "https://user:password@example.com/"):
            with self.subTest(final=final):
                self.safari.calls.clear()
                self.safari.created()
                changed = {"status": "target_changed", **({"final_url": final} if final else {})}
                self.safari.pages = [{"status": "page_loading"}, changed]
                output = self.read("safari")
                self.assertEqual(output["status"], "target_changed")
                self.assertIsNone(output.get("observed_url"))
                self.assertNotIn("text", output)
                self.assertEqual([op for op, _, _ in self.safari.calls],
                                 ["status", "find", "window_snapshot", "open", "read", "read"])
                payload = {"ref": tab()["ref"], "expected_url": URL}
                self.assertEqual([data for op, data, _ in self.safari.calls if op == "read"], [payload, payload])

    def test_browsers_follow_address_changes_on_reused_or_confirmed_tabs(self):
        for browser, private, mode in (
                ("safari", False, "public_background"), ("safari", True, "session_tab"),
                ("chrome", False, "public_background"), ("chrome", False, "existing_tab"),
                ("chrome", False, "session_tab")):
            with self.subTest(browser=browser, mode=mode, private=private):
                backend = getattr(self, browser)
                backend.tabs = [dict(tab(), private=private)]
                args = {"mode": mode, "url_policy": "allow_added_query"}
                if mode == "session_tab":
                    args["candidate_token"] = self.read(browser, **args)["candidate"]["candidate_token"]
                backend.calls.clear()
                final = "https://other.test/destination?secret=1#private"
                backend.pages = [{"status": "target_changed", "final_url": "about:blank"},
                                 {"status": "target_changed", "document_url": ADDED},
                                 {"status": "target_changed", "final_url": final},
                                 {"status": "ok", "final_url": final, "text": "Destination"}]
                output = self.read(browser, **args)
                self.assertEqual((output["status"], output["final_url"], output["redirected"], output["text"]),
                                 ("ok", sanitized_url(final), True, "Destination"))
                self.assertNotIn("cleanup_token", output)
                self.assertNotIn("tab_ref", output)
                self.assertEqual([op for op, _, _ in backend.calls], ["status", "find"] + ["read"] * 4)
                self.assertEqual([p for op, p, _ in backend.calls if op == "read"],
                                 [{"ref": tab()["ref"], "expected_url": address} for address in (URL, URL, ADDED, final)])

    def test_public_background_never_selects_private_tabs(self):
        self.safari.created()
        self.safari.opened["tab"]["ref"] = "new-regular-tab"
        self.safari.tabs = [dict(tab(), private=True)]
        output = self.read("safari")
        self.assertEqual((output["status"], output["tab_disposition"]), ("ok", "created"))
        self.assertEqual(calls_of(self.safari), [
            ("status", {}), ("find", {"url": URL}), ("window_snapshot", {}),
            ("open", {"url": URL, "window_ref": "regular-window"}),
            ("read", {"ref": "new-regular-tab", "expected_url": URL}),
        ])

    def test_reused_tab_following_stops_at_the_hop_limit(self):
        for browser in ("safari", "chrome"):
            with self.subTest(browser=browser):
                backend = getattr(self, browser)
                backend.pages = [{"status": "target_changed", "final_url": f"https://other.test/{hop}"}
                                 for hop in range(MAX_ADDRESS_HOPS + 1)]
                output = self.read(browser)
                self.assertEqual(output["status"], "target_changed")
                self.assertNotIn("text", output)
                self.assertEqual(sum(op == "read" for op, _, _ in backend.calls), MAX_ADDRESS_HOPS + 1)

    def test_reused_tabs_retry_a_known_navigation_race_before_the_new_address_is_available(self):
        for browser, race in (("safari", {"reason": "navigation_during_pin"}),
                              ("chrome", {"read_guard": "tab_state_changed", "navigation_events": ["onCommitted"]})):
            with self.subTest(browser=browser):
                backend = getattr(self, browser)
                destination = "https://other.test/"
                backend.pages = [{"status": "target_changed", **race},
                                 {"status": "target_changed", "final_url": destination}]
                output = self.read(browser)
                self.assertEqual((output["status"], output["final_url"], output["redirected"]), ("ok", destination, True))
                self.assertEqual([p["expected_url"] for op, p, _ in backend.calls if op == "read"], [URL, URL, destination])

    def test_reused_tabs_reject_invalid_destinations_and_unpinned_content(self):
        for browser in ("safari", "chrome"):
            backend = getattr(self, browser)
            for status, address in (("target_changed", "file:///private"), ("target_changed", "about:config"),
                                    ("target_changed", "https://user:password@example.test/"),
                                    ("ok", "https://other.test/")):
                with self.subTest(browser=browser, status=status, address=address):
                    backend.calls.clear()
                    backend.pages = [{"status": status, "final_url": address, "text": "Not pinned"}]
                    output = self.read(browser)
                    self.assertEqual(output["status"], "target_changed")
                    self.assertNotIn("text", output)
                    self.assertEqual(sum(op == "read" for op, _, _ in backend.calls), 1)

    def test_safari_created_tab_retries_transient_blank(self):
        self.safari.created()
        self.safari.pages = [{"status": "target_changed", "final_url": "about:blank"}]
        self.assertEqual(self.read("safari")["status"], "ok")
        reads = [payload for op, payload, _ in self.safari.calls if op == "read"]
        self.assertGreater(len(reads), 1)
        self.assertTrue(all(payload["expected_url"] == URL for payload in reads))

    def test_safari_follows_multiple_address_changes_including_return_to_start(self):
        self.safari.created()
        destination = "https://other.test/"
        self.safari.pages = [{"status": "target_changed", "final_url": destination},
                             {"status": "target_changed", "final_url": URL}]
        output = self.read("safari")
        self.assertEqual((output["status"], output["final_url"], output["redirected"]),
                         ("ok", sanitized_url(URL), True))
        reads = [payload["expected_url"] for op, payload, _ in self.safari.calls if op == "read"]
        self.assertEqual(reads[:3], [URL, destination, URL])

    def test_chrome_setup_adapter_stages_without_launching_and_does_not_pollute_stdout(self):
        class Bridge:
            def install(self, profile, *, open_settings, output):
                self.args = profile, open_settings
                self.stdout = sys.stdout
                print("installer guidance", file=output)

        bridge, out, err = Bridge(), io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            ChromeBackend(bridge).install("Default")
        self.assertEqual(bridge.args, ("Default", False))
        self.assertIs(bridge.stdout, out)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("installer guidance", err.getvalue())

    def test_mcp_stdio_framing_and_tool_list(self):
        server = Server(self.service)
        list_request = {"jsonrpc": "2.0", "method": "tools/list", "id": 2}
        requests = [b"a" * (MESSAGE_LIMIT + 10), b"{", json.dumps(list_request).encode(),
                    b'{"jsonrpc":"2.0","id":3,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}',
                    b'{"jsonrpc":"2.0","method":"notifications/initialized"}', json.dumps(list_request).encode()]
        out = io.StringIO()
        serve(io.BytesIO(b"\n".join(requests)), out, server)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([reply["error"]["code"] for reply in replies[:3]], [-32700, -32700, -32000])
        self.assertEqual({tool["name"] for tool in replies[-1]["result"]["tools"]},
                         {"read_page", "cleanup_tab", "setup_extension", "browser_tabs", "browser_page", "capture_tab", "run_background_js"})
        read_schema = next(tool["inputSchema"] for tool in replies[-1]["result"]["tools"] if tool["name"] == "read_page")
        self.assertNotIn("allow_safari_window_restore", read_schema["properties"])
        page_fields = next(tool["inputSchema"]["properties"] for tool in replies[-1]["result"]["tools"]
                           if tool["name"] == "browser_page")
        self.assertTrue({"click", "press", "submit"} <= set(page_fields["action"]["enum"]))
        self.assertIn("key", page_fields)
        setup_fields = next(tool["inputSchema"]["properties"] for tool in replies[-1]["result"]["tools"]
                            if tool["name"] == "setup_extension")
        self.assertIn("uninstall", setup_fields["action"]["enum"])
        self.assertNotIn("removal_confirmed", setup_fields)

        instructions = replies[3]["result"]["instructions"]
        self.assertIn("No separate permission prompt is needed for this open", instructions)
        self.assertIn("including X and other social sites", instructions)
        self.assertIn("automatically start with public_background", instructions)
        self.assertIn("use session_tab only when the task explicitly needs login or the tool returns login_required", instructions)
        self.assertIn("Choosing a browser or profile, or already being signed in, is not a request", instructions)
        self.assertIn("Once connected, continue automatically on the same requested URL in public_background", instructions)
        self.assertIn("do not preserve a mistakenly chosen session_tab", instructions)
        self.assertIn("Blank pages, loading, empty results, and timeouts do not establish a need to sign in", instructions)
        read_tool = next(tool for tool in replies[-1]["result"]["tools"] if tool["name"] == "read_page")
        for field in ("selector", "max_chars", "include_links"):
            self.assertIn(field, read_tool["description"])
        self.assertIn("search('tools.agent_browser.read_page')", instructions)
        self.assertIn("return only signatures", instructions)
        self.assertIn("same execute call", instructions)
        self.assertIn("tokens needed for confirmation, resumption, interaction or cleanup", instructions)
        self.assertIn("Keep every cleanup_token", instructions)
        setup = next(tool for tool in replies[-1]["result"]["tools"] if tool["name"] == "setup_extension")
        guidance = setup["inputSchema"]["properties"]["action"]["description"]
        self.assertIn("Verify uninstall with check", guidance)
        self.assertIn("safari_window_unconfirmed inspect only", guidance)

    def test_query_policy_preserves_key_value_multiplicity_and_fragment(self):
        expected = url_key(URL)
        self.assertIsNone(url_mismatch(ADDED, expected, "allow_added_query"))
        self.assertEqual(url_mismatch(ADDED, expected, "exact"), "query_added")
        self.assertEqual(url_mismatch(ADDED.replace("extra=private", "q=2"), expected, "allow_added_query"), "requested_query_changed")
        self.assertEqual(url_mismatch(ADDED.replace("q=1&q=1", "q=1"), expected, "allow_added_query"), "requested_query_changed")
        self.assertEqual(url_mismatch(ADDED.replace("#fragment", "#new"), expected, "allow_added_query"), "fragment_changed")


class StdioConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.backends = {browser: Fake() for browser in ("safari", "chrome")}
        self.server = Server(BrowserService(self.backends))
        self.started, self.release = Event(), Event()

    @staticmethod
    def call(request_id, name, **args):
        return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {"name": name, "arguments": args}}

    def read(self, request_id, browser):
        return self.call(request_id, "read_page", browser=browser, url=URL, selector=f"#read-{request_id}")

    def block_read(self, browser, request_id):
        backend = self.backends[browser]
        original = backend.request

        def request(operation, payload, timeout):
            if operation == "read" and payload.get("selector") == f"#read-{request_id}":
                self.started.set()
                if not self.release.wait(3):
                    raise AssertionError("Test did not release blocked read")
            return original(operation, payload, timeout)

        backend.request = request

    def start(self, *requests, destination=None):
        eof = self.eof = Event()
        replies = self.replies = Queue()
        out = self.out = destination if destination is not None else io.StringIO()

        class Source(io.BytesIO):
            def readline(self, *args):
                line = super().readline(*args)
                if not line:
                    eof.set()
                return line

        class Destination:
            def write(self, text):
                out.write(text)

            def flush(self):
                replies.put(json.loads(out.getvalue().splitlines()[-1]))

        handshake = (
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        source = Source(b"".join(json.dumps(request).encode() + b"\n" for request in (*handshake, *requests)))
        self.thread = Thread(target=serve, args=(source, Destination(), self.server))
        self.thread.start()
        self.addCleanup(self.finish)
        self.assertEqual(self.reply()["id"], 0)

    def finish(self):
        self.release.set()
        self.thread.join(2)
        self.assertFalse(self.thread.is_alive())

    def reply(self):
        return self.replies.get(timeout=1)

    def test_different_browsers_run_in_parallel_with_chrome_only_recovery(self):
        self.block_read("safari", 1)
        scopes = []

        @contextmanager
        def recovery_scope():
            scopes.append("enter")
            yield
            scopes.append("exit")

        self.backends["chrome"].recovery_scope = recovery_scope
        self.start(self.read(1, "safari"), self.read(2, "chrome"))
        self.assertTrue(self.started.wait(1))
        reply = self.reply()
        self.assertEqual((reply["id"], reply["result"]["structuredContent"]["status"]), (2, "ok"))
        self.assertEqual(scopes, ["enter", "exit"])
        self.release.set()
        self.assertEqual(self.reply()["id"], 1)
        self.assertEqual(scopes, ["enter", "exit"])

    def test_same_browser_runs_in_arrival_order(self):
        self.block_read("safari", 1)
        self.start(self.read(1, "safari"), self.read(2, "safari"), self.read(3, "safari"), self.read(4, "chrome"))
        self.assertTrue(self.started.wait(1))
        self.assertEqual(self.reply()["id"], 4)
        self.assertEqual([op for op, _, _ in self.backends["safari"].calls], ["status", "find"])
        self.release.set()
        self.assertEqual([self.reply()["id"] for _ in range(3)], [1, 2, 3])
        self.assertEqual([args["selector"] for op, args, _ in self.backends["safari"].calls if op == "read"],
                         ["#read-1", "#read-2", "#read-3"])

    def test_concurrent_responses_are_whole_json_lines(self):
        gate = Barrier(2, timeout=1)
        for backend in self.backends.values():
            original = backend.request

            def request(operation, payload, timeout, original=original):
                if operation == "read":
                    gate.wait()
                return original(operation, payload, timeout)

            backend.request = request

        class YieldingOutput(io.StringIO):
            def write(self, text):
                halfway = len(text) // 2
                super().write(text[:halfway])
                time.sleep(0)
                super().write(text[halfway:])

        self.start(*(self.read(i, "chrome" if i % 2 else "safari") for i in range(1, 21)),
                   destination=YieldingOutput())
        self.finish()
        replies = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual(sorted(reply["id"] for reply in replies), list(range(21)))
        self.assertTrue(all("result" in reply for reply in replies), replies)

    def test_eof_waits_for_in_flight_work_and_ping_stays_inline(self):
        self.block_read("safari", 1)
        self.start(self.read(1, "safari"), {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertTrue(self.started.wait(1))
        self.assertEqual(self.reply()["id"], 2)
        self.assertTrue(self.eof.wait(1))
        self.thread.join(0.05)
        self.assertTrue(self.thread.is_alive())
        self.release.set()
        self.assertEqual(self.reply()["id"], 1)

    def test_cleanup_queues_in_the_lane_of_its_token(self):
        safari = self.backends["safari"]
        safari.created()
        # Seed a token in this connection without changing the stdio handshake.
        opened = self.server.operations.tabs({"action": "open_background", "browser": "safari", "url": URL},
                                             (self.server.connection_scope, None))
        self.block_read("safari", 1)
        self.start(self.read(1, "safari"), self.call(2, "cleanup_tab", cleanup_token=opened["cleanup_token"]),
                   self.call(3, "cleanup_tab", cleanup_token="x" * 12), self.read(4, "chrome"))
        self.assertTrue(self.started.wait(1))
        replies = {reply["id"]: reply for reply in (self.reply(), self.reply())}
        self.assertEqual(replies.keys(), {3, 4})
        self.assertEqual(replies[3]["result"]["structuredContent"]["status"], "cleanup_unavailable")
        self.assertNotIn("close", [op for op, _, _ in safari.calls])
        self.release.set()
        self.assertEqual(self.reply()["id"], 1)
        closed = self.reply()
        self.assertEqual((closed["id"], closed["result"]["structuredContent"]["status"]), (2, "closed"))
        self.assertEqual(safari.calls[-1][0], "close")

    def test_worker_errors_are_returned_and_do_not_stop_the_lane(self):
        original = self.backends["chrome"].request

        def request(operation, payload, timeout):
            if operation == "read" and payload.get("selector") == "#read-1":
                raise RuntimeError("Unexpected backend failure")
            return original(operation, payload, timeout)

        self.backends["chrome"].request = request
        self.start(self.read(1, "chrome"), self.call(2, "read_page", browser="chrome", url=URL, max_chars=0),
                   self.read(3, "chrome"))
        self.assertEqual([(r["id"], r["error"]["code"]) for r in (self.reply(), self.reply())], [(1, -32603), (2, -32602)])
        self.assertEqual(self.reply()["id"], 3)


if __name__ == "__main__":
    unittest.main()
