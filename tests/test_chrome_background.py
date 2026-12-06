from contextlib import nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch


SOURCE = Path(__file__).resolve().parents[1] / "chrome-background"
spec = importlib.util.spec_from_file_location("bridge", SOURCE / "bridge.py")
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


class BackgroundTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))
        self.env = dict(os.environ, HOME=home, PYTHONNOUSERSITE="1")
        self.runtime = self.enterContext(patch.object(Path, "home", return_value=Path(home)))
        # INSTALL is fixed at import time; without this the tests read the machine's real installation.
        self.enterContext(patch.object(bridge, "INSTALL", Path(home) / "Library/Application Support/agent-browser/chrome-background"))
        self.addCleanup(self.clean_runtime)
        self.enterContext(patch.object(bridge, "RECONNECT_WAIT", 0))

    def clean_runtime(self):
        directory = bridge.runtime_dir()
        directory.rmdir()

    @staticmethod
    def bundled():
        return json.loads((SOURCE / "extension/manifest.json").read_bytes())["version"]

    def start_host(self):
        origin = bridge.extension_origin(SOURCE / "extension")
        process = self.enterContext(subprocess.Popen(
            [sys.executable, str(SOURCE / "bridge.py"), "host", origin],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self.env,
        ))
        self.addCleanup(self.stop_host, process)
        return process

    def stop_host(self, process):
        process.stdin.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def wait_for_hosts(self, count):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if len(list(bridge.runtime_dir().glob("host-*/socket"))) == count:
                return
            time.sleep(0.02)
        self.fail("Native host did not bind its socket")

    def production_round_trip(self, host, operation, payload, replies):
        observed = []

        def extension():
            message = bridge.receive(host.stdout.fileno(), time.monotonic() + 3)
            observed.append(message)
            for reply in replies(message):
                host.stdin.write(reply)
                host.stdin.flush()

        thread = threading.Thread(target=extension)
        thread.start()
        try:
            return bridge.request(operation, payload, 3), observed
        finally:
            thread.join(3)
            self.assertFalse(thread.is_alive())

    def test_native_versioned_round_trip(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        response, observed = self.production_round_trip(host, "find", {"url": "https://example.com"},
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "tabs": []})])
        self.assertEqual(response, {"status": "ok", "tabs": []})
        self.assertEqual(len(observed), 1)
        self.assertEqual(observed[0]["operation"], "find")
        self.assertEqual(observed[0]["payload"], {"url": "https://example.com"})
        self.assertNotIn("url", observed[0])  # A legacy receiver can't perform a write.

    def test_native_rejects_unversioned_open(self):
        with self.assertRaisesRegex(ValueError, "Invalid Chrome background request"):
            bridge.native_request({"url": "https://example.com/", "expires": int((time.time() + 3) * 1000)})

    def test_reencoding_an_oversize_response_does_not_disconnect(self):
        host = self.start_host()
        self.wait_for_hosts(1)

        def oversized(req):
            # Native UTF-8 fits but ASCII-escaped JSON is too large.
            content = json.dumps({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "text": "界" * 12000}, ensure_ascii=False).encode()
            return [bridge.struct.pack("=I", len(content)) + content]

        response, _ = self.production_round_trip(host, "read", {}, oversized)
        self.assertEqual(response, {"status": "response_too_large"})
        response, _ = self.production_round_trip(host, "status", None,
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "version": self.bundled()})])
        self.assertEqual(response, {"status": "ok"})

    def test_oversize_native_frame_replies_before_retiring_connection(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        response, _ = self.production_round_trip(host, "open", {"url": "https://example.com"},
            lambda req: [bridge.struct.pack("=I", bridge.LIMIT + 1)])
        self.assertEqual(response, {"status": "open_unconfirmed"})
        self.assertEqual(host.wait(3), 0)

    def test_legacy_extension_reply_reports_update_not_connected(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        response, _ = self.production_round_trip(host, "status", None,
            lambda req: [bridge.frame({"error": "Chrome background open requires an HTTP(S) URL"})])
        self.assertEqual(response, {"status": "disconnected", "update_required": True})

    def test_live_prior_version_host_or_worker_reports_update_without_replay(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        for operation, prior_status, expected in (
            ("status", "invalid_request", {"status": "disconnected", "update_required": True}),
            ("open", "protocol_mismatch", {"status": "disconnected", "update_required": True}),
            ("close", "protocol_mismatch", {"status": "cleanup_instance_changed"}),
        ):
            with self.subTest(operation=operation):
                response, observed = self.production_round_trip(host, operation, {},
                    lambda req: [bridge.frame({"v": 3, "id": req["id"], "status": prior_status})])
                self.assertEqual(response, expected)
                self.assertEqual([req["v"] for req in observed], [bridge.PROTOCOL])
                self.assertEqual(select.select([host.stdout], [], [], 0)[0], [])

    def test_request_does_not_retry_uncertain_writes(self):
        for operation, status in (("open", "open_unconfirmed"), ("close", "cleanup_unconfirmed"),
                                  ("uninstall", "uninstall_unverified")):
            with self.subTest(operation=operation):
                client = Mock()
                with patch.object(bridge, "connected_client", return_value=nullcontext(client)) as connect, \
                        patch.object(bridge, "verified_wake_profile", return_value=None), \
                        patch.object(bridge, "receive", side_effect=EOFError):
                    self.assertEqual(bridge.request(operation, {}, 3), {"status": status})
                connect.assert_called_once()
                client.sendall.assert_called_once()

    def test_old_uninstall_marker_does_not_verify_removal_or_touch_local_files(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        with patch.object(bridge, "CHROME", Path.home() / "chrome"), \
                patch.object(bridge, "INSTALL", Path.home() / "install"), \
                patch.object(sys, "stdout", io.StringIO()):
            bridge.install()
            files = [bridge.host_manifest(), bridge.INSTALL / "native-host", bridge.INSTALL / "extension/manifest.json"]
            original = [file.read_bytes() for file in files]
            response, observed = self.production_round_trip(host, "uninstall", {},
                lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "uninstall_dispatched"})])
            self.assertEqual(response, {"status": "uninstall_unverified"})
            self.assertEqual([(req["operation"], req["payload"]) for req in observed], [("uninstall", {})])
            self.assertEqual([file.read_bytes() for file in files], original)

    def test_uninstall_can_report_a_browser_rejection_without_replay(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        response, observed = self.production_round_trip(host, "uninstall", {},
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "uninstall_rejected"})])
        self.assertEqual(response, {"status": "uninstall_rejected"})
        self.assertEqual([(req["operation"], req["payload"]) for req in observed], [("uninstall", {})])
        response, _ = self.production_round_trip(host, "status", {},
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "version": self.bundled()})])
        self.assertEqual(response, {"status": "ok"})

    def test_connected_extension_with_another_or_no_version_requires_update(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        for reported in ({}, {"version": "0.0.1"}, {"version": 5}, {"version": None}):
            with self.subTest(reported=reported):
                response, _ = self.production_round_trip(host, "status", {},
                    lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", **reported})])
                self.assertEqual(response, {"status": "disconnected", "update_required": True})
        # Only status is gated; other operations never receive or expose a version.
        response, _ = self.production_round_trip(host, "find", {"url": "https://example.com"},
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "tabs": []})])
        self.assertEqual(response, {"status": "ok", "tabs": []})

    def test_capture_chunk_fits_native_frame(self):
        host = self.start_host()
        self.wait_for_hosts(1)
        payload = {"image_ref": "3a552cbc-80f7-4744-b511-17778bbb8c70", "offset": 0}
        chunk = {"status": "ok", "data": "a" * 48000, "next_offset": 48000}
        response, observed = self.production_round_trip(host, "capture_chunk", payload,
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], **chunk})])
        self.assertEqual(response, chunk)
        self.assertEqual([(req["operation"], req["payload"]) for req in observed], [("capture_chunk", payload)])

    def test_status_reports_missing_pending_disconnected_and_update_without_launch(self):
        with patch.object(bridge, "CHROME", Path.home() / "chrome"), \
                patch.object(bridge, "INSTALL", Path.home() / "install"), \
                patch.object(sys, "stdout", io.StringIO()):
            self.assertEqual(bridge.request("status", {}, 3), {"status": "extension_required"})
            bridge.install(open_settings=False)
            self.assertEqual(bridge.request("status", {}, 3), {"status": "pending"})
            origin = bridge.extension_origin(bridge.INSTALL / "extension")
            profile = bridge.CHROME / "Default"
            profile.mkdir()
            (profile / "Preferences").write_text(json.dumps({"extensions": {"settings": {origin.split("/")[2]: {"location": 4}}}}))
            self.assertEqual(bridge.request("status", {}, 3), {"status": "disconnected"})
            target = bridge.INSTALL / "extension/manifest.json"
            target.write_text(json.dumps(dict(json.loads(target.read_bytes()), version="2.0.0")))
            self.assertEqual(bridge.request("status", {}, 3), {"status": "disconnected", "update_required": True})
            bridge.install(open_settings=False)
            self.assertFalse(bridge.staged_update_required())
            self.assertEqual(bridge.request("status", {}, 3), {"status": "disconnected"})

    def stage_wake_setup(self):
        self.enterContext(patch.object(bridge, "CHROME", Path.home() / "chrome"))
        self.enterContext(patch.object(bridge, "INSTALL", Path.home() / "install"))
        self.enterContext(patch.object(bridge.sys, "platform", "darwin"))
        profile = bridge.CHROME / "Profile 2"
        profile.mkdir(parents=True)
        local_state = bridge.CHROME / "Local State"
        local_state.write_text(json.dumps({"profile": {"info_cache": {profile.name: {"name": "Work"}}}}))
        with patch.object(sys, "stdout", io.StringIO()):
            bridge.install()
        identifier = bridge.extension_origin(SOURCE / "extension").split("/")[2]
        entry = {"location": 4, "path": str(bridge.INSTALL / "extension"), "disable_reasons": []}
        settings = {"extensions": {"settings": {identifier: entry}}}
        (profile / "Preferences").write_text(json.dumps({"extensions": {"ui": {"developer_mode": True}}}))
        prefs = profile / "Secure Preferences"
        prefs.write_text(json.dumps(settings))
        return profile, prefs, settings, entry

    def test_wake_uses_status_only_and_one_bounded_attempt(self):
        profile, _, _, _ = self.stage_wake_setup()
        client = Mock()
        with patch.object(bridge, "connected_client", side_effect=[nullcontext(None), nullcontext(None), nullcontext(client)]) as connect, \
                patch.object(bridge, "notify_running_chrome", return_value=True) as notify, \
                patch.object(bridge, "receive", return_value={"v": bridge.PROTOCOL, "id": "0" * 32, "status": "ok", "version": self.bundled()}), \
                patch.object(bridge.secrets, "token_hex", return_value="0" * 32):
            self.assertEqual(bridge.request("wake", {}, 5), {"status": "ok"})
        initial_deadline = connect.call_args_list[0].args[0]
        wake_deadline = notify.call_args.args[1]
        notify.assert_called_once_with(profile.name, wake_deadline)
        self.assertLess(wake_deadline, initial_deadline)
        self.assertEqual(connect.call_args_list[-1].args[0], wake_deadline)
        client.sendall.assert_called_once()
        message = json.loads(client.sendall.call_args.args[0][4:])
        self.assertEqual((message["operation"], message["payload"]), ("status", {}))
        self.assertEqual(bridge.request("wake", {"url": "https://example.com"}, 5), {"status": "invalid_request"})
        with self.assertRaisesRegex(ValueError, "Invalid Chrome background request"):
            bridge.native_request(dict(message, operation="wake"))

    def test_no_wake_for_ordinary_requests_or_when_host_reconnects_itself(self):
        self.stage_wake_setup()
        with patch.object(bridge, "notify_running_chrome") as notify:
            self.assertFalse(bridge.check_setup())
            for operation in ("status", "find", "open", "read"):
                self.assertEqual(bridge.request(operation, {}, 3), {"status": "disconnected"})
            self.assertEqual(bridge.request("close", {}, 3), {"status": "cleanup_instance_changed"})
            for connected_on_first_check in (True, False):
                client = Mock()
                connections = [nullcontext(client)] if connected_on_first_check else [nullcontext(None), nullcontext(client)]
                with patch.object(bridge, "connected_client", side_effect=connections), \
                        patch.object(bridge, "receive", return_value={"v": bridge.PROTOCOL, "id": "0" * 32, "status": "ok", "version": self.bundled()}), \
                        patch.object(bridge.secrets, "token_hex", return_value="0" * 32):
                    self.assertEqual(bridge.request("wake", {}, 5), {"status": "ok"})
            notify.assert_not_called()

    def test_passive_recovery_before_send_shares_budget_across_operations(self):
        client = Mock()
        payload = {"kind": "fill", "ref": "original", "text": "fixture"}
        with patch.object(bridge, "RECONNECT_WAIT", 32), \
                patch.object(bridge, "setup_state", return_value="loaded"), \
                patch.object(bridge, "staged_update_required", return_value=False), \
                patch.object(bridge, "connected_client", return_value=nullcontext(None)), \
                patch.object(bridge, "reconnect_client", return_value=nullcontext(client)) as reconnect, \
                patch.object(bridge, "woken_client") as wake, \
                patch.object(bridge, "receive", return_value={"v": bridge.PROTOCOL, "id": "0" * 32, "status": "target_changed"}), \
                patch.object(bridge.secrets, "token_hex", return_value="0" * 32), bridge.recovery_scope():
            self.assertEqual(bridge.request_with_recovery("page", payload, 5), {"status": "target_changed"})
            self.assertEqual(bridge.request_with_recovery("list", {}, 5), {"status": "disconnected"})
            reconnect.assert_called_once()
            wake.assert_not_called()
            client.sendall.assert_called_once()
            self.assertEqual(json.loads(client.sendall.call_args.args[0][4:])["payload"], payload)

    def test_open_reconciliation_uses_remaining_reconnect_allowance_or_bounded_extra_wait(self):
        for available, wait in ((True, 32), (False, 3)):
            with self.subTest(available=available), bridge.recovery_scope():
                bridge.recovery_available.set(available)
                with patch.object(bridge, "RECONNECT_WAIT", 32), \
                        patch.object(bridge.time, "monotonic", return_value=100), \
                        patch.object(bridge, "connected_client", return_value=nullcontext(None)), \
                        patch.object(bridge, "setup_state", return_value="loaded"), \
                        patch.object(bridge, "staged_update_required", return_value=False), \
                        patch.object(bridge, "reconnect_client", return_value=nullcontext(None)) as reconnect:
                    self.assertEqual(bridge.request_with_recovery("find", {"url": "https://example.com"}, 5,
                                                                  reconcile_open=True), {"status": "disconnected"})
                    self.assertEqual(bridge.request_with_recovery("list", {}, 5), {"status": "disconnected"})
                reconnect.assert_called_once_with(100 + wait)

    def test_interrupted_reads_replay_once_with_original_payload_but_writes_never_replay(self):
        for operation, kind, replay, status in (
            ("list", None, True, "ok"), ("read", None, True, "target_changed"),
            ("page", "extract", True, "target_changed"), ("capture", None, True, "target_changed"),
            ("open", None, False, "open_unconfirmed"), ("front_open", None, False, "open_unconfirmed"),
            ("tab", "navigate", False, "action_unconfirmed"), ("tab", "activate", False, "action_unconfirmed"),
            ("page", "fill", False, "action_unconfirmed"), ("page", "select", False, "action_unconfirmed"),
            ("page", "scroll", False, "action_unconfirmed"), ("capture_chunk", None, False, "disconnected"),
        ):
            with self.subTest(operation=operation, kind=kind):
                client, recovered = Mock(), Mock()
                payload = {"ref": "original", **({"kind": kind} if kind else {})}
                with patch.object(bridge, "RECONNECT_WAIT", 32), \
                        patch.object(bridge, "setup_state", return_value="loaded"), \
                        patch.object(bridge, "staged_update_required", return_value=False), \
                        patch.object(bridge, "connected_client", return_value=nullcontext(client)), \
                        patch.object(bridge, "reconnect_client", return_value=nullcontext(recovered)) as reconnect, \
                        patch.object(bridge, "verified_wake_profile") as verify, \
                        patch.object(bridge.secrets, "token_hex", side_effect=["1" * 32, "2" * 32]), \
                        patch.object(bridge, "receive", side_effect=[EOFError(), {"v": bridge.PROTOCOL, "id": "2" * 32, "status": status}]):
                    self.assertEqual(bridge.request(operation, payload, 5)["status"], status)
                verify.assert_not_called()
                client.sendall.assert_called_once()
                if replay:
                    reconnect.assert_called_once()
                    recovered.sendall.assert_called_once()
                    self.assertEqual(json.loads(recovered.sendall.call_args.args[0][4:])["payload"], payload)
                else:
                    reconnect.assert_not_called()
                    recovered.sendall.assert_not_called()

    def test_close_eof_requires_one_matching_zero_window_snapshot(self):
        profile, _, _, _ = self.stage_wake_setup()
        empty = {"status": "ok", "windows": [], "can_create_window": True}
        for operation, payload, confirmed, uncertain in (
            ("tab", {"kind": "close", "ref": "original", "expected_url": "https://example.com/"},
             "ok", "action_unconfirmed"),
            ("close", {"ref": "original", "ownership": "owner"}, "closed", "cleanup_unconfirmed"),
        ):
            for case, snapshot in (
                ("empty", empty),
                ("window present", dict(empty, windows=[{"ref": "window"}])),
                ("ineligible window present", dict(empty, can_create_window=False)),
                ("no reconnect", None),
                ("snapshot error", {"status": "window_snapshot_unavailable"}),
                ("malformed windows", dict(empty, windows={})),
                ("malformed flag", dict(empty, can_create_window=1)),
                ("malformed last focused ref", dict(empty, last_focused_ref="window")),
                ("wrong reply id", dict(empty, id="wrong")),
                ("snapshot EOF", EOFError()),
            ):
                with self.subTest(operation=operation, case=case):
                    client, recovered = Mock(), Mock()
                    connection = recovered if snapshot is not None else None
                    reply = ({"v": bridge.PROTOCOL, "id": "2" * 32, **snapshot}
                             if isinstance(snapshot, dict) else snapshot)
                    with patch.object(bridge, "connected_client", side_effect=[
                            nullcontext(client), nullcontext(None), *([nullcontext(recovered)] if connection else []),
                         ]) as connect, \
                            patch.object(bridge, "notify_running_chrome", return_value=connection is not None) as notify, \
                            patch.object(bridge, "reconnect_client", return_value=nullcontext(None)) as reconnect, \
                            patch.object(bridge.secrets, "token_hex", side_effect=["1" * 32, "2" * 32]), \
                            patch.object(bridge, "receive", side_effect=[EOFError(), reply]) as receive:
                        result = bridge.request_with_recovery(operation, payload, 1)
                    self.assertEqual(result, {"status": confirmed if case == "empty" else uncertain})
                    client.sendall.assert_called_once()
                    original = json.loads(client.sendall.call_args.args[0][4:])
                    self.assertEqual((original["operation"], original["payload"]), (operation, payload))
                    request_deadline, confirm_deadline = [call.args[0] for call in connect.call_args_list[:2]]
                    self.assertLessEqual(confirm_deadline, request_deadline + bridge.CLOSE_CONFIRM_WAIT)
                    notify.assert_called_once()
                    self.assertEqual(notify.call_args.args[0], profile.name)
                    self.assertLessEqual(notify.call_args.args[1], confirm_deadline)
                    if connection is None:
                        reconnect.assert_called_once_with(confirm_deadline)
                        recovered.sendall.assert_not_called()
                        receive.assert_called_once()
                    else:
                        reconnect.assert_not_called()
                        recovered.sendall.assert_called_once()
                        snapshot_request = json.loads(recovered.sendall.call_args.args[0][4:])
                        self.assertEqual((snapshot_request["operation"], snapshot_request["payload"]),
                                         ("window_snapshot", {}))
                        self.assertNotEqual(snapshot_request["id"], original["id"])
                        self.assertEqual(receive.call_count, 2)
                        self.assertEqual(receive.call_args.args[1], confirm_deadline)

    def test_close_eof_does_not_snapshot_in_another_or_ambiguous_profile(self):
        client = Mock()
        for profiles in ([None, "Default"], ["Default", "Profile 2"], ["Default", "Default", None]):
            with self.subTest(profiles=profiles), \
                    patch.object(bridge, "verified_wake_profile", side_effect=profiles), \
                    patch.object(bridge, "connected_client", return_value=nullcontext(client)), \
                    patch.object(bridge, "woken_client", return_value=nullcontext(Mock())) as wake, \
                    patch.object(bridge, "receive", side_effect=EOFError) as receive:
                client.reset_mock()
                self.assertEqual(bridge.request("tab", {"kind": "close"}, 1), {"status": "action_unconfirmed"})
                client.sendall.assert_called_once()
                receive.assert_called_once()
                self.assertEqual(wake.call_count, int(len(profiles) == 3))

    def test_close_failures_other_than_eof_do_not_send_a_snapshot(self):
        for operation, payload, status in (("tab", {"kind": "close"}, "action_unconfirmed"),
                                           ("close", {}, "cleanup_unconfirmed")):
            for error in (TimeoutError, ConnectionResetError, ValueError):
                with self.subTest(operation=operation, error=error), \
                        patch.object(bridge, "connected_client", return_value=nullcontext(Mock())), \
                        patch.object(bridge, "verified_wake_profile", return_value="Default"), \
                        patch.object(bridge, "woken_client") as wake, \
                        patch.object(bridge, "receive", side_effect=error) as receive:
                    self.assertEqual(bridge.request(operation, payload, 1), {"status": status})
                    receive.assert_called_once()
                    wake.assert_not_called()

    def test_reconnect_client_waits_only_until_deadline(self):
        now = [100.0]
        def sleep(delay):
            now[0] += delay
        with patch.object(bridge.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(bridge.time, "sleep", side_effect=sleep), \
                patch.object(bridge, "connected_client", return_value=nullcontext(None)) as connect:
            with bridge.reconnect_client(100.5) as result:
                self.assertIsNone(result)
        self.assertEqual(now[0], 100.5)
        self.assertEqual(connect.call_count, 2)

    def test_partial_send_and_malformed_read_never_replay(self):
        client = Mock()
        client.sendall.side_effect = BrokenPipeError()
        with patch.object(bridge, "connected_client", return_value=nullcontext(client)), \
                patch.object(bridge, "reconnect_client") as reconnect:
            self.assertEqual(bridge.request("tab", {"kind": "navigate"}, 5), {"status": "action_unconfirmed"})
            client.sendall.side_effect = None
            with patch.object(bridge, "receive", return_value={"status": "ok"}):
                self.assertEqual(bridge.request("list", {}, 5), {"status": "disconnected"})
            reconnect.assert_not_called()

    def test_wake_requires_unambiguous_enabled_regular_profile_and_current_registration(self):
        profile, prefs, settings, entry = self.stage_wake_setup()
        self.assertEqual(bridge.wake_profile(), profile.name)
        for name in ("popup.html", "popup.css", "popup.js", "icon-16.png", "icon-128.png"):
            with self.subTest(file=name):
                target = bridge.INSTALL / "extension" / name
                original = target.read_bytes()
                target.write_bytes(b"modified")
                self.assertIsNone(bridge.wake_profile())
                target.write_bytes(original)
        for fields in ({"disable_reasons": [1]}, {"disable_reasons": 1}, {"state": 0}, {"blacklist_state": 1},
                       {"path": "/other/extension"}, {"location": 8}):
            with self.subTest(fields=fields):
                entry.update(fields)
                prefs.write_text(json.dumps(settings))
                self.assertIsNone(bridge.wake_profile())
                for field in fields:
                    entry.pop(field)
                entry.update(location=4, path=str(bridge.INSTALL / "extension"), disable_reasons=[])
        prefs.write_text(json.dumps(settings))
        main_prefs = profile / "Preferences"
        before = main_prefs.read_bytes()
        main_prefs.write_text(json.dumps({"extensions": {"ui": {"developer_mode": False}}}))
        self.assertIsNone(bridge.wake_profile())
        main_prefs.write_bytes(before)
        local_state = bridge.CHROME / "Local State"
        state = local_state.read_bytes()
        for attrs in ({"is_omitted": True}, {"is_ephemeral": True}, {"force_signin_profile_locked": True}):
            local_state.write_text(json.dumps({"profile": {"info_cache": {profile.name: attrs}}}))
            self.assertIsNone(bridge.wake_profile())
        local_state.write_bytes(state)
        copy = bridge.CHROME / "Undiscoverable Profile"
        copy.mkdir()
        other = copy / "Preferences"
        other.write_text(json.dumps(settings))
        with patch.object(bridge, "notify_running_chrome") as notify:
            self.assertEqual(bridge.request("wake", {}, 3), {"status": "disconnected"})
            other.write_text("invalid JSON")
            self.assertEqual(bridge.request("wake", {}, 3), {"status": "disconnected"})
            other.unlink()
            host = bridge.INSTALL / "bridge.py"
            host.write_text("PROTOCOL = 1\n")
            self.assertEqual(bridge.request("wake", {}, 3), {"status": "disconnected"})
            host.write_text(f"PROTOCOL = {bridge.PROTOCOL}\n")
            manifest = bridge.host_manifest()
            registration = json.loads(manifest.read_bytes())
            manifest.write_text(json.dumps(dict(registration, allowed_origins=["chrome-extension://wrong/"])))
            self.assertEqual(bridge.request("wake", {}, 3), {"status": "disconnected"})
            notify.assert_not_called()

    def test_wake_sends_only_silent_profile_load_to_verified_live_singleton(self):
        profile, _, _, _ = self.stage_wake_setup()
        pid = 314
        target = Path.home() / "singleton" / "SingletonSocket"
        target.parent.mkdir(mode=0o700)
        listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        listener.bind(str(target))
        listener.listen()
        listener.settimeout(3)
        (bridge.CHROME / "SingletonSocket").symlink_to(target)
        (bridge.CHROME / "SingletonLock").symlink_to(f"{socket.gethostname()}-{pid}")
        (bridge.CHROME / "SingletonCookie").symlink_to("cookie")
        remote_cookie = target.parent / "SingletonCookie"
        remote_cookie.symlink_to("wrong")
        executable = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        with patch.object(bridge, "singleton_peer_pid", return_value=pid) as peer, \
                patch.object(bridge, "chrome_executable", return_value=executable), \
                patch.object(bridge, "chrome_has_no_windows", return_value=False) as no_windows:
            deadline = lambda: time.monotonic() + 3
            self.assertFalse(bridge.notify_running_chrome(profile.name, deadline()))
            peer.assert_not_called()
            remote_cookie.unlink()
            remote_cookie.symlink_to("cookie")
            peer.return_value = pid + 1
            self.assertFalse(bridge.notify_running_chrome(profile.name, deadline()))
            with listener.accept()[0] as client:
                self.assertEqual(client.recv(4096), b"")
            no_windows.assert_not_called()
            peer.return_value = pid
            for observation in (False, None):
                no_windows.return_value = observation
                self.assertFalse(bridge.notify_running_chrome(profile.name, deadline()))
                with listener.accept()[0] as client:
                    self.assertEqual(client.recv(4096), b"")
            no_windows.return_value = True
            observed = []

            def chrome():
                with listener.accept()[0] as client:
                    client.settimeout(3)
                    observed.append(client.recv(4096))
                    client.sendall(b"ACK")

            thread = threading.Thread(target=chrome)
            thread.start()
            try:
                self.assertTrue(bridge.notify_running_chrome(profile.name, deadline()))
            finally:
                thread.join(3)
            self.assertEqual(observed[0].split(b"\0"), [b"START", os.fsencode(bridge.CHROME), os.fsencode(executable),
                                                        b"--profile-directory=Profile 2", b"--no-startup-window"])
            with self.assertRaises(TimeoutError):
                bridge.notify_running_chrome(profile.name, time.monotonic() - 1)
            listener.close()
            with self.assertRaises(ConnectionRefusedError):
                bridge.notify_running_chrome(profile.name, deadline())

    def test_installer_refuses_browser_launch(self):
        with self.assertRaisesRegex(ValueError, "Launching Chrome is not supported"):
            bridge.install(open_settings=True)

    def test_check_detects_connection_without_opening_a_tab(self):
        self.assertFalse(bridge.check_setup())
        host = self.start_host()
        self.wait_for_hosts(1)
        response, observed = self.production_round_trip(host, "status", {},
            lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "version": self.bundled()})])
        self.assertEqual(observed[0]["operation"], "status")
        with patch.object(sys, "stdout", io.StringIO()) as output, patch.object(bridge, "request", return_value=response):
            self.assertTrue(bridge.check_setup())
            self.assertIn("setup complete", output.getvalue())
        self.assertEqual(select.select([host.stdout], [], [], 0.1)[0], [])

    def test_multiple_profiles_do_not_send_a_native_request(self):
        hosts = [self.start_host(), self.start_host()]
        self.wait_for_hosts(2)
        self.assertEqual(bridge.request("status", None, 3), {"status": "ambiguous"})
        self.assertEqual(bridge.request("uninstall", {}, 3), {"status": "ambiguous"})
        self.assertEqual(select.select([host.stdout for host in hosts], [], [], 0.1)[0], [])

    def test_installer_stages_files_for_single_profile(self):
        home = Path.home()
        chrome = home / "chrome"
        (chrome / "Profile 5").mkdir(parents=True)
        (chrome / "Local State").write_text(json.dumps({"profile": {"info_cache": {
            "Profile 5": {"name": "Work"}, "Profile 6": {"name": "Absent"},
        }}}))
        destination = home / "install"
        with patch.object(bridge, "CHROME", chrome), patch.object(bridge, "INSTALL", destination), \
                patch.object(sys, "stdout", io.StringIO()) as output, \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch.object(sys.stderr, "isatty", return_value=True), patch.object(bridge, "check_setup") as check:
            bridge.install()
        check.assert_not_called()
        self.assertIn("Finish setup in Chrome profile 'Work'", output.getvalue())
        self.assertIn("Command+Shift+G", output.getvalue())
        self.assertIn("Click Select to load the entire folder", output.getvalue())
        self.assertIn("Setup is pending", output.getvalue())
        registration = json.loads((chrome / "NativeMessagingHosts" / f"{bridge.HOST}.json").read_text())
        self.assertTrue(os.access(registration["path"], os.X_OK))
        self.assertEqual(registration["allowed_origins"], [bridge.extension_origin(destination / "extension")])
        staged = destination / "extension/read-page.js"
        self.assertFalse(staged.is_symlink())
        self.assertEqual(staged.read_bytes(), (SOURCE.parent / "extension/shared/read-page.js").read_bytes())
        with self.enterContext(subprocess.Popen([registration["path"], registration["allowed_origins"][0]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self.env)) as host:
            self.wait_for_hosts(1)
            try:
                response, _ = self.production_round_trip(host, "status", None,
                    lambda req: [bridge.frame({"v": bridge.PROTOCOL, "id": req["id"], "status": "ok", "version": self.bundled()})])
                self.assertEqual(response, {"status": "ok"})
            finally:
                self.stop_host(host)

    def test_multiple_profiles_require_selection(self):
        chrome = Path.home() / "chrome"
        for name in ("Default", "Profile 2"):
            (chrome / name).mkdir(parents=True)
        (chrome / "Local State").write_text(json.dumps({"profile": {"info_cache": {
            "Default": {"name": "Personal"}, "Profile 2": {"name": "Work"},
        }}}))
        with patch.object(bridge, "CHROME", chrome), patch.object(sys, "stderr", io.StringIO()):
            with patch.object(sys.stdin, "isatty", return_value=False):
                with self.assertRaisesRegex(ValueError, "Ask the user which profile"):
                    bridge.choose_profile()
                self.assertEqual(bridge.choose_profile("Profile 2"), ("Profile 2", "'Work'"))
                with self.assertRaisesRegex(ValueError, "Unknown Chrome profile"):
                    bridge.choose_profile("../Profile 2")
            with patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.object(sys.stderr, "isatty", return_value=True), patch("builtins.input", return_value="2"):
                self.assertEqual(bridge.choose_profile(), ("Profile 2", "'Work'"))



if __name__ == "__main__":
    unittest.main()
