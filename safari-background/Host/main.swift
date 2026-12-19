import AppKit
import ApplicationServices
import CoreGraphics
import Darwin
import Foundation
import SafariServices
import Security
import SystemConfiguration

func run(_ request: [String: Any], id: String) throws -> [String: Any] {
    func response(_ status: String) -> [String: Any] { ["v": IPC.version, "id": id, "status": status] }
    func blocked(_ reason: IPC.QualificationBlock) -> [String: Any] { reason.response(id: id) }
    guard IPC.integer(request["v"]) == IPC.version else { return response("protocol_mismatch") }
    guard IPC.id(request["id"]) != nil, let operation = request["operation"] as? String, IPC.operations.contains(operation),
          let payload = request["payload"] as? [String: Any], let expires = IPC.integer(request["expires"]) else { return response("invalid_request") }
    let diagnostic = operation == "qualify_window_diagnose"
    let qualification = operation == "qualify_window"
    let personalWindow = operation == IPC.personalOpenOperation
    let frontWindow = personalWindow || operation == "front_open_restore"
    let traceFront = frontWindow && (request["trace_front_window"] as? Bool == true)
    var fields: Set<String> = ["v", "id", "operation", "payload", "expires"]
    if traceFront { fields.insert("trace_front_window") }
    guard Set(request.keys) == fields else { return response("invalid_request") }
    if personalWindow {
        guard Set(payload.keys) == ["url"], IPC.validHTTPURL(payload["url"]) else { return response("invalid_request") }
    } else if (qualification || diagnostic || frontWindow) && !payload.isEmpty { return response("invalid_request") }
    let now = IPC.now
    if frontWindow && expires <= now { return IPC.FrontWindowBlock.leaseExpired.response(id: id) }
    guard expires > now else { return qualification || diagnostic ? blocked(.leaseExpired) : response("timeout") }
    guard expires <= now + 300_000 else { return response("invalid_request") }
    let remaining = expires - now
    let deadline = ProcessInfo.processInfo.systemUptime + Double(remaining) / 1000
    let safari = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.Safari")
    let running = safari.count == 1 ? safari.first : nil
    let browser = running.flatMap { !$0.isTerminated && $0.isFinishedLaunching ? $0 : nil }
    // Native-only observation: no app group lookup, files, heartbeat, arm or lease.
    if diagnostic { return diagnoseQualification(id: id, browser: browser, expires: expires, deadline: deadline) }
    let binding: (Int32, URL, IPC.Selection)
    do { binding = try IPC.lockedSelection() }
    catch let error as IPCError where error.status == "busy" { return response("busy") }
    catch { return response("binding_unavailable") }
    defer { close(binding.0) }
    guard let profile = binding.2.profile else { return response("profile_required") }
    if qualification && profile == IPC.defaultProfile { return blocked(.armMissingOrInvalid) }
    if let reason = IPC.frontWindowProfileBlock(operation: operation, profile: profile) { return reason.response(id: id) }
    if frontWindow { return runFrontWindow(id: id, operation: operation, payload: payload, profile: profile, browser: browser,
                                           expires: expires, deadline: deadline, trace: traceFront) }
    let kind = payload["kind"] as? String ?? ""
    let clickAt = operation == "click_at"
    let mutation = qualification || operation == "open" || operation == "close" || operation == "tab" || operation == "front_open" || operation == "run_background_js" || clickAt ||
        (operation == "page" && IPC.pageMutations.contains(kind))
    let backgroundMutation = operation == "open" || operation == "close" || (operation == "tab" && kind == "navigate")
    let foregroundMutation = operation == "front_open" || (operation == "tab" && kind == "activate")
    let capture = operation == "capture"
    let uncertain = qualification ? "unconfirmed" : operation == "open" ? "open_unconfirmed" : operation == "close" ? "cleanup_unconfirmed" : "action_unconfirmed"
    if browser == nil && !qualification {
        return response(operation == "close" ? "cleanup_instance_changed" : "disconnected")
    }
    let root: URL
    let qualificationLock: Int32?
    do {
        root = try IPC.root(profile)
        // Only one qualification host may be active across all named profiles.
        qualificationLock = qualification ? try IPC.lock(root.deletingLastPathComponent(), "qualify.lock") : nil
    } catch {
        if qualification { return blocked(.mailboxUnavailable) }
        throw error
    }
    defer { if let qualificationLock { close(qualificationLock) } }
    let host: Int32
    do { host = try IPC.lock(root, "host.lock") }
    catch {
        if qualification { return blocked(.mailboxUnavailable) }
        throw error
    }
    defer { close(host) }

    let workspace = NSWorkspace.shared
    let initialFront = workspace.frontmostApplication?.bundleIdentifier
    let frontPID = workspace.frontmostApplication?.processIdentifier
    let safariPID = browser?.processIdentifier ?? 0
    let focus = FocusEvidence()
    var observer: NSObjectProtocol?
    if backgroundMutation || capture || qualification {
        observer = workspace.notificationCenter.addObserver(
            forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: nil
        ) { note in
            if capture || qualification { focus.mark() }
            else if let app = note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
               app.bundleIdentifier == "com.apple.Safari" { focus.mark() }
        }
    }
    defer { if let observer { workspace.notificationCenter.removeObserver(observer) } }
    if capture && workspace.frontmostApplication?.processIdentifier != safariPID {
        return response("action_unavailable")
    }

    func qualificationBackgroundBlock() -> IPC.QualificationBlock? {
        qualificationProcessBlock(browser: browser, frontPID: frontPID, workspace: workspace, focus: focus)
    }

    func checkedResult(_ data: Data) throws -> [String: Any] {
        let result = try IPC.object(data)
        if qualification {
            let answer = IPC.qualificationAnswer(result, id: id)
            if answer["status"] as? String == "candidate_observed", qualificationBackgroundBlock() != nil {
                return response(uncertain)
            }
            return answer
        }
        if capture && result["status"] as? String == "ok" &&
            (focus.observed || workspace.frontmostApplication?.processIdentifier != safariPID) {
            return response("target_changed")
        }
        if clickAt {
            guard result["status"] as? String == "ok",
                  let x = (result["x"] as? NSNumber)?.doubleValue, let y = (result["y"] as? NSNumber)?.doubleValue else {
                return response("action_unavailable")
            }
            let toX = (result["to_x"] as? NSNumber)?.doubleValue
            let toY = (result["to_y"] as? NSNumber)?.doubleValue
            guard (toX == nil) == (toY == nil) else { return response("action_unavailable") }
            guard workspace.frontmostApplication?.processIdentifier == safariPID else { return response("action_unavailable") }
            postClick(x: x, y: y, toX: toX, toY: toY)
            var clean = result
            clean.removeValue(forKey: "x")
            clean.removeValue(forKey: "y")
            clean.removeValue(forKey: "to_x")
            clean.removeValue(forKey: "to_y")
            return clean
        }
        if foregroundMutation && result["status"] as? String == "ok" &&
           workspace.frontmostApplication?.processIdentifier != safariPID {
            // The extension can only focus Safari's own window. Make one best-effort AppKit request for the
            // already-running process, then require it to actually be frontmost; no launch, no retry.
            if let browser, browser.processIdentifier == safariPID, !browser.isTerminated, browser.activate(options: []) {
                let until = min(deadline, ProcessInfo.processInfo.systemUptime + 0.5)
                while ProcessInfo.processInfo.systemUptime < until,
                      workspace.frontmostApplication?.processIdentifier != safariPID {
                    RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.02))
                }
            }
            if workspace.frontmostApplication?.processIdentifier != safariPID {
                return ["v": IPC.version, "id": id, "status": uncertain, "reason": "safari_not_frontmost"]
            }
        }
        if backgroundMutation && (result["created"] as? Bool == true || result["status"] as? String == "closed" ||
            (operation == "tab" && result["status"] as? String == "ok")) {
            let front = workspace.frontmostApplication?.bundleIdentifier
            if focus.observed || (initialFront != "com.apple.Safari" && front == "com.apple.Safari") {
                return ["v": IPC.version, "id": id, "status": uncertain, "reason": "safari_activation_observed"]
            }
        }
        return result
    }

    var browserRequest = request
    var published = false
    var prepared = false
    var publishedExpiry = expires
    func live() -> Bool { ProcessInfo.processInfo.systemUptime < deadline && IPC.now < publishedExpiry }
    func clearLease() {
        for _ in 0..<8 {
            do {
                try IPC.access(root) { state, update in
                    if state.lease?.id == id { state.lease = nil; update = true }
                }
                return
            } catch { Thread.sleep(forTimeInterval: 0.005) }
        }
    }
    defer { if published || prepared { clearLease() } }

    func stopQualification(_ reason: IPC.QualificationBlock) -> [String: Any] {
        // A snapshot of an unclaimed lease is insufficient: revoke it under the same lock used to claim it.
        do {
            return try IPC.access(root) { state, update in
                guard let lease = state.lease, lease.id == id else { return response(uncertain) }
                if let result = lease.result { return try checkedResult(result) }
                guard lease.claim == nil else { return response(uncertain) }
                state.lease = nil
                update = true
                return blocked(reason)
            }
        } catch { return response(uncertain) }
    }

    while live() {
        do {
            let early: [String: Any]? = try IPC.access(root) { state, update in
                guard live() else { return qualification ? blocked(.leaseExpired) : response("timeout") }
                if capture && (focus.observed || workspace.frontmostApplication?.processIdentifier != safariPID) {
                    return response("target_changed")
                }
                // PID/process discovery is not identity. A write additionally requires a fresh
                // Safari-authenticated heartbeat for the exact process-local instance nonce.
                let instance: UUID?
                let leaseExpiry: Int64
                let armID: UUID?
                if qualification {
                    // Consume before checking the external preconditions or publishing a lease.
                    update = state.qualificationArm != nil
                    let consumed = state.takeQualification(for: profile, now: IPC.now)
                    if let reason = qualificationBackgroundBlock() { return blocked(reason) }
                    guard let arm = consumed else { return blocked(.armMissingOrInvalid) }
                    guard let frontPID else { return blocked(.foregroundUnverified) }
                    let windowBlock = qualificationWindowFailure(pid: safariPID, frontPID: frontPID)?.block
                    if let reason = qualificationBackgroundBlock() { return blocked(reason) }
                    guard live(), IPC.now < arm.expires else { return blocked(.leaseExpired) }
                    if let windowBlock { return blocked(windowBlock) }
                    instance = arm.sender.instance
                    armID = arm.id
                    // Bound the gap between the native snapshot and the extension's observation.
                    leaseExpiry = min(expires, arm.expires, IPC.now + 4000)
                } else {
                    instance = state.presence.flatMap { presence in
                        presence.sender.profile == profile && presence.received <= IPC.now && presence.received >= IPC.now - 4000
                            ? presence.sender.instance : nil
                    }
                    armID = nil
                    leaseExpiry = expires
                }
                if mutation && instance == nil { return response(operation == "close" ? "cleanup_instance_changed" : "disconnected") }
                if mutation, let instance, ["close", "tab", "page", "click_at"].contains(operation) {
                    let ref = payload["ref"] as? String ?? ""
                    guard ref.lowercased().hasPrefix(instance.uuidString.lowercased() + ".") else {
                        if operation == "close" { return response("cleanup_instance_changed") }
                        return ["v": IPC.version, "id": id, "status": "target_changed", "reason": "host_instance_changed"]
                    }
                }
                if qualification { browserRequest["expires"] = leaseExpiry }
                state.lease = IPC.Lease(id: id, profile: profile, instance: mutation ? instance : nil,
                                         expires: leaseExpiry, request: try IPC.json(browserRequest),
                                        claim: nil, result: nil, qualificationArmID: armID)
                prepared = qualification
                publishedExpiry = leaseExpiry
                update = true
                return nil
            }
            if let early { return early }
            published = true
            break
        } catch let error as IPCError where error.status == "busy" {
            Thread.sleep(forTimeInterval: 0.01)
        } catch {
            if qualification { return prepared ? response(uncertain) : blocked(.mailboxUnavailable) }
            throw error
        }
    }
    guard published else { return qualification ? blocked(.leaseExpired) : response("timeout") }

    var claimed = false
    repeat {
        if qualification, let reason = qualificationBackgroundBlock() { return stopQualification(reason) }
        do {
            let lease = try IPC.access(root) { state, _ in state.lease }
            guard let lease, lease.id == id else { return response(mutation ? uncertain : "disconnected") }
            claimed = lease.claim != nil
            if let result = lease.result { return try checkedResult(result) }
        } catch let error as IPCError where error.status == "busy" {
            if !live() {
                if qualification { break }
                return response(mutation ? uncertain : "timeout")
            }
        } catch {
            return response(mutation ? uncertain : "disconnected")
        }
        if !live() { break }
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.025))
    } while true
    if qualification { return stopQualification(.leaseExpired) }
    return response(claimed && mutation ? uncertain : operation == "status" ? "disconnected" : "timeout")
}

