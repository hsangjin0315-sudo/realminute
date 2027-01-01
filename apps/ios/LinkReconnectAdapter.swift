import CryptoKit
import Foundation
import Network
import Security

enum NativeReconnectLifecycleEvent: Equatable {
    case appLaunch
    case appDidBecomeActive
    case appDidEnterBackground
    case appDidDisconnect
    case networkRestored
    case accountScopeChanged(String)
    case accountSuspended
    case serverBoundaryChanged
    case accountVerified
    case userSelectedCompanyServer(origin: String)
    case userRevokedPersonalPC
}

final class PCPermit {
    let accountScope: String
    private let lock = NSRecursiveLock()
    private var valid = true
    private var cancellations = [() -> Void]()

    init(accountScope: String) {
        self.accountScope = accountScope
    }

    var isValid: Bool {
        lock.lock()
        defer { lock.unlock() }
        return valid
    }

    func invalidate() {
        lock.lock()
        valid = false
        let pending = cancellations
        cancellations = []
        lock.unlock()
        pending.forEach { $0() }
    }

    @discardableResult
    func whileValid<T>(_ body: () throws -> T) throws -> T {
        lock.lock()
        defer { lock.unlock() }
        guard valid else {
            throw PersonalPCError.accountMismatch(expected: accountScope, actual: "")
        }
        return try body()
    }

    func start(cancel: @escaping () -> Void, _ begin: () -> Void) throws {
        try whileValid {
            cancellations.append(cancel)
            begin()
        }
    }
}

protocol NativePersonalPCService: AnyObject {
    var currentState: ReconnectState { get }
    func handle(_ event: NativeReconnectLifecycleEvent) -> ReconnectState
    func uploadRecording(
        accountScope: String,
        uploadKey: String,
        audio: Data,
        format: String,
        meetingDate: String,
        permit: PCPermit?
    ) throws -> String
    func reconcileUpload(accountScope: String, uploadKey: String, permit: PCPermit?) throws -> UploadRecordState
}

struct PinnedHTTPResponse: Equatable {
    let status: Int
    let body: [String: Any]

    static func == (lhs: PinnedHTTPResponse, rhs: PinnedHTTPResponse) -> Bool {
        lhs.status == rhs.status
    }
}

final class PinnedMobileLink {
    let host: String
    let port: UInt16
    let expectedPin: String
    private let testDialAddress: String?

    init(host: String, port: UInt16, expectedPin: String, testDialAddress: String? = nil) throws {
        guard PinnedPCTrust.isPrivateIPv4(host) != nil, port > 0 else {
            throw PersonalPCError.invalidAddress
        }
        guard PinnedPCTrust.isValidHex(expectedPin, length: 64) else {
            throw PersonalPCError.invalidPin
        }
        self.host = host
        self.port = port
        self.expectedPin = expectedPin
        self.testDialAddress = testDialAddress
    }

    private static func connection(
        host: String,
        port: UInt16,
        testDialAddress: String?,
        queue: DispatchQueue,
        accept: @escaping (Data) -> Bool
    ) throws -> NWConnection {
        let tls = NWProtocolTLS.Options()
        let sec = tls.securityProtocolOptions
        sec_protocol_options_set_min_tls_protocol_version(sec, .TLSv12)
        sec_protocol_options_set_tls_resumption_enabled(sec, false)
        sec_protocol_options_set_verify_block(sec, { metadata, _, complete in
            var chain = [Data]()
            let found = sec_protocol_metadata_access_peer_certificate_chain(metadata) { item in
                let cert = sec_certificate_copy_ref(item).takeRetainedValue()
                chain.append(SecCertificateCopyData(cert) as Data)
            }
            complete(found && chain.count == 1 && accept(chain[0]))
        }, queue)

        let params = NWParameters(tls: tls)
        if testDialAddress == nil {
            params.requiredInterfaceType = .wifi
        }
        guard let ip = IPv4Address(testDialAddress ?? host), let nwPort = NWEndpoint.Port(rawValue: port) else {
            throw PersonalPCError.invalidAddress
        }
        return NWConnection(host: .ipv4(ip), port: nwPort, using: params)
    }

