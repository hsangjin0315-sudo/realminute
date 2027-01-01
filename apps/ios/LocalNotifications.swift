import Foundation
import UserNotifications

enum LocalNotificationPermission: Equatable {
    case undetermined
    case authorized
    case denied

    static func classify(_ status: UNAuthorizationStatus) -> LocalNotificationPermission {
        switch status {
        case .notDetermined:
            return .undetermined
        case .authorized, .provisional, .ephemeral:
            return .authorized
        case .denied:
            return .denied
        @unknown default:
            return .denied
        }
    }

    var granted: Bool { self == .authorized }
}

enum NotificationTapDecision {
    static func allows(
        postedEpoch: Int,
        currentEpoch: Int,
        postedOrigin: AllowedOrigin?,
        currentOrigin: AllowedOrigin?,
        webURL: URL?
    ) -> Bool {
        guard postedEpoch == currentEpoch,
              let postedOrigin, postedOrigin == currentOrigin,
              let webURL, postedOrigin.matches(url: webURL) else {
            return false
        }
        return true
    }
}

enum LocalNotificationOutcome: Equatable {
    case granted
    case denied
    case failed

    static func from(permission: LocalNotificationPermission, error: Error?) -> LocalNotificationOutcome {
        if error != nil { return .failed }
        return permission.granted ? .granted : .denied
    }

    static func from(posted: Bool) -> LocalNotificationOutcome {
        posted ? .granted : .failed
    }
}

final class NotificationRoutes {
    struct Request: Codable {
        let id: String
        let sessionId: String?
        var tapped = false
    }

    private struct Registry: Codable {
        let scope: String
        var requests: [Request] = []
    }

    private enum Access: Equatable {
        case open
        case expired(String)
        case revoked
    }

    private let file: URL?
    private let remove: ([String]) -> Void
    private var registry: Registry?
    private var bound: String?
    private var access = Access.open
    private(set) var generation = 0

    init(file: URL?, remove: @escaping ([String]) -> Void) {
        self.file = file
        self.remove = remove
        guard let file, let data = try? Data(contentsOf: file),
              let saved = try? JSONDecoder().decode(Registry.self, from: data),
              saved.requests.allSatisfy({ request in
                  request.id.hasPrefix("realminute.") && UUID(uuidString: String(request.id.dropFirst("realminute.".count))) != nil
                      && (request.sessionId.map(NotificationDestination.valid) ?? !request.tapped)
              }) else { return }
        registry = saved
    }

    func pageReplaced() {
        generation += 1
        access = .open
    }

    func revoke(recovering scope: String? = nil) {
        generation += 1
        clear()
        if let scope, access == .open || access == .expired(scope) {
            access = .expired(scope)
        } else {
            access = .revoked
        }
    }

    func sync(generation: Int, verified: String?, recordingScope: String?, status: Int?, failure: LoadFailure?) {
        guard generation == self.generation else { return }
        if let verified {
            bind(verified)
        } else if SyncAccountDecision.isLoginExpired(httpStatus: status, loadFailure: failure) {
            revoke(recovering: recordingScope)
        } else if status == 403 || status == 407 {
            revoke()
        }
    }

    func bind(_ scope: String) {
        guard access == .open || access == .expired(scope) else {
            access = .revoked
            return
        }
        access = .open
        if let registry, registry.scope != scope { clear() }
        bound = scope
        if registry == nil { registry = Registry(scope: scope) }
    }

    func clear() {
        let ids = registry?.requests.map(\.id) ?? []
        bound = nil
        registry = nil
        if let file, FileManager.default.fileExists(atPath: file.path) {
            do { try FileManager.default.removeItem(at: file) }
            catch { try? Data().write(to: file, options: .atomic) }
        }
        if !ids.isEmpty { remove(ids) }
    }

    private func save() -> Bool {
        guard let file, let registry else { return false }
        do {
            let data = try JSONEncoder().encode(registry)
            #if os(iOS)
            try data.write(to: file, options: [.atomic, .completeFileProtection])
            #else
            try data.write(to: file, options: .atomic)
            #endif
            return true
        } catch {
            clear()
            return false
        }
    }

    func register(sessionId: String?) -> String? {
        guard bound != nil, file != nil else { return nil }
        let id = "realminute." + UUID().uuidString
        registry?.requests.append(Request(id: id, sessionId: sessionId))
        return save() ? id : nil
    }

    func contains(_ id: String) -> Bool {
        registry?.requests.contains { $0.id == id } == true
    }

    func complete(_ id: String, success: Bool) -> Bool {
        if success && contains(id) { return true }
        if contains(id) {
            registry?.requests.removeAll { $0.id == id }
            _ = save()
        }
        remove([id])
        return false
    }

