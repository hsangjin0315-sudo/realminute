import Foundation
import UserNotifications

private var failures = 0

private func check(_ condition: Bool, _ name: String) {
    print("\(condition ? "PASS" : "FAIL") \(name)")
    if !condition { failures += 1 }
}

@main
struct LocalNotificationCheck {
    static func main() throws {
        let granted = BridgeRequest.parse(["id": "1", "action": "requestNotifications"])
        check(granted?.action == .requestNotifications, "requestNotifications parses")

        let shown = BridgeRequest.parse([
            "id": "2", "action": "showNotification",
            "title": "회의록 작성 완료", "body": "알림을 누르면 해당 회의를 엽니다.", "tag": "demo-job:done"
        ])
        check(shown?.action == .showNotification(title: "회의록 작성 완료", body: "알림을 누르면 해당 회의를 엽니다.", tag: "demo-job:done"),
              "showNotification parses title, body and tag")

        for (name, tag) in [("empty", ""), ("unsafe tag", "a/b"), ("long tag", String(repeating: "a", count: 65))] {
            let bad = BridgeRequest.parse([
                "id": "3", "action": "showNotification", "title": "제목", "body": "본문", "tag": tag
            ])
            check(bad == nil, "showNotification refuses \(name)")
        }
        let matrix: [(UNAuthorizationStatus, LocalNotificationPermission, Bool)] = [
            (.notDetermined, .undetermined, true),
            (.denied, .denied, false),
            (.authorized, .authorized, false),
            (.provisional, .authorized, false),
        ]
        for (status, expected, requestsAuthorization) in matrix {
            let actual = LocalNotificationPermission.classify(status)
            check(actual == expected, "classify(\(status.rawValue)) == \(expected)")
            check((actual == .undetermined) == requestsAuthorization, "only notDetermined requests authorization")
        }
        #if os(iOS)
        check(LocalNotificationPermission.classify(.ephemeral) == .authorized, "ephemeral is authorized")
        #endif
        let origin = AllowedOrigin.parse("https://realminute.example")!
        let other = AllowedOrigin.parse("https://other.example")!
        let webURL = URL(string: "https://realminute.example/meetings")!
        check(NotificationTapDecision.allows(postedEpoch: 1, currentEpoch: 1,
            postedOrigin: origin, currentOrigin: origin, webURL: webURL),
            "same account notification opens its meeting")
        check(!NotificationTapDecision.allows(postedEpoch: 1, currentEpoch: 2,
            postedOrigin: origin, currentOrigin: origin, webURL: webURL),
            "previous account notification does not open a meeting")
        check(!NotificationTapDecision.allows(postedEpoch: 1, currentEpoch: 1,
            postedOrigin: other, currentOrigin: origin, webURL: webURL),
            "notification for another server does not open a meeting")
        check(LocalNotificationOutcome.from(permission: .authorized, error: nil) == .granted
            && LocalNotificationOutcome.from(permission: .denied, error: nil) == .denied
            && LocalNotificationOutcome.from(permission: .authorized, error: NSError(domain: "test", code: 1)) == .failed
            && LocalNotificationOutcome.from(posted: true) == .granted
            && LocalNotificationOutcome.from(posted: false) == .failed,
              "permission and post outcomes distinguish granted, denied and failed")
        let principal = String(repeating: "a", count: 64)
        let scope = AccountScopeBinding.derive(origin: origin, principal: principal)!
        let otherUser = AccountScopeBinding.derive(origin: origin, principal: String(repeating: "b", count: 64))!
        let port = AllowedOrigin.parse("https://realminute.example:8443")!
        let otherPort = AccountScopeBinding.derive(origin: port, principal: principal)!
        for sid in ["회의.1", "meeting-123", "20261230_105955_예시회의", String(repeating: "가", count: 128),
                    "", ".", "-meeting", "a/b", "https://realminute.example", "a?b", "x\n", String(repeating: "a", count: 129)] {
            let message = ["id": "4", "action": "showNotification", "title": "Example", "body": "",
                           "tag": "rm-1234", "sessionId": sid, "principal": principal]
            let accepted = BridgeRequest.parse(message) != nil
            check(accepted == ["회의.1", "meeting-123", "20261230_105955_예시회의", String(repeating: "가", count: 128)].contains(sid),
                  "destination validation \(sid.utf8.count) bytes")
        }
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        let file = root.appendingPathComponent("routes")
        var pending = Set<String>()
        var delivered = Set<String>()
        func launch() -> NotificationRoutes {
            NotificationRoutes(file: file) { ids in
                pending.subtract(ids)
                delivered.subtract(ids)
            }
        }
        func post(_ routes: NotificationRoutes, _ sid: String?) -> String {
            let id = routes.register(sessionId: sid)!
            pending.insert(id)
            delivered.insert(id)
            return id
        }
        let tap = UNNotificationDefaultActionIdentifier
        var routes = launch()
        routes.bind(scope)
        let first = post(routes, "회의.1")
        let second = post(routes, "meeting-2")
        let silent = post(routes, nil)
        check(first != second && !first.contains("회의") && !first.contains(scope), "OS identifiers are opaque and unique")
        routes = launch()
        check(routes.next(scope) == nil, "launch without a tap")
        check(!routes.tap(silent, action: tap) && !routes.tap("realminute.rm-1234", action: tap)
            && !routes.tap(first, action: UNNotificationDismissActionIdentifier), "no destination, legacy and non-default actions")
        check(routes.tap(second, action: tap) && !routes.tap(second, action: tap), "early tap is queued once")
        check(routes.tap(first, action: tap), "two pending taps")
        routes = launch()
        check(routes.next(scope) == nil, "cold app waits for a server-verified binding")
        routes.bind(scope)
        check(routes.next(scope)?.sessionId == "meeting-2" && routes.next(otherUser) == nil, "tap order and page account")
        check(routes.consume(second, scope: scope) && !routes.tap(second, action: tap), "consumed only once")
        check(routes.next(scope)?.sessionId == "회의.1", "second tap survives restart")
        let untapped = post(routes, "untapped")
        check(pending == [untapped] && delivered == [untapped], "untapped request is still in the notification center")
        routes.clear()
        check(pending.isEmpty && delivered.isEmpty, "logout removes pending and delivered notifications")
        routes = launch()
        routes.bind(scope)
        check(!routes.tap(first, action: tap) && !routes.tap(untapped, action: tap) && routes.next(scope) == nil,
              "same account after logout cannot reuse a tap")
        for owner in [otherUser, otherPort] {
            let old = post(routes, "retired")
            check(routes.tap(old, action: tap), "tap before switch")
            let waiting = post(routes, "waiting")
            routes = launch()
            routes.bind(owner)
            check(routes.next(owner) == nil && !routes.contains(old) && !routes.contains(waiting)
                && pending.isEmpty && delivered.isEmpty, "cold switch clears old account or port")
            let fresh = post(routes, "new")
            pending.insert(old)
            delivered.insert(old)
            check(!routes.complete(old, success: true) && pending == [fresh] && delivered == [fresh],
                  "late OS add only removes the retired ID")
            check(routes.tap(fresh, action: tap) && routes.next(owner)?.sessionId == "new", "new account can open its notification")
            routes.bind(scope)
            check(!routes.tap(old, action: tap) && routes.next(scope) == nil && delivered.isEmpty && pending.isEmpty,
                  "return to original account cannot revive old notifications")
        }
        let failed = post(routes, "retry")
        check(!routes.complete(failed, success: false) && !routes.tap(failed, action: tap), "failed post is retired")
        let retried = post(routes, "retry")
        check(retried != failed && routes.complete(retried, success: true) && routes.tap(retried, action: tap), "retry has a new ID")
        try Data("broken".utf8).write(to: file)
        routes = launch()
        routes.bind(scope)
        check(!routes.tap(retried, action: tap) && routes.next(scope) == nil, "unreadable registration fails closed")
        let old = post(routes, "old-stall")
        let beforeExpiry = routes.generation
        func syncRecording(_ status: Int, _ verified: String?, generation: Int? = nil) {
            routes.sync(generation: generation ?? routes.generation, verified: verified,
                        recordingScope: scope, status: status, failure: nil)
        }
        syncRecording(401, nil)
        check(!routes.tap(old, action: tap) && pending.isEmpty && delivered.isEmpty, "expiry retires old requests")
        syncRecording(200, scope, generation: beforeExpiry)
        syncRecording(503, nil)
        check(routes.register(sessionId: "stale") == nil, "late verification cannot reopen the recording page")
        syncRecording(200, scope)
        syncRecording(401, nil, generation: beforeExpiry)
        let meetings = ["fresh-stall", "fresh-minutes"]
        var opened: [String] = []
        for sid in meetings {
            if let id = routes.register(sessionId: sid), routes.complete(id, success: true),
               routes.tap(id, action: tap), let destination = routes.next(scope)?.sessionId,
               routes.consume(id, scope: scope), !routes.tap(id, action: tap) {
                opened.append(destination)
            }
        }
        check(opened == meetings, "same recording page after reauthentication opened \(opened) expected \(meetings)")
        check(!routes.tap(old, action: tap) && !routes.complete(old, success: true) && routes.next(scope) == nil,
              "late taps and replies from the expired login stay retired")
        for owner in [otherUser, otherPort] {
            syncRecording(401, nil)
            syncRecording(200, owner)
            check(routes.register(sessionId: "wrong-scope") == nil, "another account or server cannot resume this page")
            routes.pageReplaced()
            syncRecording(200, scope)
            check(routes.register(sessionId: "new-page") != nil, "a verified replacement page can post")
        }
        routes.revoke()
        syncRecording(401, nil)
        syncRecording(200, scope)
        check(routes.register(sessionId: "signed-out") == nil, "expiry cannot undo an explicit logout")
        try FileManager.default.removeItem(at: root)
        print("failures: \(failures)")
        exit(failures == 0 ? 0 : 1)
    }
}