func runFrontWindow(id: String, operation: String, payload: [String: Any], profile: UUID, browser: NSRunningApplication?,
                    expires: Int64, deadline: TimeInterval, trace: Bool) -> [String: Any] {
    func blocked(_ reason: IPC.FrontWindowBlock) -> [String: Any] { reason.response(id: id) }
    let uncertain: [String: Any] = ["v": IPC.version, "id": id, "status": "safari_window_unconfirmed"]
    let personal = operation == IPC.personalOpenOperation
    let workspace = NSWorkspace.shared
    let events = FrontWindowEvents()
    let center = workspace.notificationCenter
    let activation = center.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: nil) { note in
        events.recordActivation(RunningProcess(note.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication))
    }
    let consoleObservers = [NSWorkspace.sessionDidResignActiveNotification, NSWorkspace.sessionDidBecomeActiveNotification].map { name in
        center.addObserver(forName: name, object: nil, queue: nil) { _ in events.markConsoleChange() }
    }
    defer {
        center.removeObserver(activation)
        for observer in consoleObservers { center.removeObserver(observer) }
    }

    guard let safari = RunningProcess(browser) else { return blocked(.safariNotRunning) }
    guard let original = RunningProcess(workspace.frontmostApplication) else {
        return blocked(personal ? .originalForegroundUnavailable : .foregroundUnverified)
    }
    guard let console = currentConsole() else { return blocked(.consoleUnverified) }
    let binding = FrontBinding(original: original, safari: safari, console: console)
    var traceStage = "pre_dispatch"
    var extensionTrace: [String: Any] = [:]
    var focusOutcome = "not_evaluated"
    defer {
        if trace {
            let observed = events.snapshot()
            func category(_ process: RunningProcess?) -> String {
                guard let process else { return "unknown" }
                if process == binding.safari { return "safari" }
                return process == binding.original ? "original" : "other"
            }
            var record = extensionTrace
            if let checks = IPC.integer(record["trace_checks"]) {
                record["trace_checks"] = checks & 0x3fff
                record["url_rechecks"] = (checks >> 16) & 3
                let urlState = ["not_reported", "missing", "empty", "other"]
                record["url_state"] = urlState[Int((checks >> 14) & 3)]
                let stopReason = ["not_reported", "pending_mismatch", "time_budget", "count_budget"]
                record["url_recheck_stop"] = stopReason[Int((checks >> 18) & 3)]
                let observation = Int((checks >> 20) & 3)
                record["late_url_observation"] = ["not_sampled", "target_observed", "interrupted", "not_observed"][observation]
                if observation == 1 { record["target_observed_ms_after_create"] = (checks >> 22) * 10 }
            }
            record["host_stage"] = traceStage
            record["activations"] = observed.activations.map(category)
            record["activations_truncated"] = observed.truncated
            record["console_changed"] = observed.consoleChanged
            record["final_foreground"] = category(RunningProcess(workspace.frontmostApplication))
            record["focus_outcome"] = focusOutcome
            if let data = try? IPC.json(record) {
                try? FileHandle.standardError.write(contentsOf: data + Data([0x0a]))
            }
        }
    }
    let leaseExpiry = min(expires, IPC.now + 4000)
    func live() -> Bool { ProcessInfo.processInfo.systemUptime < deadline && IPC.now < leaseExpiry }
    // The lease bounds extension dispatch, not the brief attempt to return focus.
    // The adapter allows 500 ms after its request deadline for the host to exit.
    let personalObservationDeadline = deadline + 0.025
    let personalObservationExpiry = leaseExpiry + 25
    let personalRestoreDeadline = deadline + 0.225
    let personalRestoreExpiry = leaseExpiry + 225
    func restorePersonalFocus(allowUnchanged: Bool = false) -> String {
        // The workspace can report Safari as current just before its notification arrives.
        // Observe that narrow gap without treating a foreground snapshot alone as sufficient.
        if binding.original != binding.safari {
            let until = min(personalRestoreDeadline, ProcessInfo.processInfo.systemUptime + 0.05)
            while IPC.now < personalRestoreExpiry, ProcessInfo.processInfo.systemUptime < until {
                let current = RunningProcess(workspace.frontmostApplication)
                if current == binding.original { break }
                if current != binding.safari { return "user_changed" }
                let observed = events.snapshot()
                if observed.consoleChanged || !observed.activations.isEmpty || currentConsole() != binding.console { break }
                RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.005))
            }
        }
        if allowUnchanged && binding.original != binding.safari {
            RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.001))
            let observed = events.snapshot()
            if !observed.consoleChanged, observed.activations.isEmpty, binding.foregroundBlock == nil { return "unchanged" }
        }
        return restoreFrontWindow(binding: binding, events: events, deadline: personalRestoreDeadline,
                                  expires: personalRestoreExpiry, verifyProcesses: true)
    }
    func beforeDispatchBlock() -> IPC.FrontWindowBlock? {
        let observed = events.snapshot()
        if observed.consoleChanged { return .consoleUnverified }
        if !observed.activations.isEmpty { return personal ? .originalForegroundChanged : .foregroundUnverified }
        let reason = binding.foregroundBlock
        return personal && reason == .foregroundUnverified ? .originalForegroundChanged : reason
    }
    func confirmedPersonalFocus() -> Bool {
        let observed = events.snapshot()
        guard !observed.consoleChanged, !observed.truncated, binding.foregroundBlock == nil else { return false }
        switch focusOutcome {
        case "unchanged", "already_safari": return observed.activations.isEmpty
        case "restored": return observed.activations == [binding.safari, binding.original]
        default: return false
        }
    }

    let root: URL
    let crossProfileLock: Int32
    do {
        root = try IPC.root(profile)
        crossProfileLock = try IPC.lock(root.deletingLastPathComponent(), "qualify.lock")
    } catch { return blocked(.mailboxUnavailable) }
    defer { close(crossProfileLock) }
    let host: Int32
    do { host = try IPC.lock(root, "host.lock") }
    catch { return blocked(.mailboxUnavailable) }
    defer { close(host) }
    // Retire only this operation's lease. No browser cleanup and no dispatch retry.
    defer {
        _ = try? IPC.access(root) { state, update in
            if state.lease?.id == id { state.lease = nil; update = true }
        }
    }
    RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.001))
    do {
        let refusal: IPC.FrontWindowBlock? = try IPC.access(root) { state, update in
            if let reason = beforeDispatchBlock() { return reason }
            guard live() else { return .leaseExpired }
            let now = IPC.now
            guard let presence = state.presence, presence.sender.profile == profile, presence.frontWindowVersion == IPC.frontWindowVersion,
                  presence.received <= now, presence.received >= now - 4000 else { return .extensionNotFresh }
            var frame: [String: Any] = ["v": IPC.version, "id": id, "operation": operation,
                                         "payload": payload, "expires": leaseExpiry]
            if trace { frame["trace_front_window"] = true }
            let request = try IPC.json(frame)
            state.lease = IPC.Lease(id: id, profile: profile, instance: presence.sender.instance, expires: leaseExpiry,
                                    request: request, claim: nil, result: nil, frontGate: .ready)
            update = true
            return nil
        }
        if let refusal { return blocked(refusal) }
    } catch { return blocked(.mailboxUnavailable) }

    var mayHaveDispatched = false
    var authorizedPersonalDispatch = false
    func personalGrantWasReleased() -> Bool {
        if mayHaveDispatched { return true }
        guard authorizedPersonalDispatch else { return false }
        return (try? IPC.access(root) { state, _ in
            state.lease?.id == id && state.lease?.personalGrantReleased == true
        }) == true
    }
    defer {
        if personal && focusOutcome == "not_evaluated" && personalGrantWasReleased() {
            // Never request Safari activation without a candidate. If Safari was actually
            // activated, return focus only with the same native evidence as the success path.
            focusOutcome = restorePersonalFocus()
        }
    }

    traceStage = "lease_published"
    repeat {
        let observation: (result: Data?, refusal: IPC.FrontWindowBlock?, claim: IPC.Binding?, personalGrantReleased: Bool,
                          handback: IPC.PersonalHandback?)
        do {
            observation = try IPC.access(root) { state, update in
                guard var lease = state.lease, lease.id == id else { throw IPCError("mailbox_unavailable") }
                if let result = lease.result {
                    let claim = (!personal || state.presence?.sender == lease.claim) ? lease.claim : nil
                    return (result, nil, claim, lease.personalGrantReleased == true, lease.personalHandback)
                }
                if lease.frontGate != .authorized || (personal && lease.personalGrantReleased != true) {
                    if let reason = beforeDispatchBlock() ?? (live() ? nil : .leaseExpired) {
                        // Revoke under the same lock as authorization and grant release.
                        state.lease = nil
                        update = true
                        return (nil, reason, nil, false, nil)
                    }
                    if lease.frontGate == .checking {
                        let now = IPC.now
                        guard let presence = state.presence, presence.sender == lease.claim, presence.frontWindowVersion == IPC.frontWindowVersion,
                              presence.received <= now, presence.received >= now - 4000 else {
                            state.lease = nil
                            update = true
                            return (nil, .extensionNotFresh, nil, false, nil)
                        }
                        lease.frontGate = .authorized
                        lease.frontDispatchExpiry = min(leaseExpiry, now + 250)
                        state.lease = lease
                        update = true
                        if personal { authorizedPersonalDispatch = true }
                    }
                }
                let claim = (!personal || state.presence?.sender == lease.claim) ? lease.claim : nil
                return (nil, nil, claim, lease.personalGrantReleased == true, lease.personalHandback)
            }
        } catch let error as IPCError where error.status == "busy" {
            // A committed dispatch grant can have raced the final read. Allow one
            // short observation margin, but never authorize a new dispatch here.
            if !live() && (!personal || ProcessInfo.processInfo.systemUptime >= personalObservationDeadline ||
                           IPC.now >= personalObservationExpiry) { return uncertain }
            RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.025))
            continue
        } catch { traceStage = "mailbox_error"; return uncertain }
        mayHaveDispatched = mayHaveDispatched || observation.personalGrantReleased
        if let refusal = observation.refusal { return blocked(refusal) }
        if let bytes = observation.result {
            guard let result = try? IPC.object(bytes) else {
                traceStage = "result_invalid"
                if !live() { return uncertain }
                RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.025))
                continue
            }
            traceStage = "result_observed"
            if trace { extensionTrace = IPC.frontWindowTrace(result) }
            let personalSender = (personal && observation.claim?.profile == profile) ? observation.claim : nil
            var answer = IPC.frontWindowAnswer(trace ? IPC.withoutFrontWindowTrace(result) : result, id: id,
                                               personalInstance: personalSender?.instance)
            let status = answer["status"] as? String
            if status == "safari_window_blocked" {
                mayHaveDispatched = false
                authorizedPersonalDispatch = false
            }
            guard status == "safari_window_candidate" else { return answer }
            if trace && extensionTrace["trace_stage"] as? String != "packaged_candidate" { return uncertain }
            RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.001))
            if personal {
                guard observation.personalGrantReleased, observation.handback == .verified,
                      personalSender != nil, live(), confirmedPersonalFocus() else { return uncertain }
                answer["status"] = "ok"
                answer["personal_verified"] = true
                answer["focus"] = focusOutcome
                return answer
            }
            if live(), binding.original != binding.safari, beforeDispatchBlock() == nil,
               let safari = binding.safari.live {
                // One best-effort AppKit request for the already-running process. No launch or fallback.
                traceStage = safari.activate(options: []) ? "activation_requested" : "activation_request_rejected"
                if traceStage == "activation_requested" {
                    let until = min(deadline, ProcessInfo.processInfo.systemUptime + 0.25)
                    while live(), ProcessInfo.processInfo.systemUptime < until {
                        let observed = events.snapshot()
                        if observed.consoleChanged || !observed.activations.isEmpty || currentConsole() != binding.console { break }
                        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.01))
                    }
                }
            }
            let focus = live() ? restoreFrontWindow(binding: binding, events: events, deadline: deadline, expires: leaseExpiry) : "unconfirmed"
            focusOutcome = focus
            answer["verification_required"] = true
            answer["focus"] = focus
            return answer
        }
        if personal && observation.handback == .requested {
            guard observation.personalGrantReleased, let sender = observation.claim, live(),
                  focusOutcome == "not_evaluated" else { return uncertain }
            traceStage = "personal_handback_requested"
            focusOutcome = restorePersonalFocus(allowUnchanged: true)
            guard confirmedPersonalFocus(), live() else { return uncertain }
            do {
                try IPC.access(root) { state, update in
                    guard var lease = state.lease, state.presence?.sender == sender,
                          lease.acceptsPersonalHandback(sender, id: id, now: IPC.now),
                          lease.personalHandback == .requested, confirmedPersonalFocus() else { throw IPCError("result_rejected") }
                    lease.personalHandback = .verified
                    state.lease = lease
                    update = true
                }
            } catch { return uncertain }
        }
        if !live() { traceStage = "result_not_observed"; return uncertain }
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.025))
    } while true
}

