import CoreFoundation
import Darwin
import Foundation

struct IPCError: Error { let status: String; init(_ status: String) { self.status = status } }

enum IPC {
    static let version: Int64 = 5
    static let limit = 65_536
    static let stateLimit = 262_144
    static let personalOpenOperation = "personal_open_target_restore"
    static let operations: Set<String> = ["status", "find", "window_snapshot", "open", "read", "close", "list", "page", "tab", "front_open", "front_open_restore", personalOpenOperation, "capture", "capture_chunk", "qualify_window", "qualify_window_diagnose", "run_background_js", "click_at"]
    static let frontWindowVersion: Int64 = 4
    static let qualificationLifetime: Int64 = 120_000
    // Internal mailbox discriminator, never accepted as a Safari-supplied profile ID.
    static let defaultProfile = UUID(uuid: (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1))
    static let pageMutations: Set<String> = ["click", "scroll", "fill", "select", "press", "submit"]
    static var now: Int64 { Int64(Date().timeIntervalSince1970 * 1000) }

    enum QualificationBlock: String {
        case armMissingOrInvalid = "arm_missing_or_invalid"
        case safariNotRunning = "safari_not_running"
        case foregroundUnverified = "foreground_unverified"
        case screenCaptureUnavailable = "screen_capture_unavailable"
        case windowSnapshotUnavailable = "window_snapshot_unavailable"
        case accessibilityUntrusted = "accessibility_untrusted"
        case safariWindowsPresent = "safari_windows_present"
        case leaseExpired = "lease_expired"
        case permissionsUnverified = "permissions_unverified"
        case mailboxUnavailable = "mailbox_unavailable"

        func response(id: String) -> [String: Any] {
            ["v": IPC.version, "id": id, "status": "qualification_blocked", "reason": rawValue]
        }

        // Only these refusals can be attested by the browser-authenticated extension.
        var allowedFromExtension: Bool {
            switch self {
            case .armMissingOrInvalid, .foregroundUnverified, .windowSnapshotUnavailable,
                 .safariWindowsPresent, .leaseExpired, .permissionsUnverified: return true
            default: return false
            }
        }
    }

    static func qualificationAnswer(_ answer: [String: Any], id: String) -> [String: Any] {
        if integer(answer["v"]) == version, answer["id"] as? String == id {
            let status = answer["status"] as? String
            if Set(answer.keys) == ["v", "id", "status"], status == "candidate_observed" {
                return ["v": version, "id": id, "status": "candidate_observed"]
            }
            if Set(answer.keys) == ["v", "id", "status", "reason"], status == "qualification_blocked",
               let raw = answer["reason"] as? String, let reason = QualificationBlock(rawValue: raw), reason.allowedFromExtension {
                return reason.response(id: id)
            }
        }
        return ["v": version, "id": id, "status": "unconfirmed"]
    }

    enum FrontWindowBlock: String {
        case safariNotRunning = "safari_not_running"
        case foregroundUnverified = "foreground_unverified"
        case originalForegroundUnavailable = "original_foreground_unavailable"
        case originalForegroundChanged = "original_foreground_changed"
        case safariTabActivationChanged = "safari_tab_activation_changed"
        case dispatchAuthorizationUnavailable = "dispatch_authorization_unavailable"
        case dispatchAuthorizationBusy = "dispatch_authorization_busy"
        case dispatchAuthorizationRejected = "dispatch_authorization_rejected"
        case dispatchAuthorizationTimeout = "dispatch_authorization_timeout"
        case consoleUnverified = "console_unverified"
        case extensionNotFresh = "extension_not_fresh"
        case personalProfileRequired = "personal_profile_required"
        case mailboxUnavailable = "mailbox_unavailable"
        case leaseExpired = "lease_expired"
        case permissionsUnverified = "permissions_unverified"
        case windowSnapshotUnavailable = "window_snapshot_unavailable"
        case extensionWindowsPresent = "extension_windows_present"

        func response(id: String) -> [String: Any] {
            ["v": IPC.version, "id": id, "status": "safari_window_blocked", "reason": rawValue]
        }

        var allowedFromExtension: Bool {
            switch self {
            case .foregroundUnverified, .safariTabActivationChanged, .dispatchAuthorizationUnavailable,
                 .dispatchAuthorizationBusy, .dispatchAuthorizationRejected, .dispatchAuthorizationTimeout, .leaseExpired, .permissionsUnverified,
                 .windowSnapshotUnavailable, .extensionWindowsPresent: return true
            default: return false
            }
        }
    }

