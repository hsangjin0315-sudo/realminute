import CryptoKit
import Foundation

struct AllowedOrigin: Equatable {
    let scheme: String
    let host: String
    let port: Int

    var urlString: String {
        port == 443 ? "\(scheme)://\(host)" : "\(scheme)://\(host):\(port)"
    }

    var url: URL? {
        URL(string: urlString + "/")
    }

    static func parse(_ raw: String) -> AllowedOrigin? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "https",
              let host = components.host?.lowercased(),
              !host.isEmpty,
              components.user == nil,
              components.password == nil,
              components.query == nil,
              components.fragment == nil,
              components.path.isEmpty || components.path == "/" else {
            return nil
        }
        let port = components.port ?? 443
        guard (1...65535).contains(port) else { return nil }
        return AllowedOrigin(scheme: scheme, host: host, port: port)
    }

    func matches(url: URL?) -> Bool {
        guard let url = url,
              let scheme = url.scheme?.lowercased(),
              scheme == self.scheme,
              let host = url.host?.lowercased(),
              host == self.host else {
            return false
        }
        let port = url.port ?? 443
        return port == self.port
    }

    func matches(scheme: String, host: String, port: Int) -> Bool {
        let normalizedPort = port == 0 ? 443 : port
        return scheme.lowercased() == self.scheme
            && host.lowercased() == self.host
            && normalizedPort == self.port
    }
}

enum AccountScopeBinding {
    private static let emptySHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

    static func derive(origin: AllowedOrigin, principal: String) -> String? {
        let trimmed = principal.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard trimmed.utf8.count == 64,
              trimmed.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }),
              trimmed != emptySHA256 else {
            return nil
        }
        let material = Data("realminute-vault-v1\0\(origin.urlString)\0\(trimmed)".utf8)
        return SHA256.hash(data: material).map { String(format: "%02x", $0) }.joined()
    }
}

enum BridgeAction: Equatable {
    case getCapabilities
    case syncAccount
    case clearAccount
    case startRecording([String: String], withSystemAudio: Bool = false)
    case stopRecording
    case claimRecording(String)
    case setSystemAudio(Bool)
    case getRecordingState
    case discardRecording
    case listRecordings
    case exportRecording(String)
    case logout
    case openServerSettings
    case requestNotifications
    case showNotification(title: String, body: String, tag: String, sessionId: String? = nil, principal: String? = nil)
}

enum NotificationDestination {
    static func valid(_ id: String) -> Bool {
        id.range(of: #"\A[\p{L}\p{N}_][\p{L}\p{N}_.-]{0,127}\z"#, options: .regularExpression) != nil
    }
}

struct BridgeRequest: Equatable {
    let id: String
    let action: BridgeAction

    static func parse(_ body: Any) -> BridgeRequest? {
        guard let dict = body as? [String: Any],
              let id = dict["id"] as? String,
              !id.isEmpty, id.utf8.count <= 64,
              let name = dict["action"] as? String else {
            return nil
        }
        switch name {
        case "getCapabilities":
            return BridgeRequest(id: id, action: .getCapabilities)
        case "syncAccount":
            guard dict["scope"] == nil else { return nil }
            return BridgeRequest(id: id, action: .syncAccount)
        case "clearAccount":
            return BridgeRequest(id: id, action: .clearAccount)
        case "startRecording":
            return BridgeRequest(id: id, action: .startRecording(
                RecordingStartFields.parse(dict["startFields"]),
                withSystemAudio: dict["withSystemAudio"] as? Bool == true))
        case "claimRecording":
            guard let key = dict["key"] as? String, key.utf8.count == 32,
                  key.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else {
                return nil
            }
            return BridgeRequest(id: id, action: .claimRecording(key))
        case "setSystemAudio":
            guard let on = dict["on"] as? Bool else { return nil }
            return BridgeRequest(id: id, action: .setSystemAudio(on))
        case "stopRecording":
            return BridgeRequest(id: id, action: .stopRecording)
        case "getRecordingState":
            return BridgeRequest(id: id, action: .getRecordingState)
        case "discardRecording":
            return BridgeRequest(id: id, action: .discardRecording)
        case "listRecordings":
            return BridgeRequest(id: id, action: .listRecordings)
        case "exportRecording":
            guard let key = dict["key"] as? String,
                  let parsed = UUID(uuidString: key),
                  parsed.uuidString.lowercased() == key else {
                return nil
            }
            return BridgeRequest(id: id, action: .exportRecording(key))
        case "logout":
            return BridgeRequest(id: id, action: .logout)
        case "openServerSettings":
            return BridgeRequest(id: id, action: .openServerSettings)
        case "requestNotifications":
            return BridgeRequest(id: id, action: .requestNotifications)
        case "showNotification":
            guard let title = dict["title"] as? String, !title.isEmpty, title.utf8.count <= 200,
                  let body = dict["body"] as? String, body.utf8.count <= 500,
                  let tag = dict["tag"] as? String, !tag.isEmpty, tag.utf8.count <= 64,
                  tag.utf8.allSatisfy({ (48...57).contains($0) || (65...90).contains($0)
                      || (97...122).contains($0) || $0 == 45 || $0 == 58 || $0 == 95 }) else {
                return nil
            }
            let sid = dict["sessionId"] as? String
            let principal = dict["principal"] as? String
            if dict["sessionId"] != nil {
                guard let sid, NotificationDestination.valid(sid), principal != nil else { return nil }
            }
            return BridgeRequest(id: id, action: .showNotification(
                title: title, body: body, tag: tag, sessionId: sid, principal: principal))
        default:
            return nil
        }
    }
}

enum RecordingStartFields {
    private static let allowed: Set<String> = [
        "prepared_session_id", "speech_language", "audience", "meeting_date", "time_zone", "backup_of"
    ]

