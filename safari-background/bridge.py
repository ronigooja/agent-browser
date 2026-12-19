"""Internal Safari request adapter; never launches Safari or installs anything."""

import json
import math
import os
from pathlib import Path
import secrets
import subprocess
import time

from browser_policy import url_key


LIMIT = 65536
VERSION = 5
MAX_TIMEOUT = 300
OPERATIONS = {"status", "find", "window_snapshot", "open", "read", "close", "list", "page", "tab", "front_open", "capture", "capture_chunk",
              "qualify_window", "qualify_window_diagnose", "front_open_restore", "personal_open_target_restore", "run_background_js", "click_at"}
PAGE_MUTATIONS = ("click", "scroll", "fill", "select", "press", "submit")
QUALIFICATION_BLOCK_REASONS = frozenset((
    "arm_missing_or_invalid", "safari_not_running", "foreground_unverified", "screen_capture_unavailable",
    "window_snapshot_unavailable", "accessibility_untrusted", "safari_windows_present", "lease_expired",
    "permissions_unverified", "mailbox_unavailable",
))
QUALIFICATION_DIAGNOSTIC_REASONS = frozenset((
    "safari_not_running", "foreground_unverified", "screen_capture_unavailable", "quartz_snapshot_unavailable",
    "quartz_owner_unverified", "accessibility_untrusted", "accessibility_timeout_configuration_failed",
    "accessibility_query_failed", "accessibility_result_invalid", "safari_windows_present", "lease_expired",
))
FRONT_WINDOW_BLOCK_REASONS = frozenset((
    "safari_not_running", "foreground_unverified", "console_unverified", "extension_not_fresh", "mailbox_unavailable",
    "lease_expired", "permissions_unverified", "window_snapshot_unavailable", "extension_windows_present",
))
PERSONAL_WINDOW_BLOCK_REASONS = FRONT_WINDOW_BLOCK_REASONS | {
    "personal_profile_required", "original_foreground_unavailable", "original_foreground_changed",
    "safari_tab_activation_changed", "dispatch_authorization_unavailable",
    "dispatch_authorization_busy", "dispatch_authorization_rejected", "dispatch_authorization_timeout",
}
DEFAULT_BINARY = Path.home() / "Applications/AgentBrowserSafari.app/Contents/MacOS/AgentBrowserSafari"


def uninstall_plan():
    """Describe Safari UI guidance alongside automatic uninstall cleanup."""
    return {
        "status": "removal_guidance",
        "instructions": (
            "To clear the saved profile, choose Disconnect in the toolbar popup before uninstalling. "
            "In Safari > Settings > Extensions, select Agent Browser and click Uninstall. "
            "If Safari says the extension is part of AgentBrowserSafari, follow its Finder prompt to move the signed companion app to Trash. "
            "Return to Safari and verify Agent Browser is absent from every named profile where it was enabled. "
            "After removal, clear any obsolete AGENT_BROWSER_SAFARI_BINARY override from your MCP configuration. "
            "Automatic uninstall attempts companion cleanup; a disconnected response does not verify removal."
        ),
    }


