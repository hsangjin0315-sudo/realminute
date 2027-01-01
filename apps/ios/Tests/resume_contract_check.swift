import CryptoKit
import Foundation
import Security

// The stored literals stand for what installed apps already hold. If a check fails, fix the product, not the literal.

private var failures = 0

private func check(_ condition: Bool, _ name: String) {
    print("\(condition ? "PASS" : "FAIL") \(name)")
    if !condition { failures += 1 }
}

// These shadow the Security framework for every file in this build, so KeychainTrustStore
// runs unchanged and the real keychain is never touched.
private var keychain = [String: Data]()

private func slot(_ query: CFDictionary) -> (String, [String: Any]) {
    let values = query as! [String: Any]
    return ("\(values[kSecAttrService as String]!)|\(values[kSecAttrAccount as String]!)", values)
}

func SecItemCopyMatching(_ query: CFDictionary, _ result: UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus {
    guard let data = keychain[slot(query).0] else { return errSecItemNotFound }
    result?.pointee = data as CFData
    return errSecSuccess
}

func SecItemAdd(_ query: CFDictionary, _ result: UnsafeMutablePointer<CFTypeRef?>?) -> OSStatus {
    let (name, values) = slot(query)
    keychain[name] = values[kSecValueData as String] as? Data
    return errSecSuccess
}

@discardableResult
func SecItemDelete(_ query: CFDictionary) -> OSStatus {
    keychain.removeValue(forKey: slot(query).0) == nil ? errSecItemNotFound : errSecSuccess
}

private let pcID = String(repeating: "a", count: 32)
private let pcPin = String(repeating: "b", count: 64)
private let deviceID = String(repeating: "c", count: 32)
private let accountScope = String(repeating: "d", count: 64)
private let deviceKey = Data(repeating: 7, count: 32)
private let vaultScope = "586de9960b020d6c37618d9fed06efa61ac9d1a065500a9355b35064b952a0da"

private let trustJSON = """
{"pcID":"\(pcID)","host":"192.168.10.5","port":8443,"pcPin":"\(pcPin)","deviceID":"\(deviceID)",\
"accountScope":"\(accountScope)","trustedAt":1790000000,"revoked":false,"independent":true}
"""

private let freshClip = "2026-12-01_16000_11111111-2222-3333-4444-555555555555.part"
private let freshSidecar = """
{"pcID":"\(pcID)","accountScope":"\(accountScope)","recordingKey":"11111111222233334444555555555555",\
"startedAt":"2026-12-01T01:00:00Z","confirmedSeq":-1,"stopped":false}
"""
private let startedClip = "2026-12-02_16000_66666666-7777-8888-9999-000000000000.ready"
private let startedSidecar = """
{"pcID":"\(pcID)","accountScope":"\(accountScope)","recordingKey":"66666666777788889999000000000000",\
"sessionID":"synthetic-meeting","startedAt":"2026-12-02T01:00:00Z","confirmedSeq":0,"stopped":false,\
"startFields":{"title":"Synthetic"}}
"""
private let loneClip = "2026-12-03_48000_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.ready"

private let trustedPC = pcID
private let trustedScope = accountScope

private final class FakeReconnect: PCReconnectTransport {
    var failure: PersonalPCError?
    var seenTrust: PinnedPCTrust?
    var seenKey: Data?

    func probeServer(origin: String) throws {}

    func pair(ticket: PairingTicket, key: P256.Signing.PrivateKey, permit: PCPermit?) throws -> PCSession {
        PCSession(
            address: PCAddress(host: ticket.ip, port: ticket.port), leafPin: "leaf", token: "token",
            identity: PairedSessionIdentity(pcID: trustedPC, deviceID: String(repeating: "e", count: 32),
                                            accountScope: trustedScope, sessionExpiresAt: 2_000_000_000)
        )
    }

    func sharedSession(trust: PinnedPCTrust, key: P256.Signing.PrivateKey, permit: PCPermit?) throws -> PCSession {
        seenTrust = trust
        seenKey = key.rawRepresentation
        if let failure { throw failure }
        return PCSession(
            address: PCAddress(host: trust.host, port: trust.port), leafPin: "leaf", token: "token",
            identity: PairedSessionIdentity(pcID: trust.pcID, deviceID: trust.deviceID,
                                            accountScope: trust.accountScope, sessionExpiresAt: 2_000_000_000)
        )
    }
}

private final class FakeUpload: SegmentUploadTransport {
    var startedAt = ""
    var sessionID = ""
    var pcIDs = Set<String>()
    var keys = Set<String>()
    var startFields = [String: String]()
    var chunks = [Int: Data]()
    var sentSeqs = [Int]()
    var stoppedTotal: Int?
    var startFailure: SegmentTransportError?

    init(sessionID: String, held: [Int: Data] = [:]) {
        self.sessionID = sessionID
        chunks = held
    }

    func segmentStart(accountScope: String, expectedPCID: String, recordingKey: String, startedAt: String,
                      meetingDate: String, startFields: [String: String], permit: PCPermit) throws -> SegmentStartResult {
        if let startFailure { throw startFailure }
        self.startedAt = startedAt
        self.startFields = startFields
        pcIDs.insert(expectedPCID)
        keys.insert(recordingKey)
        return SegmentStartResult(sessionID: sessionID)
    }

    func segmentStart(accountScope: String, expectedPCID: String, recordingKey: String, startedAt: String,
                      meetingDate: String, permit: PCPermit) throws -> SegmentStartResult {
        throw SegmentTransportError.transient("start_fields_dropped")
    }

    func segmentChunks(accountScope: String, expectedPCID: String, sessionID: String, recordingKey: String,
                       firstSeq: Int, sizes: [Int], payload: Data, permit: PCPermit) throws -> SegmentChunksResult {
        keys.insert(recordingKey)
        var offset = 0
        for (index, size) in sizes.enumerated() {
            chunks[firstSeq + index] = payload.subdata(in: offset..<offset + size)
            sentSeqs.append(firstSeq + index)
            offset += size
        }
        return SegmentChunksResult(missing: [])
    }

    func segmentReceipts(accountScope: String, expectedPCID: String, sessionID: String, recordingKey: String,
                         permit: PCPermit) throws -> SegmentReceiptsResult {
        let receipts = chunks.mapValues { SegmentChunkReceipt(len: $0.count, sha: SegmentMath.sha256Hex($0)) }
        return SegmentReceiptsResult(receipts: receipts, complete: stoppedTotal != nil, status: "recording")
    }

    func segmentStop(accountScope: String, expectedPCID: String, sessionID: String, recordingKey: String,
                     chunkTotal: Int, durationSeconds: Double, interrupted: Bool, permit: PCPermit) throws {
        stoppedTotal = chunkTotal
    }
}

private func keeps(_ url: URL, _ original: UploadSidecar) -> Bool {
    guard var now = UploadSidecar.load(for: url) else { return false }
    now.blockedReason = original.blockedReason
    return now == original
}

private func contentsOrEmpty(_ folder: URL) -> [String: Data] {
    let files = (try? FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)) ?? []
    return Dictionary(uniqueKeysWithValues: files.map { ($0.lastPathComponent, (try? Data(contentsOf: $0)) ?? Data()) })
}