    static func parse(_ raw: Any?) -> [String: String] {
        guard let dict = raw as? [String: Any] else { return [:] }
        var fields = [String: String]()
        for (key, value) in dict where allowed.contains(key) {
            if let text = value as? String, !text.isEmpty, text.utf8.count <= 200 {
                fields[key] = text
            }
        }
        return fields
    }
}

struct RecordingHandoff {
    private(set) var pageGeneration = 0
    private var pageShowingRecording: Int?
    private var undeliveredResult: [String: Any]?

    mutating func pageReplaced() { pageGeneration += 1 }

    mutating func shownOnCurrentPage() { pageShowingRecording = pageGeneration }

    mutating func ended(_ result: [String: Any]) {
        undeliveredResult = pageShowingRecording == pageGeneration ? nil : result
        pageShowingRecording = nil
    }

    mutating func handOver(recording: [String: Any]?) -> [String: Any] {
        var payload: [String: Any] = ["ok": true, "active": recording != nil]
        if let recording {
            pageShowingRecording = pageGeneration
            payload.merge(recording) { own, _ in own }
        } else if let undeliveredResult {
            payload["finished"] = undeliveredResult
        }
        undeliveredResult = nil
        return payload
    }

    mutating func forget() {
        pageShowingRecording = nil
        undeliveredResult = nil
    }
}

enum NavigationDecision: Equatable {
    case allowWithBridge
    case allowWithoutBridge
    case openExternalHTTPS
    case cancel
}

enum NavigationPolicy {
    static func isWebLogout(target: URL?, method: String?, allowed: AllowedOrigin, isMainFrame: Bool) -> Bool {
        guard isMainFrame, let url = target, allowed.matches(url: url) else { return false }
        if url.path == "/cdn-cgi/access/logout" { return true }
        return url.path == "/logout" && method == "POST"
    }

    static func decide(target: URL?, allowed: AllowedOrigin, isMainFrame: Bool) -> NavigationDecision {
        guard let url = target, let scheme = url.scheme?.lowercased() else {
            return .cancel
        }
        if scheme != "https" {
            return .cancel
        }
        if allowed.matches(url: url) {
            return isMainFrame ? .allowWithBridge : .allowWithoutBridge
        }
        return .allowWithoutBridge
    }
}

enum LoadFailure: Equatable {
    case network
    case certificate
    case noResponse
    case authRequired
    case serverError(Int)

    static func classify(_ error: Error) -> LoadFailure? {
        let failure = error as NSError
        guard failure.domain == NSURLErrorDomain else { return nil }
        switch failure.code {
        case NSURLErrorCancelled:
            return nil
        case NSURLErrorTimedOut:
            return .noResponse
        case NSURLErrorSecureConnectionFailed,
             NSURLErrorServerCertificateHasBadDate,
             NSURLErrorServerCertificateUntrusted,
             NSURLErrorServerCertificateHasUnknownRoot,
             NSURLErrorServerCertificateNotYetValid:
            return .certificate
        case NSURLErrorUserAuthenticationRequired,
             NSURLErrorUserCancelledAuthentication,
             NSURLErrorClientCertificateRejected,
             NSURLErrorClientCertificateRequired:
            return .authRequired
        default:
            return .network
        }
    }