    static func frontWindowProfileBlock(operation: String, profile: UUID) -> FrontWindowBlock? {
        if operation == "front_open_restore" && profile == defaultProfile { return .extensionNotFresh }
        if operation == personalOpenOperation && profile != defaultProfile { return .personalProfileRequired }
        return nil
    }

    static func frontWindowAnswer(_ answer: [String: Any], id: String, personalInstance: UUID? = nil) -> [String: Any] {
        if integer(answer["v"]) == version, answer["id"] as? String == id {
            let status = answer["status"] as? String
            if status == "safari_window_candidate" {
                if let instance = personalInstance {
                    var fields: Set<String> = ["v", "id", "status", "tab", "created"]
                    if answer["redirect_tracking"] != nil { fields.insert("redirect_tracking") }
                    if Set(answer.keys) == fields, trueBoolean(answer["created"]),
                       (answer["redirect_tracking"] == nil || trueBoolean(answer["redirect_tracking"])),
                       let tab = answer["tab"] as? [String: Any], Set(tab.keys) == ["ref", "url", "title"],
                       let ref = tab["ref"] as? String, instanceRef(ref, instance: instance), validHTTPURL(tab["url"]),
                       let title = tab["title"] as? String, title.utf16.count <= 500 { return answer }
                } else if Set(answer.keys) == ["v", "id", "status"] { return answer }
            }
            if Set(answer.keys) == ["v", "id", "status", "reason"], status == "safari_window_blocked",
               let raw = answer["reason"] as? String, let reason = FrontWindowBlock(rawValue: raw), reason.allowedFromExtension {
                return reason.response(id: id)
            }
        }
        return ["v": version, "id": id, "status": "safari_window_unconfirmed"]
    }

    static func validHTTPURL(_ value: Any?) -> Bool {
        guard let value = value as? String, value.utf16.count <= 4096,
              value.lowercased().hasPrefix("https://") || value.lowercased().hasPrefix("http://"),
              !value.contains("\\"), !value.unicodeScalars.contains(where: {
                  $0.value <= 32 || $0.value == 127 || CharacterSet.whitespacesAndNewlines.contains($0)
              }), let parts = URLComponents(string: value), let host = parts.host, !host.isEmpty,
              parts.user == nil, parts.password == nil else { return false }
        return true
    }

    private static func trueBoolean(_ value: Any?) -> Bool {
        guard let n = value as? NSNumber, CFGetTypeID(n) == CFBooleanGetTypeID() else { return false }
        return n.boolValue
    }

    private static func instanceRef(_ ref: String, instance: UUID) -> Bool {
        let parts = ref.split(separator: ".", omittingEmptySubsequences: false)
        guard parts.count == 2, parts[0].utf8.count == 36, parts[1].utf8.count == 36,
              parts[0].lowercased() == instance.uuidString.lowercased(),
              let nonce = UUID(uuidString: String(parts[1])) else { return false }
        return parts[1].lowercased() == nonce.uuidString.lowercased()
    }

    static func frontWindowTrace(_ answer: [String: Any]) -> [String: Any] {
        guard let stage = answer["trace_stage"] as? String,
              ["create_rejected", "snapshot_rejected", "postcheck_failed", "packaged_candidate", "page_load_unconfirmed",
               "postcheck_error", "selection_changed"].contains(stage) else { return [:] }
        var trace: [String: Any] = ["trace_stage": stage]
        if let checks = integer(answer["trace_checks"]), (0...0x1fff_ffff).contains(checks) {
            trace["trace_checks"] = checks
        }
        return trace
    }

    static func withoutFrontWindowTrace(_ answer: [String: Any]) -> [String: Any] {
        answer.filter { $0.key != "trace_stage" && $0.key != "trace_checks" }
    }

    enum FrontGate: String, Codable { case ready, checking, authorized }
    enum PersonalHandback: String, Codable { case requested, verified }

    struct Binding: Codable, Equatable {
        let profile: UUID
        let instance: UUID
    }

    struct Presence: Codable {
        let sender: Binding
        let received: Int64
        var frontWindowVersion: Int64? = nil
        var setupReady: Bool? = nil

        func isReady(at now: Int64) -> Bool {
            setupReady == true && received <= now && received >= now - 4000
        }
    }

    struct QualificationArm: Codable {
        let sender: Binding
        let id: UUID
        let expires: Int64
    }

    struct Lease: Codable {
        let id: String
        let profile: UUID
        let instance: UUID?
        let expires: Int64
        let request: Data
        var claim: Binding?
        var result: Data?
        var qualificationArmID: UUID? = nil
        var frontGate: FrontGate? = nil
        var frontDispatchExpiry: Int64? = nil
        var personalGrantReleased: Bool? = nil
        var personalHandback: PersonalHandback? = nil

