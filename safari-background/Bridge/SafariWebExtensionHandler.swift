import Foundation
import SafariServices

final class SafariWebExtensionHandler: NSObject, NSExtensionRequestHandling {
    func beginRequest(with context: NSExtensionContext) {
        let details = (context.inputItems.first as? NSExtensionItem)?.userInfo
        let response: [String: Any]
        do {
            guard let message = details?[SFExtensionMessageKey] as? [String: Any],
                  let nonce = message["instance"] as? String, let instance = UUID(uuidString: nonce),
                  let phase = message["phase"] as? String else { throw IPCError("invalid_request") }
            guard IPC.integer(message["v"]) == IPC.version else { throw IPCError("protocol_mismatch") }
            let profile: UUID
            let capability: UUID?
            if let value = details?[SFExtensionProfileKey] {
                guard let supplied = value as? UUID, supplied != IPC.defaultProfile else { throw IPCError("safari_profile_not_uuid") }
                guard message["defaultContext"] == nil, message["defaultCapability"] == nil else { throw IPCError("wrong_profile") }
                profile = supplied
                capability = nil
            } else {
                // Personal was observed without a profile key. Absence only selects the
                // compatibility path; it does not authorize an anonymous mailbox claim.
                profile = IPC.defaultProfile
                capability = (message["defaultCapability"] as? String).flatMap(UUID.init(uuidString:))
                guard phase == "identify" || message["defaultContext"] as? Bool == true else { throw IPCError("safari_profile_missing") }
                if message["defaultCapability"] != nil, capability == nil { throw IPCError("invalid_request") }
            }
            let sender = IPC.Binding(profile: profile, instance: instance)
            if phase == "identify" {
                response = ["status": "identified", "profile": profile.uuidString]
            } else if ["selection_status", "selection_connect", "selection_replace", "selection_clear"].contains(phase) {
                var keys: Set<String> = ["v", "phase", "instance"]
                if profile == IPC.defaultProfile {
                    keys.insert("defaultContext")
                    if capability != nil { keys.insert("defaultCapability") }
                    if ["selection_connect", "selection_replace"].contains(phase), capability == nil {
                        throw IPCError("default_binding_unavailable")
                    }
                }
                var expected: UUID?
                if phase == "selection_replace" {
                    keys.insert("revision")
                    expected = (message["revision"] as? String).flatMap(UUID.init(uuidString:))
                    guard expected != nil else { throw IPCError("invalid_request") }
                }
                guard Set(message.keys) == keys else { throw IPCError("invalid_request") }
                do { response = try IPC.selection(phase, sender: sender, expected: expected, capability: capability) }
                catch let error as IPCError where error.status == "busy" { throw IPCError("selection_busy") }
                catch let error as IPCError where error.status == "default_binding_unavailable" { throw error }
                catch { throw IPCError("binding_unavailable") }
            } else {
                response = try exchange(phase, message: message, sender: sender, capability: capability)
            }
        } catch let error as IPCError {
            response = ["status": error.status]
        } catch {
            response = ["status": "mailbox_unavailable"]
        }
        let item = NSExtensionItem()
        item.userInfo = [SFExtensionMessageKey: response]
        context.completeRequest(returningItems: [item], completionHandler: nil)
    }