    static func probeUnverifiedLeafPin(
        host: String,
        port: UInt16,
        testDialAddress: String? = nil,
        permit: PCPermit? = nil
    ) throws -> String {
        let queue = DispatchQueue(label: "mobile.pc.handshake")
        let done = DispatchSemaphore(value: 0)
        var verdict: Result<String, Error>?
        var outcome: Result<String, Error> = .failure(PersonalPCError.pcSleeping)
        let connection = try connection(host: host, port: port, testDialAddress: testDialAddress, queue: queue) { der in
            let checked = Result { try CertificateVerifier.verify(der: der, expectedIP: host) }
            verdict = checked
            return (try? checked.get()) != nil
        }
        var denied = false
        connection.stateUpdateHandler = { state in
            switch state {
            case .ready:
                outcome = verdict ?? .failure(PersonalPCError.certificateInvalid)
                connection.stateUpdateHandler = nil
                connection.cancel()
                done.signal()
            case .failed:
                if case .failure(let refused)? = verdict { outcome = .failure(refused) }
                connection.stateUpdateHandler = nil
                connection.cancel()
                done.signal()
            case .waiting where connection.currentPath?.unsatisfiedReason == .localNetworkDenied:
                denied = true
            case .cancelled:
                done.signal()
            default:
                break
            }
        }
        try start(connection, on: queue, permit: permit)
        if done.wait(timeout: .now() + 5) == .timedOut {
            connection.cancel()
            if case .failure(let refused)? = verdict { throw refused }
            throw denied ? PersonalPCError.localNetworkDenied : PersonalPCError.pcSleeping
        }
        return try outcome.get()
    }

    func sendRequest(
        method: String,
        path: String,
        token: String? = nil,
        deviceID: String? = nil,
        body: Data? = nil,
        contentType: String = "application/json",
        permit: PCPermit? = nil
    ) throws -> PinnedHTTPResponse {
        let queue = DispatchQueue(label: "mobile.pc.request")
        let done = DispatchSemaphore(value: 0)
        var result: Result<PinnedHTTPResponse, Error>?
        var pinValid = false
        var sent = false
        var buffer = Data()

        var header = "\(method) \(path) HTTP/1.1\r\n"
        header += "Host: \(host):\(port)\r\n"
        header += "Origin: https://\(host):\(port)\r\n"
        header += "X-Requested-With: XMLHttpRequest\r\n"
        header += "Connection: close\r\n"
        if let token = token, !token.isEmpty {
            header += "Authorization: Bearer \(token)\r\n"
        }
        if let deviceID = deviceID, !deviceID.isEmpty {
            header += "X-Device-Id: \(deviceID)\r\n"
        }
        if let body = body {
            header += "Content-Type: \(contentType)\r\n"
            header += "Content-Length: \(body.count)\r\n"
        }
        var wire = Data((header + "\r\n").utf8)
        if let body = body {
            wire.append(body)
        }

        let connection = try Self.connection(
            host: host, port: port, testDialAddress: testDialAddress, queue: queue
        ) { [expectedPin] der in
            pinValid = CertificateVerifier.sha256Hex(der) == expectedPin
            return pinValid
        }

        func finish(_ value: Result<PinnedHTTPResponse, Error>) {
            guard result == nil else { return }
            result = value
            connection.stateUpdateHandler = nil
            connection.cancel()
            done.signal()
        }

        func readLoop() {
            connection.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, isComplete, error in
                if let bytes = data {
                    buffer.append(bytes)
                }
                if buffer.count > 8_388_608 {
                    finish(.failure(PersonalPCError.certificateInvalid))
                    return
                }
                if isComplete || error != nil {
                    finish(Result { try Self.parseResponse(buffer) })
                } else {
                    readLoop()
                }
            }
        }

        connection.stateUpdateHandler = { state in
            switch state {
            case .ready:
                guard !sent, pinValid else {
                    finish(.failure(PersonalPCError.certificateChanged))
                    return
                }
                sent = true
                let transmit = {
                    connection.send(content: wire, completion: .contentProcessed { sendErr in
                        if sendErr != nil {
                            finish(.failure(PersonalPCError.pcSleeping))
                            return
                        }
                        readLoop()
                    })
                }
                guard let permit else {
                    transmit()
                    return
                }
                do { try permit.whileValid(transmit) }
                catch { finish(.failure(error)) }
            case .failed:
                finish(.failure(pinValid ? PersonalPCError.pcSleeping : PersonalPCError.certificateChanged))
            case .cancelled:
                finish(.failure(PersonalPCError.pcSleeping))
            default:
                break
            }
        }
        try Self.start(connection, on: queue, permit: permit)

