import CryptoKit
import Foundation
import Security

enum PersonalPCError: Error, Equatable {
    case invalidTicket
    case expiredTicket
    case pairingRefused
    case invalidPin
    case invalidAddress
    case certificateChanged
    case addressChanged
    case certificateExpired
    case certificateInvalid
    case sessionExpired
    case refusedAsRevoked
    case deviceReplaced
    case accountMismatch(expected: String, actual: String)
    case pcSleeping
    case serverOutage(reason: String)
    case uploadConflict
    case pcOnlyExcluded
    case storeFailure(status: Int32)
    case localNetworkDenied
    case uploadRefused(status: Int)
    case identityUnverified
    case pairingUnavailable
}

enum PersonalPCGuide {
    private static let appName = Bundle.main.object(forInfoDictionaryKey: "CFBundleDisplayName") as? String ?? "RealMinute"
    static let localNetworkDenied = "로컬 네트워크 권한이 꺼져 있어 PC에 연결하지 못했습니다. 설정에서 \(appName)의 로컬 네트워크를 켠 뒤 다시 시도하세요."

    static func pairingFailure(_ error: Error) -> String {
        switch error as? PersonalPCError {
        case .localNetworkDenied:
            return localNetworkDenied
        case .expiredTicket:
            return "QR 코드의 유효 시간이 지났습니다. PC에서 새 QR 코드를 만들어 스캔하세요. 계속되면 iPhone의 날짜와 시간이 자동 설정인지 확인하세요."
        case .pairingRefused:
            return "PC가 이 QR 코드를 받지 않았습니다. PC에서 새 QR 코드를 만들어 스캔하세요."
        case .pairingUnavailable:
            return "PC가 지금은 연결을 처리하지 못했습니다. 잠시 후 PC에서 새 QR 코드를 만들어 스캔하세요."
        case .pcSleeping:
            return "PC가 응답하지 않습니다. iPhone의 Wi-Fi가 PC와 같은지, PC에 연결 화면이 열려 있는지 확인한 뒤 새 QR 코드를 스캔하세요."
        default:
            return "PC에 연결하지 못했습니다. 같은 Wi-Fi인지 확인하고 PC에서 새 연결 코드를 만들어 스캔하세요."
        }
    }
}

enum ConnectionMode: Codable, Equatable {
    case companyServer(origin: String)
    case personalPC(pcID: String)
}

enum ReconnectTrigger: Equatable {
    case appLaunch
    case appForeground
    case networkRestored
    case manual
}

enum IdentityMismatchReason: Equatable {
    case certificateChanged
    case addressChanged
    case certificateInvalid
    case certificateExpired
}

enum ReconnectState: Equatable {
    case idle
    case setupRequired(message: String)
    case connecting(trigger: ReconnectTrigger, attempt: Int)
    case connected(pcID: String, accountScope: String)
    case pcSleeping(retryAfter: TimeInterval, message: String)
    case serverOutagePreserved(origin: String, message: String)
    case sessionExpired(pcID: String, message: String)
    case revoked(pcID: String, message: String)
    case deviceReplaced(pcID: String, message: String)
    case accountSwitched(previousScope: String, currentScope: String, message: String)
    case identityMismatch(reason: IdentityMismatchReason, message: String)
}

struct PinnedPCTrust: Codable, Equatable {
    let pcID: String
    var host: String
    var port: UInt16
    let pcPin: String
    let deviceID: String
    let accountScope: String
    let trustedAt: Int
    var revoked: Bool
    var independent: Bool? = nil

    var endpoint: String { "\(host):\(port)" }

    static func isValidHex(_ value: String, length: Int) -> Bool {
        value.utf8.count == length && value.utf8.allSatisfy {
            (48...57).contains($0) || (97...102).contains($0)
        }
    }