        func acceptsFrontWindow(_ sender: Binding, id: String, now: Int64) -> Bool {
            frontGate != nil && profile == sender.profile && instance == sender.instance && accepts(sender, id: id, now: now)
        }

        func acceptsPersonalHandback(_ sender: Binding, id: String, now: Int64) -> Bool {
            sender.profile == IPC.defaultProfile && frontGate == .authorized && personalGrantReleased == true &&
                acceptsFrontWindow(sender, id: id, now: now)
        }

        mutating func take(_ sender: Binding, now: Int64) -> Bool {
            guard expires > now, profile == sender.profile, claim == nil,
                  instance == nil || instance == sender.instance else { return false }
            claim = sender
            return true
        }

        func accepts(_ sender: Binding, id: String, now: Int64) -> Bool {
            expires > now && self.id == id && claim == sender && result == nil
        }
    }

    struct State: Codable {
        var presence: Presence? = nil
        var lease: Lease? = nil
        var qualificationArm: QualificationArm? = nil

        mutating func takeQualification(for profile: UUID, now: Int64) -> QualificationArm? {
            let arm = qualificationArm
            qualificationArm = nil
            guard let arm, arm.expires > now, arm.sender.profile == profile,
                  let presence, presence.sender == arm.sender,
                  presence.received <= now, presence.received >= now - 4000 else { return nil }
            return arm
        }
    }

    static func json(_ value: [String: Any]) throws -> Data {
        let data = try JSONSerialization.data(withJSONObject: value, options: [.withoutEscapingSlashes])
        guard data.count <= limit else { throw IPCError("response_too_large") }
        return data
    }

    static func object(_ input: Data) throws -> [String: Any] {
        guard input.count <= limit, let value = try JSONSerialization.jsonObject(with: input) as? [String: Any] else {
            throw IPCError("invalid_request")
        }
        return value
    }

    static func integer(_ value: Any?) -> Int64? {
        guard let n = value as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
              let i = Int64(exactly: n.doubleValue) else { return nil }
        return i
    }

    static func id(_ value: Any?) -> String? {
        guard let string = value as? String, string.utf8.count == 32,
              string.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
        return string
    }

    private static func parent() throws -> URL {
        guard let groupID = Bundle.main.object(forInfoDictionaryKey: "AgentBrowserAppGroup") as? String,
              let group = FileManager.default.containerURL(forSecurityApplicationGroupIdentifier: groupID) else {
            throw IPCError("app_group_unavailable")
        }
        // Do not accept a heartbeat or claim from an older installed extension.
        let parent = group.appendingPathComponent("agent-browser-ipc-v\(version)", isDirectory: true)
        try privateDirectory(parent)
        return parent
    }

    static func root(_ profile: UUID) throws -> URL {
        let root = try parent().appendingPathComponent(profile.uuidString, isDirectory: true)
        try privateDirectory(root)
        return root
    }

    struct Selection: Codable {
        var profile: UUID? = nil
        var revision: UUID? = nil
        var defaultCapability: UUID? = nil

        func allows(_ sender: UUID, defaultCapability supplied: UUID?) -> Bool {
            profile == sender && (sender != IPC.defaultProfile || (supplied != nil && defaultCapability == supplied))
        }

        // The caller supplies Safari's authenticated sender, never a profile from the popup message.
        mutating func apply(_ phase: String, profile sender: UUID, expected: UUID?) -> String {
            if phase == "selection_status" {
                return profile == sender ? "selected" : profile == nil ? "identified" : "replacement_required"
            }
            if phase == "selection_clear" {
                guard profile == sender else { return "disabled" }
                profile = nil
            } else {
                if phase == "selection_replace" {
                    guard profile != nil, profile != sender, expected == revision else { return "stale_selection" }
                } else if let profile, profile != sender { return "replacement_required" }
                if profile == sender { return "selected" }
                profile = sender
            }
            revision = UUID()
            defaultCapability = nil
            return profile == nil ? "disabled" : "selected"
        }
    }

    // Hold a shared lock for the lifetime of a host request. A switch cannot reroute it.
    static func lockedSelection(exclusive: Bool = false) throws -> (Int32, URL, Selection) {
        let parent = try parent()
        let fd = try lock(parent, "selection.lock", exclusive: exclusive)
        let path = parent.appendingPathComponent("selection.json")
        do {
            let data = try readPrivateFile(path, limit: 1024)
            let state = try data.map { try JSONDecoder().decode(Selection.self, from: $0) } ?? Selection()
            guard state.profile == nil || state.revision != nil,
                  (state.profile == defaultProfile) == (state.defaultCapability != nil) else { throw IPCError("binding_unavailable") }
            return (fd, path, state)
        } catch {
            close(fd)
            throw error
        }
    }

