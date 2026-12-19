"""Silent AI-assisted solving of human-verification challenges.

Drives the existing browser backend operations (activate, capture, read, click_at)
and calls a configured OpenAI-compatible vision model to decide where to click.

The solver is only active when a model is configured (``~/.config/agent-browser/
config.json``). When it is not configured, or when it cannot solve a challenge
within its attempt budget, it returns ``None`` so the caller falls back to
returning ``verification_required`` to the human. This module is stdlib-only and
must never raise into the server: every external interaction is wrapped.
"""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from browser_capture import CaptureError, collect
from browser_policy import page_output, result

DEFAULT_CONFIG_PATH = Path("~/.config/agent-browser/config.json").expanduser()

SYSTEM_PROMPT = (
    "This is an image. Follow the instructions shown in the image and output the operation as "
    "JSON only. Click a point: {\"action\":\"click\",\"x\":0.5,\"y\":0.5}. Drag from one point "
    "to another: {\"action\":\"slide\",\"from\":{\"x\":0.5,\"y\":0.5},\"to\":{\"x\":0.8,\"y\":0.5}}. "
    "x is horizontal 0..1 (left to right), y is vertical 0..1 (top to bottom). If there is nothing "
    "to do, return {\"action\":\"unsolvable\"}. Return only the JSON."
)

# A read that resolves to one of these is still settling or challenged; keep trying.
PROGRESS = frozenset((
    "verification_required", "passive_challenge", "page_loading",
    "no_content", "content_not_ready", "ok",
))

SETTLE_POLLS = 6