    static func isPrivateIPv4(_ host: String) -> [UInt8]? {
        let pieces = host.split(separator: ".", omittingEmptySubsequences: false).map(String.init)
        guard pieces.count == 4 else { return nil }
        let bytes = pieces.compactMap { UInt8($0) }
        guard bytes.count == 4, bytes.map(String.init) == pieces else { return nil }
        let isRFC1918 = bytes[0] == 10
            || (bytes[0] == 172 && (16...31).contains(bytes[1]))
            || (bytes[0] == 192 && bytes[1] == 168)
        return isRFC1918 ? bytes : nil
    }

    static func isValidOrigin(_ raw: String) -> Bool {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "https",
              let host = components.host, !host.isEmpty,
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              components.path.isEmpty || components.path == "/" else {
            return false
        }
        if let port = components.port {
            return (1...65535).contains(port)
        }
        return true
    }

    func validateShape() -> Bool {
        Self.isValidHex(pcID, length: 32)
            && Self.isPrivateIPv4(host) != nil
            && port > 0
            && Self.isValidHex(pcPin, length: 64)
            && !deviceID.isEmpty && deviceID.utf8.count <= 64
            && Self.isValidHex(accountScope, length: 64)
            && trustedAt > 0
    }
}

struct PairedSessionIdentity: Equatable {
    let pcID: String
    let deviceID: String
    let accountScope: String
    let sessionExpiresAt: Int
}

struct PCAddress: Equatable {
    let host: String
    let port: UInt16
}

struct PCSession: Equatable {
    let address: PCAddress
    let leafPin: String
    let token: String
    let identity: PairedSessionIdentity
}

struct PairingTicket: Equatable {
    let ip: String
    let address: [UInt8]
    let port: UInt16
    let pcPin: String
    let code: String
    let expires: Int

    init(raw: String, now: Int = Int(Date().timeIntervalSince1970)) throws {
        guard raw.utf8.count <= 160, raw.utf8.allSatisfy({ $0 < 128 }) else {
            throw PersonalPCError.invalidTicket
        }
        let fields = raw.components(separatedBy: "|")
        guard fields.count == 6, fields[0] == "RM2" else {
            throw PersonalPCError.invalidTicket
        }
        guard let bytes = PinnedPCTrust.isPrivateIPv4(fields[1]) else {
            throw PersonalPCError.invalidAddress
        }
        guard let portNum = UInt16(fields[2]), portNum > 0, String(portNum) == fields[2],
              let end = Int(fields[5]), String(end) == fields[5], fields[5].count == 10 else {
            throw PersonalPCError.invalidTicket
        }
        guard PinnedPCTrust.isValidHex(fields[3], length: 64) else {
            throw PersonalPCError.invalidPin
        }
        guard fields[4].count == 32, fields[4].allSatisfy({ $0.isLetter || $0.isNumber || $0 == "-" || $0 == "_" }) else {
            throw PersonalPCError.invalidTicket
        }
        guard end > now, end <= now + 330 else {
            throw PersonalPCError.expiredTicket
        }
        ip = fields[1]
        address = bytes
        port = portNum
        pcPin = fields[3]
        code = fields[4]
        expires = end
    }
}

