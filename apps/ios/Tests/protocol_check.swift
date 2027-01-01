import CryptoKit
import Foundation

private var failures = 0

private func check(_ condition: Bool, _ name: String) {
    print("\(condition ? "PASS" : "FAIL") \(name)")
    if !condition { failures += 1 }
}

private func pc(_ command: String) -> String {
    print("@pc \(command)")
    fflush(stdout)
    return readLine() ?? ""
}

private func isConnected(_ state: ReconnectState) -> Bool {
    if case .connected = state { return true }
    return false
}

@main
struct ProtocolCheck {
    static func main() throws {
        if CommandLine.arguments.contains("lan") {
            try discovery()
        } else {
            parsing()
            try live()
        }
        print("failures: \(failures)")
        exit(failures == 0 ? 0 : 1)
    }

    static func parsing() {
        let now = 1_900_000_000
        let pin = String(repeating: "a", count: 64)
        let code = String(repeating: "C", count: 32)
        let good = "RM2|192.168.10.5|8443|\(pin)|\(code)|\(now + 300)"
        check((try? PairingTicket(raw: good, now: now))?.pcPin == pin, "RM2 ticket parses")
        for (name, raw) in [
            ("RM1", good.replacingOccurrences(of: "RM2", with: "RM1")),
            ("public address", good.replacingOccurrences(of: "192.168.10.5", with: "8.8.8.8")),
            ("short pin", good.replacingOccurrences(of: pin, with: "ab")),
            ("expired", "RM2|192.168.10.5|8443|\(pin)|\(code)|\(now - 1)"),
            ("far future", "RM2|192.168.10.5|8443|\(pin)|\(code)|\(now + 600)")
        ] {
            check((try? PairingTicket(raw: raw, now: now)) == nil, "ticket rejects \(name)")
        }
        check(PCProtocol.message("A", ["bc"]) == Data([0, 0, 0, 1, 65, 0, 0, 0, 2, 98, 99]), "fields are length prefixed")
        check(PCProtocol.data(hex: "0aff") == Data([10, 255]) && PCProtocol.data(hex: "0A") == nil
            && PCProtocol.data(hex: "abc") == nil, "hex decoding")

        let identity = P256.Signing.PrivateKey()
        let spki = identity.publicKey.derRepresentation
        let fields = ["pc", "scope", "cn", "sn", "leaf"]
        let signature = try! identity.signature(for: PCProtocol.message(PCProtocol.serverDomain, fields)).derRepresentation
        func verifies(pin: String, leaf: String) -> Bool {
            (try? PCProtocol.verifyServer(
                pcPin: pin, identityPub: PCProtocol.hex(spki), signature: PCProtocol.hex(signature),
                pcID: "pc", accountScope: "scope", clientNonce: "cn", serverNonce: "sn", leafPin: leaf
            )) != nil
        }
        check(verifies(pin: CertificateVerifier.sha256Hex(spki), leaf: "leaf"), "server signature verifies")
        check(!verifies(pin: pin, leaf: "leaf"), "another identity key is refused")
        check(!verifies(pin: CertificateVerifier.sha256Hex(spki), leaf: "other"), "another leaf is refused")
    }

    static func discovery() throws {
        _ = pc("start")
        let store = InMemoryTrustStore()
        func service() -> PersonalPCServiceImpl { PersonalPCServiceImpl(store: store) }
        try service().pairPersonalPC(pc("qr"))
        let paired = try store.loadTrust()!
        check(isConnected(service().openPersonalPC()), "connects after pairing")

        _ = pc("start")
        check(isConnected(service().openPersonalPC()), "a restarted PC connects")
        check(try store.loadTrust()?.port == paired.port, "the PC kept its port across a restart")

        _ = pc("squat \(paired.port)")
        _ = pc("start")
        check(isConnected(service().openPersonalPC()), "discovery finds the PC after its port changed")
        let moved = try store.loadTrust()!
        check(moved.port != paired.port, "the new port is remembered")

        _ = pc("unsquat")
        _ = pc("start")
        check(isConnected(service().openPersonalPC()), "the replacement port still connects")
        check(try store.loadTrust()?.port == moved.port, "the replacement port is kept")
    }