    static func classify(status: Int, mimeType: String?) -> LoadFailure? {
        switch status {
        case 401, 403, 407:
            return mimeType?.lowercased() == "text/html" ? nil : .authRequired
        case 404, 500...599:
            return .serverError(status)
        default:
            return nil
        }
    }

    var message: String {
        switch self {
        case .network:
            return "네트워크로 서버에 닿지 못했습니다. 인터넷 연결과 서버 주소를 확인하고 다시 시도하세요."
        case .certificate:
            return "서버의 보안 인증서를 확인하지 못해 연결을 중단했습니다. 주소가 맞는지 확인하고, 맞으면 운영자에게 알려 주세요."
        case .noResponse:
            return "서버가 제때 응답하지 않았습니다. 잠시 뒤 다시 시도하세요."
        case .authRequired:
            return "서버가 인증을 요구했지만 로그인 화면을 보내지 않았습니다. 주소가 맞는지 확인하고, 맞으면 운영자에게 알려 주세요."
        case .serverError(let status):
            return "서버가 오류로 응답했습니다(HTTP \(status)). 잠시 뒤 다시 시도하거나 주소를 확인하세요."
        }
    }
}

enum SyncAccountDecision: Equatable {
    case keepActive
    case keepActiveCertificateError
    case keepRecordingLoginExpired
    case resetAndStop
    case bindNew

    static func isLoginExpired(httpStatus: Int?, loadFailure: LoadFailure?) -> Bool {
        loadFailure == .authRequired
            || httpStatus.map { $0 == 200 || $0 == 401 || (300..<400).contains($0) } == true
    }

    static func classify(
        currentScope: String?,
        isRecording: Bool,
        httpStatus: Int?,
        loadFailure: LoadFailure?,
        derivedScope: String?
    ) -> SyncAccountDecision {
        if let derivedScope {
            if currentScope == derivedScope {
                return .keepActive
            }
            return .bindNew
        }
        let recordingForAccount = isRecording && currentScope != nil
        if isLoginExpired(httpStatus: httpStatus, loadFailure: loadFailure) {
            return recordingForAccount ? .keepRecordingLoginExpired : .resetAndStop
        }
        if let status = httpStatus, status == 403 || status == 407 {
            return .resetAndStop
        }
        if let loadFailure {
            switch loadFailure {
            case .authRequired:
                return .resetAndStop
            case .certificate:
                return recordingForAccount ? .keepActiveCertificateError : .resetAndStop
            case .network, .noResponse:
                return recordingForAccount ? .keepActive : .resetAndStop
            case .serverError(let code):
                return recordingForAccount && (code >= 500 || code == 429) ? .keepActive : .resetAndStop
            }
        }
        if let status = httpStatus, status >= 500 || status == 429 {
            return recordingForAccount ? .keepActive : .resetAndStop
        }
        return .resetAndStop
    }
}

struct SignInPrompt {
    private(set) var loginExpired = false

    mutating func expired(isRecording: Bool, askedByUser: Bool) -> Bool {
        let offer = !isRecording && (askedByUser || !loginExpired)
        loginExpired = true
        return offer
    }

    func recordingStopped() -> Bool {
        loginExpired
    }

    mutating func signedIn() {
        loginExpired = false
    }
}

enum CookieMatcher {
    static func survivesLogout(name: String) -> Bool {
        name == "rm_device" || name == "__Host-rm_device"
    }

    static func matchesDomain(_ cookieDomain: String, originHost: String) -> Bool {
        let host = originHost.lowercased()
        let raw = cookieDomain.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !raw.isEmpty else { return false }
        if raw.hasPrefix(".") {
            let suffix = String(raw.dropFirst())
            guard !suffix.isEmpty else { return false }
            return host == suffix || host.hasSuffix("." + suffix)
        }
        return host == raw
    }

    static func matchesPath(_ cookiePath: String, requestPath: String) -> Bool {
        let cPath = cookiePath.isEmpty ? "/" : cookiePath
        let rPath = requestPath.isEmpty ? "/" : requestPath
        if cPath == rPath { return true }
        guard rPath.hasPrefix(cPath) else { return false }
        if cPath.hasSuffix("/") { return true }
        let idx = rPath.index(rPath.startIndex, offsetBy: cPath.count)
        return rPath[idx] == "/"
    }

    static func matches(domain: String, path: String, origin: AllowedOrigin, requestPath: String) -> Bool {
        matchesDomain(domain, originHost: origin.host) && matchesPath(path, requestPath: requestPath)
    }
}