enum CertificateVerifier {
    static func sha256Hex(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    @discardableResult
    static func verify(
        der: Data,
        expectedIP: String,
        now: Date = Date()
    ) throws -> String {
        guard let expectedBytes = PinnedPCTrust.isPrivateIPv4(expectedIP) else {
            throw PersonalPCError.invalidAddress
        }
        guard !der.isEmpty, der.count <= 1024 else {
            throw PersonalPCError.certificateInvalid
        }
        var input = MiniDER(der)
        var cert = try input.sequence()
        let signed = cert.data
        var body = try cert.sequence()
        let tbs = signed.prefix(signed.count - cert.data.count)
        let algorithm = "300a06082a8648ce3d040302"
        try cert.match(algorithm)
        let signature = try cert.read(3)
        guard input.data.isEmpty, cert.data.isEmpty, signature.first == 0 else {
            throw PersonalPCError.certificateInvalid
        }
        try body.match("a003020102")
        let serial = try body.read(2)
        guard (1...20).contains(serial.count) else {
            throw PersonalPCError.certificateInvalid
        }
        try body.match(algorithm)
        let name = "30153113301106035504030c0a5265616c4d696e757465"
        try body.match(name)
        var dates = try body.sequence()
        let start = try dates.date()
        let end = try dates.date()
        guard dates.data.isEmpty, end.timeIntervalSince(start) <= 13 * 3600 + 120 else {
            throw PersonalPCError.certificateInvalid
        }
        guard start <= now, now < end else {
            throw PersonalPCError.certificateExpired
        }
        try body.match(name)
        try body.match("3059301306072a8648ce3d020106082a8648ce3d030107034200")
        let key = try P256.Signing.PublicKey(x963Representation: body.take(65))
        try body.match("a3363034300f0603551d11040830068704")
        let san = Array(try body.take(4))
        guard san == expectedBytes else {
            throw PersonalPCError.addressChanged
        }
        try body.match("300c0603551d130101ff0402300030130603551d25040c300a06082b06010505070301")
        let proof = try P256.Signing.ECDSASignature(derRepresentation: Data(signature.dropFirst()))
        guard body.data.isEmpty, key.isValidSignature(proof, for: Data(tbs)) else {
            throw PersonalPCError.certificateInvalid
        }
        return sha256Hex(der)
    }
}

enum PCProtocol {
    static let serverDomain = "RM-PC-V2"
    static let pairingDomain = "RM-PAIR-V2"
    static let deviceDomain = "RM-DEV-V2"

    static func message(_ domain: String, _ fields: [String]) -> Data {
        var data = Data()
        for part in [domain] + fields {
            withUnsafeBytes(of: UInt32(part.utf8.count).bigEndian) { data.append(contentsOf: $0) }
            data.append(contentsOf: part.utf8)
        }
        return data
    }

    static func hex(_ data: Data) -> String {
        data.map { String(format: "%02x", $0) }.joined()
    }

    static func data(hex: String) -> Data? {
        let digits = Array(hex.utf8)
        guard !digits.isEmpty, digits.count % 2 == 0, PinnedPCTrust.isValidHex(hex, length: digits.count) else { return nil }
        return Data(stride(from: 0, to: digits.count, by: 2).map {
            UInt8(String(decoding: digits[$0...$0 + 1], as: UTF8.self), radix: 16)!
        })
    }

    static func nonce() -> String {
        var generator = SystemRandomNumberGenerator()
        return hex(Data((0..<32).map { _ in UInt8.random(in: .min ... .max, using: &generator) }))
    }

    static func verifyServer(
        pcPin: String,
        identityPub: String,
        signature: String,
        pcID: String,
        accountScope: String,
        clientNonce: String,
        serverNonce: String,
        leafPin: String
    ) throws {
        try verify(
            pcPin: pcPin, identityPub: identityPub, signature: signature,
            message: message(serverDomain, [pcID, accountScope, clientNonce, serverNonce, leafPin])
        )
    }

    static func verifyPairingHello(
        pcPin: String,
        identityPub: String,
        signature: String,
        pcID: String,
        clientNonce: String,
        leafPin: String
    ) throws {
        try verify(
            pcPin: pcPin, identityPub: identityPub, signature: signature,
            message: message(pairingDomain, [pcID, clientNonce, leafPin])
        )
    }

    private static func verify(pcPin: String, identityPub: String, signature: String, message: Data) throws {
        guard let spki = data(hex: identityPub), CertificateVerifier.sha256Hex(spki) == pcPin,
              let key = try? P256.Signing.PublicKey(derRepresentation: spki),
              let raw = data(hex: signature),
              let proof = try? P256.Signing.ECDSASignature(derRepresentation: raw),
              key.isValidSignature(proof, for: message)
        else {
            throw PersonalPCError.identityUnverified
        }
    }

