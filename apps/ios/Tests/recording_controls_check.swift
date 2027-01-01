import AppIntents
import Foundation
import UserNotifications

typealias LiveActivityIntent = AppIntent
protocol ActivityAttributes: Codable {}
enum ActivityState { case active, ended }
enum Dismissal { case immediate }
var history = [Activity<RecordingActivityAttributes>]()

final class Activity<A> {
    static var activities: [Activity<RecordingActivityAttributes>] { history }
    let id = UUID().uuidString
    let attributes: A
    var activityState = ActivityState.active
    var phase = LiveActivityPhase.recording
    init(_ attributes: A) { self.attributes = attributes }
    static func request(attributes: A, contentState: RecordingActivityContentState, pushType: String?) throws -> Activity {
        precondition(pushType == nil)
        let item = Activity(attributes)
        history.append(item as! Activity<RecordingActivityAttributes>)
        return item
    }
    func update(using state: RecordingActivityContentState) async { phase = state.phase }
    func end(using: RecordingActivityContentState?, dismissalPolicy: Dismissal) async { activityState = .ended }
}

@MainActor class UIResponder {}
protocol UIApplicationDelegate {}
protocol UIWindowSceneDelegate {}
class UIScene { struct ConnectionOptions { var notificationResponse: Int? } }
class UIWindowScene: UIScene {}
struct UISceneSession {}
enum SceneEvent { case appLaunch, appDidBecomeActive, appDidEnterBackground, appDidDisconnect }
class LocalNotificationBridge {
    static let shared = LocalNotificationBridge()
    func receive(_ response: Int) {}
}
class UIApplication {
    static let shared = UIApplication()
    enum State { case active, inactive }
    typealias LaunchOptionsKey = String
    var applicationState = State.active
    var isIdleTimerDisabled = false
    var delegate: AnyObject?
}
@MainActor class UIWindow {
    var rootViewController: ShellController?
    var isHidden = false
    init(windowScene: UIWindowScene) {}
    func makeKeyAndVisible() {
        if let shell = rootViewController, !shell.loaded {
            shell.loaded = true
            shell.hasScreen = true
            shell.monitoring = true
        }
    }
}
enum UIAccessibility {
    enum Notification { case announcement }
    static func post(notification: Notification, argument: String) {}
}
enum DiagLog {
    static func record(_ name: String, _ props: [String: String]) {}
    static func appStateName() -> String { "test" }
}
final class WKWebView { var url = URL(string: "https://controls.example/meetings") }
final class WKNavigation {}
struct WKUserContentController {}
struct WKScriptMessage {
    struct Origin {
        let `protocol` = "https", port = 443
        let host: String
    }
    struct Frame {
        let securityOrigin: Origin
        let isMainFrame: Bool
    }
    let name = notificationHandlerName
    let webView: WKWebView
    let frameInfo: Frame
    let body: Any
}
final class AVAudioSession {
    static let current = AVAudioSession()
    static func sharedInstance() -> AVAudioSession { current }
    enum InterruptionType: UInt { case began = 1, ended = 0 }
    struct InterruptionOptions: OptionSet {
        let rawValue: UInt
        static let shouldResume = Self(rawValue: 1)
    }
    enum Permission: Int { case granted, denied }
    enum Options { case notifyOthersOnDeactivation }
    var recordPermission = Permission.granted
    var deferred = false
    var replies = [(Bool) -> Void]()
    func setActive(_ active: Bool, options: Options? = nil) throws {}
    func requestRecordPermission(_ reply: @escaping (Bool) -> Void) {
        if deferred { replies.append(reply) } else { reply(recordPermission == .granted) }
    }
}
final class AVAudioEngine {
    enum Format: Int { case pcmFormatFloat32 }
    let commonFormat = Format.pcmFormatFloat32
    var isRunning = false
    var inputNode: AVAudioEngine { self }
    let sampleRate = 16000.0, channelCount = 1, isInterleaved = false
    func outputFormat(forBus: Int) -> AVAudioEngine { self }
    func removeTap(onBus: Int) {}
    func start() throws { isRunning = true }
    func pause() { isRunning = false }
    func stop() { isRunning = false }
}
final class RecordingStream {
    static let samples = Data(repeating: 0x35, count: 320)
    let writer: PCMWriter
    var clipURL: URL { writer.clip.url }
    var hasPartialSamples: Bool { writer.byteCount > 0 }
    init(in vault: Vault, rate: Int) throws {
        writer = try PCMWriter(vault, rate: rate)
        try writer.append(Self.samples)
    }
    func finish(interrupted: Bool) throws { try writer.finish(interrupted: interrupted) }
    func resetTimeline() {}
    func reconfigureInput(rate: Int) throws {}
}
extension Microphone {
    func configurationChanged() { handleConfigurationChange(interrupted: onInterrupted!) }
    func system(_ type: AVAudioSession.InterruptionType) {
        handleInterruption(typeRaw: type.rawValue, optionsRaw: 0, interrupted: onInterrupted!)
    }
}
struct SystemAudioCoordinator {
    static let isAvailable = false
    enum State {
        case active, idle, picking, cancelled, stoppedOnLock, stoppedBySystem, failed
        var userMessage: String { "" }
    }
    let state = State.idle
    var mixBuffer: Self { self }
    func clearSamples() {}
    func reset() {}
    func stop() {}
    func teardown() {}
}

