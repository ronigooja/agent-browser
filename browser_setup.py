"""Consent-gated extension setup, separate from all page reads."""

import time

from browser_policy import BROWSERS, clipped, result, token_valid
from browser_removal import cleanup as cleanup_installation
from browser_service import Capabilities, blocker


GRANT_SECONDS = 300
PROFILE_LIMIT = 50
QUALIFICATION_BLOCKERS = {
    "arm_missing_or_invalid": "The one-shot arm is missing, expired, or no longer matches the connected profile instance.",
    "safari_not_running": "A single running, fully launched Safari process could not be verified.",
    "foreground_unverified": "A stable foreground app other than Safari could not be verified.",
    "screen_capture_unavailable": "The host could not verify existing Screen Recording access.",
    "window_snapshot_unavailable": "The host could not reliably determine whether Safari has windows with the permissions it already has.",
    "accessibility_untrusted": "Quartz found Safari surfaces, but the host does not have existing Accessibility access to distinguish them from windows.",
    "accessibility_query_failed": "Quartz found Safari surfaces, but the signed host could not read Safari’s Accessibility window list.",
    "safari_windows_present": "The window check found a Safari window.",
    "lease_expired": "The test request expired before it could be dispatched.",
    "permissions_unverified": "The extension could not verify the access and browser checks required for this test.",
    "mailbox_unavailable": "The native host could not publish the test request to the extension mailbox.",
}
QUALIFICATION_DIAGNOSTIC_BLOCKERS = {
    **QUALIFICATION_BLOCKERS,
    "quartz_snapshot_unavailable": "The signed host did not receive a usable WindowServer snapshot.",
    "quartz_owner_unverified": "The signed host could not verify the owner of a WindowServer surface.",
    "accessibility_timeout_configuration_failed": "The signed host could not configure a bounded Accessibility query.",
    "accessibility_result_invalid": "Safari's Accessibility reply was not a verified window list.",
}
FRONT_WINDOW_BLOCKERS = {
    **{key: QUALIFICATION_BLOCKERS[key] for key in (
        "safari_not_running", "foreground_unverified", "mailbox_unavailable", "lease_expired",
        "permissions_unverified", "window_snapshot_unavailable",
    )},
    "console_unverified": "The current macOS console session could not be verified.",
    "extension_not_fresh": "The selected Safari profile did not have a fresh compatible extension connection.",
    "extension_windows_present": "The Safari extension still sees an open window.",
}


def profile_directory(value):
    return (isinstance(value, str) and 0 < len(value) <= 255 and not value.startswith("-")
            and value not in (".", "..") and value.isprintable() and "/" not in value and "\\" not in value)