    private func exchange(_ phase: String, message: [String: Any], sender: IPC.Binding, capability: UUID?) throws -> [String: Any] {
        guard ["pull", "result", "arm_qualification", "check_front_window", "check_personal_handback"].contains(phase) else { throw IPCError("invalid_request") }
        guard let selected = (message["selectedProfile"] as? String).flatMap(UUID.init(uuidString:)),
              selected == sender.profile else { throw IPCError("wrong_profile") }
        let (selectionLock, _, selection) = try IPC.lockedSelection()
        defer { close(selectionLock) }
        guard selection.allows(sender.profile, defaultCapability: capability), let revision = selection.revision else { throw IPCError("wrong_profile") }
        if sender.profile == IPC.defaultProfile && phase == "arm_qualification" { throw IPCError("invalid_request") }
        let root = try IPC.root(sender.profile)
        if phase == "check_front_window" || phase == "check_personal_handback" {
            // The Personal route's two additional fields have already been authenticated by Selection.allows.
            var keys: Set<String> = ["v", "phase", "instance", "selectedProfile", "id"]
            if sender.profile == IPC.defaultProfile { keys.formUnion(["defaultContext", "defaultCapability"]) }
            guard Set(message.keys) == keys, let id = IPC.id(message["id"]) else { throw IPCError("invalid_request") }
            if phase == "check_personal_handback" {
                guard sender.profile == IPC.defaultProfile else { throw IPCError("wrong_profile") }
                return try checkPersonalHandback(id, root: root, sender: sender)
            }
            return try checkFrontWindow(id, root: root, sender: sender)
        }
        return try IPC.access(root) { state, update in
            let now = IPC.now
            if phase == "arm_qualification" {
                guard Set(message.keys) == ["v", "phase", "instance", "selectedProfile"] else { throw IPCError("invalid_request") }
                guard state.qualificationArm.map({ $0.expires <= now }) ?? true else {
                    return ["status": "qualification_already_armed"]
                }
                let arm = IPC.QualificationArm(sender: sender, id: UUID(), expires: now + IPC.qualificationLifetime)
                state.qualificationArm = arm
                update = true
                return ["status": "qualification_armed", "profile": sender.profile.uuidString, "instance": sender.instance.uuidString,
                        "arm": arm.id.uuidString]
            }
            if phase == "pull" {
                // Retain an expired special lease until its host can classify dispatch.
                if let lease = state.lease, lease.qualificationArmID == nil, lease.frontGate == nil, lease.expires <= now { state.lease = nil; update = true }
                if let arm = state.qualificationArm, arm.expires <= now { state.qualificationArm = nil; update = true }
                // The native sender route (and, for Personal, its binding credential) selects the mailbox.
                state.presence = IPC.Presence(sender: sender, received: now, frontWindowVersion: IPC.integer(message["frontWindow"]),
                                              setupReady: message["setupReady"] as? Bool == true)
                update = true
                guard var lease = state.lease, lease.take(sender, now: now) else {
                    return ["status": "empty", "revision": revision.uuidString]
                }
                let request = try IPC.object(lease.request)
                if sender.profile == IPC.defaultProfile, request["operation"] as? String == "qualify_window" {
                    throw IPCError("invalid_request")
                }
                state.lease = lease // Commit before releasing the grant.
                var grant: [String: Any] = ["status": "claimed", "revision": revision.uuidString, "profile": sender.profile.uuidString,
                                            "instance": sender.instance.uuidString, "request": request]
                if let arm = lease.qualificationArmID { grant["arm"] = arm.uuidString }
                return grant
            }
            guard var lease = state.lease, let id = IPC.id(message["id"]), lease.accepts(sender, id: id, now: now),
                  let answer = message["answer"] as? [String: Any], IPC.integer(answer["v"]) == IPC.version,
                  answer["id"] as? String == id, answer["status"] is String else { throw IPCError("result_rejected") }
            if lease.qualificationArmID != nil {
                lease.result = try IPC.json(IPC.qualificationAnswer(answer, id: id))
            } else if lease.frontGate != nil {
                guard lease.acceptsFrontWindow(sender, id: id, now: now) else { throw IPCError("result_rejected") }
                let personal = sender.profile == IPC.defaultProfile
                if personal && state.presence?.sender != sender { throw IPCError("result_rejected") }
                let traced = (try IPC.object(lease.request))["trace_front_window"] as? Bool == true
                var clean = IPC.frontWindowAnswer(traced ? IPC.withoutFrontWindowTrace(answer) : answer, id: id,
                                                  personalInstance: personal ? sender.instance : nil)
                let attempted = clean["status"] as? String != "safari_window_blocked"
                guard !attempted || (lease.frontGate == .authorized && (!personal || lease.personalGrantReleased == true)) else {
                    throw IPCError("result_rejected")
                }
                if personal && clean["status"] as? String == "safari_window_candidate" && lease.personalHandback != .verified {
                    throw IPCError("result_rejected")
                }
                if traced && attempted {
                    clean.merge(IPC.frontWindowTrace(answer)) { original, _ in original }
                }
                lease.result = try IPC.json(clean)
            } else {
                lease.result = try IPC.json(answer)
            }
            state.lease = lease
            update = true
            return ["status": "accepted"]
        }
    }