func restoreFrontWindow(binding: FrontBinding, events: FrontWindowEvents, deadline: TimeInterval, expires: Int64,
                        verifyProcesses: Bool = false) -> String {
    // Drain pending notifications before making the one permitted activation request.
    RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.001))
    let front = RunningProcess(NSWorkspace.shared.frontmostApplication)
    let evidence = events.snapshot()
    guard !evidence.consoleChanged, currentConsole() == binding.console,
          let safari = binding.safari.live, let original = binding.original.live else { return "unconfirmed" }
    if binding.original == binding.safari {
        return evidence.activations.isEmpty && front == binding.safari ? "already_safari" : "user_changed"
    }
    // Exactly one observed activation of this Safari process; suppress on any other activation
    // (including a switch away and back), or in the absence of positive transition evidence.
    if evidence.activations.isEmpty && front == binding.original { return "unconfirmed" }
    if front != binding.safari || (!evidence.activations.isEmpty && evidence.activations != [binding.safari]) {
        return "user_changed"
    }
    guard evidence.activations == [binding.safari], ProcessInfo.processInfo.systemUptime < deadline, IPC.now < expires,
          currentConsole() == binding.console,
          RunningProcess(original) == binding.original, RunningProcess(safari) == binding.safari,
          RunningProcess(NSWorkspace.shared.frontmostApplication) == binding.safari,
          events.allowsRestore(after: binding.safari) else { return "unconfirmed" }
    // A true return is not evidence that focus changed. No forced activation, retry or Apple Event.
    guard original.activate(options: []) else { return "unconfirmed" }
    let observeUntil = min(deadline, ProcessInfo.processInfo.systemUptime + 0.15)
    repeat {
        let current = RunningProcess(NSWorkspace.shared.frontmostApplication)
        let after = events.snapshot()
        guard !after.consoleChanged, currentConsole() == binding.console,
              !verifyProcesses || (binding.original.live != nil && binding.safari.live != nil) else { return "unconfirmed" }
        guard after.activations == [binding.safari] || after.activations == [binding.safari, binding.original],
              current == binding.safari || current == binding.original else { return "user_changed" }
        if current == binding.original && after.activations == [binding.safari, binding.original] { return "restored" }
        RunLoop.main.run(until: Date(timeIntervalSinceNow: 0.01))
    } while ProcessInfo.processInfo.systemUptime < observeUntil && IPC.now < expires
    return "unconfirmed"
}