private func upload(_ clip: Clip, _ sidecar: UploadSidecar, _ transport: SegmentUploadTransport,
                    _ permit: PCPermit) -> SegmentUploadStatus? {
    let done = DispatchSemaphore(value: 0)
    var last: SegmentUploadStatus?
    let uploader = SegmentUploader(
        clipURL: clip.url, meetingDate: clip.date, sidecar: sidecar, transport: transport,
        permitProvider: { permit }, finalized: true, isPartial: clip.partial,
        onStatus: { status in
            last = status
            switch status {
            case .uploading, .finishing: break
            default: done.signal()
            }
        },
        onComplete: { _, _ in }
    )
    uploader.start()
    _ = done.wait(timeout: .now() + 10)
    uploader.cancel()
    return last
}

@main
struct ResumeContractCheck {
    static func main() throws {
        let manager = FileManager.default
        let home = URL(fileURLWithPath: CommandLine.arguments[1])
        let support = try manager.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                      appropriateFor: nil, create: false)
        guard support.resolvingSymlinksInPath().path.hasPrefix(home.resolvingSymlinksInPath().path + "/") else {
            print("FAIL Application Support is not inside the temporary home")
            exit(1)
        }

        keychain = [
            "example.realminute.shell|personal_pc.trust": Data(trustJSON.utf8),
            "example.realminute.shell|personal_pc.key.\(pcID)": deviceKey,
            "example.realminute.shell|connection.explicit_mode": Data(#"{"personalPC":{"pcID":"\#(pcID)"}}"#.utf8)
        ]
        let reconnect = FakeReconnect()
        let service = PersonalPCServiceImpl(transport: reconnect)
        let trust = service.independentTrust
        check(trust == PinnedPCTrust(pcID: pcID, host: "192.168.10.5", port: 8443, pcPin: pcPin, deviceID: deviceID,
                                     accountScope: accountScope, trustedAt: 1_790_000_000, revoked: false,
                                     independent: true), "stored pairing is read")
        check(service.explicitMode == .personalPC(pcID: pcID), "stored connection mode is read")
        let state = service.openPersonalPC()
        check(state == .connected(pcID: pcID, accountScope: accountScope)
            && reconnect.seenKey == deviceKey && reconnect.seenTrust?.deviceID == deviceID,
              "stored device key reconnects without pairing again")

        check(AppScope.pcVaultScope(accountScope) == vaultScope, "vault scope of the account is unchanged")
        let folder = support.appendingPathComponent("Recordings/\(vaultScope)")
        try manager.createDirectory(at: folder, withIntermediateDirectories: true)
        let audio = Data((0..<48_000).map { UInt8(truncatingIfNeeded: $0 &* 31) })
        for name in [freshClip, startedClip, loneClip] { try audio.write(to: folder.appendingPathComponent(name)) }
        for (name, json) in [(freshClip, freshSidecar), (startedClip, startedSidecar)] {
            let url = folder.appendingPathComponent(name).deletingPathExtension().appendingPathExtension("upload")
            try Data(json.utf8).write(to: url)
        }

        let vault = try Vault(scope: AppScope.pcVaultScope(trust?.accountScope ?? ""))
        let clips = Dictionary(uniqueKeysWithValues: try vault.clips().map { ($0.url.lastPathComponent, $0) })
        check(Set(clips.keys) == [freshClip, startedClip, loneClip] && clips.values.allSatisfy { !$0.sent },
              "stored recordings are found unsent")
        guard let fresh = clips[freshClip], let started = clips[startedClip], let lone = clips[loneClip] else {
            exit(1)
        }
        check(fresh.partial && !started.partial, ".part is partial and .ready is complete")
        check(!lone.hasUploadSidecar && lone.rate == 48_000 && lone.key == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
              "a recording without a sidecar keeps its upload key")
        check(UploadSidecar.recordingKey(from: fresh.key) == "11111111222233334444555555555555",
              "recording key of a clip is unchanged")

        for (clip, json) in [(fresh, freshSidecar), (started, startedSidecar)] {
            guard let sidecar = UploadSidecar.load(for: clip.url) else {
                check(false, "stored sidecar loads: \(clip.url.pathExtension)")
                continue
            }
            let written = try JSONSerialization.jsonObject(with: JSONEncoder().encode(sidecar)) as! NSDictionary
            let stored = try JSONSerialization.jsonObject(with: Data(json.utf8)) as! NSDictionary
            check(written == stored, "stored sidecar round-trips: \(clip.url.pathExtension)")
        }

        guard let permit = try? service.permit(for: accountScope) else {
            check(false, "a reconnected app may upload")
            exit(1)
        }
        let header = SegmentMath.wavHeader()
        let expected = [header + audio.prefix(32_000), audio.suffix(16_000)]
        for (clip, held, sent) in [(fresh, [Int: Data](), [0, 1]), (started, [0: expected[0]], [1])] {
            guard let sidecar = UploadSidecar.load(for: clip.url) else { continue }
            let transport = FakeUpload(sessionID: "synthetic-meeting", held: held)
            let last = upload(clip, sidecar, transport, permit)
            let label = clip.url.pathExtension
            check(last == .completed(sessionID: "synthetic-meeting") && transport.stoppedTotal == 2,
                  "stored \(label) recording uploads to the end")
            check(transport.keys == [sidecar.recordingKey] && transport.pcIDs == [pcID]
                && transport.startedAt == sidecar.startedAt && transport.startFields == (sidecar.startFields ?? [:]),
                  "stored \(label) recording keeps its identity")
            check(transport.sentSeqs == sent && transport.chunks == [0: expected[0], 1: expected[1]],
                  "stored \(label) recording sends the missing audio only")
            check(UploadSidecar.load(for: clip.url)?.stopped == true, "stored \(label) recording is marked stopped")
        }

        try printCurrentBlockedReasons(folder: folder, audio: audio)
        try checkFinishingAndOldPC(folder: folder, audio: audio, permit: permit)
        try checkPairingAgain(service, reconnect, folder: folder, audio: audio)
        check((try? vault.clips())?.filter { (try? Data(contentsOf: $0.url)) == audio }.count == 10,
              "no stored audio is removed or rewritten")
        try checkRefusedStarts(folder: folder, audio: audio)
        print("failures: \(failures)")
        exit(failures == 0 ? 0 : 1)
    }

