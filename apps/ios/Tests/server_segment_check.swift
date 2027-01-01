import CryptoKit
import Foundation

final class TrustAnyLocalCertDelegate: NSObject, URLSessionDelegate, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession,
        didReceive challenge: URLAuthenticationChallenge,
        completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
    ) {
        if let trust = challenge.protectionSpace.serverTrust {
            completionHandler(.useCredential, URLCredential(trust: trust))
        } else {
            completionHandler(.performDefaultHandling, nil)
        }
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

func assertTrue(_ condition: Bool, _ message: String) {
    if !condition {
        fputs("FAIL: \(message)\n", stderr)
        exit(1)
    }
}

@main
enum ServerSegmentCheckMain {
    static func main() throws {
let args = CommandLine.arguments
guard args.count == 4 || args.count == 6 else {
    fputs("usage: server_segment_check <https-origin> <principal-hex> <cookie-name=value> [<same-account-relogin-cookie> <other-account-cookie>]\n", stderr)
    exit(2)
}

let originStr = args[1]
let principal = args[2]
guard let origin = AllowedOrigin.parse(originStr) else {
    fputs("invalid origin: \(originStr)\n", stderr)
    exit(2)
}
guard let scope = AccountScopeBinding.derive(origin: origin, principal: principal) else {
    fputs("failed to derive account scope\n", stderr)
    exit(2)
}

func makeCookie(_ pair: String) -> HTTPCookie {
    let parts = pair.split(separator: "=", maxSplits: 1).map(String.init)
    guard parts.count == 2, let cookie = HTTPCookie(properties: [
        .domain: origin.host,
        .path: "/",
        .name: parts[0],
        .value: parts[1],
        .secure: "TRUE"
    ]) else {
        fputs("invalid cookie pair\n", stderr)
        exit(2)
    }
    return cookie
}

var authCookie = makeCookie(args[3])

assertTrue(["rm_device", "__Host-rm_device"].allSatisfy { CookieMatcher.survivesLogout(name: $0) },
           "sign-out drops the device cookie")
assertTrue(!["rm_session", "__Host-rm_session", "_oauth2_proxy"].contains { CookieMatcher.survivesLogout(name: $0) },
           "sign-out keeps a session cookie")

let delegate = TrustAnyLocalCertDelegate()
let transport = ServerSegmentTransport(
    origin: origin,
    cookieProvider: { target, path in
        CookieMatcher.matches(domain: authCookie.domain, path: authCookie.path, origin: target, requestPath: path)
            ? [authCookie] : []
    },
    sessionDelegate: delegate
)

let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("rm-srv-seg-\(UUID().uuidString)")
try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: tmp) }

let serverPCID = ServerSegmentTransport.pcID(for: origin)
assertTrue(ServerSegmentTransport.isServerPCID(serverPCID), "server pcID prefix missing")
assertTrue(!ServerSegmentTransport.isServerPCID("abc123"), "personal pcID misclassified as server")

let totalBytes = 3 * SegmentConstants.bytesPerSecond + 16000
var pcm = Data(capacity: totalBytes)
for i in 0..<(totalBytes / 2) {
    let s = Int16(truncatingIfNeeded: (i * 37) % 16000 - 8000)
    var le = s.littleEndian
    withUnsafeBytes(of: &le) { pcm.append(contentsOf: $0) }
}
let clipKey = UUID().uuidString.lowercased()
let recKey = UploadSidecar.recordingKey(from: clipKey)
let clipURL = tmp.appendingPathComponent("2026-12-23_\(clipKey)_16000.ready")
try pcm.write(to: clipURL)

let sidecar = UploadSidecar(
    pcID: serverPCID,
    accountScope: scope,
    recordingKey: recKey,
    sessionID: nil,
    startedAt: "2026-12-23T03:00:00Z",
    confirmedSeq: -1,
    stopped: false,
    blockedReason: nil
)
try sidecar.save(for: clipURL)

let permit = PCPermit(accountScope: scope)
let done = DispatchSemaphore(value: 0)
var completedSID: String?
var completedURL: URL?
var statuses: [SegmentUploadStatus] = []

let uploader = SegmentUploader(
    clipURL: clipURL,
    meetingDate: "2026-12-23",
    sampleRate: 16000,
    sidecar: sidecar,
    transport: transport,
    permitProvider: { permit },
    activeWriter: nil,
    finalized: true,
    isPartial: false,
    onStatus: { status in
        statuses.append(status)
        if case .completed(let sid) = status {
            completedSID = sid
        }
        if case .blocked = status {
            done.signal()
        }
    },
    onComplete: { url, _ in
        completedURL = url
        done.signal()
    }
)
uploader.start()
assertTrue(done.wait(timeout: .now() + 20) == .success, "upload timed out; statuses=\(statuses)")
assertTrue(completedSID != nil, "upload did not complete; statuses=\(statuses)")
assertTrue(completedURL == clipURL, "unexpected completed URL")

let savedSidecar = UploadSidecar.load(for: clipURL)
assertTrue(savedSidecar?.stopped == true, "sidecar not marked stopped")
assertTrue(savedSidecar?.sessionID == completedSID, "sidecar sessionID mismatch")
assertTrue(savedSidecar?.confirmedSeq == 3, "expected confirmedSeq=3, got \(String(describing: savedSidecar?.confirmedSeq))")

let replay = try transport.segmentStart(
    accountScope: scope,
    expectedPCID: serverPCID,
    recordingKey: recKey,
    startedAt: "2026-12-23T03:00:00Z",
    meetingDate: "2026-12-23",
    permit: permit
)
assertTrue(replay.sessionID == completedSID, "idempotent start returned different sessionID")

let wrongScope = String(repeating: "a", count: 64)
let wrongPermit = PCPermit(accountScope: wrongScope)
var mismatchCaught = false
do {
    _ = try transport.segmentStart(
        accountScope: wrongScope,
        expectedPCID: serverPCID,
        recordingKey: UploadSidecar.recordingKey(from: UUID().uuidString.lowercased()),
        startedAt: "2026-12-23T03:00:00Z",
        meetingDate: "2026-12-23",
        permit: wrongPermit
    )
} catch SegmentTransportError.accountMismatch {
    mismatchCaught = true
}
assertTrue(mismatchCaught, "wrong account scope was not rejected")

var pcidMismatchCaught = false
do {
    _ = try transport.segmentStart(
        accountScope: scope,
        expectedPCID: "personal-pc-id-1234",
        recordingKey: recKey,
        startedAt: "2026-12-23T03:00:00Z",
        meetingDate: "2026-12-23",
        permit: permit
    )
} catch SegmentTransportError.accountMismatch {
    pcidMismatchCaught = true
}
assertTrue(pcidMismatchCaught, "mismatched pcID was not rejected")

if args.count == 6 {
    func startNewRecording() throws -> SegmentStartResult {
        try transport.segmentStart(
            accountScope: scope,
            expectedPCID: serverPCID,
            recordingKey: UploadSidecar.recordingKey(from: UUID().uuidString.lowercased()),
            startedAt: "2026-12-23T04:00:00Z",
            meetingDate: "2026-12-23",
            permit: permit
        )
    }

    authCookie = makeCookie(args[4])
    assertTrue(try startNewRecording().sessionID != completedSID, "upload after signing in again failed")

    authCookie = makeCookie(args[5])
    var otherAccountRefused = false
    do {
        _ = try startNewRecording()
    } catch SegmentTransportError.accountMismatch {
        otherAccountRefused = true
    }
    assertTrue(otherAccountRefused, "another account's sign-in was used for this recording")
}

authCookie = makeCookie(args[3])
let cancelledKey = UUID().uuidString.lowercased()
let cancelledURL = tmp.appendingPathComponent("2026-12-23_\(cancelledKey)_16000.ready")
try pcm.write(to: cancelledURL)
var cancelled = sidecar
cancelled.recordingKey = UploadSidecar.recordingKey(from: cancelledKey)
cancelled.startedAt = "2026-12-23T05:00:00Z"
try cancelled.save(for: cancelledURL)
let trashed = DispatchSemaphore(value: 0)
var cancelledStatuses: [SegmentUploadStatus] = []
let cancelling = SegmentUploader(
    clipURL: cancelledURL, meetingDate: "2026-12-23", sampleRate: 16000, sidecar: cancelled, transport: transport,
    permitProvider: { permit }, finalized: true, isPartial: false,
    onStatus: { cancelledStatuses.append($0) },
    onComplete: { _, _ in trashed.signal() }
)
cancelling.requestDiscard()
cancelling.start()
assertTrue(trashed.wait(timeout: .now() + 20) == .success, "cancel timed out; statuses=\(cancelledStatuses)")
assertTrue(cancelledStatuses.last == .discarded, "not moved to the trash; statuses=\(cancelledStatuses)")
let cancelledSID = UploadSidecar.load(for: cancelledURL)!.sessionID!

permit.invalidate()
var invalidatedCaught = false
do {
    _ = try transport.segmentStart(
        accountScope: scope,
        expectedPCID: serverPCID,
        recordingKey: recKey,
        startedAt: "2026-12-23T03:00:00Z",
        meetingDate: "2026-12-23",
        permit: permit
    )
} catch SegmentTransportError.accountMismatch {
    invalidatedCaught = true
}
assertTrue(invalidatedCaught, "invalidated permit was not rejected")

let pcmSha = SegmentMath.sha256Hex(pcm)
print("OK trashed=\(cancelledSID) sid=\(completedSID!) bytes=\(pcm.count) pcm_sha256=\(pcmSha)")
    }
}
