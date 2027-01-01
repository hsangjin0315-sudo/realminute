import ActivityKit
import Foundation
import UIKit

@available(iOS 17.0, *)
@MainActor
final class LiveActivityController {
    static let shared = LiveActivityController()

    private var activity: Activity<RecordingActivityAttributes>?

    func isCurrent(_ id: String) -> Bool {
        activity?.id == id && activity?.activityState == .active
    }

    func start(startedAt: Date) {
        if let activity, activity.activityState == .active {
            update(phase: .recording, startedAt: startedAt)
            return
        }
        let attributes = RecordingActivityAttributes(startedAt: startedAt)
        let state = RecordingActivityContentState(phase: .recording, startedAt: startedAt)
        do {
            activity = try Activity.request(attributes: attributes, contentState: state, pushType: nil)
        } catch {
            activity = nil
        }
    }

    func update(phase: LiveActivityPhase, startedAt: Date? = nil) {
        guard let activity, activity.activityState == .active else { return }
        let state = RecordingActivityContentState(
            phase: phase,
            startedAt: startedAt ?? activity.attributes.startedAt
        )
        Task { await activity.update(using: state) }
    }

    func end() {
        guard let current = activity else { return }
        activity = nil
        Task { await current.end(using: nil, dismissalPolicy: .immediate) }
    }

    func endAll() {
        activity = nil
        for current in Activity<RecordingActivityAttributes>.activities {
            Task { await current.end(using: nil, dismissalPolicy: .immediate) }
        }
    }
}
