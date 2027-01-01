import CryptoKit
import Foundation
import Network

final class PersonalPCServiceImpl: NativePersonalPCService {
    private let store: TrustStore
    private let transport: PCReconnectTransport
    private let testDialAddress: String?
    private let coordinator: ReconnectCoordinator
    private let deduplicator = UploadDeduplicator()
    private let lock = NSLock()
    private let authorityLock = NSLock()
    private var permit: PCPermit?
    private var pendingPermit: PCPermit?
    private var lastState = ReconnectState.idle
    private let pathMonitor = NWPathMonitor()
    private let monitorQueue = DispatchQueue(label: "realminute.network.monitor")
    private var lastSatisfied = false
    private var monitoring = false
    private var stateHandler: ((ReconnectState) -> Void)?
    var onNetworkRestored: (() -> Void)?

    init(
        store: TrustStore = KeychainTrustStore(service: "example.realminute.shell"),
        transport: PCReconnectTransport? = nil,
        testDialAddress: String? = nil
    ) {
        let transport = transport ?? LinkReconnectTransport(testDialAddress: testDialAddress)
        self.testDialAddress = testDialAddress
        self.store = store
        self.transport = transport
        self.coordinator = ReconnectCoordinator(store: store, transport: transport)
    }

    var currentState: ReconnectState {
        lock.lock()
        defer { lock.unlock() }
        return coordinator.state
    }

    var explicitMode: ConnectionMode? {
        try? store.loadExplicitMode()
    }

    func startMonitoring(onChange: @escaping (ReconnectState) -> Void) {
        lock.lock()
        stateHandler = onChange
        guard !monitoring else {
            lock.unlock()
            return
        }
        monitoring = true
        lock.unlock()

        pathMonitor.pathUpdateHandler = { [weak self] path in
            guard let self = self else { return }
            let satisfied = path.status == .satisfied
            self.lock.lock()
            let becameSatisfied = satisfied && !self.lastSatisfied
            self.lastSatisfied = satisfied
            self.lock.unlock()
            if becameSatisfied {
                let updated = self.handle(.networkRestored)
                DispatchQueue.main.async {
                    self.stateHandler?(updated)
                    self.onNetworkRestored?()
                }
            }
        }
        pathMonitor.start(queue: monitorQueue)
    }

    func stopMonitoring() {
        lock.lock()
        guard monitoring else {
            lock.unlock()
            return
        }
        monitoring = false
        stateHandler = nil
        lock.unlock()
        pathMonitor.cancel()
    }

    @discardableResult
    func handle(_ event: NativeReconnectLifecycleEvent) -> ReconnectState {
        switch event {
        case .accountSuspended:
            replacePermit(nil)
            authorityLock.lock()
            defer { authorityLock.unlock() }
            return lastState
        case .accountScopeChanged, .serverBoundaryChanged, .userSelectedCompanyServer, .userRevokedPersonalPC:
            replacePermit(nil)
        case .appLaunch, .appDidBecomeActive, .appDidEnterBackground, .appDidDisconnect, .networkRestored, .accountVerified:
            break
        }
        lock.lock()
        defer { lock.unlock() }
        let state = apply(event)
        authorityLock.lock()
        lastState = state
        authorityLock.unlock()
        return state
    }

    private func apply(_ event: NativeReconnectLifecycleEvent) -> ReconnectState {
        switch event {
        case .appLaunch:
            return coordinator.reconnect(trigger: .appLaunch, permit: currentPermit())
        case .appDidBecomeActive:
            return coordinator.reconnect(trigger: .appForeground, permit: currentPermit())
        case .appDidEnterBackground, .appDidDisconnect, .accountSuspended:
            return coordinator.state
        case .networkRestored:
            return coordinator.reconnect(trigger: .networkRestored, permit: currentPermit())
        case .accountVerified:
            return coordinator.reconnect(trigger: .manual, permit: currentPermit())
        case .accountScopeChanged(let scope):
            do {
                try coordinator.notifyAccountSwitch(newScope: scope)
                replacePermit(PCPermit(accountScope: scope))
            } catch {}
            return coordinator.state
        case .serverBoundaryChanged:
            try? coordinator.handleServerChange()
            return coordinator.state
        case .userSelectedCompanyServer(let origin):
            try? store.saveExplicitMode(.companyServer(origin: origin))
            return coordinator.reconnect(trigger: .manual, permit: nil)
        case .userRevokedPersonalPC:
            try? coordinator.handleLocalRevoke()
            return coordinator.state
        }
    }