        if done.wait(timeout: .now() + 10 + Double(body?.count ?? 0) / 250_000) == .timedOut {
            connection.cancel()
            throw PersonalPCError.pcSleeping
        }
        return try (result ?? .failure(PersonalPCError.pcSleeping)).get()
    }

    private static func start(_ connection: NWConnection, on queue: DispatchQueue, permit: PCPermit?) throws {
        guard let permit else {
            connection.start(queue: queue)
            return
        }
        try permit.start(cancel: { connection.cancel() }) {
            connection.start(queue: queue)
        }
    }

    private static func parseResponse(_ data: Data) throws -> PinnedHTTPResponse {
        guard let split = data.range(of: Data("\r\n\r\n".utf8)),
              let headerText = String(data: data[..<split.lowerBound], encoding: .ascii) else {
            throw PersonalPCError.certificateInvalid
        }
        let lines = headerText.components(separatedBy: "\r\n")
        let first = lines[0].split(separator: " ")
        guard first.count >= 2, let status = Int(first[1]) else {
            throw PersonalPCError.certificateInvalid
        }
        let bodyData = data[split.upperBound...]
        let obj = (try JSONSerialization.jsonObject(with: bodyData) as? [String: Any]) ?? [:]
        return PinnedHTTPResponse(status: status, body: obj)
    }
}

enum PCDiscovery {
    static let serviceType = "_realminute._tcp"

    static func tag(pcID: String) -> String {
        String(CertificateVerifier.sha256Hex(Data(pcID.utf8)).prefix(16))
    }

    /// Candidate addresses only. The caller must verify the PC at each one.
    static func find(pcID: String, timeout: TimeInterval = 3) -> [PCAddress] {
        let wanted = tag(pcID: pcID)
        let queue = DispatchQueue(label: "mobile.pc.discovery")
        let found = DispatchSemaphore(value: 0)
        var endpoints = [NWEndpoint]()
        let parameters = NWParameters.tcp
        parameters.requiredInterfaceType = .wifi
        let browser = NWBrowser(for: .bonjourWithTXTRecord(type: serviceType, domain: nil), using: parameters)
        browser.browseResultsChangedHandler = { results, _ in
            let matches = results.filter {
                guard case .bonjour(let record) = $0.metadata else { return false }
                return record["id"] == wanted
            }
            guard endpoints.isEmpty, !matches.isEmpty else { return }
            endpoints = matches.map(\.endpoint)
            found.signal()
        }
        browser.start(queue: queue)
        _ = found.wait(timeout: .now() + timeout)
        browser.cancel()
        return queue.sync { endpoints }.prefix(4).compactMap(resolve)
    }

    private static func resolve(_ endpoint: NWEndpoint) -> PCAddress? {
        let queue = DispatchQueue(label: "mobile.pc.resolve")
        let done = DispatchSemaphore(value: 0)
        var address: PCAddress?
        let parameters = NWParameters.tcp
        parameters.requiredInterfaceType = .wifi
        (parameters.defaultProtocolStack.internetProtocol as? NWProtocolIP.Options)?.version = .v4
        let connection = NWConnection(to: endpoint, using: parameters)
        connection.stateUpdateHandler = { state in
            switch state {
            case .ready:
                if case .hostPort(.ipv4(let ip), let port)? = connection.currentPath?.remoteEndpoint {
                    address = PCAddress(host: ip.rawValue.map(String.init).joined(separator: "."), port: port.rawValue)
                }
                done.signal()
            case .failed:
                done.signal()
            default:
                break
            }
        }
        connection.start(queue: queue)
        _ = done.wait(timeout: .now() + 3)
        connection.cancel()
        return queue.sync { address }
    }
}

final class LinkReconnectTransport: PCReconnectTransport {
    private let discover: (String) -> [PCAddress]
    private let testDialAddress: String?
    private let serverProbe: (String) throws -> Void
    private let lock = NSLock()
    private var cached: PCSession?