    static func deviceSignature(
        key: P256.Signing.PrivateKey,
        pcID: String,
        deviceID: String,
        accountScope: String,
        serverNonce: String,
        leafPin: String
    ) throws -> String {
        hex(try key.signature(for: message(deviceDomain, [pcID, deviceID, accountScope, serverNonce, leafPin])).derRepresentation)
    }
}

private struct MiniDER {
    var data: Data
    init(_ bytes: Data) { data = bytes }

    mutating func take(_ count: Int) throws -> Data {
        guard data.count >= count else { throw PersonalPCError.certificateInvalid }
        defer { data.removeFirst(count) }
        return Data(data.prefix(count))
    }

    mutating func read(_ tag: UInt8) throws -> Data {
        let pair = Array(try take(2))
        guard pair[0] == tag, pair[1] != 128, pair[1] <= 130 else {
            throw PersonalPCError.certificateInvalid
        }
        let n = Int(pair[1])
        if n < 128 { return try take(n) }
        let length = try take(n - 128).reduce(0) { $0 * 256 + Int($1) }
        guard length >= (n == 129 ? 128 : 256) else {
            throw PersonalPCError.certificateInvalid
        }
        return try take(length)
    }

    mutating func sequence() throws -> MiniDER { try MiniDER(read(48)) }

    mutating func match(_ hex: String) throws {
        let bytes = try take(hex.count / 2)
        guard bytes.map({ String(format: "%02x", $0) }).joined() == hex else {
            throw PersonalPCError.certificateInvalid
        }
    }

    mutating func date() throws -> Date {
        let raw = try read(23)
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = TimeZone(secondsFromGMT: 0)
        fmt.dateFormat = "yyyyMMddHHmmss'Z'"
        guard raw.count == 13,
              let str = String(data: raw, encoding: .ascii),
              let date = fmt.date(from: "20" + str),
              fmt.string(from: date) == "20" + str else {
            throw PersonalPCError.certificateInvalid
        }
        return date
    }
}

protocol TrustStore: AnyObject {
    func loadTrust() throws -> PinnedPCTrust?
    func saveTrust(_ trust: PinnedPCTrust) throws
    func clearTrust() throws
    func loadDeviceKey(pcID: String) throws -> Data?
    func saveDeviceKey(_ key: Data, pcID: String) throws
    func clearDeviceKey(pcID: String) throws
    func loadExplicitMode() throws -> ConnectionMode?
    func saveExplicitMode(_ mode: ConnectionMode?) throws
}

final class KeychainTrustStore: TrustStore {
    private let service: String
    private let trustAccount = "personal_pc.trust"
    private let modeAccount = "connection.explicit_mode"

    init(service: String = "example.realminute.mobile") {
        self.service = service
    }

    private func keyAccount(pcID: String) -> String {
        "personal_pc.key.\(pcID)"
    }

    private func readData(account: String) throws -> Data? {
        var query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne
        ]
        #if os(iOS)
        query[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        #endif
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess else { throw PersonalPCError.storeFailure(status: status) }
        return item as? Data
    }

    private func writeData(_ data: Data, account: String) throws {
        let baseQuery: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account
        ]
        SecItemDelete(baseQuery as CFDictionary)
        var addQuery = baseQuery
        addQuery[kSecValueData as String] = data
        #if os(iOS)
        addQuery[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        #endif
        let status = SecItemAdd(addQuery as CFDictionary, nil)
        guard status == errSecSuccess else { throw PersonalPCError.storeFailure(status: status) }
    }