    private func checkFrontWindow(_ id: String, root: URL, sender: IPC.Binding) throws -> [String: Any] {
        let deadline = ProcessInfo.processInfo.systemUptime + 0.35
        while true {
            do {
                try IPC.access(root) { state, update in
                    guard var lease = state.lease, lease.frontGate == .ready, state.presence?.sender == sender,
                          state.presence?.frontWindowVersion == IPC.frontWindowVersion,
                          lease.acceptsFrontWindow(sender, id: id, now: IPC.now) else { throw IPCError("result_rejected") }
                    lease.frontGate = .checking
                    state.lease = lease
                    update = true
                }
                break
            } catch let error as IPCError where error.status == "busy" {
                // The state lock was not acquired, so the transition was not published.
                Thread.sleep(forTimeInterval: 0.01)
                if ProcessInfo.processInfo.systemUptime >= deadline { throw error }
            }
        }
        // Wait briefly for the already-running caller to check focus; hold no mailbox lock while waiting.
        while ProcessInfo.processInfo.systemUptime < deadline {
            do {
                let dispatchExpiry = try IPC.access(root) { state, update -> Int64? in
                    guard var lease = state.lease, state.presence?.sender == sender,
                          lease.acceptsFrontWindow(sender, id: id, now: IPC.now) else { throw IPCError("result_rejected") }
                    guard lease.frontGate == .authorized else { return nil }
                    guard let expiry = lease.frontDispatchExpiry, expiry > IPC.now else { throw IPCError("result_rejected") }
                    if sender.profile == IPC.defaultProfile {
                        // Commit before handing the authorization to the credentialed extension.
                        lease.personalGrantReleased = true
                        state.lease = lease
                        update = true
                    }
                    return expiry
                }
                if let dispatchExpiry { return ["status": "front_window_authorized", "expires": dispatchExpiry] }
            } catch let error as IPCError where error.status == "busy" { /* Host is checking. */ }
            Thread.sleep(forTimeInterval: 0.01)
        }
        throw IPCError("front_window_authorization_timeout")
    }

    private func checkPersonalHandback(_ id: String, root: URL, sender: IPC.Binding) throws -> [String: Any] {
        try IPC.access(root) { state, update in
            guard var lease = state.lease, lease.personalHandback == nil, state.presence?.sender == sender,
                  lease.acceptsPersonalHandback(sender, id: id, now: IPC.now),
                  (try IPC.object(lease.request))["operation"] as? String == IPC.personalOpenOperation else { throw IPCError("result_rejected") }
            lease.personalHandback = .requested
            state.lease = lease
            update = true
        }
        let deadline = ProcessInfo.processInfo.systemUptime + 0.5
        repeat {
            do {
                let verified = try IPC.access(root) { state, _ in
                    guard let lease = state.lease, state.presence?.sender == sender,
                          lease.acceptsPersonalHandback(sender, id: id, now: IPC.now) else { throw IPCError("result_rejected") }
                    return lease.personalHandback == .verified
                }
                if verified { return ["status": "personal_handback_verified"] }
            } catch let error as IPCError where error.status == "busy" { /* Host is checking. */ }
            Thread.sleep(forTimeInterval: 0.01)
        } while ProcessInfo.processInfo.systemUptime < deadline
        throw IPCError("result_rejected")
    }
}