func postClick(x: Double, y: Double, toX: Double? = nil, toY: Double? = nil) {
    let point = CGPoint(x: x, y: y)
    let source = CGEventSource(stateID: .hidSystemState)
    CGEvent(mouseEventSource: source, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left)?.post(tap: .cghidEventTap)
    usleep(50_000)
    if let toX, let toY {
        let end = CGPoint(x: toX, y: toY)
        let steps = 8
        for i in 1...steps {
            let t = Double(i) / Double(steps)
            let step = CGPoint(x: x + (toX - x) * t, y: y + (toY - y) * t)
            CGEvent(mouseEventSource: source, mouseType: .leftMouseDragged, mouseCursorPosition: step, mouseButton: .left)?.post(tap: .cghidEventTap)
            usleep(15_000)
        }
        CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: end, mouseButton: .left)?.post(tap: .cghidEventTap)
    } else {
        CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left)?.post(tap: .cghidEventTap)
    }
}

struct RunningProcess: Equatable, Sendable {
    let pid: pid_t
    let launched: Date
    let bundle: String

    init(pid: pid_t, launched: Date, bundle: String) {
        self.pid = pid
        self.launched = launched
        self.bundle = bundle
    }

    init?(_ app: NSRunningApplication?) {
        guard let app, !app.isTerminated, app.isFinishedLaunching, app.processIdentifier > 0,
              let launched = app.launchDate, let bundle = app.bundleIdentifier else { return nil }
        self.init(pid: app.processIdentifier, launched: launched, bundle: bundle)
    }