    private func deleteData(account: String) throws {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account
        ]
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw PersonalPCError.storeFailure(status: status)
        }
    }

    func loadTrust() throws -> PinnedPCTrust? {
        guard let data = try readData(account: trustAccount) else { return nil }
        guard let trust = try? JSONDecoder().decode(PinnedPCTrust.self, from: data),
              trust.validateShape() else { return nil }
        return trust
    }

    func saveTrust(_ trust: PinnedPCTrust) throws {
        guard trust.validateShape() else { throw PersonalPCError.invalidTicket }
        let data = try JSONEncoder().encode(trust)
        try writeData(data, account: trustAccount)
    }

    func clearTrust() throws {
        try deleteData(account: trustAccount)
    }

    func loadDeviceKey(pcID: String) throws -> Data? {
        try readData(account: keyAccount(pcID: pcID))
    }

    func saveDeviceKey(_ key: Data, pcID: String) throws {
        try writeData(key, account: keyAccount(pcID: pcID))
    }

    func clearDeviceKey(pcID: String) throws {
        try deleteData(account: keyAccount(pcID: pcID))
    }

    func loadExplicitMode() throws -> ConnectionMode? {
        guard let data = try readData(account: modeAccount) else { return nil }
        return try JSONDecoder().decode(ConnectionMode.self, from: data)
    }

    func saveExplicitMode(_ mode: ConnectionMode?) throws {
        guard let mode = mode else {
            try deleteData(account: modeAccount)
            return
        }
        let data = try JSONEncoder().encode(mode)
        try writeData(data, account: modeAccount)
    }
}

final class InMemoryTrustStore: TrustStore {
    private var trust: PinnedPCTrust?
    private var keys = [String: Data]()
    private var mode: ConnectionMode?

    func loadTrust() throws -> PinnedPCTrust? { trust }

    func saveTrust(_ trust: PinnedPCTrust) throws {
        guard trust.validateShape() else { throw PersonalPCError.invalidTicket }
        self.trust = trust
    }

    func clearTrust() throws { trust = nil }
    func loadDeviceKey(pcID: String) throws -> Data? { keys[pcID] }
    func saveDeviceKey(_ key: Data, pcID: String) throws { keys[pcID] = key }
    func clearDeviceKey(pcID: String) throws { keys.removeValue(forKey: pcID) }
    func loadExplicitMode() throws -> ConnectionMode? { mode }
    func saveExplicitMode(_ mode: ConnectionMode?) throws { self.mode = mode }
}

protocol PCReconnectTransport {
    func probeServer(origin: String) throws
    func pair(ticket: PairingTicket, key: P256.Signing.PrivateKey, permit: PCPermit?) throws -> PCSession
    func sharedSession(trust: PinnedPCTrust, key: P256.Signing.PrivateKey, permit: PCPermit?) throws -> PCSession
}

extension TrustStore {
    func rememberAddress(_ address: PCAddress, of trust: PinnedPCTrust) {
        guard var latest = try? loadTrust(),
              latest.pcPin == trust.pcPin, latest.deviceID == trust.deviceID, !latest.revoked,
              latest.host != address.host || latest.port != address.port else { return }
        latest.host = address.host
        latest.port = address.port
        try? saveTrust(latest)
    }
}

final class ReconnectCoordinator {
    private let store: TrustStore
    private let transport: PCReconnectTransport
    private let clock: () -> Date
    private(set) var state: ReconnectState = .idle
    private var attempt = 0
    private var generation = 0
    private var activeAccountScope: String?

    init(
        store: TrustStore,
        transport: PCReconnectTransport,
        clock: @escaping () -> Date = { Date() }
    ) {
        self.store = store
        self.transport = transport
        self.clock = clock
    }

    func selectCompanyServer(origin: String) throws {
        guard PinnedPCTrust.isValidOrigin(origin) else {
            throw PersonalPCError.invalidAddress
        }
        try store.saveExplicitMode(.companyServer(origin: origin))
        attempt = 0
        generation += 1
    }