    private static func midUpload(_ name: String, folder: URL, audio: Data) throws -> (Clip, UploadSidecar) {
        let url = folder.appendingPathComponent(name)
        try audio.write(to: url)
        let clip = Clip(url)!
        let sidecar = UploadSidecar(
            pcID: pcID, accountScope: accountScope, recordingKey: UploadSidecar.recordingKey(from: clip.key),
            sessionID: "synthetic-meeting", startedAt: "2026-12-05T01:00:00Z", confirmedSeq: -1, stopped: false,
            blockedReason: nil, startFields: ["title": "Synthetic"]
        )
        try sidecar.save(for: url)
        return (clip, sidecar)
    }

    private static func checkFinishingAndOldPC(folder: URL, audio: Data, permit: PCPermit) throws {
        let (finishing, stored) = try midUpload("2026-12-05_16000_10000000-0000-0000-0000-000000000000.part",
                                                folder: folder, audio: audio)
        var url = finishing.url
        for suffix in ["ready", "done"] {
            let next = url.deletingPathExtension().appendingPathExtension(suffix)
            try FileManager.default.moveItem(at: url, to: next)
            UploadSidecar.relocate(from: url, to: next)
            url = next
            check(keeps(url, stored), "upload record survives the recording becoming .\(suffix)")
        }

        let (old, sidecar) = try midUpload("2026-12-05_16000_20000000-0000-0000-0000-000000000000.ready",
                                           folder: folder, audio: audio)
        let transport = FakeUpload(sessionID: "synthetic-meeting")
        transport.startFailure = .legacyPC
        let last = upload(old, sidecar, transport, permit)
        check(last == .legacyPC && keeps(old.url, sidecar), "upload record survives an older PC")
    }

