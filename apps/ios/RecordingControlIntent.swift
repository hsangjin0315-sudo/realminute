import AppIntents
import Foundation

@available(iOS 17.0, *)
struct RecordingControlIntent: LiveActivityIntent {
    static var title: LocalizedStringResource = "녹음 제어"
    static var isDiscoverable = false
    @MainActor static var handle: ((RecordingIntentAction, String) -> Void)?

    @Parameter(title: "동작") var action: String
    @Parameter(title: "녹음 활동") var activityID: String

    init(action: RecordingIntentAction, activityID: String) {
        self.action = action.rawValue
        self.activityID = activityID
    }

    init() {}

    @MainActor
    func perform() async throws -> some IntentResult {
        if let command = RecordingIntentAction(rawValue: action), command != .startQuickRecording {
            Self.handle?(command, activityID)
        }
        return .result()
    }
}