    func completeInitialPairing(
        ticket: PairingTicket,
        identity: PairedSessionIdentity,
        deviceKey: Data,
        independent: Bool = false
    ) throws {
        let trust = PinnedPCTrust(
            pcID: identity.pcID,
            host: ticket.ip,
            port: ticket.port,
            pcPin: ticket.pcPin,
            deviceID: identity.deviceID,
            accountScope: identity.accountScope,
            trustedAt: Int(clock().timeIntervalSince1970),
            revoked: false,
            independent: independent
        )
        if let previous = try store.loadTrust() {
            try store.clearDeviceKey(pcID: previous.pcID)
        }
        try store.saveTrust(trust)
        try store.saveDeviceKey(deviceKey, pcID: identity.pcID)
        try store.saveExplicitMode(.personalPC(pcID: identity.pcID))
        activeAccountScope = identity.accountScope
        attempt = 0
        generation += 1
        state = .connected(pcID: identity.pcID, accountScope: identity.accountScope)
    }

    func handleLocalRevoke() throws {
        generation += 1
        attempt = 0
        if var trust = try store.loadTrust() {
            trust.revoked = true
            try store.saveTrust(trust)
            try store.clearDeviceKey(pcID: trust.pcID)
            state = .revoked(pcID: trust.pcID, message: "이 PC 연결이 해제되었습니다. 다시 연결하려면 PC에서 새 QR 코드를 스캔하세요.")
        } else {
            state = .setupRequired(message: "연결된 서버나 개인 PC가 없습니다. 서버 주소를 입력하거나 PC의 QR 코드를 스캔하세요.")
        }
        activeAccountScope = nil
    }

    func handleServerChange() throws {
        generation += 1
        attempt = 0
        activeAccountScope = nil
        if let trust = try store.loadTrust(), trust.independent != true {
            try store.clearDeviceKey(pcID: trust.pcID)
        }
    }

    func notifyAccountSwitch(newScope: String) throws {
        guard PinnedPCTrust.isValidHex(newScope, length: 64) else {
            throw PersonalPCError.invalidTicket
        }
        if try store.loadTrust()?.independent == true { return }
        let previous: String
        if let activeAccountScope {
            previous = activeAccountScope
        } else {
            previous = try store.loadTrust()?.accountScope ?? ""
        }
        guard previous != newScope else { return }
        generation += 1
        attempt = 0
        if let trust = try store.loadTrust() {
            try store.clearDeviceKey(pcID: trust.pcID)
        }
        activeAccountScope = newScope
        state = .accountSwitched(
            previousScope: previous,
            currentScope: newScope,
            message: "계정이 전환되어 이전 PC 연결을 중단했습니다. 현재 계정으로 다시 확인하세요."
        )
    }

    @discardableResult
    func reconnect(trigger: ReconnectTrigger, permit: PCPermit?) -> ReconnectState {
        generation += 1
        let currentGen = generation
        let mode: ConnectionMode?
        let trust: PinnedPCTrust?
        do {
            mode = try store.loadExplicitMode()
            trust = try store.loadTrust()
        } catch {
            state = .setupRequired(message: "저장된 연결 정보를 읽지 못했습니다. 다시 설정해 주세요.")
            return state
        }

        if let explicitMode = mode {
            switch explicitMode {
            case .companyServer(let origin):
                attempt += 1
                state = .connecting(trigger: trigger, attempt: attempt)
                do {
                    try transport.probeServer(origin: origin)
                    guard currentGen == generation else { return state }
                    attempt = 0
                    state = .idle
                    return state
                } catch {
                    state = .serverOutagePreserved(
                        origin: origin,
                        message: "선택한 서버에 연결할 수 없습니다. 잠시 후 다시 시도하거나 설정에서 연결 대상을 직접 바꾸세요."
                    )
                    return state
                }
            case .personalPC(let pcID):
                guard let stored = trust, stored.pcID == pcID else {
                    state = .setupRequired(message: "저장된 개인 PC 정보를 찾을 수 없습니다. PC에서 새 QR 코드를 스캔하세요.")
                    return state
                }
                return reconnectPersonalPC(stored, trigger: trigger, currentGen: currentGen, permit: permit)
            }
        }

        if let stored = trust, !stored.revoked {
            return reconnectPersonalPC(stored, trigger: trigger, currentGen: currentGen, permit: permit)
        }

        state = .setupRequired(message: "연결된 서버나 개인 PC가 없습니다. 서버 주소를 입력하거나 PC의 QR 코드를 스캔하세요.")
        return state
    }