    var live: NSRunningApplication? {
        guard let app = NSRunningApplication(processIdentifier: pid), Self(app) == self else { return nil }
        return app
    }
}

func currentConsole() -> SecuritySessionId? {
    let caller = getuid()
    guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
          session[kCGSessionOnConsoleKey] as? Bool == true,
          session[kCGSessionLoginDoneKey] as? Bool == true,
          IPC.integer(session[kCGSessionUserIDKey]) == Int64(caller) else { return nil }
    var consoleUID: uid_t = 0
    guard let consoleUser = SCDynamicStoreCopyConsoleUser(nil, &consoleUID, nil),
          consoleUser as String != "loginwindow", consoleUID == caller else { return nil }
    // The Quartz dictionary need not include kCGSessionConsoleSetKey.
    // The caller's graphical security session identifies its login, not the active console;
    // the Quartz and console-user checks above and workspace notifications check activity.
    var sessionID: SecuritySessionId = 0
    var attributes: SessionAttributeBits = []
    guard SessionGetInfo(callerSecuritySession, &sessionID, &attributes) == errSecSuccess,
          sessionID != noSecuritySession, sessionID != callerSecuritySession,
          attributes.contains(.sessionHasGraphicAccess),
          !attributes.contains(.sessionIsRoot), !attributes.contains(.sessionIsRemote) else { return nil }
    return sessionID
}

struct FrontBinding {
    let original: RunningProcess
    let safari: RunningProcess
    let console: SecuritySessionId

    var foregroundBlock: IPC.FrontWindowBlock? {
        guard currentConsole() == console else { return .consoleUnverified }
        guard safari.live != nil else { return .safariNotRunning }
        guard original.live != nil, RunningProcess(NSWorkspace.shared.frontmostApplication) == original else { return .foregroundUnverified }
        return nil
    }
}

final class FrontWindowEvents: @unchecked Sendable {
    private let lock = NSLock()
    private var activations: [RunningProcess?] = []
    private var truncated = false
    private var consoleChanged = false

    func recordActivation(_ app: RunningProcess?) {
        lock.lock(); defer { lock.unlock() }
        if activations.count < 3 { activations.append(app) } else { truncated = true }
    }

    func markConsoleChange() {
        lock.lock(); defer { lock.unlock() }
        consoleChanged = true
    }

    func snapshot() -> (activations: [RunningProcess?], consoleChanged: Bool, truncated: Bool) {
        lock.lock(); defer { lock.unlock() }
        return (activations, consoleChanged, truncated)
    }

    func allowsRestore(after safari: RunningProcess) -> Bool {
        let observed = snapshot()
        return !observed.consoleChanged && observed.activations == [safari]
    }
}

func qualificationProcessBlock(browser: NSRunningApplication?, frontPID: pid_t?, workspace: NSWorkspace,
                               focus: FocusEvidence) -> IPC.QualificationBlock? {
    guard let browser, !browser.isTerminated, browser.isFinishedLaunching, browser.processIdentifier > 0 else { return .safariNotRunning }
    guard let frontPID, frontPID > 0, frontPID != browser.processIdentifier, !focus.observed,
          workspace.frontmostApplication?.processIdentifier == frontPID else { return .foregroundUnverified }
    return nil
}

func diagnoseQualification(id: String, browser: NSRunningApplication?, expires: Int64, deadline: TimeInterval) -> [String: Any] {
    let workspace = NSWorkspace.shared
    let frontPID = workspace.frontmostApplication?.processIdentifier
    let focus = FocusEvidence()
    let observer = workspace.notificationCenter.addObserver(
        forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: nil
    ) { _ in focus.mark() }
    defer { workspace.notificationCenter.removeObserver(observer) }
    func processBlock() -> IPC.QualificationBlock? {
        qualificationProcessBlock(browser: browser, frontPID: frontPID, workspace: workspace, focus: focus)
    }
    if let reason = processBlock() { return reason.response(id: id) }
    guard let browser, let frontPID else { return IPC.QualificationBlock.foregroundUnverified.response(id: id) }
    let failure = qualificationWindowFailure(pid: browser.processIdentifier, frontPID: frontPID)
    if let reason = processBlock() { return reason.response(id: id) }
    guard ProcessInfo.processInfo.systemUptime < deadline, IPC.now < expires else {
        return IPC.QualificationBlock.leaseExpired.response(id: id)
    }
    if let failure { return ["v": IPC.version, "id": id, "status": "qualification_blocked", "reason": failure.rawValue] }
    return ["v": IPC.version, "id": id, "status": "qualification_ready"]
}

enum QualificationWindowFailure: String {
    case screenCaptureUnavailable = "screen_capture_unavailable"
    case foregroundUnverified = "foreground_unverified"
    case quartzSnapshotUnavailable = "quartz_snapshot_unavailable"
    case quartzOwnerUnverified = "quartz_owner_unverified"
    case accessibilityUntrusted = "accessibility_untrusted"
    case accessibilityTimeoutConfigurationFailed = "accessibility_timeout_configuration_failed"
    case accessibilityQueryFailed = "accessibility_query_failed"
    case accessibilityResultInvalid = "accessibility_result_invalid"
    case safariWindowsPresent = "safari_windows_present"