    private func currentPermit() -> PCPermit? {
        authorityLock.lock()
        defer { authorityLock.unlock() }
        return permit
    }

    private func replacePermit(_ next: PCPermit?) {
        authorityLock.lock()
        let previous = permit
        let attempted = pendingPermit
        permit = next
        pendingPermit = nil
        authorityLock.unlock()
        previous?.invalidate()
        attempted?.invalidate()
    }

    private func attempt(accountScope: String) -> PCPermit {
        replacePermit(nil)
        let candidate = PCPermit(accountScope: accountScope)
        authorityLock.lock()
        pendingPermit = candidate
        authorityLock.unlock()
        return candidate
    }

    private func grant(_ next: PCPermit, after candidate: PCPermit) throws {
        try candidate.whileValid {
            authorityLock.lock()
            defer { authorityLock.unlock() }
            pendingPermit = nil
            permit = next
        }
    }

    var independentTrust: PinnedPCTrust? {
        guard let trust = try? store.loadTrust(), trust.independent == true else { return nil }
        return trust
    }

    func openPersonalPC() -> ReconnectState {
        guard let trust = independentTrust, !trust.revoked else {
            replacePermit(nil)
            return .setupRequired(message: "같은 Wi-Fi에서 본인 PC의 ‘휴대폰 연결’ QR 코드를 스캔하세요.")
        }
        let candidate = attempt(accountScope: trust.accountScope)
        lock.lock()
        defer { lock.unlock() }
        guard candidate.isValid else { return coordinator.state }
        try? store.saveExplicitMode(.personalPC(pcID: trust.pcID))
        let state = coordinator.reconnect(trigger: .manual, permit: candidate)
        if case .connected = state {
            try? grant(candidate, after: candidate)
        }
        return state
    }

    func pairPersonalPC(_ code: String) throws {
        let ticket = try PairingTicket(raw: code)
        let candidate = attempt(accountScope: "")
        let key = P256.Signing.PrivateKey()
        let identity = try transport.pair(ticket: ticket, key: key, permit: candidate).identity
        lock.lock()
        defer { lock.unlock() }
        try candidate.whileValid {
            try coordinator.completeInitialPairing(
                ticket: ticket, identity: identity, deviceKey: key.rawRepresentation, independent: true
            )
        }
        try grant(PCPermit(accountScope: identity.accountScope), after: candidate)
    }

    func disconnectPersonalPC() {
        let trust = independentTrust
        let key = trust.flatMap { deviceKey($0.pcID) }
        _ = handle(.userRevokedPersonalPC)
        guard let trust, let key else { return }
        DispatchQueue.global(qos: .utility).async { [transport] in
            guard let session = try? transport.sharedSession(trust: trust, key: key, permit: nil),
                  let link = try? self.link(session) else { return }
            _ = try? link.sendRequest(
                method: "POST", path: "/mobile/logout",
                token: session.token, deviceID: trust.deviceID, body: Data("{}".utf8)
            )
        }
    }

    private func deviceKey(_ pcID: String) -> P256.Signing.PrivateKey? {
        guard let raw = try? store.loadDeviceKey(pcID: pcID) else { return nil }
        return try? P256.Signing.PrivateKey(rawRepresentation: raw)
    }

    private func link(_ session: PCSession) throws -> PinnedMobileLink {
        try PinnedMobileLink(
            host: session.address.host, port: session.address.port,
            expectedPin: session.leafPin, testDialAddress: testDialAddress
        )
    }

    private func openSession(
        _ trust: PinnedPCTrust,
        _ key: P256.Signing.PrivateKey,
        permit: PCPermit
    ) throws -> PCSession {
        do {
            let session = try transport.sharedSession(trust: trust, key: key, permit: permit)
            try permit.whileValid { store.rememberAddress(session.address, of: trust) }
            return session
        } catch PersonalPCError.refusedAsRevoked, PersonalPCError.identityUnverified {
            throw PersonalPCError.sessionExpired
        }
    }

    func permit(for accountScope: String) throws -> PCPermit {
        guard let permit = currentPermit(), permit.accountScope == accountScope else {
            throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
        }
        return permit
    }