    func tap(_ id: String, action: String) -> Bool {
        guard action == UNNotificationDefaultActionIdentifier,
              let index = registry?.requests.firstIndex(where: { $0.id == id && !$0.tapped }),
              var request = registry?.requests.remove(at: index) else { return false }
        request.tapped = true
        if request.sessionId != nil { registry?.requests.append(request) }
        let saved = save()
        remove([id])
        return saved && request.sessionId != nil
    }

    var hasPendingTap: Bool { registry?.requests.contains(where: \.tapped) == true }

    func next(_ scope: String) -> Request? {
        guard bound == scope else { return nil }
        return registry?.requests.first(where: \.tapped)
    }

    func consume(_ id: String, scope: String) -> Bool {
        guard next(scope)?.id == id else { return false }
        registry?.requests.removeAll { $0.id == id }
        let saved = save()
        remove([id])
        return saved
    }
}

final class LocalNotificationBridge: NSObject, UNUserNotificationCenterDelegate {
    static let shared = LocalNotificationBridge()

    private let center = UNUserNotificationCenter.current()
    let routes: NotificationRoutes
    var onTap: (() -> Void)?

    private static func storeURL() throws -> URL {
        let manager = FileManager.default
        let base = try manager.url(for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true)
        var folder = base.appendingPathComponent("Notifications", isDirectory: true)
        try manager.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
        let flags = try folder.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        guard flags.isDirectory == true, flags.isSymbolicLink != true else { throw CocoaError(.fileWriteNoPermission) }
        #if os(iOS)
        var settings = URLResourceValues()
        settings.isExcludedFromBackup = true
        try folder.setResourceValues(settings)
        try manager.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: folder.path)
        #endif
        return folder.appendingPathComponent("requests")
    }

    override init() {
        routes = NotificationRoutes(file: try? Self.storeURL()) { [center] ids in
            center.removePendingNotificationRequests(withIdentifiers: ids)
            center.removeDeliveredNotifications(withIdentifiers: ids)
        }
        super.init()
        center.delegate = self
        center.getPendingNotificationRequests { requests in
            DispatchQueue.main.async {
                self.center.removePendingNotificationRequests(withIdentifiers: self.obsolete(requests))
            }
        }
        center.getDeliveredNotifications { notifications in
            DispatchQueue.main.async {
                self.center.removeDeliveredNotifications(withIdentifiers: self.obsolete(notifications.map(\.request)))
            }
        }
    }

    private func obsolete(_ requests: [UNNotificationRequest]) -> [String] {
        requests.map(\.identifier).filter { $0.hasPrefix("realminute.") && !routes.contains($0) }
    }

    func requestPermissions(_ completion: @escaping (LocalNotificationOutcome) -> Void) {
        center.getNotificationSettings { settings in
            let current = LocalNotificationPermission.classify(settings.authorizationStatus)
            guard current == .undetermined else {
                DispatchQueue.main.async { completion(current.granted ? .granted : .denied) }
                return
            }
            self.center.requestAuthorization(options: [.alert, .sound]) { granted, error in
                let outcome = LocalNotificationOutcome.from(
                    permission: granted ? .authorized : .denied, error: error)
                DispatchQueue.main.async { completion(outcome) }
            }
        }
    }

    func show(
        title: String,
        body: String,
        sessionId: String?,
        _ completion: @escaping (LocalNotificationOutcome) -> Void
    ) {
        guard let id = routes.register(sessionId: sessionId) else { completion(.failed); return }
        center.getNotificationSettings { settings in
            DispatchQueue.main.async {
                guard self.routes.contains(id) else { completion(.failed); return }
                guard LocalNotificationPermission.classify(settings.authorizationStatus).granted else {
                    _ = self.routes.complete(id, success: false)
                    completion(.denied)
                    return
                }
                let content = UNMutableNotificationContent()
                content.title = title
                content.body = body
                content.sound = .default
                let request = UNNotificationRequest(identifier: id, content: content, trigger: nil)
                self.center.add(request) { error in
                    DispatchQueue.main.async {
                        completion(.from(posted: self.routes.complete(id, success: error == nil)))
                    }
                }
            }
        }
    }

    func receive(_ response: UNNotificationResponse) {
        if routes.tap(response.notification.request.identifier, action: response.actionIdentifier) { onTap?() }
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        DispatchQueue.main.async {
            completionHandler(self.routes.contains(notification.request.identifier) ? [.banner, .sound, .list] : [])
        }
    }

    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse,
        withCompletionHandler completionHandler: @escaping () -> Void
    ) {
        DispatchQueue.main.async {
            self.receive(response)
            completionHandler()
        }
    }
}
