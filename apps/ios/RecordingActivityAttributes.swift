import ActivityKit
import Foundation

@available(iOS 17.0, *)
struct RecordingActivityAttributes: ActivityAttributes {
    typealias ContentState = RecordingActivityContentState
    let startedAt: Date
}