    private static let allowedFormats: Set<String> = ["wav", "mp4", "mpeg", "ogg", "flac", "aac", "webm"]

    func uploadRecording(
        accountScope: String,
        uploadKey: String,
        audio: Data,
        format: String,
        meetingDate: String,
        permit granted: PCPermit? = nil
    ) throws -> String {
        let permit = try granted ?? self.permit(for: accountScope)
        try permit.whileValid {}
        guard permit.accountScope == accountScope else {
            throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
        }
        guard case .personalPC(let modePCID)? = try store.loadExplicitMode(),
              let trust = try store.loadTrust(),
              trust.pcID == modePCID,
              !trust.revoked,
              trust.accountScope == accountScope,
              let parsedUUID = UUID(uuidString: uploadKey),
              parsedUUID.uuidString.lowercased() == uploadKey,
              Self.allowedFormats.contains(format),
              Self.isValidMeetingDate(meetingDate),
              let key = deviceKey(trust.pcID) else {
            throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
        }
        let expectedDeviceID = trust.deviceID
        let session = try openSession(trust, key, permit: permit)
        _ = try deduplicator.beginUpload(accountScope: accountScope, uploadKey: uploadKey)
        let link = try link(session)
        let encodedDate = Self.encodeQueryValue(meetingDate)
        let path = "/mobile/upload?upload_key=\(uploadKey)&mime_type=audio%2F\(format)&meeting_date=\(encodedDate)"
        let response = try link.sendRequest(
            method: "POST",
            path: path,
            token: session.token,
            deviceID: expectedDeviceID,
            body: audio,
            contentType: "application/octet-stream",
            permit: permit
        )
        return try permit.whileValid {
            guard let latestTrust = try store.loadTrust(),
                  !latestTrust.revoked,
                  latestTrust.pcPin == trust.pcPin,
                  latestTrust.deviceID == expectedDeviceID,
                  latestTrust.accountScope == accountScope else {
                throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
            }
            if response.status == 401 || response.status == 403 {
                throw PersonalPCError.sessionExpired
            }
            if [400, 404, 409, 413].contains(response.status) {
                deduplicator.markUncertain(accountScope: accountScope, uploadKey: uploadKey)
                throw PersonalPCError.uploadRefused(status: response.status)
            }
            guard let sessionID = Self.storedSession(status: response.status, body: response.body) else {
                deduplicator.markUncertain(accountScope: accountScope, uploadKey: uploadKey)
                throw PersonalPCError.pcSleeping
            }
            _ = try? deduplicator.reconcileWithServer(
                accountScope: accountScope,
                uploadKey: uploadKey,
                existingSessionID: sessionID
            )
            return sessionID
        }
    }

    private static func storedSession(status: Int, body: [String: Any]) -> String? {
        guard status == 200, body["ok"] as? Bool == true,
              let sessionID = body["session_id"] as? String, !sessionID.isEmpty else { return nil }
        return sessionID
    }

    func reconcileUpload(accountScope: String, uploadKey: String, permit granted: PCPermit? = nil) throws -> UploadRecordState {
        let permit = try granted ?? self.permit(for: accountScope)
        try permit.whileValid {}
        guard permit.accountScope == accountScope else {
            throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
        }
        guard case .personalPC(let modePCID)? = try store.loadExplicitMode(),
              let trust = try store.loadTrust(),
              trust.pcID == modePCID,
              !trust.revoked,
              trust.accountScope == accountScope,
              let key = deviceKey(trust.pcID) else {
            throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
        }
        let expectedDeviceID = trust.deviceID
        let session = try openSession(trust, key, permit: permit)
        let link = try link(session)
        let response = try link.sendRequest(
            method: "GET",
            path: "/mobile/upload-status?upload_key=\(uploadKey)",
            token: session.token,
            deviceID: expectedDeviceID,
            permit: permit
        )
        return try permit.whileValid {
            guard let latestTrust = try store.loadTrust(),
                  !latestTrust.revoked,
                  latestTrust.pcPin == trust.pcPin,
                  latestTrust.deviceID == expectedDeviceID,
                  latestTrust.accountScope == accountScope else {
                throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
            }
            if response.status == 200 {
                let sid = Self.storedSession(status: response.status, body: response.body)
                return try deduplicator.reconcileWithServer(
                    accountScope: accountScope,
                    uploadKey: uploadKey,
                    existingSessionID: sid
                )
            }
            if response.status == 404 {
                return try deduplicator.reconcileWithServer(
                    accountScope: accountScope,
                    uploadKey: uploadKey,
                    existingSessionID: nil
                )
            }
            if response.status == 401 || response.status == 403 {
                throw PersonalPCError.sessionExpired
            }
            throw PersonalPCError.pcSleeping
        }
    }
}

