import Foundation

private var failures = 0

private func check(_ condition: Bool, _ name: String) {
    print("\(condition ? "PASS" : "FAIL") \(name)")
    if !condition { failures += 1 }
}

private let sensitiveSamples = [
    "예시 기획 회의", "김민수", "이영희", "minutes.example", "참석자", "안건", "녹취록"
]

@main
struct LiveActivityShortcutsCheck {
    static func main() {
        transitionTable()
        privacyAllowlist()
        shortcutRoute()
        controlActions()
        print("failures: \(failures)")
        exit(failures == 0 ? 0 : 1)
    }

    static func transitionTable() {
        let states: [LiveActivityPhase?] = [nil, .recording, .paused]
        let events: [LiveActivityEvent] = [
            .start, .pause, .resume, .stop, .logout, .accountSwitch,
            .interruptionBegan, .interruptionEnded, .recordingFailed
        ]
        let expected: [LiveActivityPhase?: [LiveActivityEvent: LiveActivityPhase?]] = [
            nil: [.start: .recording, .pause: nil, .resume: nil, .stop: nil, .logout: nil,
                  .accountSwitch: nil, .interruptionBegan: nil, .interruptionEnded: nil, .recordingFailed: nil],
            .recording: [.start: .recording, .pause: .paused, .resume: .recording, .stop: nil, .logout: nil,
                         .accountSwitch: nil, .interruptionBegan: .paused, .interruptionEnded: .recording,
                         .recordingFailed: nil],
            .paused: [.start: .paused, .pause: .paused, .resume: .recording, .stop: nil, .logout: nil,
                      .accountSwitch: nil, .interruptionBegan: .paused, .interruptionEnded: .recording,
                      .recordingFailed: nil]
        ]
        for state in states {
            for event in events {
                let actual = LiveActivityTransition.reduce(state, event)
                check(actual == expected[state]?[event], "transition \(String(describing: state)) x \(event)")
                if [.stop, .logout, .accountSwitch, .recordingFailed].contains(event) {
                    check(actual == nil, "immediate end \(String(describing: state)) x \(event)")
                }
            }
        }
    }

    static func privacyAllowlist() {
        let allowed = ["RealMinute", "녹음 중", "일시정지됨"]
        for phase in [LiveActivityPhase.recording, .paused] {
            let text = LiveActivityCopy.visibleText(phase: phase)
            check(allowed.contains(text), "visible copy allowlist \(phase.rawValue)")
            check(sensitiveSamples.allSatisfy { !text.contains($0) }, "no sensitive copy \(phase.rawValue)")
            let state = RecordingActivityContentState(phase: phase, startedAt: Date(timeIntervalSince1970: 1_700_000_000))
            let data = (try? JSONEncoder().encode(state)) ?? Data()
            let json = String(data: data, encoding: .utf8) ?? ""
            let fields = Mirror(reflecting: state).children.compactMap(\.label)
            check(Set(fields) == Set(["phase", "startedAt"]), "content state fields \(phase.rawValue)")
            check(sensitiveSamples.allSatisfy { !json.contains($0) }, "no sensitive state \(phase.rawValue)")
        }
        let identity = RecordingActivityIdentity(startedAt: Date(timeIntervalSince1970: 1_700_000_000))
        let fields = Mirror(reflecting: identity).children.compactMap(\.label)
        check(fields == ["startedAt"], "attributes carry only startedAt")
    }

    static func shortcutRoute() {
        let cases: [(Bool, Bool, Bool, QuickRecordingDecision)] = [
            (false, false, false, .accountScopeRequired),
            (false, false, true,  .accountScopeRequired),
            (false, true,  false, .accountScopeRequired),
            (false, true,  true,  .accountScopeRequired),
            (true,  false, false, .appNotActive),
            (true,  false, true,  .start),
            (true,  true,  false, .alreadyRecording),
            (true,  true,  true,  .alreadyRecording)
        ]
        for (hasVault, isRecording, isAppActive, expected) in cases {
            let actual = QuickRecordingDecision.evaluate(
                hasVault: hasVault, isRecording: isRecording, isAppActive: isAppActive)
            check(actual == expected, "shortcut route vault=\(hasVault) rec=\(isRecording) active=\(isAppActive)")
            if actual == .start {
                check(hasVault && !isRecording && isAppActive, "start invariant")
            }
        }
    }

    static func controlActions() {
        check(RecordingIntentAction.allCases.map(\.rawValue) ==
              ["pause", "resume", "stop", "startQuickRecording"], "intent action vocabulary")
        let pairs: [(RecordingIntentAction, LiveActivityPhase?, LiveActivityPhase?)] = [
            (.pause, .recording, .paused),
            (.pause, .paused, .paused),
            (.resume, .paused, .recording),
            (.resume, .recording, .recording),
            (.stop, .recording, nil),
            (.stop, .paused, nil),
            (.startQuickRecording, .recording, .recording)
        ]
        for (action, state, expected) in pairs {
            check(LiveActivityTransition.apply(action, to: state) == expected, "intent \(action.rawValue) from \(String(describing: state))")
        }
        var seen = [String: String]()
        RecordingIntentActionBus.register { seen["last"] = $0.rawValue }
        RecordingIntentActionBus.send(.startQuickRecording)
        check(seen["last"] == "startQuickRecording", "intent dispatch reaches the app handler")
    }
}