    private static func checkPairingAgain(_ service: PersonalPCServiceImpl, _ reconnect: FakeReconnect,
                                  folder: URL, audio: Data) throws {
        let (clip, sidecar) = try midUpload("2026-12-05_16000_30000000-0000-0000-0000-000000000000.ready",
                                            folder: folder, audio: audio)
        let before = contentsOrEmpty(folder)

        reconnect.failure = .pcSleeping  // the goodbye sent on disconnect must not reach a network
        service.disconnectPersonalPC()
        check(contentsOrEmpty(folder) == before, "disconnecting keeps every recording and upload record")

        let expires = Int(Date().timeIntervalSince1970) + 300
        try service.pairPersonalPC(
            "RM2|192.168.10.5|8443|\(pcPin)|\(String(repeating: "C", count: 32))|\(expires)")
        check(contentsOrEmpty(folder) == before && service.independentTrust?.deviceID != deviceID,
              "pairing again keeps every recording and upload record")

        let transport = FakeUpload(sessionID: "another-meeting")
        let last = upload(clip, sidecar, transport, try service.permit(for: accountScope))
        check((try? Data(contentsOf: clip.url)) == audio && keeps(clip.url, sidecar) && transport.sentSeqs.isEmpty,
              "a different meeting on the PC costs neither the audio nor the upload record")
        if case let .blocked(reason, _) = last {
            print("NOW different meeting after pairing again: blocked = \(reason), "
                + "saved blockedReason = \(UploadSidecar.load(for: clip.url)?.blockedReason ?? "none")")
        } else {
            print("NOW different meeting after pairing again: \(String(describing: last))")
        }
    }