extension PersonalPCServiceImpl: SegmentUploadTransport {
    private func segmentContext(
        accountScope: String,
        expectedPCID: String,
        permit: PCPermit
    ) throws -> (trust: PinnedPCTrust, session: PCSession, link: PinnedMobileLink) {
        try permit.whileValid {}
        guard permit.accountScope == accountScope else {
            throw SegmentTransportError.accountMismatch
        }
        guard case .personalPC(let modePCID)? = try? store.loadExplicitMode(),
              modePCID == expectedPCID,
              let trust = try? store.loadTrust(),
              trust.pcID == expectedPCID,
              !trust.revoked,
              trust.accountScope == accountScope,
              let key = deviceKey(trust.pcID) else {
            throw SegmentTransportError.accountMismatch
        }
        let session: PCSession
        do {
            session = try openSession(trust, key, permit: permit)
        } catch PersonalPCError.sessionExpired {
            throw SegmentTransportError.revoked
        } catch {
            throw SegmentTransportError.transient("connect_failed")
        }
        let mobileLink: PinnedMobileLink
        do {
            mobileLink = try link(session)
        } catch {
            throw SegmentTransportError.transient("link_failed")
        }
        return (trust, session, mobileLink)
    }

    private func verifyTrustAfterRequest(
        trust: PinnedPCTrust,
        accountScope: String,
        expectedPCID: String,
        permit: PCPermit
    ) throws {
        try permit.whileValid {
            guard let latest = try? store.loadTrust(),
                  !latest.revoked,
                  latest.pcID == expectedPCID,
                  latest.pcPin == trust.pcPin,
                  latest.deviceID == trust.deviceID,
                  latest.accountScope == accountScope else {
                throw SegmentTransportError.accountMismatch
            }
        }
    }

    private static func isValidMeetingDate(_ value: String) -> Bool {
        let bytes = Array(value.utf8)
        guard bytes.count == 10, bytes[4] == 45, bytes[7] == 45 else { return false }
        for (idx, b) in bytes.enumerated() where idx != 4 && idx != 7 {
            if b < 48 || b > 57 { return false }
        }
        return true
    }

    private static func encodeQueryValue(_ value: String) -> String {
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-._~"))
        return value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
    }

