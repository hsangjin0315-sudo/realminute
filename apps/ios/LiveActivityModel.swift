import Foundation

enum LiveActivityPhase: String, Codable, Hashable {
    case recording
    case paused
}

enum LiveActivityEvent: Equatable {
    case start
    case pause
    case resume
    case stop
    case logout
    case accountSwitch
    case interruptionBegan
    case interruptionEnded
    case recordingFailed
}

enum LiveActivityTransition {
    static func reduce(_ active: LiveActivityPhase?, _ event: LiveActivityEvent) -> LiveActivityPhase? {
        switch event {
        case .start:
            return active ?? .recording
        case .pause, .interruptionBegan:
            return active == .recording ? .paused : active
        case .resume, .interruptionEnded:
            return active == .paused ? .recording : active
        case .stop, .logout, .accountSwitch, .recordingFailed:
            return nil
        }
    }

    static func apply(_ action: RecordingIntentAction, to active: LiveActivityPhase?) -> LiveActivityPhase? {
        switch action {
        case .pause: return reduce(active, .pause)
        case .resume: return reduce(active, .resume)
        case .stop: return reduce(active, .stop)
        case .startQuickRecording: return active
        }
    }
}

enum LiveActivityCopy {
    static let title = "RealMinute"
    static let pauseLabel = "일시정지"
    static let resumeLabel = "재개"
    static let stopLabel = "녹음 마치기"

    static func visibleText(phase: LiveActivityPhase) -> String {
        switch phase {
        case .recording: return "녹음 중"
        case .paused: return "일시정지됨"
        }
    }
}

struct RecordingActivityIdentity: Codable, Hashable {
    let startedAt: Date
}

struct RecordingActivityContentState: Codable, Hashable {
    let phase: LiveActivityPhase
    let startedAt: Date
}

enum QuickRecordingDecision: Equatable {
    case start
    case alreadyRecording
    case accountScopeRequired
    case appNotActive

    static func evaluate(hasVault: Bool, isRecording: Bool, isAppActive: Bool) -> QuickRecordingDecision {
        guard hasVault else { return .accountScopeRequired }
        guard !isRecording else { return .alreadyRecording }
        guard isAppActive else { return .appNotActive }
        return .start
    }
}

enum RecordingIntentAction: String, Codable, CaseIterable, Equatable {
    case pause
    case resume
    case stop
    case startQuickRecording
}

enum RecordingIntentActionBus {
    private static let lock = NSLock()
    private static var handler: ((RecordingIntentAction) -> Void)?

    static func register(_ handler: ((RecordingIntentAction) -> Void)?) {
        lock.lock()
        self.handler = handler
        lock.unlock()
    }

    @discardableResult
    static func send(_ action: RecordingIntentAction) -> Bool {
        lock.lock()
        let current = handler
        lock.unlock()
        guard let current else { return false }
        current(action)
        return true
    }
}
