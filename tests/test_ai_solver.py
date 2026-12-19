"""Unit tests for ai_solver.py (no browser or network required)."""

import base64
import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from ai_solver import AISolver


def make_png(width=1, height=1):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00\x00" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


PNG = "data:image/png;base64," + base64.b64encode(make_png()).decode("ascii")


class FakeService:
    def __init__(self, script=None):
        self.calls = []
        self.script = dict(script or {})
        self.clock = lambda: 0.0
        self.sleep = lambda s: None

    def request(self, browser, operation, payload, timeout):
        self.calls.append((operation, payload))
        value = self.script.get(operation)
        if isinstance(value, list):
            return value.pop(0) if value else {"status": "ok"}
        return value if value is not None else {"status": "ok"}


def ai_config(**overrides):
    base = {"base_url": "https://api.example.com/v1", "api_key": "k", "model": "m"}
    base.update(overrides)
    return base


class ConfigTests(unittest.TestCase):
    def test_missing_or_empty_config_is_disabled(self):
        self.assertFalse(AISolver(config={}).enabled)
        self.assertFalse(AISolver(config={"ai": {}}).enabled)
        self.assertFalse(AISolver(config={"ai": {"base_url": "", "api_key": "", "model": ""}}).enabled)

    def test_enabled_and_base_url_normalized(self):
        solver = AISolver(config=ai_config(base_url="https://api.example.com/v1/"))
        self.assertTrue(solver.enabled)
        self.assertEqual(solver.config["base_url"], "https://api.example.com/v1")

    def test_trailing_chat_completions_stripped(self):
        solver = AISolver(config=ai_config(base_url="https://api.example.com/v1/chat/completions"))
        self.assertEqual(solver.config["base_url"], "https://api.example.com/v1")

    def test_numeric_fields_clamped(self):
        solver = AISolver(config=ai_config(max_attempts=99, timeout_seconds=1))
        self.assertEqual(solver.config["max_attempts"], 20)
        self.assertEqual(solver.config["timeout_seconds"], 5)

    def test_loads_from_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"ai": ai_config()}))
            self.assertTrue(AISolver(config_path=path).enabled)

    def test_malformed_file_is_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text("{not json")
            self.assertFalse(AISolver(config_path=path).enabled)


class ResolveTests(unittest.TestCase):
    def test_disabled_returns_none_without_calls(self):
        service = FakeService()
        self.assertIsNone(AISolver(config={}).resolve(service, "chrome", "ref", "https://e.com/", "turnstile"))
        self.assertEqual(service.calls, [])

    def test_chat_failure_returns_none(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "page": {"status": "ok", "elements": []},
            "read": {"status": "verification_required"},
        })
        solver = AISolver(config=ai_config(max_attempts=1))
        with mock.patch.object(solver, "_chat", return_value=None):
            self.assertIsNone(solver.resolve(service, "chrome", "ref", "https://e.com/", "recaptcha"))

    def test_successful_solve(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "page": {"status": "ok", "elements": [{"ref": "r1", "tag": "button", "text": "Verify"}]},
            "read": {"status": "ok", "text": "Hello", "title": "T", "final_url": "https://e.com/", "truncated": False},
        })
        solver = AISolver(config=ai_config(max_attempts=1))
        with mock.patch.object(solver, "_chat", return_value='{"action":"click","selector":"#go"}') as chat:
            result = solver.resolve(service, "chrome", "ref", "https://e.com/", "recaptcha")
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["text"], "Hello")
        chat.assert_called_once()

    def test_turnstile_direct_click_skips_ai(self):
        service = FakeService({
            "page": {"status": "ok"},
            "read": {"status": "ok", "text": "Solved", "title": "T", "final_url": "https://e.com/", "truncated": False},
        })
        solver = AISolver(config=ai_config(max_attempts=1))
        with mock.patch.object(solver, "_chat", return_value='{"action":"unsolvable"}') as chat:
            result = solver.resolve(service, "chrome", "ref", "https://e.com/", "turnstile")
        self.assertEqual(result["status"], "ok")
        chat.assert_not_called()
        self.assertEqual(service.calls[0][0], "page")

    def test_gives_up_after_max_attempts(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "page": {"status": "ok", "elements": []},
            "read": {"status": "verification_required"},
        })
        solver = AISolver(config=ai_config(max_attempts=2))
        with mock.patch.object(solver, "_chat", return_value='{"action":"click","selector":"#go"}') as chat:
            result = solver.resolve(service, "chrome", "ref", "https://e.com/", "recaptcha")
        self.assertIsNone(result)
        self.assertEqual(chat.call_count, 2)


if __name__ == "__main__":
    unittest.main()