class Setup:
    def __init__(self, service, clock=time.monotonic):
        self.service = service
        self.grants = Capabilities(clock, GRANT_SECONDS, 64)
        self.staged_update = None

    def call(self, args, scope):
        allowed = {"check": set(), "prepare": {"approved", "update"}, "install": {"grant", "profile"},
                   "uninstall": {"approved"}, "cleanup_uninstall": {"approved", "removal_confirmed"},
                   "qualify_window": {"approved"}, "qualify_window_diagnose": set(),
                   "front_open_restore": {"approved"}}
        if not isinstance(args, dict) or args.get("browser") not in BROWSERS:
            raise ValueError("Choose safari or chrome for setup_extension.")
        browser, action = args["browser"], args.get("action")
        if not isinstance(action, str) or action not in allowed or args.keys() - allowed[action] - {"action", "browser"}:
            raise ValueError("Invalid action or arguments for setup_extension.")
        if action in ("qualify_window", "qualify_window_diagnose", "front_open_restore") and browser != "safari":
            raise ValueError("This window action is only for Safari.")
        if browser == "safari" and action not in ("check", "uninstall", "cleanup_uninstall", "qualify_window", "front_open_restore") and (action == "install" or {"approved", "update"} & args.keys()):
            raise ValueError("Safari setup is manual; use check for production setup guidance.")
        if action == "prepare" and any(type(args.get(key, False)) is not bool for key in ("approved", "update")):
            raise ValueError("approved and update must be booleans.")
        if action == "install" and (not token_valid(args.get("grant")) or (
                "profile" in args and not profile_directory(args["profile"]))):
            raise ValueError("Use the grant and profile returned by prepare.")
        if action in ("uninstall", "cleanup_uninstall", "qualify_window", "front_open_restore") and any(
                type(args.get(key, False)) is not bool for key in ("approved", "removal_confirmed")):
            raise ValueError("Approval and removal confirmation must be booleans.")
        try:
            if action == "front_open_restore":
                return self.front_open_restore(args.get("approved", False))
            if action == "qualify_window_diagnose":
                return self.diagnose_window()
            if action == "qualify_window":
                return self.qualify_window(args.get("approved", False))
            if action == "cleanup_uninstall":
                return self.cleanup_uninstall(browser, args.get("approved", False), args.get("removal_confirmed", False))
            if action == "uninstall":
                return self.uninstall(browser, args.get("approved", False))
            if action == "check" or browser == "safari":
                return self.check(browser)
            if action == "prepare":
                return self.prepare(args.get("approved", False), args.get("update", False), scope)
            return self.install(args["grant"], args.get("profile"), scope)
        except (OSError, EOFError, ValueError, TypeError, RuntimeError, KeyError, AttributeError):
            return result("setup_error", browser, "Setup could not finish. Check the connection before making any further changes.", next_action="check")

    def qualify_window(self, approved):
        if not approved:
            return result("consent_required", "safari", "Obtain explicit permission for one Safari test window. Verify the intended named profile and explain that the test may activate Safari or use the wrong profile.")
        reply = self.service.request("safari", "qualify_window")
        status = reply["status"]
        if status == "candidate_observed":
            return result(status, "safari", "The extension reported a candidate test window. Independently check its actual named profile and whether Safari ever gained focus. Do not retry or close it automatically.", dispatched=True)
        if status == "qualification_blocked":
            reason = reply.get("reason")
            if isinstance(reason, str) and reason in QUALIFICATION_BLOCKERS:
                return result(status, "safari", QUALIFICATION_BLOCKERS[reason] + " No test window request was sent.", reason=reason, dispatched=False)
        if status in ("extension_disconnected", "extension_required", "permission_required", "profile_required", "binding_unavailable", "busy"):
            return blocker("safari", reply)
        dispatched = True if reply.get("dispatched") is True else None
        message = ("Safari received a window creation request, but its outcome could not be verified."
                   if dispatched else "Could not establish whether Safari received a window creation request.")
        return result("qualification_unconfirmed", "safari", message + " Inspect Safari before another attempt; no retry was sent.", dispatched=dispatched)

    def diagnose_window(self):
        reply = self.service.request("safari", "qualify_window_diagnose")
        status, reason = reply["status"], reply.get("reason")
        if status == "qualification_ready":
            return result(status, "safari", "Native preflight passed for this snapshot only. Extension readiness and approval were not checked. No window was opened and no arm was consumed.", dispatched=False)
        if status == "qualification_blocked" and isinstance(reason, str) and reason in QUALIFICATION_DIAGNOSTIC_BLOCKERS:
            return result(status, "safari", QUALIFICATION_DIAGNOSTIC_BLOCKERS[reason], reason=reason, dispatched=False)
        if status in ("extension_disconnected", "extension_required", "permission_required", "profile_required", "binding_unavailable", "busy"):
            return blocker("safari", reply)
        return result("diagnostic_unavailable", "safari", "No verified native preflight result was returned.", dispatched=False)

    def front_open_restore(self, approved):
        if not approved:
            return result("consent_required", "safari", "Ask for explicit approval to briefly activate Safari and open one neutral test window. The actual profile must be verified before using that window.")
        reply = self.service.request("safari", "front_open_restore")
        status = reply["status"]
        if status == "safari_window_candidate":
            focus = reply.get("focus")
            if focus not in ("restored", "already_safari", "user_changed", "unconfirmed"):
                focus = "unconfirmed"
            return result(status, "safari", "Verify the window’s actual named Safari profile before using it. No target URL or automatic cleanup was authorized.", focus=focus, verification_required=True)
        if status == "safari_window_blocked":
            reason = reply.get("reason")
            if isinstance(reason, str) and reason in FRONT_WINDOW_BLOCKERS:
                return result(status, "safari", FRONT_WINDOW_BLOCKERS[reason] + " No window creation request was sent.", reason=reason, dispatched=False)
        if status in ("extension_disconnected", "extension_required", "permission_required", "profile_required", "binding_unavailable", "busy"):
            return blocker("safari", reply)
        return result("safari_window_unconfirmed", "safari", "Could not verify the window outcome. Inspect Safari; no retry was sent.")

    def uninstall(self, browser, approved):
        if not approved:
            return result("consent_required", browser, "Ask before uninstalling Agent Browser. Identify the intended browser profile first.")
        if browser == "safari":
            return result("manual_uninstall_required", browser,
                          "To clear the saved profile, choose Disconnect in the Agent Browser toolbar popup before uninstalling. In Safari > Settings > Extensions, select Agent Browser and click Uninstall. Follow Safari’s Finder prompt if it asks to remove the companion app, then verify removal in every affected profile. If the default companion remains, confirm removal and approve cleanup_uninstall. No local files or settings were changed.")
        reply = self.service.request(browser, "uninstall")
        status = reply["status"]
        if status in ("ok", "uninstall_requested", "uninstall_unverified", "uninstall_unconfirmed", "action_unconfirmed", "timeout", "browser_error"):
            return result("uninstall_unconfirmed", browser,
                          "Chrome removal could not be verified. Check Agent Browser is gone from the intended profile at chrome://extensions/. Do not retry automatically. Native host files were retained.")
        if status == "extension_ambiguous":
            return result(status, browser, "Multiple Chrome extensions are connected. No uninstall request was sent. Disconnect all profiles except the intended one, then check again.")
        if status == "uninstall_unavailable":
            return result(status, browser, "Chrome did not offer self-removal. Remove Agent Browser manually at chrome://extensions/ in the intended profile.")
        if status == "uninstall_rejected":
            return result(status, browser, "Chrome rejected the self-removal request. Check the intended profile at chrome://extensions/ before taking further action. Native host files were retained.")
        return blocker(browser, reply)

    def cleanup_uninstall(self, browser, approved, confirmed):
        if not (approved and confirmed):
            return result("consent_required", browser, "Ask the user to confirm they removed Agent Browser in every profile that had it and approve moving its local files to Trash.")
        reply = self.service.request(browser, "status")
        # This is a veto, not evidence of removal. Status can show a connected
        # extension even when permission/profile gates refuse ordinary reads.
        offline = {"extension_disconnected", "extension_pending", "extension_required"}
        if browser == "safari":
            offline.add("profile_required")
        if reply["status"] not in offline or reply.get("update_required") is True:
            return result("cleanup_refused", browser, "The current browser connection state does not permit cleanup. No files were moved.")
        outcome = cleanup_installation(browser)
        moved, errors = outcome["moved"], outcome["errors"]
        status = "cleanup_partial" if moved and errors else "cleanup_refused" if errors else "cleanup_complete"
        return result(status, browser, moved=moved, errors=errors)

    def pending(self, backend, profile=None, update=False):
        instructions = backend.loading_instructions()
        if not isinstance(instructions, str) or len(instructions) > 4096:
            raise ValueError("Invalid loading instructions")
        action = ("Reload the existing Agent Browser extension at chrome://extensions/ to finish updating; do not load a second copy.\n"
                  if update else "")
        return result("extension_pending", "chrome", "Finish loading the extension in Chrome; do not reinstall.",
                      instructions=("In the intended regular Chrome profile, verify the profile is correct. "
                                    "If the extensions page did not open there, switch to that profile and go to chrome://extensions/.\n"
                                     f"{action}{instructions}\n"
                                     "In the extension's Details, make sure Site access is set to On all sites once. "
                                     "Do not make per-site grants. After loading or reloading it, use setup_extension with action=check."),
                      next_action="check", **({"profile": profile} if profile else {}))

    def check(self, browser):
        reply = self.service.request(browser, "status")
        state = reply["status"]
        if state == "ok":
            if browser == "chrome":
                self.staged_update = None
            return result("extension_connected", browser, "The browser extension is connected.")
        if browser == "chrome" and state == "permission_required":
            return result(state, browser, "Open the Agent Browser extension's Details and set Site access to On all sites once. Then check the connection again.",
                          next_action="check")
        if browser == "safari" and reply.get("update_required") is True:
            return dict(blocker(browser, reply), next_action="check")
        if browser == "safari":
            if state == "extension_required":
                instructions = "Open the signed AgentBrowserSafari app and choose Open Safari Extension Settings. Enable Agent Browser only in the intended named Safari profile and leave Private Browsing access off. On a regular website in that profile, use the Agent Browser toolbar popup to connect."
            elif state in ("profile_required", "permission_required", "extension_pending", "extension_disconnected", "timeout", "private_access_enabled_or_unverified"):
                instructions = "In the intended named Safari profile open a regular website, not the Start Page, then click the Agent Browser toolbar button. Follow the popup guidance and check the connection again when it shows Connected. Do not reinstall for a temporary disconnection."
            else:
                return dict(blocker(browser, reply), next_action="check")
            return result(state, browser, "Use the signed production companion.", instructions=instructions, next_action="check")
        if browser == "chrome" and self.staged_update and state in ("extension_pending", "extension_disconnected"):
            return self.pending(self.service.backends[browser], self.staged_update, update=True)
        if state == "extension_pending":
            return self.pending(self.service.backends[browser])
        if state == "extension_disconnected" and reply.get("update_required") is not True:
            return result(state, browser, "Do not reinstall. In the intended regular Chrome profile, open a regular window and ensure Agent Browser is enabled at chrome://extensions/. Keep it enabled in only one profile and check again.",
                          next_action="check")
        output = blocker(browser, reply)
        if state == "extension_required" or output.get("update_required") is True:
            output["next_action"] = "prepare"
        return output

    def profiles(self):
        values = self.service.backends["chrome"].profiles()
        if (not isinstance(values, dict) or not 1 <= len(values) <= PROFILE_LIMIT or
                not all(profile_directory(key) and isinstance(label, str) for key, label in values.items())):
            raise ValueError("Cannot verify regular Chrome profiles")
        return dict(values)

    @staticmethod
    def choices(profiles):
        return [{"directory": key, "name": clipped(name, 200)} for key, name in profiles.items()]

    def prepare(self, approved, update, scope):
        self.grants.revoke_scope(scope)
        if not approved:
            message = ("Ask the user before staging an update to the existing extension and its native messaging host. The user reloads the extension themselves."
                       if update else "Ask the user before staging the extension files and registering the local native messaging host. The user loads the extension themselves; setup does not open the requested page.")
            return result("consent_required", "chrome", message,
                          next_action="prepare")
        state = self.check("chrome")
        if not self.can_stage(state, update):
            return state
        profiles = self.profiles()
        grant = self.grants.issue(scope, (profiles, update))
        if not grant:
            return result("setup_error", "chrome", "Too many outstanding setup approvals. No changes were made.")
        multi = len(profiles) > 1
        return result("profile_required" if multi else "install_ready", "chrome",
                      "Ask which regular Chrome profile to use. Do not guess." if multi else "Use the only listed Chrome profile.",
                      profiles=self.choices(profiles), grant=grant, expires_in_seconds=GRANT_SECONDS, next_action="install",
                      **({"update_required": True} if update else {}))

    @staticmethod
    def can_stage(state, update):
        if update:
            return state["status"] == "extension_disconnected" and state.get("update_required") is True
        return state["status"] == "extension_required"

    def install(self, grant, profile, scope):
        missing = result("grant_required", "chrome", "This session has no valid grant. Obtain fresh user approval before preparing again.", next_action="prepare")
        entry = self.grants.get(grant, scope)
        if entry is None:
            return missing
        profiles, update = entry
        if profile is None and len(profiles) > 1:
            return result("profile_required", "chrome", "Ask which listed Chrome profile to use before installing.",
                          profiles=self.choices(profiles), next_action="install")
        profile = profile if profile is not None else next(iter(profiles))
        if profile not in profiles:
            return result("profile_invalid", "chrome", "Use one of the regular Chrome profiles returned by prepare.", next_action="install")
        # A valid install attempt consumes consent even if the subsequent preflight fails.
        self.grants.discard(grant)
        state = self.check("chrome")
        if not self.can_stage(state, update):
            return state
        if self.profiles() != profiles:
            return result("profiles_changed", "chrome", "Chrome profiles changed. Ask for fresh approval and profile selection.", next_action="prepare")
        backend = self.service.backends["chrome"]
        backend.install(profile)
        choice = self.choices({profile: profiles[profile]})[0]
        if update:
            self.staged_update = choice
        return self.pending(backend, choice, update=update)