    private func reconnectPersonalPC(
        _ trust: PinnedPCTrust,
        trigger: ReconnectTrigger,
        currentGen: Int,
        permit: PCPermit?
    ) -> ReconnectState {
        if trust.revoked {
            state = .revoked(pcID: trust.pcID, message: "이 PC 연결이 해제되었습니다. PC에서 새 QR 코드를 스캔하세요.")
            return state
        }
        guard let permit, permit.isValid, permit.accountScope == trust.accountScope else {
            return state
        }
        guard let stored = try? store.loadDeviceKey(pcID: trust.pcID),
              let key = try? P256.Signing.PrivateKey(rawRepresentation: stored) else {
            state = .setupRequired(message: "저장된 연결 정보를 읽지 못했습니다. 다시 설정해 주세요.")
            return state
        }

        attempt += 1
        state = .connecting(trigger: trigger, attempt: attempt)

        let opened = Result { try transport.sharedSession(trust: trust, key: key, permit: permit) }
        let applied = try? permit.whileValid {
            apply(opened, to: trust, currentGen: currentGen)
        }
        return applied ?? state
    }

    private func apply(
        _ opened: Result<PCSession, Error>,
        to trust: PinnedPCTrust,
        currentGen: Int
    ) -> ReconnectState {
        guard currentGen == generation else { return state }
        do {
            let session = try opened.get()
            store.rememberAddress(session.address, of: trust)
            let identity = session.identity
            activeAccountScope = identity.accountScope
            attempt = 0
            state = .connected(pcID: identity.pcID, accountScope: identity.accountScope)
        } catch PersonalPCError.identityUnverified {
            state = .identityMismatch(
                reason: .certificateChanged,
                message: "다른 PC로 확인되어 연결을 중단했습니다. PC에서 새 QR 코드를 스캔하세요."
            )
        } catch PersonalPCError.addressChanged {
            state = .identityMismatch(
                reason: .addressChanged,
                message: "PC 주소가 바뀌었습니다. 안전을 위해 토큰을 보내지 않았습니다. PC에서 새 QR 코드를 스캔하세요."
            )
        } catch PersonalPCError.certificateChanged {
            state = .identityMismatch(
                reason: .certificateChanged,
                message: "PC 인증서가 바뀌었습니다. 안전을 위해 토큰을 보내지 않았습니다. PC에서 새 QR 코드를 스캔하세요."
            )
        } catch PersonalPCError.certificateExpired {
            state = .identityMismatch(
                reason: .certificateExpired,
                message: "PC 인증서 유효기간이 지났습니다. PC에서 새 QR 코드를 스캔하세요."
            )
        } catch PersonalPCError.certificateInvalid {
            state = .identityMismatch(
                reason: .certificateInvalid,
                message: "PC 신원을 확인할 수 없어 연결을 중단했습니다. PC에서 새 QR 코드를 스캔하세요."
            )
        } catch PersonalPCError.refusedAsRevoked {
            state = .revoked(pcID: trust.pcID, message: "PC에서 이 기기 연결을 해제했습니다. 다시 연결하려면 새 QR 코드를 스캔하세요.")
        } catch PersonalPCError.sessionExpired {
            state = .sessionExpired(pcID: trust.pcID, message: "세션이 만료되었습니다. PC에서 새 QR 코드를 스캔하세요.")
        } catch PersonalPCError.accountMismatch(let expected, let actual) {
            state = .accountSwitched(
                previousScope: expected,
                currentScope: actual,
                message: "PC 계정이 변경되어 기존 연결을 중단했습니다. 현재 계정으로 다시 연결하세요."
            )
        } catch PersonalPCError.localNetworkDenied {
            state = .pcSleeping(retryAfter: 0, message: PersonalPCGuide.localNetworkDenied)
        } catch {
            let delay = min(60.0, pow(2.0, Double(min(attempt, 6))))
            state = .pcSleeping(
                retryAfter: delay,
                message: "PC에 닿지 않습니다. PC 전원 및 같은 Wi-Fi 연결을 확인하세요."
            )
        }
        return state
    }
}

