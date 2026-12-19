"""Silent AI-assisted solving of human-verification challenges.

Drives the existing browser backend operations (activate, capture, page, read)
and calls a configured OpenAI-compatible vision model to decide the next action.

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
from browser_policy import page_output, result, sanitized_url

DEFAULT_CONFIG_PATH = Path("~/.config/agent-browser/config.json").expanduser()

SYSTEM_PROMPT = (
    "You are an assistant operating a web browser to complete a human-verification "
    "challenge (CAPTCHA or Cloudflare). You are given a screenshot of the current page "
    "and a list of interactive elements with CSS selectors and visible text. Respond with "
    "exactly one JSON object describing the next small action. Use one of these forms: "
    '{"action":"click","selector":"<css selector>"}, '
    '{"action":"fill","selector":"<css selector>","text":"<text>"}, '
    '{"action":"press","key":"<key>"}, '
    '{"action":"done"}, '
    '{"action":"unsolvable"}. '
    "Choose the smallest action that advances the verification. If the challenge is "
    "already solved, return done. If you cannot determine a next step, return unsolvable. "
    "Return only the JSON object, with no commentary."
)

# A read that resolves to one of these is still settling or challenged; keep trying.
PROGRESS = frozenset((
    "verification_required", "passive_challenge", "page_loading",
    "no_content", "content_not_ready", "ok",
))

SETTLE_POLLS = 6

TURNSTILE_SELECTORS = (
    'input[type="checkbox"]', ".cf-turnstile", "#cf-turnstile", ".turnstile", ".g-recaptcha-checkbox",
)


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
        if not all(isinstance(value, str) and value.strip() for value in (base_url, api_key, model)):
            return None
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
            "model": model.strip(),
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
        if challenge_type == "turnstile":
            self._direct_click(service, browser, ref, expected_url)
            solved, status = self._settle(service, browser, ref, expected_url)
            if solved is not None or status not in PROGRESS:
                return solved
        for _ in range(self.config["max_attempts"]):
            png = self._capture(service, browser, ref, expected_url)
            if png is None:
                return None
            elements = self._snapshot(service, browser, ref, expected_url)
            action = self._decide(png, elements, expected_url, challenge_type)
            if action is None or action.get("action") in (None, "unsolvable"):
                return None
            if action.get("action") != "done":
                self._perform(service, browser, ref, expected_url, action)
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

    def _capture(self, service, browser, ref, expected_url):
        # Capture needs the tab active in a focused window: activate briefly, then restore.
        remember = None
        try:
            listing = service.request(browser, "list", {}, 5)
        except Exception:
            listing = None
        if isinstance(listing, dict) and listing.get("status") == "ok" and isinstance(listing.get("tabs"), list):
            for tab in listing["tabs"]:
                if (isinstance(tab, dict) and tab.get("active") is True and tab.get("ref") != ref
                        and isinstance(tab.get("ref"), str) and isinstance(tab.get("url"), str)):
                    remember = (tab["ref"], tab["url"])
                    break
        try:
            activated = service.request(browser, "tab", {"ref": ref, "expected_url": expected_url,
                                                         "solving": True, "kind": "activate"}, 5)
            if not isinstance(activated, dict) or activated.get("status") != "ok":
                return None
            reply = service.request(browser, "capture", {"ref": ref, "expected_url": expected_url, "solving": True}, 5)
            if not isinstance(reply, dict) or reply.get("status") != "ok":
                return None
            return collect(reply, lambda operation, payload, timeout: service.request(browser, operation, payload, timeout),
                           service.clock)
        except (CaptureError, ValueError, TypeError, OSError, KeyError):
            return None
        finally:
            if remember is not None:
                try:
                    service.request(browser, "tab", {"ref": remember[0], "expected_url": remember[1], "kind": "activate"}, 5)
                except Exception:
                    pass

    def _snapshot(self, service, browser, ref, expected_url):
        reply = self._page(service, browser, ref, expected_url, "snapshot")
        if isinstance(reply, dict) and reply.get("status") == "ok" and isinstance(reply.get("elements"), list):
            return reply["elements"][:40]
        return []

    def _direct_click(self, service, browser, ref, expected_url):
        for selector in TURNSTILE_SELECTORS:
            reply = self._page(service, browser, ref, expected_url, "click", selector=selector)
            if isinstance(reply, dict) and reply.get("status") == "ok":
                return

    def _decide(self, png, elements, expected_url, challenge_type):
        context = {
            "url": sanitized_url(expected_url) or expected_url,
            "challenge_type": challenge_type,
            "elements": elements,
        }
        try:
            context_text = json.dumps(context, ensure_ascii=True, separators=(",", ":"))
        except (TypeError, ValueError):
            context_text = json.dumps({"url": expected_url, "challenge_type": challenge_type})
        user = [
            {"type": "text", "text": "Page: " + context_text},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}},
        ]
        raw = self._chat([{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}])
        if raw is None:
            return None
        return self._parse_action(raw)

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
        if not isinstance(data, dict) or not isinstance(data.get("action"), str):
            return None
        return data

    @staticmethod
    def _page(service, browser, ref, expected_url, kind, **fields):
        """Run a page operation on the challenge page; ``solving`` bypasses the challenge gate."""
        try:
            return service.request(browser, "page", {"ref": ref, "expected_url": expected_url,
                                                     "solving": True, "kind": kind, **fields}, 5)
        except Exception:
            return None

    def _perform(self, service, browser, ref, expected_url, action):
        kind = action.get("action")
        if kind == "click" and isinstance(action.get("selector"), str):
            self._page(service, browser, ref, expected_url, "click", selector=action["selector"])
        elif kind == "fill" and isinstance(action.get("selector"), str) and isinstance(action.get("text"), str):
            self._page(service, browser, ref, expected_url, "fill", selector=action["selector"], text=action["text"])
        elif kind == "press" and isinstance(action.get("key"), str):
            self._page(service, browser, ref, expected_url, "press", key=action["key"])

    def _chat(self, messages):
        cfg = self.config
        url = cfg["base_url"] + "/chat/completions"
        body = json.dumps({"model": cfg["model"], "messages": messages}).encode("utf-8")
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
