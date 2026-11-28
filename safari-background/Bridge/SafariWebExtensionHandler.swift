import Foundation
import SafariServices

final class SafariWebExtensionHandler: NSObject, NSExtensionRequestHandling {
    func beginRequest(with context: NSExtensionContext) {
        let details = (context.inputItems.first as? NSExtensionItem)?.userInfo
        let response: [String: Any]
        do {
            guard let profileValue = details?[SFExtensionProfileKey] else { throw IPCError("safari_profile_missing") }
            guard let profile = profileValue as? UUID else { throw IPCError("safari_profile_not_uuid") }
            guard let message = details?[SFExtensionMessageKey] as? [String: Any],
                  let nonce = message["instance"] as? String, let instance = UUID(uuidString: nonce),
                  let phase = message["phase"] as? String else { throw IPCError("invalid_request") }
            guard IPC.integer(message["v"]) == IPC.version else { throw IPCError("protocol_mismatch") }
            let sender = IPC.Binding(profile: profile, instance: instance)
            if phase == "identify" {
                response = ["status": "identified", "profile": profile.uuidString]
            } else if ["selection_status", "selection_connect", "selection_replace", "selection_clear"].contains(phase) {
                var keys: Set<String> = ["v", "phase", "instance"]
                var expected: UUID?
                if phase == "selection_replace" {
                    keys.insert("revision")
                    expected = (message["revision"] as? String).flatMap(UUID.init(uuidString:))
                    guard expected != nil else { throw IPCError("invalid_request") }
                }
                guard Set(message.keys) == keys else { throw IPCError("invalid_request") }
                do { response = try IPC.selection(phase, sender: sender, expected: expected) }
                catch let error as IPCError where error.status == "busy" { throw IPCError("selection_busy") }
                catch { throw IPCError("binding_unavailable") }
            } else {
                response = try exchange(phase, message: message, sender: sender)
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

    private func exchange(_ phase: String, message: [String: Any], sender: IPC.Binding) throws -> [String: Any] {
        guard ["pull", "result", "arm_qualification", "check_front_window"].contains(phase) else { throw IPCError("invalid_request") }
        guard let selected = (message["selectedProfile"] as? String).flatMap(UUID.init(uuidString:)),
              selected == sender.profile else { throw IPCError("wrong_profile") }
        let (selectionLock, _, selection) = try IPC.lockedSelection()
        defer { close(selectionLock) }
        guard selection.profile == sender.profile, let revision = selection.revision else { throw IPCError("wrong_profile") }
        let root = try IPC.root(sender.profile)
        if phase == "check_front_window" { return try checkFrontWindow(message, root: root, sender: sender) }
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
                // Only the browser-verified profile chooses a directory. No message can select a profile.
                state.presence = IPC.Presence(sender: sender, received: now, frontWindowVersion: IPC.integer(message["frontWindow"]),
                                              setupReady: message["setupReady"] as? Bool == true)
                update = true
                guard var lease = state.lease, lease.take(sender, now: now) else {
                    return ["status": "empty", "revision": revision.uuidString]
                }
                let request = try IPC.object(lease.request)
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
                let traced = (try IPC.object(lease.request))["trace_front_window"] as? Bool == true
                var clean = IPC.frontWindowAnswer(traced ? IPC.withoutFrontWindowTrace(answer) : answer, id: id)
                let attempted = clean["status"] as? String != "safari_window_blocked"
                guard !attempted || lease.frontGate == .authorized else { throw IPCError("result_rejected") }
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

    private func checkFrontWindow(_ message: [String: Any], root: URL, sender: IPC.Binding) throws -> [String: Any] {
        guard Set(message.keys) == ["v", "phase", "instance", "selectedProfile", "id"],
              let id = IPC.id(message["id"]) else { throw IPCError("invalid_request") }
        try IPC.access(root) { state, update in
            guard var lease = state.lease, lease.frontGate == .ready, state.presence?.sender == sender,
                  state.presence?.frontWindowVersion == 3,
                  lease.accepts(sender, id: id, now: IPC.now) else { throw IPCError("result_rejected") }
            lease.frontGate = .checking
            state.lease = lease
            update = true
        }
        // Wait briefly for the already-running caller to check focus; hold no mailbox lock while waiting.
        let deadline = ProcessInfo.processInfo.systemUptime + 0.35
        repeat {
            do {
                let dispatchExpiry = try IPC.access(root) { state, _ -> Int64? in
                    guard let lease = state.lease, state.presence?.sender == sender,
                          lease.accepts(sender, id: id, now: IPC.now) else { throw IPCError("result_rejected") }
                    guard lease.frontGate == .authorized else { return nil }
                    guard let expiry = lease.frontDispatchExpiry, expiry > IPC.now else { throw IPCError("result_rejected") }
                    return expiry
                }
                if let dispatchExpiry { return ["status": "front_window_authorized", "expires": dispatchExpiry] }
            } catch let error as IPCError where error.status == "busy" { /* Host is checking. */ }
            Thread.sleep(forTimeInterval: 0.01)
        } while ProcessInfo.processInfo.systemUptime < deadline
        throw IPCError("result_rejected")
    }
}