    init(
        testDialAddress: String? = nil,
        serverProbe: @escaping (String) throws -> Void = { _ in throw PersonalPCError.serverOutage(reason: "unreachable") },
        discover: @escaping (String) -> [PCAddress] = { PCDiscovery.find(pcID: $0) }
    ) {
        self.discover = discover
        self.testDialAddress = testDialAddress
        self.serverProbe = serverProbe
    }

    func probeServer(origin: String) throws {
        try serverProbe(origin)
    }

    private func link(host: String, port: UInt16, permit: PCPermit?) throws -> (link: PinnedMobileLink, leafPin: String) {
        let leafPin = try PinnedMobileLink.probeUnverifiedLeafPin(host: host, port: port, testDialAddress: testDialAddress, permit: permit)
        let link = try PinnedMobileLink(host: host, port: port, expectedPin: leafPin, testDialAddress: testDialAddress)
        return (link, leafPin)
    }

    private static func post(
        _ link: PinnedMobileLink,
        _ path: String,
        _ body: [String: String],
        permit: PCPermit?
    ) throws -> PinnedHTTPResponse {
        try link.sendRequest(
            method: "POST", path: path,
            body: try JSONSerialization.data(withJSONObject: body), permit: permit
        )
    }

    private static func fields(_ response: PinnedHTTPResponse, _ names: [String]) throws -> [String: String] {
        var values = [String: String]()
        for name in names {
            guard let value = response.body[name] as? String, !value.isEmpty else {
                throw PersonalPCError.identityUnverified
            }
            values[name] = value
        }
        return values
    }

    private static func refusal(_ response: PinnedHTTPResponse, accountScope: String) -> PersonalPCError {
        switch response.body["reason"] as? String {
        case "revoked", "unknown_device": return .refusedAsRevoked
        case "account_mismatch": return .accountMismatch(expected: accountScope, actual: "")
        default: return response.status == 401 || response.status == 403 ? .sessionExpired : .pcSleeping
        }
    }

    private static func pairingError(_ response: PinnedHTTPResponse) -> PersonalPCError {
        switch response.status {
        case 403: return .pairingRefused
        case 429, 500...599: return .pairingUnavailable
        default: return .invalidTicket
        }
    }