    var block: IPC.QualificationBlock {
        switch self {
        case .screenCaptureUnavailable: return .screenCaptureUnavailable
        case .foregroundUnverified: return .foregroundUnverified
        case .accessibilityUntrusted: return .accessibilityUntrusted
        case .safariWindowsPresent: return .safariWindowsPresent
        case .quartzSnapshotUnavailable, .quartzOwnerUnverified, .accessibilityTimeoutConfigurationFailed,
             .accessibilityQueryFailed, .accessibilityResultInvalid: return .windowSnapshotUnavailable
        }
    }
}

// Quartz must establish positive console/foreground evidence independently of AX.
// Do not filter on name, layer, minimization or profile; no permission requests.
func qualificationWindowFailure(pid: pid_t, frontPID: pid_t) -> QualificationWindowFailure? {
    guard CGPreflightScreenCaptureAccess() else { return .screenCaptureUnavailable }
    guard let session = CGSessionCopyCurrentDictionary() as? [String: Any],
          session["kCGSSessionOnConsoleKey"] as? Bool == true,
          IPC.integer(session["kCGSSessionUserIDKey"]) == Int64(getuid()) else { return .foregroundUnverified }
    let windows = CGWindowListCopyWindowInfo(.optionAll, kCGNullWindowID) as? [[String: Any]]
    return qualificationSurfaceBlock(windows, pid: pid, frontPID: frontPID) {
        // Owned surfaces alone do not establish that Safari has a real window. Resolve
        // only that case, using existing AX trust and a read-only app-wide AXWindows query.
        guard AXIsProcessTrusted() else { return .accessibilityUntrusted }
        let app = AXUIElementCreateApplication(pid)
        var value: CFTypeRef?
        guard AXUIElementSetMessagingTimeout(app, 0.5) == .success else { return .accessibilityTimeoutConfigurationFailed }
        guard AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &value) == .success else { return .accessibilityQueryFailed }
        guard let value, CFGetTypeID(value) == CFArrayGetTypeID(), let windows = value as? [Any] else { return .accessibilityResultInvalid }
        return windows.isEmpty ? nil : .safariWindowsPresent
    }
}

func qualificationSurfaceBlock(_ windows: [[String: Any]]?, pid: pid_t, frontPID: pid_t,
                                resolveSafari: () -> QualificationWindowFailure?) -> QualificationWindowFailure? {
    guard let windows, !windows.isEmpty else { return .quartzSnapshotUnavailable }
    var frontObserved = false
    var safariObserved = false
    for window in windows {
        guard let owner = IPC.integer(window[kCGWindowOwnerPID as String]), owner > 0 else { return .quartzOwnerUnverified }
        if owner == Int64(frontPID) { frontObserved = true }
        if owner == Int64(pid) { safariObserved = true }
    }
    guard frontObserved else { return .foregroundUnverified }
    return safariObserved ? resolveSafari() : nil
}

final class FocusEvidence: @unchecked Sendable {
    private let lock = NSLock()
    private var value = false
    var observed: Bool { lock.lock(); defer { lock.unlock() }; return value }
    func mark() { lock.lock(); defer { lock.unlock() }; value = true }
}