def request(operation, payload, timeout, *, trace_front_window=False):
    """Return Chrome-compatible result objects; never retry a possibly delivered write."""
    if operation in ("status", "list") and payload is None:
        payload = {}
    if (not isinstance(operation, str) or operation not in OPERATIONS or not isinstance(payload, dict)
            or type(timeout) not in (int, float) or not 0 < timeout <= MAX_TIMEOUT):
        return {"status": "invalid_request"}
    qualification = operation == "qualify_window"
    diagnostic = operation == "qualify_window_diagnose"
    personal_window = operation == "personal_open_target_restore"
    front_window = personal_window or operation == "front_open_restore"
    if type(trace_front_window) is not bool or (trace_front_window and not front_window):
        return {"status": "invalid_request"}
    if (qualification or diagnostic or operation == "front_open_restore") and payload:
        return {"status": "invalid_request"}
    if personal_window:
        try:
            if set(payload) != {"url"}:
                raise ValueError
            url_key(payload["url"])
        except ValueError:
            return {"status": "invalid_request"}
    frame = {}
    if trace_front_window:
        frame["trace_front_window"] = True
    binary = Path(os.environ.get("AGENT_BROWSER_SAFARI_BINARY", str(DEFAULT_BINARY))).expanduser()
    if not binary.is_absolute():
        return {"status": "extension_required"}
    message_id = secrets.token_hex(16)
    expires = math.ceil((time.time() + timeout) * 1000)
    uncertain = ("safari_window_unconfirmed" if front_window else "unconfirmed" if qualification else
                 "open_unconfirmed" if operation == "open" else "cleanup_unconfirmed" if operation == "close"
                  else "action_unconfirmed" if operation in ("tab", "front_open", "run_background_js", "click_at") or (
                     operation == "page" and payload.get("kind") in PAGE_MUTATIONS) else None)
    try:
        frame.update(v=VERSION, id=message_id, operation=operation, payload=payload, expires=expires)
        data = json.dumps(frame, separators=(",", ":"), allow_nan=False).encode()
        if len(data) > LIMIT:
            return {"status": "invalid_request"}
    except (TypeError, ValueError, RecursionError):
        return {"status": "invalid_request"}
    try:
        out = subprocess.run([str(binary), "ipc"], input=data, stdout=subprocess.PIPE,
                             stderr=None if trace_front_window else subprocess.DEVNULL,
                             timeout=timeout + 0.5, check=True).stdout
        if not 0 < len(out) <= LIMIT + 1:
            raise ValueError
        reply = json.loads(out)
        if not isinstance(reply, dict) or type(reply.get("v")) is not int or (
            reply.get("id") != message_id or not isinstance(reply.get("status"), str)
        ):
            raise ValueError
        if ((reply["status"] == "protocol_mismatch" and reply["v"] > 0)
                or (reply["v"], reply["status"]) == (1, "invalid_request")):
            # A mismatched host rejects the request before publishing a lease.
            return {"status": "disconnected", "update_required": True}
        if reply["v"] != VERSION:
            raise ValueError
        if set(reply) == {"v", "id", "status"} and reply["status"] in ("profile_required", "busy", "binding_unavailable"):
            return {"status": reply["status"]}
        if front_window:
            status = reply["status"]
            required = {"v", "id", "status", "focus", "personal_verified", "created", "tab"}
            if (personal_window and required <= reply.keys() <= required | {"redirect_tracking"}
                    and status == "ok" and reply["personal_verified"] is True and reply["created"] is True
                    and reply["focus"] in ("restored", "already_safari", "unchanged") and isinstance(reply["tab"], dict)
                    and ("redirect_tracking" not in reply or reply["redirect_tracking"] is True)):
                return {key: value for key, value in reply.items() if key not in ("v", "id")}
            if (not personal_window and set(reply) == {"v", "id", "status", "focus", "verification_required"}
                    and status == "safari_window_candidate" and reply["verification_required"] is True
                    and reply["focus"] in ("restored", "already_safari", "user_changed", "unconfirmed")):
                return {"status": status, "focus": reply["focus"], "verification_required": True}
            reasons = PERSONAL_WINDOW_BLOCK_REASONS if personal_window else FRONT_WINDOW_BLOCK_REASONS
            if (set(reply) == {"v", "id", "status", "reason"} and status == "safari_window_blocked"
                    and isinstance(reply["reason"], str) and reply["reason"] in reasons):
                return {"status": status, "reason": reply["reason"]}
            if set(reply) == {"v", "id", "status"} and status == "invalid_request":
                return {"status": "disconnected", "update_required": True}
            return {"status": uncertain}
        if qualification or diagnostic:
            success = "qualification_ready" if diagnostic else "candidate_observed"
            if set(reply) == {"v", "id", "status"} and reply["status"] == success:
                return {"status": success}
            reasons = QUALIFICATION_DIAGNOSTIC_REASONS if diagnostic else QUALIFICATION_BLOCK_REASONS
            if (set(reply) == {"v", "id", "status", "reason"} and reply["status"] == "qualification_blocked"
                    and isinstance(reply["reason"], str) and reply["reason"] in reasons):
                return {"status": "qualification_blocked", "reason": reply["reason"]}
            return {"status": "disconnected" if diagnostic else "unconfirmed"}
        return {key: value for key, value in reply.items() if key not in ("v", "id")}
    except (FileNotFoundError, PermissionError):
        return {"status": "extension_required"}
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError) as error:
        status = uncertain or ("timeout" if isinstance(error, subprocess.TimeoutExpired) else "disconnected")
        return {"status": status}