    static func live() throws {
        _ = pc("start")
        let store = InMemoryTrustStore()
        var found = [PCAddress]()
        func service() -> PersonalPCServiceImpl {
            PersonalPCServiceImpl(
                store: store,
                transport: LinkReconnectTransport(testDialAddress: "127.0.0.1", discover: { _ in found }),
                testDialAddress: "127.0.0.1"
            )
        }
        check((try? service().pairPersonalPC(pc("relay-qr"))) == nil, "pairing through a relay is refused")
        check(pc("relay-saw-code") == "no", "the relay never receives the pairing code")

        for (status, expected) in [
            (403, PersonalPCError.pairingRefused),
            (429, .pairingUnavailable),
            (503, .pairingUnavailable),
            (400, .invalidTicket)
        ] {
            var thrown: Error?
            do { try service().pairPersonalPC(pc("answer-qr \(status)")) } catch { thrown = error }
            check(thrown as? PersonalPCError == expected, "pairing answered \(status) is classified")
        }

        let first = service()
        try first.pairPersonalPC(pc("qr"))
        let trust = try store.loadTrust()!
        check(pc("devices") == trust.deviceID, "pairing registers this device")
        check(isConnected(first.openPersonalPC()), "connects after pairing")

        let key = UUID().uuidString.lowercased()
        var wave = Data("RIFF".utf8)
        func put<T: FixedWidthInteger>(_ value: T) {
            withUnsafeBytes(of: value.littleEndian) { wave.append(contentsOf: $0) }
        }
        put(UInt32(36 + 32000)); wave.append(Data("WAVEfmt ".utf8))
        put(UInt32(16)); put(UInt16(1)); put(UInt16(1)); put(UInt32(16000)); put(UInt32(32000))
        put(UInt16(2)); put(UInt16(16)); wave.append(Data("data".utf8)); put(UInt32(32000))
        wave.append(Data(count: 32000))
        do {
            let sessionID = try first.uploadRecording(
                accountScope: trust.accountScope, uploadKey: key, audio: wave, format: "wav", meetingDate: "2026-12-23"
            )
            check(!sessionID.isEmpty, "upload is stored")
            check(try first.reconcileUpload(accountScope: trust.accountScope, uploadKey: key)
                == .completed(sessionID: sessionID), "upload status is reconciled")
        } catch {
            check(false, "upload is stored: \(error)")
        }

        _ = first.handle(.serverBoundaryChanged)
        _ = first.handle(.accountSuspended)
        _ = first.handle(.accountScopeChanged(String(repeating: "b", count: 64)))
        check(try store.loadTrust() == trust && store.loadDeviceKey(pcID: trust.pcID) != nil,
              "company account events keep the PC trust")

        _ = pc("start")
        check(isConnected(service().openPersonalPC()), "a restarted PC with a new leaf connects without a QR code")

        let movedPort = UInt16(pc("move"))!
        check(!isConnected(service().openPersonalPC()), "a moved PC is not found without discovery")
        let decoy = PCAddress(host: "192.168.10.5", port: UInt16(pc("decoy"))!)
        found = [decoy, PCAddress(host: "192.168.10.5", port: movedPort)]
        check(isConnected(service().openPersonalPC()), "a moved PC is found again past an impostor")
        check(try store.loadTrust()?.port == movedPort, "the new address is remembered")
        found = []
        check(isConnected(service().openPersonalPC()), "the remembered address is used next time")

        _ = pc("start other")
        let impostor = service().openPersonalPC()
        if case .identityMismatch = impostor {
            check(true, "another PC at the same address is refused")
        } else if case .revoked = impostor {
            check(try store.loadTrust()?.revoked == false, "another PC at the same address cannot erase the trust")
        } else {
            check(false, "another PC at the same address is refused: \(impostor)")
        }

        _ = pc("start")
        check(isConnected(service().openPersonalPC()), "the real PC connects again")

        _ = pc("switch-account")
        if case .accountSwitched = service().openPersonalPC() {
            check(true, "a changed PC account stops the connection")
        } else {
            check(false, "a changed PC account stops the connection")
        }

        let again = service()
        try again.pairPersonalPC(pc("qr"))
        let second = try store.loadTrust()!
        _ = pc("revoke \(second.deviceID)")
        if case .revoked = again.openPersonalPC() {
            check(try store.loadDeviceKey(pcID: second.pcID) != nil, "a revoked device is refused")
        } else {
            check(false, "a revoked device is refused")
        }

        try again.pairPersonalPC(pc("qr"))
        let third = try store.loadTrust()!
        check(pc("devices").contains(third.deviceID), "pairing again registers a new device")
        again.disconnectPersonalPC()
        var remaining = pc("devices")
        for _ in 0..<50 where remaining.contains(third.deviceID) {
            usleep(100_000)
            remaining = pc("devices")
        }
        check(!remaining.contains(third.deviceID), "disconnect revokes the device on the PC")
        check(try store.loadTrust()?.revoked == true && store.loadDeviceKey(pcID: third.pcID) == nil,
              "disconnect erases the device key")
    }
}