func verifyGate() -> Bool {
    let profile = UUID(), instance = UUID()
    let target = IPC.Binding(profile: profile, instance: instance)
    let wrongProfile = IPC.Binding(profile: UUID(), instance: instance)
    let wrongInstance = IPC.Binding(profile: profile, instance: UUID())
    let id = String(repeating: "a", count: 32)
    let owner = kCGWindowOwnerPID as String
    let front = [owner: 10], safari = [owner: 20]
    func surface(_ windows: [[String: Any]]?, ax: QualificationWindowFailure? = nil) -> (QualificationWindowFailure?, Bool) {
        var queried = false
        let result = qualificationSurfaceBlock(windows, pid: 20, frontPID: 10) { queried = true; return ax }
        return (result, queried)
    }
    let cases: [([[String: Any]]?, QualificationWindowFailure?, QualificationWindowFailure?, Bool)] = [
        (nil, nil, .quartzSnapshotUnavailable, false), ([], nil, .quartzSnapshotUnavailable, false),
        ([safari], nil, .foregroundUnverified, false), ([front, [:]], nil, .quartzOwnerUnverified, false),
        ([front], .accessibilityUntrusted, nil, false), ([front, safari], nil, nil, true),
        ([front, safari], .accessibilityUntrusted, .accessibilityUntrusted, true),
        ([front, safari], .accessibilityTimeoutConfigurationFailed, .accessibilityTimeoutConfigurationFailed, true),
        ([front, safari], .accessibilityQueryFailed, .accessibilityQueryFailed, true),
        ([front, safari], .accessibilityResultInvalid, .accessibilityResultInvalid, true),
        ([front, safari], .safariWindowsPresent, .safariWindowsPresent, true),
    ]
    for (windows, ax, expected, queried) in cases {
        guard surface(windows, ax: ax) == (expected, queried) else { return false }
    }
    for unavailable in [QualificationWindowFailure.quartzSnapshotUnavailable, .quartzOwnerUnverified,
                         .accessibilityTimeoutConfigurationFailed, .accessibilityQueryFailed, .accessibilityResultInvalid] {
        guard unavailable.block == .windowSnapshotUnavailable else { return false }
    }
    let diagnostic: [String: Any] = ["v": IPC.version, "id": id, "operation": "qualify_window_diagnose",
                                     "payload": [String: Any](), "expires": IPC.now - 1]
    var badDiagnostic = diagnostic
    badDiagnostic["profile"] = profile.uuidString
    guard let expired = try? run(diagnostic, id: id),
          expired["status"] as? String == "qualification_blocked", expired["reason"] as? String == "lease_expired",
          let invalid = try? run(badDiagnostic, id: id), invalid["status"] as? String == "invalid_request" else { return false }
    let refusal = IPC.QualificationBlock.safariWindowsPresent.response(id: id)
    let unexpected = refusal.merging(["ref": "unsafe"]) { first, _ in first }
    let nativeOnly = IPC.QualificationBlock.accessibilityUntrusted.response(id: id)
    guard IPC.qualificationAnswer(refusal, id: id)["reason"] as? String == "safari_windows_present",
          IPC.qualificationAnswer(unexpected, id: id)["status"] as? String == "unconfirmed",
          IPC.qualificationAnswer(nativeOnly, id: id)["status"] as? String == "unconfirmed",
          IPC.qualificationAnswer(refusal, id: "wrong")["status"] as? String == "unconfirmed" else { return false }
    var frontWindow = diagnostic
    frontWindow["operation"] = "front_open_restore"
    var legacyFrontWindow = frontWindow
    legacyFrontWindow["profile"] = profile.uuidString
    var unsafeFrontWindow = frontWindow
    unsafeFrontWindow["payload"] = ["url": "https://example.com/private"]
    let frontCandidate: [String: Any] = ["v": IPC.version, "id": id, "status": "safari_window_candidate"]
    let personalRef = instance.uuidString.lowercased() + "." + UUID().uuidString.lowercased()
     let personalCandidate = frontCandidate.merging(["tab": ["ref": personalRef, "url": "https://example.com/", "title": "Fixture"],
                                                     "created": true, "redirect_tracking": true]) { first, _ in first }
     var legacyPersonalWindow = frontWindow
     legacyPersonalWindow["operation"] = "personal_open_restore"
     var personalWindow = unsafeFrontWindow
     personalWindow["operation"] = IPC.personalOpenOperation
     var unsafePersonalWindow = personalWindow
     unsafePersonalWindow["payload"] = ["url": "https://username@example.com/private"]
    guard let frontExpired = try? run(frontWindow, id: id), frontExpired["status"] as? String == "safari_window_blocked",
           frontExpired["reason"] as? String == "lease_expired",
           let legacy = try? run(legacyFrontWindow, id: id), legacy["status"] as? String == "invalid_request",
           let unsafe = try? run(unsafeFrontWindow, id: id),
            unsafe["status"] as? String == "invalid_request",
            let legacyPersonal = try? run(legacyPersonalWindow, id: id), legacyPersonal["status"] as? String == "invalid_request",
            let unsafePersonal = try? run(unsafePersonalWindow, id: id), unsafePersonal["status"] as? String == "invalid_request",
            let personalExpired = try? run(personalWindow, id: id), personalExpired["reason"] as? String == "lease_expired",
            IPC.frontWindowProfileBlock(operation: IPC.personalOpenOperation, profile: profile) == .personalProfileRequired,
            IPC.frontWindowProfileBlock(operation: IPC.personalOpenOperation, profile: IPC.defaultProfile) == nil,
           IPC.frontWindowProfileBlock(operation: "front_open_restore", profile: IPC.defaultProfile) == .extensionNotFresh,
           IPC.frontWindowProfileBlock(operation: "front_open_restore", profile: profile) == nil,
           IPC.frontWindowAnswer(frontCandidate, id: id)["status"] as? String == "safari_window_candidate",
            (IPC.frontWindowAnswer(personalCandidate, id: id, personalInstance: instance)["tab"] as? [String: String])?["ref"] == personalRef,
           IPC.frontWindowAnswer(personalCandidate, id: id, personalInstance: wrongInstance.instance)["status"] as? String == "safari_window_unconfirmed",
           IPC.frontWindowAnswer(personalCandidate, id: id)["status"] as? String == "safari_window_unconfirmed",
           IPC.frontWindowAnswer(frontCandidate, id: id, personalInstance: instance)["status"] as? String == "safari_window_unconfirmed",
            IPC.frontWindowAnswer(personalCandidate.merging(["personal_verified": true]) { first, _ in first }, id: id,
                                  personalInstance: instance)["status"] as? String == "safari_window_unconfirmed",
            IPC.frontWindowAnswer(personalCandidate.merging(["created": 1]) { _, second in second }, id: id,
                                  personalInstance: instance)["status"] as? String == "safari_window_unconfirmed",
           IPC.frontWindowAnswer(frontCandidate.merging(["ref": "unsafe"]) { first, _ in first }, id: id)["status"] as? String == "safari_window_unconfirmed",
           IPC.frontWindowAnswer(IPC.FrontWindowBlock.extensionNotFresh.response(id: id), id: id)["status"] as? String == "safari_window_unconfirmed"
    else { return false }
    let safariProcess = RunningProcess(pid: 10, launched: Date(timeIntervalSince1970: 100), bundle: "com.apple.Safari")
    let reusedPID = RunningProcess(pid: 10, launched: Date(timeIntervalSince1970: 101), bundle: "com.apple.Safari")
    let activations = FrontWindowEvents()
    guard !activations.allowsRestore(after: safariProcess) else { return false }
    activations.recordActivation(safariProcess)
    guard activations.allowsRestore(after: safariProcess), !activations.allowsRestore(after: reusedPID) else { return false }
    activations.recordActivation(nil)
    activations.recordActivation(safariProcess)
    guard !activations.allowsRestore(after: safariProcess) else { return false }
    let consoleChanged = FrontWindowEvents()
    consoleChanged.recordActivation(safariProcess)
    consoleChanged.markConsoleChange()
    guard !consoleChanged.allowsRestore(after: safariProcess) else { return false }
    let switchBack = FrontWindowEvents()
    switchBack.recordActivation(safariProcess)
    switchBack.recordActivation(RunningProcess(pid: 20, launched: Date(timeIntervalSince1970: 100), bundle: "some.other.app"))
    switchBack.recordActivation(safariProcess)
    guard !switchBack.allowsRestore(after: safariProcess) else { return false }
    // A slash-only base64 chunk must not expand beyond the native message limit.
    let chunk = String(repeating: "/", count: 48_000)
    guard let frame = try? IPC.json(["v": IPC.version, "id": id, "status": "ok", "data": chunk, "next_offset": chunk.count]),
          let decoded = try? IPC.object(frame), decoded["data"] as? String == chunk else { return false }
    var lease = IPC.Lease(id: id, profile: profile, instance: instance, expires: 200, request: Data(), claim: nil, result: nil)
    guard !lease.take(wrongProfile, now: 100), !lease.take(wrongInstance, now: 100),
          !lease.take(target, now: 200), lease.take(target, now: 100), !lease.take(target, now: 100),
          !lease.accepts(wrongProfile, id: id, now: 100), !lease.accepts(wrongInstance, id: id, now: 100),
          !lease.accepts(target, id: "wrong", now: 100),
          !lease.accepts(target, id: id, now: 200), lease.accepts(target, id: id, now: 100) else { return false }
    lease.result = Data()
    guard !lease.accepts(target, id: id, now: 100) else { return false }
    let personal = IPC.Binding(profile: IPC.defaultProfile, instance: instance)
    var personalLease = IPC.Lease(id: id, profile: IPC.defaultProfile, instance: instance, expires: 200,
                                  request: Data(), claim: nil, result: nil, frontGate: .ready)
    guard personalLease.take(personal, now: 100), personalLease.acceptsFrontWindow(personal, id: id, now: 100),
          !personalLease.acceptsFrontWindow(target, id: id, now: 100),
          !personalLease.acceptsFrontWindow(personal, id: id, now: 200),
          !personalLease.acceptsPersonalHandback(personal, id: id, now: 100) else { return false }
    personalLease.frontGate = .authorized
    guard !personalLease.acceptsPersonalHandback(personal, id: id, now: 100) else { return false }
    personalLease.personalGrantReleased = true
    guard personalLease.acceptsPersonalHandback(personal, id: id, now: 100),
          !personalLease.acceptsPersonalHandback(target, id: id, now: 100),
          !personalLease.acceptsPersonalHandback(personal, id: id, now: 200) else { return false }
    let arm = IPC.QualificationArm(sender: target, id: UUID(), expires: 20_000)
    let fresh = IPC.Presence(sender: target, received: 10_000)
    var qualified = IPC.State(presence: fresh, qualificationArm: arm)
    guard qualified.takeQualification(for: profile, now: 14_000)?.id == arm.id,
          qualified.takeQualification(for: profile, now: 14_000) == nil else { return false }
    for (caller, heartbeat, now) in [(wrongProfile.profile, fresh, Int64(12_000)),
        (profile, IPC.Presence(sender: wrongInstance, received: 10_000), 12_000),
        (profile, fresh, 9000), (profile, fresh, 14_001),
        (profile, IPC.Presence(sender: target, received: 19_999), 20_000)] {
        var refused = IPC.State(presence: heartbeat, qualificationArm: arm)
        guard refused.takeQualification(for: caller, now: now) == nil, refused.qualificationArm == nil else { return false }
    }
    // A read-only lease allows either instance to claim, but binds its result to the claimant.
    var unbound = IPC.Lease(id: id, profile: profile, instance: nil, expires: 200, request: Data(), claim: nil, result: nil)
    return !unbound.take(wrongProfile, now: 100) && unbound.take(wrongInstance, now: 100) &&
        !unbound.take(target, now: 100) && !unbound.accepts(target, id: id, now: 100) &&
        unbound.accepts(wrongInstance, id: id, now: 100)
}

