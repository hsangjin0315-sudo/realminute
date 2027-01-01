import Foundation

final class TrustLocalCertificate: NSObject, URLSessionDelegate, URLSessionTaskDelegate {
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

func expect(_ condition: Bool, _ message: String) {
    if !condition {
        fputs("FAIL: \(message)\n", stderr)
        exit(1)
    }
}

@main
enum SessionExpiryCheck {
    static func main() throws {
        checkAccountSync()
        checkStartFields()
        checkMicSilence()
        checkSignInPrompt()

        let args = CommandLine.arguments
        expect(args.count == 6, "usage: <origin> <principal> <cookie> <prepared-session-id> <redirecting-origin>")
        let origin = AllowedOrigin.parse(args[1])!
        let scope = AccountScopeBinding.derive(origin: origin, principal: args[2])!
        let valid = args[3].split(separator: "=", maxSplits: 1).map(String.init)
        let preparedID = args[4]
        var cookieValue = "expired-session"
        let cookies: ServerSegmentTransport.CookieProvider = { target, _ in
            [HTTPCookie(properties: [
                .domain: target.host, .path: "/", .name: valid[0], .value: cookieValue, .secure: "TRUE"
            ])!]
        }
        let transport = ServerSegmentTransport(
            origin: origin, cookieProvider: cookies, sessionDelegate: TrustLocalCertificate())

        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("rm-expiry-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: folder) }
        let clipKey = UUID().uuidString.lowercased()
        let clipURL = folder.appendingPathComponent("2026-12-23_\(clipKey)_16000.ready")
        try Data(repeating: 1, count: 2 * SegmentConstants.bytesPerSecond).write(to: clipURL)
        try UploadSidecar(
            pcID: ServerSegmentTransport.pcID(for: origin),
            accountScope: scope,
            recordingKey: UploadSidecar.recordingKey(from: clipKey),
            sessionID: nil,
            startedAt: "2026-12-23T03:00:00Z",
            confirmedSeq: -1,
            stopped: false,
            blockedReason: nil,
            startFields: ["prepared_session_id": preparedID, "speech_language": "ko"]
        ).save(for: clipURL)
        let reloaded = UploadSidecar.load(for: clipURL)!
        expect(reloaded.startFields?["prepared_session_id"] == preparedID, "start fields lost on reload")

        let permit = PCPermit(accountScope: scope)
        let askedToSignIn = DispatchSemaphore(value: 0)
        let completed = DispatchSemaphore(value: 0)
        var sessionID = ""
        var statuses: [SegmentUploadStatus] = []
        let uploader = SegmentUploader(
            clipURL: clipURL,
            meetingDate: "2026-12-23",
            sidecar: reloaded,
            transport: transport,
            permitProvider: { permit },
            finalized: true,
            onStatus: { status in
                statuses.append(status)
                if case .loginRequired = status { askedToSignIn.signal() }
                if case .completed(let sid) = status { sessionID = sid }
            },
            onComplete: { _, _ in completed.signal() }
        )
        uploader.start()
        expect(askedToSignIn.wait(timeout: .now() + 20) == .success, "no sign-in request; statuses=\(statuses)")

        cookieValue = valid[1]
        uploader.wake()
        expect(completed.wait(timeout: .now() + 20) == .success, "upload did not resume; statuses=\(statuses)")
        expect(sessionID == preparedID, "recording went to \(sessionID), not the prepared meeting \(preparedID)")

        let redirected = AllowedOrigin.parse(args[5])!
        let proxied = ServerSegmentTransport(
            origin: redirected, cookieProvider: cookies, sessionDelegate: TrustLocalCertificate())
        var redirectMeansSignIn = false
        do {
            _ = try proxied.segmentStart(
                accountScope: scope, expectedPCID: ServerSegmentTransport.pcID(for: redirected),
                recordingKey: UploadSidecar.recordingKey(from: clipKey), startedAt: "2026-12-23T03:00:00Z",
                meetingDate: "2026-12-23", permit: permit)
        } catch SegmentTransportError.sessionExpired {
            redirectMeansSignIn = true
        }
        expect(redirectMeansSignIn, "a redirect to the sign-in page was not treated as an expired login")
        print("OK resumed_into=\(sessionID)")
    }

    static func checkAccountSync() {
        func decide(_ status: Int?, recording: Bool, failure: LoadFailure? = nil,
                    derived: String? = nil) -> SyncAccountDecision {
            SyncAccountDecision.classify(currentScope: "a", isRecording: recording, httpStatus: status,
                                         loadFailure: failure, derivedScope: derived)
        }
        for status in [401, 302, 200] {
            expect(decide(status, recording: true) == .keepRecordingLoginExpired, "\(status) stopped a recording")
            expect(decide(status, recording: false) == .resetAndStop, "\(status) kept a signed-out account")
        }
        expect(decide(nil, recording: true, failure: .authRequired) == .keepRecordingLoginExpired, "auth challenge")
        expect(decide(403, recording: true) == .resetAndStop, "a refusal must still stop")
        expect(decide(200, recording: true, derived: "b") == .bindNew, "another account must rebind")
        expect(decide(200, recording: true, derived: "a") == .keepActive, "same account")
    }

    static func checkSignInPrompt() {
        var prompt = SignInPrompt()
        expect(!prompt.recordingStopped(), "asked to sign in while signed in")
        expect(!prompt.expired(isRecording: true, askedByUser: true), "offered to leave the page mid-recording")
        expect(prompt.recordingStopped(), "no way to sign in after the recording")
        expect(!prompt.expired(isRecording: false, askedByUser: false), "upload retries repeat the prompt")
        expect(prompt.expired(isRecording: false, askedByUser: true), "returning to the app did not offer sign-in")
        prompt.signedIn()
        expect(prompt.expired(isRecording: false, askedByUser: false), "first upload refusal did not offer sign-in")
    }

    static func checkMicSilence() {
        func silent(_ peak: Float, seconds: Int, after watch: inout MicSilence) -> Bool {
            for _ in 0..<seconds { watch.feed([Float](repeating: -peak, count: 8_000), rate: 8_000) }
            return watch.silent
        }
        var zero = MicSilence()
        expect(!silent(0, seconds: 4, after: &zero), "digital silence warned early")
        expect(silent(0, seconds: 1, after: &zero), "digital silence not warned at 5s")
        expect(!silent(0.01, seconds: 1, after: &zero), "sound did not clear the warning")
        var quiet = MicSilence()
        expect(!silent(1e-4, seconds: 19, after: &quiet), "-80 dB warned early")
        expect(silent(1e-4, seconds: 1, after: &quiet), "-80 dB not warned at 20s")
        var faint = MicSilence()
        expect(!silent(2e-4, seconds: 60, after: &faint), "sound above -80 dB warned")
    }

    static func checkStartFields() {
        let request = BridgeRequest.parse([
            "id": "1", "action": "startRecording",
            "startFields": ["prepared_session_id": "m1", "audience": "internal", "owner": "x", "time_zone": 9]
        ] as [String: Any])
        expect(request?.action == .startRecording(["prepared_session_id": "m1", "audience": "internal"]),
               "start fields not filtered")
        expect(BridgeRequest.parse(["id": "2", "action": "startRecording"])?.action == .startRecording([:]),
               "old web page")
    }
}
