import AppIntents
import Foundation

@available(iOS 17.0, *)
struct StartQuickRecordingIntent: AppIntent {
    static var title: LocalizedStringResource = "빠른 녹음 시작"
    static var description = IntentDescription("로그인한 계정에서 즉시 녹음을 시작합니다.")
    static var openAppWhenRun = true

    init() {}

    private struct AppUnavailable: LocalizedError {
        var errorDescription: String? { "앱을 열고 로그인한 뒤 다시 녹음을 시작하세요." }
    }

    func perform() async throws -> some IntentResult {
        guard RecordingIntentActionBus.send(.startQuickRecording) else { throw AppUnavailable() }
        return .result()
    }
}

@available(iOS 17.0, *)
struct RealMinuteShortcuts: AppShortcutsProvider {
    static var appShortcuts: [AppShortcut] {
        AppShortcut(
            intent: StartQuickRecordingIntent(),
            phrases: ["\(.applicationName) 빠른 녹음 시작"],
            shortTitle: "빠른 녹음 시작",
            systemImageName: "mic"
        )
    }
}