@MainActor final class ShellController {
    var loaded = false, hasScreen = false, monitoring = false
    var signInPrompt = SignInPrompt()
    var accountEpoch = 0, recordingInFlight = false, syncFailureNotified = false
    var webView: WKWebView? = WKWebView()
    var currentNavigation: WKNavigation?, hasShownPage = false
    let notificationRoutes = NotificationRoutes(file: nil, remove: { _ in })
    enum Mode { case server, personalPC }
    enum AccountEvent { case accountVerified, accountSuspended }
    let explicitMode = Mode.server
    nonisolated func handle(_ event: AccountEvent) -> Bool { true }
    var queries = [(String?, Int?, Error?) -> Void]()
    var wakes = 0
    func wakeSegmentUploaders() { wakes += 1 }
    func queryAccount(_ origin: AllowedOrigin, completion: @escaping (String?, Int?, Error?) -> Void) {
        queries.append(completion)
    }
    func verify() -> Bool {
        var ok = false
        syncAccountFromServer { reply, _ in ok = reply["ok"] as? Bool == true }
        queries.removeLast()(boundScope, 200, nil)
        return ok
    }
    func receive(_ body: [String: Any], host: String = "controls.example", main: Bool = true, view: WKWebView? = nil) -> Bool {
        let message = WKScriptMessage(webView: view ?? webView!,
            frameInfo: .init(securityOrigin: .init(host: host), isMainFrame: main), body: body)
        var accepted = false
        userContentController(WKUserContentController(), didReceive: message) { value, error in
            accepted = value as? Bool == true && error == nil
        }
        return accepted
    }
    func navigate(_ path: String) {
        let navigation = WKNavigation()
        webView!.url = URL(string: "https://controls.example" + path)
        webView(webView!, didStartProvisionalNavigation: navigation)
        webView(webView!, didCommit: navigation)
    }
    var allowedOrigin = AllowedOrigin.parse("https://controls.example")
    var boundScope: String?
    var vault: Vault?, microphone: Microphone?, recordingState: RecordingState?
    var micSilent = false, previousIdleSetting: Bool?, handoff = RecordingHandoff()
    var recordingPreparedID: String?, recordingStartedAt = Date(), segmentStatusText = ""
    var pcContainer: Int?, vaultButton: Int?, notice = ""
    var buttons = [String: (ShellController) -> Void]()
    var events = [String]()
    var pcService: ShellController { self }
    struct Uploader { let recordingKey: String }
    let segmentUploader: Uploader? = nil
    let systemAudio = SystemAudioCoordinator()
    func stopMonitoring() { monitoring = false }
    func clearRootSubviews() { hasScreen = false }
    func handleSceneEvent(_ event: SceneEvent) {}
    func offerSignIn() { notice = "다시 로그인" }
    func presentNotice(_ text: String) { notice = text }
    func micSilenceChanged(_ silent: Bool, expectedEpoch: Int, origin: AllowedOrigin?) {}
    func requestSystemAudioConsent() {}
    func openPersonalPCVault() {}
    func disconnectPersonalPC() {}
    func leaveButton() {}
    func showSendProgress() {}
    func pcPage(_ message: String) { buttons.removeAll(); notice = message }
    @discardableResult func pcButton(_ name: String, _ tap: @escaping (ShellController) -> Void) -> Int {
        buttons[name] = tap
        return 1
    }
    func dispatchNativeEvent(event: String, payload: [String: Any], expectedEpoch: Int, expectedOrigin: AllowedOrigin) {
        precondition(expectedEpoch == accountEpoch && expectedOrigin == allowedOrigin)
        events.append(event + "/" + (payload["state"] as? String ?? ""))
    }
    func bind(_ next: Vault?) {
        resetAccountState()
        vault = next
        boundScope = next?.folder.lastPathComponent
        notice = ""
        events.removeAll()
    }
    func expire() {
        let decision = SyncAccountDecision.classify(currentScope: boundScope, isRecording: microphone != nil,
                                                    httpStatus: 401, loadFailure: nil, derivedScope: nil)
        precondition(decision == .keepRecordingLoginExpired)
        _ = signInPrompt.expired(isRecording: true, askedByUser: true)
    }
}

