import json
import os
import subprocess
import unittest
from unittest.mock import patch

import bridge


class BridgeTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"AGENT_BROWSER_SAFARI_PROFILE": "ignored-legacy-setting"})
        env.start()
        self.addCleanup(env.stop)

    def test_host_frame_leaves_profile_selection_to_the_signed_bundle(self):
        payload = {"image_ref": "a" * 32, "offset": 0}

        def host(argv, **kwargs):
            self.assertEqual(argv[1:], ["ipc"])
            message = json.loads(kwargs["input"])
            self.assertEqual(message["v"], 5)
            self.assertNotIn("profile", message)
            self.assertEqual(message["operation"], "capture_chunk")
            self.assertEqual(message["payload"], payload)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"v": bridge.VERSION, "id": message["id"],
                                                                     "status": "ok", "data": "AAAA", "next_offset": 4}).encode())

        with patch.object(bridge.subprocess, "run", side_effect=host):
            self.assertEqual(bridge.request("capture_chunk", payload, 5), {"status": "ok", "data": "AAAA", "next_offset": 4})

    def test_matching_old_host_rejection_reports_update_without_retry(self):
        for version, status in ((1, "invalid_request"), (4, "protocol_mismatch"), (5, "protocol_mismatch"), (6, "protocol_mismatch")):
            def old_host(argv, **kwargs):
                message = json.loads(kwargs["input"])
                return subprocess.CompletedProcess(argv, 0, json.dumps({"v": version, "id": message["id"],
                                                                         "status": status}).encode())

            with self.subTest(version=version), patch.object(bridge.subprocess, "run", side_effect=old_host) as run:
                self.assertEqual(bridge.request("status", {}, 5),
                                 {"status": "disconnected", "update_required": True})
                run.assert_called_once()

    def test_pre_dispatch_no_binding_is_not_an_uncertain_write(self):
        def host(argv, **kwargs):
            frame = json.loads(kwargs["input"])
            return subprocess.CompletedProcess(argv, 0, json.dumps({"v": bridge.VERSION, "id": frame["id"], "status": "profile_required"}).encode())

        with patch.dict(os.environ, {}, clear=True), patch.object(bridge.subprocess, "run", side_effect=host):
            for operation in ("status", "front_open_restore", "qualify_window"):
                self.assertEqual(bridge.request(operation, {}, 5), {"status": "profile_required"})

    def test_qualification_accepts_only_empty_payload_and_returns_no_browser_data(self):
        with patch.object(bridge.subprocess, "run") as run:
            for payload in (None, {"url": "https://example.com/"}, {"arm": "true"}):
                self.assertEqual(bridge.request("qualify_window", payload, 5), {"status": "invalid_request"})
            run.assert_not_called()

        blocked = "qualification_blocked"
        cases = [("candidate_observed", {}, {"status": "candidate_observed"}),
                 ("candidate_observed", {"ref": "unsafe"}, {"status": "unconfirmed"}),
                 ("unconfirmed", {}, {"status": "unconfirmed"}), ("ok", {}, {"status": "unconfirmed"}),
                 (blocked, {}, {"status": "unconfirmed"}),
                 (blocked, {"reason": "other"}, {"status": "unconfirmed"}),
                 (blocked, {"reason": ["lease_expired"]}, {"status": "unconfirmed"}),
                 (blocked, {"reason": "lease_expired", "ref": "unsafe"}, {"status": "unconfirmed"}),
                 (blocked, {"reason": "lease_expired", "id": "0" * 32}, {"status": "unconfirmed"})]
        cases.extend((blocked, {"reason": reason}, {"status": blocked, "reason": reason})
                     for reason in bridge.QUALIFICATION_BLOCK_REASONS)
        for status, extras, expected in cases:
            def host(argv, **kwargs):
                message = json.loads(kwargs["input"])
                self.assertEqual((message["operation"], message["payload"]), ("qualify_window", {}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"v": bridge.VERSION, "id": message["id"],
                                                                         "status": status, **extras}).encode())

            with self.subTest(status=status, extras=extras), patch.object(bridge.subprocess, "run", side_effect=host) as run:
                self.assertEqual(bridge.request("qualify_window", {}, 5), expected)
                run.assert_called_once()

    def test_native_diagnostic_needs_no_profile_and_exposes_only_fixed_outcomes(self):
        operation = "qualify_window_diagnose"
        blocked = "qualification_blocked"
        disconnected = {"status": "disconnected"}
        with patch.object(bridge.subprocess, "run") as run:
            for payload in (None, {"profile": "unsafe"}, {"url": "https://example.com/"}):
                self.assertEqual(bridge.request(operation, payload, 5), {"status": "invalid_request"})
            run.assert_not_called()

        cases = [("qualification_ready", {}, {"status": "qualification_ready"}),
                 ("qualification_ready", {"title": "unsafe"}, disconnected),
                 ("candidate_observed", {}, disconnected), ("invalid_request", {}, disconnected),
                 (blocked, {}, disconnected), (blocked, {"reason": "unsafe"}, disconnected),
                 (blocked, {"reason": ["accessibility_query_failed"]}, disconnected),
                 (blocked, {"reason": "accessibility_query_failed", "profile": "unsafe"}, disconnected)]
        cases.extend((blocked, {"reason": reason}, {"status": blocked, "reason": reason})
                     for reason in bridge.QUALIFICATION_DIAGNOSTIC_REASONS)
        for status, extras, expected in cases:
            def host(argv, **kwargs):
                frame = json.loads(kwargs["input"])
                self.assertEqual(set(frame), {"v", "id", "operation", "payload", "expires"})
                self.assertEqual((frame["v"], frame["operation"], frame["payload"]), (bridge.VERSION, operation, {}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"v": bridge.VERSION, "id": frame["id"],
                                                                         "status": status, **extras}).encode())

            with self.subTest(status=status, extras=extras), patch.dict(os.environ, {"AGENT_BROWSER_SAFARI_PROFILE": ""}), \
                    patch.object(bridge.subprocess, "run", side_effect=host) as run:
                self.assertEqual(bridge.request(operation, {}, 5), expected)
                run.assert_called_once()

    def test_subprocess_timeout_distinguishes_reads_from_possible_writes(self):
        with patch.object(bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired("ipc", 5)):
            for operation, payload, status in (("page", {"kind": "info"}, "timeout"),
                                                ("page", {"kind": "click"}, "action_unconfirmed"),
                                                ("tab", {"kind": "navigate"}, "action_unconfirmed"),
                                                ("front_open", {}, "action_unconfirmed"),
                                                ("run_background_js", {"source": "return 1;"}, "action_unconfirmed"),
                                                ("front_open_restore", {}, "safari_window_unconfirmed"),
                                                ("personal_open_target_restore", {"url": "https://example.org/target"}, "safari_window_unconfirmed"),
                                                ("open", {}, "open_unconfirmed"),
                                                ("close", {}, "cleanup_unconfirmed"),
                                                ("qualify_window", {}, "unconfirmed"),
                                                ("qualify_window_diagnose", {}, "timeout"),
                                                ("capture", {}, "timeout")):
                with self.subTest(operation=operation, payload=payload):
                    self.assertEqual(bridge.request(operation, payload, 5), {"status": status})

    def test_front_window_accepts_only_empty_payload_and_fixed_metadata(self):
        operation = "front_open_restore"
        with patch.object(bridge.subprocess, "run") as run:
            for payload in (None, {"url": "https://example.com/private"}, {"approved": True}):
                self.assertEqual(bridge.request(operation, payload, 5), {"status": "invalid_request"})
            run.assert_not_called()
        unknown = {"status": "safari_window_unconfirmed"}
        candidate = {"status": "safari_window_candidate", "focus": "restored", "verification_required": True}
        cases = [(candidate, candidate), (unknown, unknown), ({**candidate, "ref": "unsafe"}, unknown),
                 ({**candidate, "focus": "unsafe"}, unknown), ({**candidate, "verification_required": 1}, unknown),
                 ({"status": "safari_window_blocked", "reason": "unknown"}, unknown)]
        for reason in bridge.FRONT_WINDOW_BLOCK_REASONS:
            refusal = {"status": "safari_window_blocked", "reason": reason}
            cases.append((refusal, refusal))
        for reply, expected in cases:
            def host(argv, **kwargs):
                frame = json.loads(kwargs["input"])
                self.assertEqual((frame["operation"], frame["payload"]), (operation, {}))
                self.assertNotIn("trace_front_window", frame)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                return subprocess.CompletedProcess(argv, 0, json.dumps({"v": bridge.VERSION, "id": frame["id"], **reply}).encode())

            with self.subTest(reply=reply), patch.object(bridge.subprocess, "run", side_effect=host) as run:
                self.assertEqual(bridge.request(operation, {}, 5), expected)
                run.assert_called_once()

    def test_front_window_trace_only_changes_private_frame_and_stderr(self):
        def host(argv, **kwargs):
            frame = json.loads(kwargs["input"])
            self.assertIs(frame["trace_front_window"], True)
            self.assertEqual(frame["payload"], {})
            self.assertIsNone(kwargs["stderr"])
            reply = {"v": bridge.VERSION, "id": frame["id"], "status": "safari_window_unconfirmed"}
            return subprocess.CompletedProcess(argv, 0, json.dumps(reply).encode())

        with patch.object(bridge.subprocess, "run", side_effect=host) as run:
            self.assertEqual(bridge.request("status", {}, 5, trace_front_window=True), {"status": "invalid_request"})
            self.assertEqual(bridge.request("front_open_restore", {}, 5, trace_front_window=True),
                             {"status": "safari_window_unconfirmed"})
            run.assert_called_once()

    def test_personal_window_accepts_only_host_verified_created_tab_metadata(self):
        operation = "personal_open_target_restore"
        payload = {"url": "https://example.org/target"}
        with patch.object(bridge.subprocess, "run") as run:
            for bad in (None, {}, {"url": "about:blank"}, {"url": "https://user@example.org/"}, {**payload, "profile": "Personal"}):
                self.assertEqual(bridge.request(operation, bad, 5), {"status": "invalid_request"})
            run.assert_not_called()
        verified = {"status": "ok", "focus": "restored", "personal_verified": True, "created": True,
                    "tab": {"ref": "verified-tab", "url": payload["url"], "title": "Target"}}
        unknown = {"status": "safari_window_unconfirmed"}
        refusal = {"status": "safari_window_blocked", "reason": "personal_profile_required"}
        already = {**verified, "focus": "already_safari"}
        unchanged = {**verified, "focus": "unchanged", "redirect_tracking": True}
        cases = [(verified, verified), (already, already), (unchanged, unchanged), (refusal, refusal), (unknown, unknown),
                 ({key: value for key, value in verified.items() if key != "tab"}, unknown),
                 ({**verified, "personal_verified": 1}, unknown), ({**verified, "personal_verified": False}, unknown),
                 ({**verified, "focus": "unconfirmed"}, unknown), ({**verified, "focus": "user_changed"}, unknown),
                 ({**verified, "tab": []}, unknown), ({**verified, "created": 1}, unknown),
                 ({**verified, "redirect_tracking": 1}, unknown), ({**verified, "ownership": "not-authorized"}, unknown),
                 ({**refusal, "tab": {}}, unknown),
                 ({"status": "invalid_request"}, {"status": "disconnected", "update_required": True}),
                 ({"status": "safari_window_candidate", "focus": "restored", "verification_required": True}, unknown)]
        for reason in ("original_foreground_unavailable", "original_foreground_changed", "safari_tab_activation_changed",
                       "dispatch_authorization_unavailable"):
            blocked = {"status": "safari_window_blocked", "reason": reason}
            cases.append((blocked, blocked))
        for reply, expected in cases:
            def host(argv, **kwargs):
                frame = json.loads(kwargs["input"])
                self.assertEqual(set(frame), {"v", "id", "operation", "payload", "expires"})
                self.assertEqual((frame["v"], frame["payload"]), (bridge.VERSION, payload if frame["operation"] == operation else {}))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"v": bridge.VERSION, "id": frame["id"], **reply}).encode())

            with self.subTest(reply=reply), patch.object(bridge.subprocess, "run", side_effect=host) as run:
                self.assertEqual(bridge.request(operation, payload, 5), expected)
                self.assertEqual(json.loads(run.call_args.kwargs["input"])["operation"], operation)
                if reply == verified or reply == refusal:
                    self.assertEqual(bridge.request("front_open_restore", {}, 5), unknown)

    def test_uninstall_plan_requires_user_action_without_dispatch(self):
        with patch.object(bridge.subprocess, "run") as run:
            plan = bridge.uninstall_plan()
        run.assert_not_called()
        self.assertEqual(plan["status"], "removal_guidance")
        self.assertIn("Automatic uninstall", plan["instructions"])
        self.assertIn("Safari > Settings > Extensions", plan["instructions"])
