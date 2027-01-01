import Foundation

final class ServerSegmentTransport: SegmentUploadTransport {
    static let pcIDPrefix = UploadSidecar.serverPrefix

    static func pcID(for origin: AllowedOrigin) -> String {
        pcIDPrefix + origin.urlString
    }

    static func isServerPCID(_ pcID: String) -> Bool {
        pcID.hasPrefix(pcIDPrefix)
    }

    typealias CookieProvider = (AllowedOrigin, String) -> [HTTPCookie]

    private let origin: AllowedOrigin
    private let cookieProvider: CookieProvider
    private let sessionDelegate: URLSessionDelegate
    private let requestTimeout: TimeInterval
    private let lock = NSLock()
    private var cachedPrincipal: String?
    private var csrfToken: String?

    init(
        origin: AllowedOrigin,
        cookieProvider: @escaping CookieProvider,
        sessionDelegate: URLSessionDelegate? = nil,
        requestTimeout: TimeInterval = 30
    ) {
        self.origin = origin
        self.cookieProvider = cookieProvider
        self.sessionDelegate = sessionDelegate ?? RedirectBlocker()
        self.requestTimeout = requestTimeout
    }

    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        permit: PCPermit
    ) throws -> SegmentStartResult {
        try segmentStart(accountScope: accountScope, expectedPCID: expectedPCID, recordingKey: recordingKey,
                         startedAt: startedAt, meetingDate: meetingDate, startFields: [:], permit: permit)
    }

    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        startFields: [String: String],
        permit: PCPermit
    ) throws -> SegmentStartResult {
        try verifyTarget(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        let principal = try resolvePrincipal(accountScope: accountScope, permit: permit)
        var body: [String: Any] = [
            "device_recording_key": recordingKey,
            "device_principal": principal,
            "mime_type": "audio/wav",
            "recording_started_at": startedAt,
            "meeting_date": meetingDate,
            "time_zone": TimeZone.current.identifier
        ]
        body.merge(startFields) { _, chosen in chosen }
        let payload = try JSONSerialization.data(withJSONObject: body)
        let (status, data) = try perform(
            method: "POST",
            path: "/api/meetings/start",
            query: nil,
            body: payload,
            contentType: "application/json",
            permit: permit
        )
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if status == 200, let sid = json?["session_id"] as? String, !sid.isEmpty {
            return SegmentStartResult(sessionID: sid)
        }
        throw mapError(status: status, json: json, isStart: true)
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
        try verifyTarget(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        var cursor = payload.startIndex
        var lastMissing: [Int] = []
        for (idx, size) in sizes.enumerated() {
            guard size > 0, cursor + size <= payload.endIndex else {
                throw SegmentTransportError.transient("invalid_chunk_slice")
            }
            let slice = payload.subdata(in: cursor..<(cursor + size))
            cursor += size
            let seq = firstSeq + idx
            let query = [
                URLQueryItem(name: "session_id", value: sessionID),
                URLQueryItem(name: "seq", value: String(seq))
            ]
            let (status, data) = try perform(
                method: "POST",
                path: "/api/meetings/chunk",
                query: query,
                body: slice,
                contentType: "application/octet-stream",
                permit: permit
            )
            let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
            if status == 200 {
                if let missing = json?["missing"] as? [Int] {
                    lastMissing = missing
                }
                continue
            }
            throw mapError(status: status, json: json, isStart: false)
        }
        return SegmentChunksResult(missing: lastMissing)
    }

    func segmentReceipts(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        permit: PCPermit
    ) throws -> SegmentReceiptsResult {
        try verifyTarget(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        let query = [
            URLQueryItem(name: "id", value: sessionID),
            URLQueryItem(name: "device_receipts", value: "1"),
            URLQueryItem(name: "verify", value: "1")
        ]
        let (status, data) = try perform(
            method: "GET",
            path: "/api/meetings/session",
            query: query,
            body: nil,
            contentType: nil,
            permit: permit
        )
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        if status == 200, let json {
            var parsed = [Int: SegmentChunkReceipt]()
            if let raw = json["receipts"] as? [String: Any] {
                for (key, value) in raw {
                    guard let seq = Int(key),
                          let entry = value as? [String: Any],
                          let len = entry["len"] as? Int,
                          let sha = entry["sha"] as? String else {
                        continue
                    }
                    parsed[seq] = SegmentChunkReceipt(len: len, sha: sha)
                }
            }
            let complete = (json["complete"] as? Bool) ?? false
            let state = (json["status"] as? String) ?? ""
            return SegmentReceiptsResult(receipts: parsed, complete: complete, status: state)
        }
        throw mapError(status: status, json: json, isStart: false)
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
        try verifyTarget(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        var body: [String: Any] = [
            "session_id": sessionID,
            "chunk_total": chunkTotal,
            "duration_seconds": durationSeconds
        ]
        if interrupted { body["interrupted"] = true }
        let payload = try JSONSerialization.data(withJSONObject: body)
        let (status, data) = try perform(
            method: "POST",
            path: "/api/meetings/stop",
            query: nil,
            body: payload,
            contentType: "application/json",
            permit: permit
        )
        if status == 200 {
            return
        }
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        throw mapError(status: status, json: json, isStart: false)
    }

    func segmentDiscard(accountScope: String, expectedPCID: String, sessionID: String, permit: PCPermit) throws -> Bool {
        try verifyTarget(accountScope: accountScope, expectedPCID: expectedPCID, permit: permit)
        let payload = try JSONSerialization.data(withJSONObject: ["session_id": sessionID])
        let (status, data) = try perform(
            method: "POST",
            path: "/api/meetings/discard",
            query: nil,
            body: payload,
            contentType: "application/json",
            permit: permit
        )
        if status == 200 {
            return true
        }
        if status == 404 || status == 409 {
            return false
        }
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        throw mapError(status: status, json: json, isStart: false)
    }

    private func verifyTarget(accountScope: String, expectedPCID: String, permit: PCPermit) throws {
        guard permit.isValid, permit.accountScope == accountScope else {
            throw SegmentTransportError.accountMismatch
        }
        guard expectedPCID == Self.pcID(for: origin) else {
            throw SegmentTransportError.accountMismatch
        }
    }

    private func resolvePrincipal(accountScope: String, permit: PCPermit) throws -> String {
        lock.lock()
        let cached = cachedPrincipal
        lock.unlock()
        if let cached,
           AccountScopeBinding.derive(origin: origin, principal: cached) == accountScope {
            return cached
        }
        let (status, data) = try perform(
            method: "GET",
            path: "/api/meetings/device-profile",
            query: nil,
            body: nil,
            contentType: nil,
            permit: permit
        )
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        guard status == 200, let principal = json?["principal"] as? String else {
            throw mapError(status: status, json: json, isStart: true)
        }
        guard AccountScopeBinding.derive(origin: origin, principal: principal) == accountScope else {
            lock.lock()
            cachedPrincipal = nil
            lock.unlock()
            throw SegmentTransportError.accountMismatch
        }
        lock.lock()
        cachedPrincipal = principal
        lock.unlock()
        return principal
    }

    private func mapError(status: Int, json: [String: Any]?, isStart: Bool) -> SegmentTransportError {
        let block = (json?["block"] as? String) ?? ""
        if isStart, ["no-meeting", "not-portal", "ended", "sealed", "backup-taken", "invalid-backup"].contains(block) {
            return .backupRefused
        }
        switch status {
        case 300..<400, 401:
            return .sessionExpired
        case 403, 407:
            if block == "device-account" {
                return .accountMismatch
            }
            if block == "csrf-stale" {
                return .transient(block)
            }
            return .revoked
        case 404:
            return isStart ? .legacyPC : .transient("not_found")
        case 410:
            return .trashed
        case 409:
            switch block {
            case "chunk-conflict":
                return .chunkConflict
            case "audio-damaged":
                return .audioDamaged
            case "session-completed":
                return .sessionCompleted
            case "chunk-gap":
                let missing = (json?["missing"] as? [Int]) ?? []
                return .chunkGap(missing: missing)
            default:
                return .transient(block.isEmpty ? "conflict" : block)
            }
        default:
            return .transient("http_\(status)")
        }
    }

    private static func isStaleCSRF(status: Int, data: Data) -> Bool {
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        return status == 403 && json?["block"] as? String == "csrf-stale"
    }

    private func renewCSRFToken(permit: PCPermit) throws {
        let (status, data) = try send(
            method: "GET",
            path: "/auth/session",
            query: nil,
            body: nil,
            contentType: nil,
            permit: permit
        )
        let json = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
        guard status == 200, let token = json?["csrf"] as? String else {
            throw mapError(status: status, json: json, isStart: false)
        }
        lock.lock()
        cachedPrincipal = nil
        lock.unlock()
        _ = try resolvePrincipal(accountScope: permit.accountScope, permit: permit)
        lock.lock()
        csrfToken = token
        lock.unlock()
    }

    private func perform(
        method: String,
        path: String,
        query: [URLQueryItem]?,
        body: Data?,
        contentType: String?,
        permit: PCPermit
    ) throws -> (Int, Data) {
        func attempt() throws -> (Int, Data) {
            try send(method: method, path: path, query: query, body: body, contentType: contentType, permit: permit)
        }
        let (status, data) = try attempt()
        guard Self.isStaleCSRF(status: status, data: data) else { return (status, data) }
        try renewCSRFToken(permit: permit)
        return try attempt()
    }

    private func send(
        method: String,
        path: String,
        query: [URLQueryItem]?,
        body: Data?,
        contentType: String?,
        permit: PCPermit
    ) throws -> (Int, Data) {
        var components = URLComponents(string: origin.urlString + path)
        if let query, !query.isEmpty {
            components?.queryItems = query
        }
        guard let url = components?.url, origin.matches(url: url) else {
            throw SegmentTransportError.transient("invalid_url")
        }
        var request = URLRequest(url: url)
        request.httpMethod = method
        request.timeoutInterval = requestTimeout
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue("XMLHttpRequest", forHTTPHeaderField: "X-Requested-With")
        request.setValue(origin.urlString, forHTTPHeaderField: "Origin")
        if let contentType {
            request.setValue(contentType, forHTTPHeaderField: "Content-Type")
        }
        lock.lock()
        let token = csrfToken
        lock.unlock()
        if method != "GET", let token {
            request.setValue(token, forHTTPHeaderField: "X-CSRF-Token")
        }
        request.httpBody = body
        let cookies = cookieProvider(origin, path)
        if !cookies.isEmpty {
            let headers = HTTPCookie.requestHeaderFields(with: cookies)
            for (k, v) in headers {
                request.setValue(v, forHTTPHeaderField: k)
            }
        }

        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieAcceptPolicy = .never
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        let session = URLSession(configuration: config, delegate: sessionDelegate, delegateQueue: nil)
        defer { session.finishTasksAndInvalidate() }

        let semaphore = DispatchSemaphore(value: 0)
        var outStatus = 0
        var outData = Data()
        var outError: Error?
        var outURL: URL?

        let task = session.dataTask(with: request) { data, response, error in
            if let http = response as? HTTPURLResponse {
                outStatus = http.statusCode
                outURL = http.url
            }
            if let data {
                outData = data
            }
            outError = error
            semaphore.signal()
        }
        try permit.start(cancel: { task.cancel() }) {
            task.resume()
        }
        let waitResult = semaphore.wait(timeout: .now() + requestTimeout + 5)
        if waitResult == .timedOut {
            task.cancel()
            throw SegmentTransportError.transient("timeout")
        }
        if let outError {
            throw SegmentTransportError.transient(outError.localizedDescription)
        }
        if let outURL, !origin.matches(url: outURL) {
            throw SegmentTransportError.accountMismatch
        }
        return (outStatus, outData)
    }

    private final class RedirectBlocker: NSObject, URLSessionTaskDelegate {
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
}