    private func mapSegmentFailure(status: Int, body: [String: Any]) -> SegmentTransportError {
        let reason = body["reason"] as? String ?? ""
        let block = body["block"] as? String ?? ""
        if status == 401 {
            if reason == "revoked" { return .revoked }
            if reason == "account_mismatch" { return .accountMismatch }
            return .sessionExpired
        }
        if status == 403 {
            return .revoked
        }
        if status == 404 {
            if reason == "pc_only_excluded" { return .pcOnlyExcluded }
            return .legacyPC
        }
        if status == 410 {
            return .trashed
        }
        if status == 409 {
            if block == "chunk-conflict" { return .chunkConflict }
            if block == "audio-damaged" { return .audioDamaged }
            if block == "session-completed" { return .sessionCompleted }
            if block == "chunk-gap" {
                let missing = (body["missing"] as? [Int]) ?? []
                return .chunkGap(missing: missing)
            }
            return .transient("conflict")
        }
        return .transient("http_\(status)")
    }

    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        permit: PCPermit
    ) throws -> SegmentStartResult {
        let ctx = try segmentContext(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        let payload: [String: Any] = [
            "recording_key": recordingKey,
            "mime_type": "audio/wav",
            "recording_started_at": startedAt,
            "meeting_date": meetingDate,
            "time_zone": TimeZone.current.identifier,
        ]
        let bodyData = try JSONSerialization.data(withJSONObject: payload)
        let response: PinnedHTTPResponse
        do {
            response = try ctx.link.sendRequest(
                method: "POST",
                path: "/mobile/recording/start",
                token: ctx.session.token,
                deviceID: ctx.trust.deviceID,
                body: bodyData,
                contentType: "application/json",
                permit: permit
            )
        } catch {
            throw SegmentTransportError.transient("network")
        }
        try verifyTrustAfterRequest(trust: ctx.trust, accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        if response.status == 200,
           response.body["ok"] as? Bool == true,
           let sid = response.body["session_id"] as? String, !sid.isEmpty {
            return SegmentStartResult(sessionID: sid)
        }
        throw mapSegmentFailure(status: response.status, body: response.body)
    }

    func segmentChunks(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        firstSeq: Int,
        sizes: [Int],
        payload: Data,
        permit: PCPermit
    ) throws -> SegmentChunksResult {
        let ctx = try segmentContext(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        let sizesQuery = sizes.map(String.init).joined(separator: ",")
        let encodedSID = Self.encodeQueryValue(sessionID)
        let path = "/mobile/recording/chunks?session_id=\(encodedSID)&recording_key=\(recordingKey)&first_seq=\(firstSeq)&sizes=\(sizesQuery)"
        let response: PinnedHTTPResponse
        do {
            response = try ctx.link.sendRequest(
                method: "POST",
                path: path,
                token: ctx.session.token,
                deviceID: ctx.trust.deviceID,
                body: payload,
                contentType: "application/octet-stream",
                permit: permit
            )
        } catch {
            throw SegmentTransportError.transient("network")
        }
        try verifyTrustAfterRequest(trust: ctx.trust, accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        if response.status == 200, response.body["ok"] as? Bool == true {
            return SegmentChunksResult(missing: (response.body["missing"] as? [Int]) ?? [])
        }
        throw mapSegmentFailure(status: response.status, body: response.body)
    }

    func segmentReceipts(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        permit: PCPermit
    ) throws -> SegmentReceiptsResult {
        let ctx = try segmentContext(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        let encodedSID = Self.encodeQueryValue(sessionID)
        let path = "/mobile/recording/receipts?session_id=\(encodedSID)&recording_key=\(recordingKey)&verify=1"
        let response: PinnedHTTPResponse
        do {
            response = try ctx.link.sendRequest(
                method: "GET",
                path: path,
                token: ctx.session.token,
                deviceID: ctx.trust.deviceID,
                permit: permit
            )
        } catch {
            throw SegmentTransportError.transient("network")
        }
        try verifyTrustAfterRequest(trust: ctx.trust, accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        if response.status == 200, response.body["ok"] as? Bool == true {
            var parsed: [Int: SegmentChunkReceipt] = [:]
            if let raw = response.body["receipts"] as? [String: Any] {
                for (key, value) in raw {
                    if let seq = Int(key),
                       let dict = value as? [String: Any],
                       let len = dict["len"] as? Int,
                       let sha = dict["sha"] as? String {
                        parsed[seq] = SegmentChunkReceipt(len: len, sha: sha)
                    }
                }
            }
            return SegmentReceiptsResult(
                receipts: parsed,
                complete: response.body["complete"] as? Bool == true,
                status: (response.body["status"] as? String) ?? ""
            )
        }
        throw mapSegmentFailure(status: response.status, body: response.body)
    }

    func segmentStop(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        chunkTotal: Int,
        durationSeconds: Double,
        interrupted: Bool,
        permit: PCPermit
    ) throws {
        let ctx = try segmentContext(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        var payload: [String: Any] = [
            "session_id": sessionID,
            "recording_key": recordingKey,
            "chunk_total": chunkTotal,
            "duration_seconds": durationSeconds,
        ]
        if interrupted { payload["interrupted"] = true }
        let bodyData = try JSONSerialization.data(withJSONObject: payload)
        let response: PinnedHTTPResponse
        do {
            response = try ctx.link.sendRequest(
                method: "POST",
                path: "/mobile/recording/stop",
                token: ctx.session.token,
                deviceID: ctx.trust.deviceID,
                body: bodyData,
                contentType: "application/json",
                permit: permit
            )
        } catch {
            throw SegmentTransportError.transient("network")
        }
        try verifyTrustAfterRequest(trust: ctx.trust, accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        if response.status == 200, response.body["ok"] as? Bool == true {
            return
        }
        throw mapSegmentFailure(status: response.status, body: response.body)
    }
}