    private static func checkRefusedStarts(folder: URL, audio: Data) throws {
        let refusals: [SegmentTransportError] = [.trashed, .pcOnlyExcluded, .sessionCompleted, .chunkConflict,
                                                 .audioDamaged]
        for (index, refusal) in refusals.enumerated() {
            let (clip, sidecar) = try midUpload(
                "2026-12-06_16000_40000000-0000-0000-0000-00000000000\(index).ready", folder: folder, audio: audio)
            let transport = FakeUpload(sessionID: "synthetic-meeting")
            transport.startFailure = refusal
            let last = upload(clip, sidecar, transport, PCPermit(accountScope: accountScope))
            var answered = false
            if case .blocked = last { answered = true }
            check(answered && (try? Data(contentsOf: clip.url)) == audio && keeps(clip.url, sidecar),
                  "audio and upload record survive the PC answering \(refusal)")
        }
    }

    static func printCurrentBlockedReasons(folder: URL, audio: Data) throws {
        let cases: [(String, PersonalPCError)] = [
            ("identity check failed", .identityUnverified),
            ("401 other than revoked while connecting", .sessionExpired),
            ("PC says revoked", .refusedAsRevoked),
            ("PC not reachable", .pcSleeping)
        ]
        for (index, (name, failure)) in cases.enumerated() {
            let url = folder.appendingPathComponent("2026-12-04_16000_00000000-0000-0000-0000-00000000000\(index).ready")
            try audio.write(to: url)
            let store = InMemoryTrustStore()
            let trust = try JSONDecoder().decode(PinnedPCTrust.self, from: Data(trustJSON.utf8))
            try store.saveTrust(trust)
            try store.saveDeviceKey(deviceKey, pcID: pcID)
            try store.saveExplicitMode(.personalPC(pcID: pcID))
            let reconnect = FakeReconnect()
            reconnect.failure = failure
            let clip = Clip(url)!
            let sidecar = UploadSidecar(
                pcID: pcID, accountScope: accountScope, recordingKey: UploadSidecar.recordingKey(from: clip.key),
                sessionID: "synthetic-meeting", startedAt: "2026-12-04T01:00:00Z", confirmedSeq: -1, stopped: false,
                blockedReason: nil, startFields: ["title": "Synthetic"]
            )
            try sidecar.save(for: url)
            _ = upload(clip, sidecar, PersonalPCServiceImpl(store: store, transport: reconnect),
                       PCPermit(accountScope: accountScope))
            check(keeps(url, sidecar), "upload record survives: \(name)")
            check(try store.loadTrust() == trust && store.loadDeviceKey(pcID: pcID) == deviceKey,
                  "pairing and device key survive: \(name)")
            let saved = UploadSidecar.load(for: url)?.blockedReason
            print("NOW \(name): saved blockedReason = \(saved ?? "none (retries)")")
            if failure == .pcSleeping {
                check(saved == nil, "a sleeping PC never blocks the recording for good")
            }
            _ = PersonalPCServiceImpl(store: store, transport: reconnect).openPersonalPC()
            check(try store.loadTrust()?.deviceID == deviceID && store.loadDeviceKey(pcID: pcID) == deviceKey,
                  "pairing and device key survive opening the app: \(name)")
        }
    }
}