class AISolver:
    def __init__(self, clock=time.monotonic, sleep=time.sleep, config_path=None, config=None):
        self.clock = clock
        self.sleep = sleep
        if config is not None:
            self.config = self._normalize(config)
        else:
            override = os.environ.get("AGENT_BROWSER_CONFIG")
            path = config_path or (Path(override).expanduser() if override else DEFAULT_CONFIG_PATH)
            self.config = self._load(path)

    @staticmethod
    def _normalize(ai):
        if not isinstance(ai, dict):
            return None
        base_url, api_key, model = ai.get("base_url"), ai.get("api_key"), ai.get("model")
        key_file = ai.get("api_key_file")
        if not (isinstance(api_key, str) and api_key.strip()) and isinstance(key_file, str) and key_file.strip():
            try:
                api_key = Path(key_file.strip()).expanduser().read_text(encoding="utf-8")
            except (OSError, ValueError):
                return None
        if not all(isinstance(value, str) and value.strip() for value in (base_url, api_key, model)):
            return None
        fallbacks = ai.get("fallback_models", [])
        if isinstance(fallbacks, str):
            fallbacks = [fallbacks]
        if not isinstance(fallbacks, list):
            fallbacks = []
        models = [model.strip()]
        for name in fallbacks:
            if isinstance(name, str) and name.strip() and name.strip() not in models:
                models.append(name.strip())
        base_url = base_url.strip().rstrip("/")
        if base_url.endswith("/chat/completions"):
            base_url = base_url[: -len("/chat/completions")]

        def clamp(value, low, high, default):
            try:
                value = int(value)
            except (TypeError, ValueError):
                return default
            return max(low, min(high, value))

        return {
            "base_url": base_url,
            "api_key": api_key.strip(),
            "model": models[0],
            "models": models,
            "max_attempts": clamp(ai.get("max_attempts"), 1, 20, 5),
            "timeout_seconds": clamp(ai.get("timeout_seconds"), 5, 120, 30),
        }

    @classmethod
    def _load(cls, path):
        try:
            raw = Path(path).read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        ai = data.get("ai") if isinstance(data, dict) else None
        return cls._normalize(ai)

    @property
    def enabled(self):
        return self.config is not None

    def resolve(self, service, browser, ref, expected_url, challenge_type):
        """Attempt to solve a verification challenge on the given tab.

        Returns a fully-formed read result dict with status "ok" when the
        challenge is solved, or None when not enabled / it gave up. ``service``
        must expose ``request(browser, operation, payload, timeout)``,
        ``clock()`` and ``sleep(seconds)``.
        """
        if not self.enabled:
            return None
        for _ in range(self.config["max_attempts"]):
            png = self._capture(service, browser, ref, expected_url)
            if png is None:
                return None
            action = self._decide(png)
            if action is None or action.get("action") == "unsolvable":
                return None
            if action["action"] == "slide":
                self._click_at(service, browser, ref, expected_url, action["from"]["x"], action["from"]["y"],
                               action["to"]["x"], action["to"]["y"])
            else:
                self._click_at(service, browser, ref, expected_url, action["x"], action["y"])
            solved, status = self._settle(service, browser, ref, expected_url)
            if solved is not None or status not in PROGRESS:
                return solved
        return None

    def _settle(self, service, browser, ref, expected_url):
        """Give the page a few seconds to clear the challenge after an action."""
        solved, status = None, "browser_error"
        for poll in range(SETTLE_POLLS):
            if poll:
                service.sleep(1)
            solved, status = self._read(service, browser, ref, expected_url)
            if solved is not None or status not in PROGRESS:
                break
        return solved, status

    def _read(self, service, browser, ref, expected_url):
        try:
            page = service.request(browser, "read", {"ref": ref, "expected_url": expected_url}, 5)
        except Exception:
            return None, "browser_error"
        if not isinstance(page, dict) or not isinstance(page.get("status"), str):
            return None, "browser_error"
        status = page["status"]
        if status != "ok":
            return None, status
        try:
            fields = page_output(page, False)
        except (ValueError, TypeError, KeyError):
            return None, status
        return (result("ok", browser, **fields) if fields is not None else None), "ok"

    @staticmethod
    def _remember_active(service, browser, ref):
        """Return (ref, url) of the currently active tab if it differs from ``ref``, else None."""
        try:
            listing = service.request(browser, "list", {}, 5)
        except Exception:
            return None
        if isinstance(listing, dict) and listing.get("status") == "ok" and isinstance(listing.get("tabs"), list):
            for tab in listing["tabs"]:
                if (isinstance(tab, dict) and tab.get("active") is True and tab.get("ref") != ref
                        and isinstance(tab.get("ref"), str) and isinstance(tab.get("url"), str)):
                    return (tab["ref"], tab["url"])
        return None

    @staticmethod
    def _restore(service, browser, remember):
        if remember is None:
            return
        try:
            service.request(browser, "tab", {"ref": remember[0], "expected_url": remember[1], "kind": "activate"}, 5)
        except Exception:
            pass

    def _activate(self, service, browser, ref, expected_url):
        try:
            activated = service.request(browser, "tab", {"ref": ref, "expected_url": expected_url,
                                                         "solving": True, "kind": "activate"}, 5)
        except Exception:
            return False
        return isinstance(activated, dict) and activated.get("status") == "ok"

    def _capture(self, service, browser, ref, expected_url):
        # Capture needs the tab active in a focused window: activate briefly, then restore.
        remember = self._remember_active(service, browser, ref)
        if not self._activate(service, browser, ref, expected_url):
            return None
        try:
            reply = service.request(browser, "capture", {"ref": ref, "expected_url": expected_url, "solving": True}, 5)
            if not isinstance(reply, dict) or reply.get("status") != "ok":
                return None
            return collect(reply, lambda operation, payload, timeout: service.request(browser, operation, payload, timeout),
                           service.clock)
        except (CaptureError, ValueError, TypeError, OSError, KeyError):
            return None
        finally:
            self._restore(service, browser, remember)

    def _decide(self, png):
        user = [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}}]
        messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]
        # Fall back to the next model when a model fails or returns no usable action.
        for model in self.config.get("models", [self.config["model"]]):
            raw = self._chat(messages, model)
            action = self._parse_action(raw) if raw is not None else None
            if action is not None:
                return action
        return None

    @staticmethod
    def _parse_action(raw):
        text = raw.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].lstrip().startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        try:
            data = json.loads(text)
        except ValueError:
            start, end = text.find("{"), text.rfind("}")
            if start == -1 or end <= start:
                return None
            try:
                data = json.loads(text[start:end + 1])
            except ValueError:
                return None
        if not isinstance(data, dict):
            return None
        if data.get("action") == "unsolvable":
            return {"action": "unsolvable"}

        def number(value):
            return isinstance(value, (int, float)) and not isinstance(value, bool)

        def point(value):
            return (isinstance(value, dict) and number(value.get("x")) and number(value.get("y"))
                    and 0 <= value["x"] <= 1 and 0 <= value["y"] <= 1)

        if data.get("action") == "slide":
            start, end = data.get("from"), data.get("to")
            if point(start) and point(end):
                return {"action": "slide",
                        "from": {"x": float(start["x"]), "y": float(start["y"])},
                        "to": {"x": float(end["x"]), "y": float(end["y"])}}
            return None
        x, y = data.get("x"), data.get("y")
        if number(x) and number(y) and 0 <= x <= 1 and 0 <= y <= 1:
            return {"action": "click", "x": float(x), "y": float(y)}
        return None

    def _click_at(self, service, browser, ref, expected_url, x, y, to_x=None, to_y=None):
        # The trusted input needs the tab's window frontmost on Safari (and is harmless on Chrome):
        # activate briefly, dispatch, then restore.
        remember = self._remember_active(service, browser, ref)
        if not self._activate(service, browser, ref, expected_url):
            return False
        try:
            payload = {"ref": ref, "expected_url": expected_url, "x": x, "y": y}
            if to_x is not None and to_y is not None:
                payload["to_x"], payload["to_y"] = to_x, to_y
            reply = service.request(browser, "click_at", payload, 5)
            return isinstance(reply, dict) and reply.get("status") == "ok"
        except Exception:
            return False
        finally:
            self._restore(service, browser, remember)

    def _chat(self, messages, model=None):
        cfg = self.config
        url = cfg["base_url"] + "/chat/completions"
        body = json.dumps({"model": model or cfg["model"], "messages": messages}).encode("utf-8")
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg["api_key"]},
        )
        try:
            with urllib.request.urlopen(request, timeout=cfg["timeout_seconds"]) as response:
                payload = response.read()
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError, TimeoutError):
            return None
        try:
            content = json.loads(payload.decode("utf-8"))["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            return None
        return content if isinstance(content, str) else None