    static func selection(_ phase: String, sender: Binding, expected: UUID?, capability: UUID?) throws -> [String: Any] {
        let (fd, path, initial) = try lockedSelection(exclusive: phase != "selection_status")
        defer { close(fd) }
        if sender.profile == defaultProfile, initial.profile == defaultProfile, !initial.allows(sender.profile, defaultCapability: capability) {
            throw IPCError("default_binding_unavailable")
        }
        var selection = initial
        var status = selection.apply(phase, profile: sender.profile, expected: expected)
        if selection.revision != initial.revision {
            if selection.profile == defaultProfile {
                guard let capability else { throw IPCError("default_binding_unavailable") }
                selection.defaultCapability = capability
            }
            func resetMailbox(_ profile: UUID) throws {
                let root = try root(profile)
                try access(root) { state, update in
                    // A crashed host may have released its lock after dispatch. Don't switch during that lease.
                    if let lease = state.lease, lease.claim != nil, lease.result == nil, lease.expires > now {
                        throw IPCError("busy")
                    }
                    state = State()
                    update = true
                }
            }
            if let outgoing = initial.profile, outgoing != sender.profile {
                try resetMailbox(outgoing)
            }
            try resetMailbox(sender.profile)
            try JSONEncoder().encode(selection).write(to: path, options: .atomic)
        }
        if phase == "selection_status", status == "selected" {
            let root = try root(sender.profile)
            let now = Self.now
            let ready = try access(root) { state, _ in
                state.presence.map { $0.sender == sender && $0.isReady(at: now) } ?? false
            }
            status = ready ? "enabled" : "connecting"
        } else if status == "selected" { status = "connecting" }
        var response = ["status": status]
        if status == "replacement_required", let revision = selection.revision { response["revision"] = revision.uuidString }
        return response
    }

    private static func privateDirectory(_ url: URL) throws {
        guard mkdir(url.path, 0o700) == 0 || errno == EEXIST else { throw IPCError("mailbox_unavailable") }
        var info = stat()
        guard lstat(url.path, &info) == 0, info.st_uid == geteuid(),
              info.st_mode & mode_t(S_IFMT) == mode_t(S_IFDIR), info.st_mode & 0o777 == 0o700 else {
            throw IPCError("unsafe_mailbox")
        }
    }

    static func lock(_ root: URL, _ name: String, exclusive: Bool = true) throws -> Int32 {
        let fd = open(root.appendingPathComponent(name).path, O_RDWR | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0o600)
        guard fd >= 0 else { throw IPCError("mailbox_unavailable") }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(),
              info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG), info.st_mode & 0o777 == 0o600 else {
            close(fd)
            throw IPCError("unsafe_mailbox")
        }
        guard flock(fd, (exclusive ? LOCK_EX : LOCK_SH) | LOCK_NB) == 0 else {
            let status = errno == EWOULDBLOCK ? "busy" : "mailbox_unavailable"
            close(fd)
            throw IPCError(status)
        }
        return fd
    }

    static func access<T>(_ root: URL, _ body: (inout State, inout Bool) throws -> T) throws -> T {
        let lock = try lock(root, "state.lock")
        defer { close(lock) }
        let path = root.appendingPathComponent("state.json")
        var state = try readState(path)
        var update = false
        let result = try body(&state, &update)
        if update {
            if state.lease == nil && state.presence == nil && state.qualificationArm == nil {
                if unlink(path.path) != 0 && errno != ENOENT { throw IPCError("mailbox_unavailable") }
            } else {
                let bytes = try JSONEncoder().encode(state)
                guard bytes.count <= stateLimit else { throw IPCError("mailbox_unavailable") }
                try bytes.write(to: path, options: .atomic)
            }
        }
        return result
    }

    private static func readPrivateFile(_ path: URL, limit: Int) throws -> Data? {
        let fd = open(path.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        if fd < 0 && errno == ENOENT { return nil }
        guard fd >= 0 else { throw IPCError("mailbox_unavailable") }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? file.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_uid == geteuid(), info.st_mode & mode_t(S_IFMT) == mode_t(S_IFREG),
              let data = try file.read(upToCount: limit + 1), data.count <= limit else {
            throw IPCError("unsafe_mailbox")
        }
        return data
    }

    private static func readState(_ path: URL) throws -> State {
        guard let data = try readPrivateFile(path, limit: stateLimit) else { return State() }
        return try JSONDecoder().decode(State.self, from: data)
    }
}