@main @MainActor struct RecordingControlsCheck {
    static var failures = 0

    static func check(_ ok: Bool, _ name: String) {
        print(ok ? "PASS" : "FAIL", name)
        if !ok { failures += 1 }
    }

    static func drain() async {
        for _ in 0..<5 { await withCheckedContinuation { reply in DispatchQueue.main.async { reply.resume() } } }
    }

    static func main() async throws {
        let root = URL(fileURLWithPath: CommandLine.arguments[1])
        let a = try Vault(scope: String(repeating: "a", count: 64), root: root)
        let b = try Vault(scope: String(repeating: "b", count: 64), root: root)
        let app = App(), ui = UIApplication.shared, audio = AVAudioSession.current
        ui.delegate = app
        _ = app.application(ui, didFinishLaunchingWithOptions: nil)
        func connect() -> SceneDelegate {
            let scene = SceneDelegate()
            scene.scene(UIWindowScene(), willConnectTo: UISceneSession(), options: UIScene.ConnectionOptions())
            return scene
        }
        let scene = connect()
        let shell = scene.window!.rootViewController!
        func quick() async throws {
            _ = try await StartQuickRecordingIntent().perform()
            await drain()
        }
        func tap(_ action: RecordingIntentAction, id: String? = nil) async throws {
            _ = try await button(action, activityID: id ?? history.last!.id).perform()
            await drain()
        }
        func fresh() async throws {
            ui.applicationState = .active
            audio.recordPermission = .granted
            shell.bind(a)
            try await quick()
            precondition(shell.microphone?.running == true && history.last?.activityState == .active)
        }
        func keys<T: Encodable>(_ value: T) throws -> Set<String> {
            Set((try JSONSerialization.jsonObject(with: JSONEncoder().encode(value)) as! [String: Any]).keys)
        }
        check(try keys(RecordingActivityAttributes(startedAt: Date())) == ["startedAt"], "attribute allowlist")
        check(try keys(RecordingActivityContentState(phase: .paused, startedAt: Date())) == ["phase", "startedAt"], "state allowlist")
        let expired: [String: Any] = ["action": "clear", "expired": true]
        shell.bind(a)
        check(!shell.receive(expired, host: "other.example") && !shell.receive(expired, main: false) &&
              !shell.receive(expired, view: WKWebView()), "reject foreign expiry")
        check(shell.receive(["action": "clearPrevious"]) && shell.receive(["action": "clear"]) &&
              shell.receive(["action": "clear", "expired": false]) && !shell.signInPrompt.loginExpired,
              "ordinary notification cleanup does not expire login")
        func begin(_ direct: Bool) async throws {
            if direct {
                shell.startNativeRecording { _ in }
                await drain()
            } else { try await quick() }
        }
        for direct in [false, true] {
            for stage in ["idle", "recording", "permission"] {
                shell.bind(a)
                shell.navigate("/meetings")
                if stage == "recording" { try await quick() }
                if stage == "permission" { audio.deferred = true; try await begin(direct) }
                check(shell.receive(expired), "web expiry accepted")
                if stage == "recording" {
                    check(shell.microphone?.running == true, "web expiry keeps the original recording")
                    try await tap(.stop)
                    check(shell.notice.contains("로그인"), "sign in after saving")
                }
                let count = try a.clips().count, activities = history.count
                if stage == "permission" {
                    audio.deferred = false
                    audio.replies.removeFirst()(true)
                    await drain()
                } else {
                    shell.navigate("/login")
                    shell.notice = ""
                    try await begin(direct)
                    if !direct { check(shell.notice.contains("로그인"), "sign in before a new shortcut") }
                }
                let delta = try a.clips().count - count
                check(delta == 0 && history.count == activities && !shell.recordingInFlight && shell.microphone == nil,
                      "web expiry \(stage) direct=\(direct) newFiles=\(delta)")
                shell.navigate("/meetings")
                check(shell.verify(), "verified the original account")
                let before = try a.clips().count
                try await begin(direct)
                let added = try a.clips().count - before
                check(added == 1, "fresh start after verification newFiles=\(added)")
                try await tap(.stop)
            }
            shell.bind(a)
            audio.deferred = true
            try await begin(direct)
            let old = audio.replies.removeFirst()
            check(shell.receive(expired) && shell.verify(), "same-page sign-in during permission")
            let before = try a.clips().count
            try await begin(direct)
            old(true)
            await drain()
            let late = try a.clips().count - before
            check(late == 0 && shell.recordingInFlight && audio.replies.count == 1,
                  "old permission cannot start or cancel a fresh request direct=\(direct) newFiles=\(late)")
            audio.deferred = false
            audio.replies.popLast()?(true)
            await drain()
            check(shell.microphone?.running == true, "new permission starts recording")
            try await tap(.stop)
        }
        shell.bind(a)
        let wakes = shell.wakes
        var stale: Bool?
        shell.syncAccountFromServer { result, _ in stale = result["ok"] as? Bool }
        check(shell.receive(expired) && shell.receive(["action": "clear"]), "expiry followed by ordinary cleanup")
        shell.queries.removeFirst()(shell.boundScope, 200, nil)
        check(stale == false && shell.wakes == wakes && shell.signInPrompt.loginExpired,
              "late verification cannot restore access or restart uploads")
        for alreadyExpired in [false, true] {
            shell.bind(a)
            if alreadyExpired { check(shell.receive(expired), "expire before posting") }
            RecordingIntentActionBus.send(.startQuickRecording)
            if !alreadyExpired { check(shell.receive(expired), "expire after posting") }
            check(shell.verify(), "verify before delivery")
            await drain()
            check(shell.microphone == nil, "queued start discarded across sign-in expiredAtPost=\(alreadyExpired)")
        }
        for account in ["none", "valid", "expired"] {
            for busy in [false, true] {
                for active in [false, true] {
                    for granted in [false, true] {
                        shell.bind(account == "none" ? nil : a)
                        if busy || account == "expired" {
                            try await fresh()
                            if account == "expired" { shell.expire() }
                            if !busy { try await tap(.stop) }
                            if account == "none" { shell.vault = nil; shell.boundScope = nil }
                        }
                        ui.applicationState = active ? .active : .inactive
                        audio.recordPermission = granted ? .granted : .denied
                        let before = shell.microphone, count = history.count
                        let expected = account == "valid" && !busy && active && granted
                        shell.notice = ""
                        try await quick()
                        let started = shell.microphone !== before
                        check(started == expected && history.count == count + (expected ? 1 : 0),
                              "\(account) busy=\(busy) active=\(active) granted=\(granted) started=\(started)")
                        if active && !busy && account != "valid" { check(shell.notice.contains("로그인"), "login guidance") }
                        if active && !busy && account == "valid" && !granted {
                            check(shell.notice.contains("마이크") && shell.notice.contains("설정"), "permission guidance")
                        }
                    }
                }
            }
        }

        try await fresh()
        check(shell.events.contains("recordingState/recording"), "open web page receives start")
        try await tap(.pause)
        check(shell.recordingSnapshot()?["manual"] as? Bool == true, "manual pause survives page reload")
        scene.sceneDidBecomeActive(UIWindowScene())
        check(shell.microphone?.running == false, "manual pause survives foreground")
        try await fresh()
        try await tap(.pause)
        shell.microphone!.configurationChanged()
        check(shell.microphone?.running == false, "manual pause survives configuration")
        shell.microphone!.system(.began)
        shell.microphone!.system(.ended)
        check(shell.microphone?.running == false, "manual pause survives system interruption")
        try await fresh()
        try await tap(.pause)
        try await tap(.resume)
        check(shell.microphone?.running == true && history.last?.phase == .recording, "explicit resume")
        try await tap(.pause)
        check(shell.microphone?.running == false && history.last?.phase == .paused, "second pause")
        try await tap(.stop)
        check(shell.microphone == nil && history.last?.activityState == .ended, "finish while paused")
        let oldID = history.last!.id
        try await fresh()
        try await tap(.pause, id: oldID)
        check(shell.microphone?.running == true, "reject old pause")
        try await tap(.pause)
        try await tap(.resume, id: oldID)
        check(shell.microphone?.running == false, "reject old resume")
        try await tap(.stop, id: oldID)
        check(shell.microphone != nil, "reject old stop")
        try await fresh()
        shell.microphone!.system(.began)
        scene.sceneDidBecomeActive(UIWindowScene())
        check(shell.microphone?.running == true, "recover system interruption")
        try await fresh()
        try await tap(.pause)
        audio.recordPermission = .denied
        try await tap(.resume)
        check(shell.microphone == nil && history.last?.activityState == .ended, "revoked permission stops recording")

        try await fresh()
        shell.expire()
        try await tap(.stop)
        check(shell.vault != nil && shell.notice.contains("로그인"), "expired login preserves vault and offers sign in")
        shell.startNativeRecording { _ in }
        await drain()
        check(shell.microphone == nil, "direct start denied after expiry")
        shell.signInPrompt.signedIn()
        try await quick()
        check(shell.microphone?.running == true, "start after sign in")
        try await tap(.stop)

        for next in [nil, b, a] {
            try await fresh()
            let activity = history.last!, file = shell.microphone!.activeClipURL!
            shell.bind(next)
            await drain()
            check(shell.microphone == nil && activity.activityState == .ended &&
                  (try? Data(contentsOf: file)) == RecordingStream.samples, "end immediately and keep old samples")
            shell.bind(a)
            audio.deferred = true
            try await quick()
            try await quick()
            check(audio.replies.count == 1, "one permission request")
            shell.bind(next)
            audio.replies.removeFirst()(true)
            audio.deferred = false
            await drain()
            check(shell.microphone == nil, "invalidate pending permission")
            shell.bind(a)
            DispatchQueue.main.async { shell.bind(next) }
            RecordingIntentActionBus.send(.startQuickRecording)
            await drain()
            check(shell.microphone == nil, "queued start crossed account switch=\(next?.folder == b.folder) logout=\(next == nil)")
        }
        shell.bind(a)
        audio.deferred = true
        try await quick()
        shell.handoff.pageReplaced()
        audio.replies.removeFirst()(true)
        audio.deferred = false
        await drain()
        check(shell.microphone == nil, "page replacement cancels permission")
        shell.bind(a)
        audio.deferred = true
        try await quick()
        _ = shell.signInPrompt.expired(isRecording: false, askedByUser: false)
        audio.replies.removeFirst()(true)
        audio.deferred = false
        await drain()
        check(shell.microphone == nil, "login expired during permission")
        shell.bind(a)
        let foreignFiles = try b.clips().count
        check(foreignFiles == 0, "new account stale files=\(foreignFiles)")
        shell.pcContainer = 1
        shell.showPersonalPCHome("")
        try await quick()
        check(shell.buttons["녹음 마치고 저장"] != nil && shell.buttons["녹음 시작"] == nil, "personal PC offers finish")
        shell.buttons["녹음 마치고 저장"]?(shell)
        check(shell.microphone == nil && shell.buttons["녹음 시작"] != nil && shell.notice.contains("저장했습니다"), "save and start again")
        scene.sceneDidDisconnect(UIWindowScene())
        let nextScene = connect()
        let next = nextScene.window!.rootViewController!
        check(next.hasScreen && next.monitoring, "reconnect restores screen and monitoring")
        check(try a.clips().allSatisfy { try Data(contentsOf: $0.url) == RecordingStream.samples }, "preserve sample bytes")
        print("failures:", failures)
        exit(failures == 0 ? 0 : 1)
    }
}
