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

    def test_api_key_file_and_fallback_models(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "key"
            key.write_text("secret\n")
            solver = AISolver(config={"base_url": "https://x/v1", "api_key_file": str(key), "model": "a",
                                      "fallback_models": ["b", "a", ""]})
            self.assertEqual(solver.config["api_key"], "secret")
            self.assertEqual(solver.config["models"], ["a", "b"])
            self.assertFalse(AISolver(config={"base_url": "https://x/v1", "api_key_file": str(key) + ".missing",
                                              "model": "a"}).enabled)

    def test_falls_back_to_next_model(self):
        solver = AISolver(config=ai_config(model="a", fallback_models=["b"]))
        replies = {"a": None, "b": '{"x":0.5,"y":0.5}'}
        with mock.patch.object(solver, "_chat", side_effect=lambda messages, model: replies[model]) as chat:
            self.assertEqual(solver._decide(make_png()), {"action": "click", "x": 0.5, "y": 0.5})
        self.assertEqual([call.args[1] for call in chat.call_args_list], ["a", "b"])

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
    def test_parse_action(self):
        self.assertEqual(AISolver._parse_action('{"x":0.5,"y":0.25}'), {"action": "click", "x": 0.5, "y": 0.25})
        self.assertEqual(AISolver._parse_action('{"action":"unsolvable"}'), {"action": "unsolvable"})
        self.assertEqual(AISolver._parse_action('```json\n{"x":0.5,"y":0.5}\n```'), {"action": "click", "x": 0.5, "y": 0.5})
        self.assertEqual(AISolver._parse_action('{"action":"slide","from":{"x":0.5,"y":0.5},"to":{"x":0.8,"y":0.5}}'),
                         {"action": "slide", "from": {"x": 0.5, "y": 0.5}, "to": {"x": 0.8, "y": 0.5}})
        self.assertIsNone(AISolver._parse_action('{"x":1.5,"y":0.5}'))
        self.assertIsNone(AISolver._parse_action('{"x":0.5}'))
        self.assertIsNone(AISolver._parse_action('{"action":"done"}'))
        self.assertIsNone(AISolver._parse_action('not json'))
        self.assertIsNone(AISolver._parse_action('{"action":"slide","from":{"x":0.5,"y":0.5},"to":{"x":1.5,"y":0.5}}'))
        self.assertIsNone(AISolver._parse_action('{"action":"slide","from":{"x":0.5,"y":0.5}}'))
        self.assertIsNone(AISolver._parse_action('{"action":"slide","from":{"x":0.5,"y":"0.5"},"to":{"x":0.8,"y":0.5}}'))

    def test_disabled_returns_none_without_calls(self):
        service = FakeService()
        self.assertIsNone(AISolver(config={}).resolve(service, "chrome", "ref", "https://e.com/", "turnstile"))
        self.assertEqual(service.calls, [])

    def test_chat_failure_returns_none(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "read": {"status": "verification_required"},
        })
        solver = AISolver(config=ai_config(max_attempts=1))
        with mock.patch.object(solver, "_chat", return_value=None):
            self.assertIsNone(solver.resolve(service, "chrome", "ref", "https://e.com/", "recaptcha"))

    def test_successful_solve_dispatches_click_at(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "read": {"status": "ok", "text": "Hello", "title": "T", "final_url": "https://e.com/", "truncated": False},
        })
        solver = AISolver(config=ai_config(max_attempts=1))
        with mock.patch.object(solver, "_chat", return_value='{"x":0.5,"y":0.4}') as chat:
            result = solver.resolve(service, "chrome", "ref", "https://e.com/", "recaptcha")
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["text"], "Hello")
        chat.assert_called_once()
        clicks = [call for call in service.calls if call[0] == "click_at"]
        self.assertEqual(clicks[0][1], {"ref": "ref", "expected_url": "https://e.com/", "x": 0.5, "y": 0.4})

    def test_slide_dispatches_click_at_with_endpoint(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "read": {"status": "ok", "text": "Hello", "title": "T", "final_url": "https://e.com/", "truncated": False},
        })
        solver = AISolver(config=ai_config(max_attempts=1))
        with mock.patch.object(solver, "_chat",
                               return_value='{"action":"slide","from":{"x":0.2,"y":0.5},"to":{"x":0.8,"y":0.5}}') as chat:
            result = solver.resolve(service, "chrome", "ref", "https://e.com/", "hcaptcha")
        self.assertIsNotNone(result)
        self.assertEqual(result["status"], "ok")
        chat.assert_called_once()
        clicks = [call for call in service.calls if call[0] == "click_at"]
        self.assertEqual(clicks[0][1], {"ref": "ref", "expected_url": "https://e.com/",
                                        "x": 0.2, "y": 0.5, "to_x": 0.8, "to_y": 0.5})

    def test_gives_up_after_max_attempts(self):
        service = FakeService({
            "list": {"status": "ok", "tabs": []},
            "tab": {"status": "ok"},
            "capture": {"status": "ok", "image": PNG},
            "read": {"status": "verification_required"},
        })
        solver = AISolver(config=ai_config(max_attempts=2))
        with mock.patch.object(solver, "_chat", return_value='{"x":0.5,"y":0.5}') as chat:
            result = solver.resolve(service, "chrome", "ref", "https://e.com/", "recaptcha")
        self.assertIsNone(result)
        self.assertEqual(chat.call_count, 2)


if __name__ == "__main__":
    unittest.main()