final class SetupWindow: NSObject, NSApplicationDelegate {
    private let status = NSTextField(wrappingLabelWithString: "Checking connection…")
    private let feedback = NSTextField(wrappingLabelWithString: "")
    private var window: NSWindow?
    private var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let title = NSTextField(labelWithString: "Agent Browser for Safari")
        title.font = .systemFont(ofSize: 24, weight: .semibold)
        status.font = .systemFont(ofSize: 15, weight: .semibold)
        let help = NSTextField(wrappingLabelWithString:
            "Enable Agent Browser in the Safari profile you want to use. Open a website, then use the toolbar button to connect. Private tabs follow Safari’s extension permission.")
        let settings = NSButton(title: "Open Safari Extension Settings", target: self, action: #selector(openSettings))
        settings.bezelStyle = .rounded
        feedback.textColor = .secondaryLabelColor
        let content = NSView()
        let stack = NSStackView(views: [title, status, help, settings, feedback])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 26),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -26),
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 24),
            stack.bottomAnchor.constraint(lessThanOrEqualTo: content.bottomAnchor, constant: -20),
            help.widthAnchor.constraint(equalTo: stack.widthAnchor),
            status.widthAnchor.constraint(equalTo: stack.widthAnchor),
            feedback.widthAnchor.constraint(equalTo: stack.widthAnchor),
        ])
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 460, height: 300),
                              styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        window.title = "Safari Setup"
        window.contentView = content
        window.center()
        window.makeKeyAndOrderFront(nil)
        self.window = window
        refresh()
        timer = Timer.scheduledTimer(timeInterval: 1, target: self, selector: #selector(refresh), userInfo: nil, repeats: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    @objc private func refresh() {
        do {
            let (fd, _, selection) = try IPC.lockedSelection()
            defer { close(fd) }
            guard let profile = selection.profile else { status.stringValue = "Not connected"; return }
            let now = IPC.now
            let root = try IPC.root(profile)
            let live = try IPC.access(root) { state, _ in
                state.presence.map { $0.sender.profile == profile && $0.isReady(at: now) } ?? false
            }
            let safari = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.Safari")
            let running = safari.count == 1 && safari[0].isFinishedLaunching && !safari[0].isTerminated
            status.stringValue = live && running ? "Connected — ready to use" : "Profile selected — waiting for Safari"
        } catch let error as IPCError where error.status == "busy" { /* Keep the current status during a lock. */ }
        catch { status.stringValue = "Cannot verify the connection" }
    }

    @objc private func openSettings() {
        feedback.stringValue = ""
        SFSafariApplication.showPreferencesForExtension(withIdentifier: "com.ronigooja.agentbrowser.safaribackground.extension") { [weak self] error in
            guard error != nil else { return }
            DispatchQueue.main.async { [weak self] in
                self?.feedback.stringValue = "Open Safari → Settings → Extensions and select Agent Browser."
            }
        }
    }
}

func verifySelection() -> Bool {
    let first = UUID(), second = UUID()
    var state = IPC.Selection()
    guard state.apply("selection_status", profile: first, expected: nil) == "identified",
          state.apply("selection_connect", profile: first, expected: nil) == "selected",
          let revision = state.revision,
          state.apply("selection_connect", profile: second, expected: nil) == "replacement_required",
          state.apply("selection_clear", profile: second, expected: nil) == "disabled", state.profile == first,
          state.apply("selection_replace", profile: second, expected: UUID()) == "stale_selection", state.profile == first,
          state.apply("selection_replace", profile: second, expected: revision) == "selected", state.profile == second,
          state.apply("selection_replace", profile: first, expected: revision) == "stale_selection",
          state.apply("selection_clear", profile: second, expected: nil) == "disabled" else { return false }
    guard state.profile == nil,
          state.apply("selection_connect", profile: IPC.defaultProfile, expected: nil) == "selected" else { return false }
    let capability = UUID()
    state.defaultCapability = capability
    return state.allows(IPC.defaultProfile, defaultCapability: capability) &&
        !state.allows(IPC.defaultProfile, defaultCapability: nil) &&
        !state.allows(IPC.defaultProfile, defaultCapability: UUID()) &&
        !state.allows(first, defaultCapability: capability)
}

let args = Array(CommandLine.arguments.dropFirst()).filter { !$0.hasPrefix("-psn_") }
if args.isEmpty {
    let app = NSApplication.shared
    let delegate = SetupWindow()
    app.setActivationPolicy(.regular)
    app.delegate = delegate
    withExtendedLifetime(delegate) { app.run() }
    exit(0)
}
if args == ["verify-gate"] {
    let gateOK = verifyGate(), selectionOK = verifySelection()
    if !gateOK { FileHandle.standardError.write(Data("Native request gate self-check failed\n".utf8)) }
    if !selectionOK { FileHandle.standardError.write(Data("Safari profile selection self-check failed\n".utf8)) }
    exit(gateOK && selectionOK ? 0 : 2)
}
guard args == ["ipc"] else { exit(2) }
var id = ""
var result: [String: Any]
do {
    // Internal caller closes stdin after one bounded object. Only a command frame, never code.
    var data = Data()
    while data.count <= IPC.limit, let chunk = try FileHandle.standardInput.read(upToCount: IPC.limit + 1 - data.count), !chunk.isEmpty {
        data.append(chunk)
    }
    let request = try IPC.object(data)
    id = IPC.id(request["id"]) ?? ""
    result = try run(request, id: id)
} catch let error as IPCError {
    result = ["v": IPC.version, "id": id, "status": error.status]
} catch {
    result = ["v": IPC.version, "id": id, "status": "disconnected"]
}
do {
    try FileHandle.standardOutput.write(contentsOf: IPC.json(result))
    try FileHandle.standardOutput.write(contentsOf: Data([0x0a]))
} catch { exit(2) }