    private static func session(
        address: PCAddress,
        leafPin: String,
        pcID: String,
        deviceID: String,
        accountScope: String,
        response: PinnedHTTPResponse
    ) throws -> PCSession {
        guard let token = response.body["session_token"] as? String, !token.isEmpty,
              token.allSatisfy({ $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-" || $0 == "_") }),
              let expiresAt = response.body["session_expires_at"] as? Int else {
            throw PersonalPCError.sessionExpired
        }
        return PCSession(
            address: address,
            leafPin: leafPin,
            token: token,
            identity: PairedSessionIdentity(
                pcID: pcID, deviceID: deviceID, accountScope: accountScope, sessionExpiresAt: expiresAt
            )
        )
    }

    func pair(ticket: PairingTicket, key: P256.Signing.PrivateKey, permit: PCPermit?) throws -> PCSession {
        lock.lock()
        defer { lock.unlock() }
        let (link, leafPin) = try link(host: ticket.ip, port: ticket.port, permit: permit)
        let helloNonce = PCProtocol.nonce()
        let hello = try Self.post(link, "/mobile/pair/hello", ["client_nonce": helloNonce], permit: permit)
        guard hello.status == 200 else { throw Self.pairingError(hello) }
        let proof = try Self.fields(hello, ["pc_id", "pc_identity_pub", "server_sig"])
        try PCProtocol.verifyPairingHello(
            pcPin: ticket.pcPin, identityPub: proof["pc_identity_pub"]!, signature: proof["server_sig"]!,
            pcID: proof["pc_id"]!, clientNonce: helloNonce, leafPin: leafPin
        )
        let clientNonce = PCProtocol.nonce()
        let response = try Self.post(link, "/mobile/pair", [
            "code": ticket.code,
            "device_pub": PCProtocol.hex(key.publicKey.x963Representation),
            "client_nonce": clientNonce
        ], permit: permit)
        guard response.status == 200 else { throw Self.pairingError(response) }
        let reply = try Self.fields(response, [
            "pc_id", "pc_identity_pub", "device_id", "account_scope", "server_nonce", "server_sig"
        ])
        try PCProtocol.verifyServer(
            pcPin: ticket.pcPin, identityPub: reply["pc_identity_pub"]!, signature: reply["server_sig"]!,
            pcID: reply["pc_id"]!, accountScope: reply["account_scope"]!,
            clientNonce: clientNonce, serverNonce: reply["server_nonce"]!, leafPin: leafPin
        )
        let session = try Self.session(
            address: PCAddress(host: ticket.ip, port: ticket.port),
            leafPin: leafPin, pcID: reply["pc_id"]!, deviceID: reply["device_id"]!,
            accountScope: reply["account_scope"]!, response: response
        )
        cached = session
        return session
    }

    func sharedSession(trust: PinnedPCTrust, key: P256.Signing.PrivateKey, permit: PCPermit?) throws -> PCSession {
        lock.lock()
        defer { lock.unlock() }
        let last = PCAddress(host: trust.host, port: trust.port)
        do {
            return try session(at: last, trust: trust, key: key, permit: permit)
        } catch PersonalPCError.localNetworkDenied {
            throw PersonalPCError.localNetworkDenied
        } catch let failure {
            try permit?.whileValid {}
            var refusal: Error?
            for address in discover(trust.pcID) where address != last {
                do {
                    return try session(at: address, trust: trust, key: key, permit: permit)
                } catch PersonalPCError.refusedAsRevoked {
                    refusal = PersonalPCError.refusedAsRevoked
                } catch let PersonalPCError.accountMismatch(expected, actual) {
                    refusal = PersonalPCError.accountMismatch(expected: expected, actual: actual)
                } catch {}
            }
            if case PersonalPCError.pcSleeping = failure, let refusal { throw refusal }
            throw failure
        }
    }

    private func session(
        at address: PCAddress,
        trust: PinnedPCTrust,
        key: P256.Signing.PrivateKey,
        permit: PCPermit?
    ) throws -> PCSession {
        let (link, leafPin) = try link(host: address.host, port: address.port, permit: permit)
        if let session = cached, session.leafPin == leafPin,
           session.identity.pcID == trust.pcID, session.identity.deviceID == trust.deviceID,
           session.identity.accountScope == trust.accountScope {
            let check = try link.sendRequest(
                method: "GET", path: "/mobile/recordings",
                token: session.token, deviceID: trust.deviceID, permit: permit
            )
            if check.status == 200 {
                return PCSession(address: address, leafPin: leafPin, token: session.token, identity: session.identity)
            }
        }
        cached = nil

        let clientNonce = PCProtocol.nonce()
        let challenge = try Self.post(link, "/mobile/auth/challenge", [
            "device_id": trust.deviceID, "client_nonce": clientNonce
        ], permit: permit)
        guard challenge.status == 200 else { throw Self.refusal(challenge, accountScope: trust.accountScope) }
        let reply = try Self.fields(challenge, [
            "pc_id", "pc_identity_pub", "account_scope", "server_nonce", "server_sig"
        ])
        try PCProtocol.verifyServer(
            pcPin: trust.pcPin, identityPub: reply["pc_identity_pub"]!, signature: reply["server_sig"]!,
            pcID: reply["pc_id"]!, accountScope: reply["account_scope"]!,
            clientNonce: clientNonce, serverNonce: reply["server_nonce"]!, leafPin: leafPin
        )
        guard reply["pc_id"] == trust.pcID else { throw PersonalPCError.identityUnverified }
        guard reply["account_scope"] == trust.accountScope else {
            throw PersonalPCError.accountMismatch(expected: trust.accountScope, actual: reply["account_scope"]!)
        }
        let signature = try PCProtocol.deviceSignature(
            key: key, pcID: trust.pcID, deviceID: trust.deviceID, accountScope: trust.accountScope,
            serverNonce: reply["server_nonce"]!, leafPin: leafPin
        )
        let granted = try Self.post(link, "/mobile/auth/token", [
            "device_id": trust.deviceID, "server_nonce": reply["server_nonce"]!, "device_sig": signature
        ], permit: permit)
        guard granted.status == 200 else { throw Self.refusal(granted, accountScope: trust.accountScope) }
        let session = try Self.session(
            address: address, leafPin: leafPin, pcID: trust.pcID, deviceID: trust.deviceID,
            accountScope: trust.accountScope, response: granted
        )
        cached = session
        return session
    }
}