enum UploadRecordState: Codable, Equatable {
    case pending
    case uploading
    case uncertain
    case completed(sessionID: String)
}

struct UploadRecord: Codable, Equatable {
    let accountScope: String
    let uploadKey: String
    var state: UploadRecordState
    var updatedAt: Int
}

final class UploadDeduplicator {
    private var records = [String: UploadRecord]()
    private let clock: () -> Int

    init(clock: @escaping () -> Int = { Int(Date().timeIntervalSince1970) }) {
        self.clock = clock
    }

    private func compositeKey(accountScope: String, uploadKey: String) -> String {
        "\(accountScope):\(uploadKey.lowercased())"
    }

    func canStartUpload(accountScope: String, uploadKey: String) -> Bool {
        guard PinnedPCTrust.isValidHex(accountScope, length: 64),
              UUID(uuidString: uploadKey) != nil else {
            return false
        }
        guard let existing = records[compositeKey(accountScope: accountScope, uploadKey: uploadKey)] else {
            return true
        }
        switch existing.state {
        case .pending:
            return true
        case .uploading, .uncertain, .completed:
            return false
        }
    }

    func beginUpload(accountScope: String, uploadKey: String) throws -> UploadRecord {
        guard canStartUpload(accountScope: accountScope, uploadKey: uploadKey) else {
            throw PersonalPCError.uploadConflict
        }
        let record = UploadRecord(
            accountScope: accountScope,
            uploadKey: uploadKey.lowercased(),
            state: .uploading,
            updatedAt: clock()
        )
        records[compositeKey(accountScope: accountScope, uploadKey: uploadKey)] = record
        return record
    }

    func markUncertain(accountScope: String, uploadKey: String) {
        let key = compositeKey(accountScope: accountScope, uploadKey: uploadKey)
        guard var existing = records[key] else { return }
        if case .completed = existing.state { return }
        existing.state = .uncertain
        existing.updatedAt = clock()
        records[key] = existing
    }

    func markCompleted(accountScope: String, uploadKey: String, sessionID: String) throws {
        guard !sessionID.isEmpty else { throw PersonalPCError.invalidTicket }
        let key = compositeKey(accountScope: accountScope, uploadKey: uploadKey)
        records[key] = UploadRecord(
            accountScope: accountScope,
            uploadKey: uploadKey.lowercased(),
            state: .completed(sessionID: sessionID),
            updatedAt: clock()
        )
    }

    func record(accountScope: String, uploadKey: String) -> UploadRecord? {
        records[compositeKey(accountScope: accountScope, uploadKey: uploadKey)]
    }

    func recordsForAccount(_ accountScope: String) -> [UploadRecord] {
        records.values.filter { $0.accountScope == accountScope }
            .sorted { $0.uploadKey < $1.uploadKey }
    }

    func reconcileWithServer(accountScope: String, uploadKey: String, existingSessionID: String?) throws -> UploadRecordState {
        if let sid = existingSessionID, !sid.isEmpty {
            try markCompleted(accountScope: accountScope, uploadKey: uploadKey, sessionID: sid)
            return .completed(sessionID: sid)
        }
        let key = compositeKey(accountScope: accountScope, uploadKey: uploadKey)
        let pending = UploadRecord(
            accountScope: accountScope,
            uploadKey: uploadKey.lowercased(),
            state: .pending,
            updatedAt: clock()
        )
        records[key] = pending
        return .pending
    }
}
