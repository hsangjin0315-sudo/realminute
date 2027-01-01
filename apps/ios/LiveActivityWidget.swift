import ActivityKit
import AppIntents
import SwiftUI
import WidgetKit

@main
struct MinuteLiveActivity: Widget {
    var body: some WidgetConfiguration {
        ActivityConfiguration(for: RecordingActivityAttributes.self) { context in
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text(LiveActivityCopy.title)
                        .font(.headline)
                    Spacer()
                    Text(LiveActivityCopy.visibleText(phase: context.state.phase))
                        .font(.subheadline.weight(.semibold))
                }
                if context.state.phase == .recording {
                    Text(timerInterval: context.attributes.startedAt...Date.distantFuture, countsDown: false)
                        .font(.title2.monospacedDigit())
                }
                HStack(spacing: 8) {
                    controlButton(phase: context.state.phase, activityID: context.activityID)
                    controlButton(label: LiveActivityCopy.stopLabel, action: .stop, activityID: context.activityID)
                }
            }
            .padding(14)
            .activityBackgroundTint(Color.black.opacity(0.6))
            .activitySystemActionForegroundColor(Color.white)
        } dynamicIsland: { context in
            DynamicIsland {
                DynamicIslandExpandedRegion(.leading) {
                    Text(LiveActivityCopy.title)
                }
                DynamicIslandExpandedRegion(.trailing) {
                    Text(LiveActivityCopy.visibleText(phase: context.state.phase))
                }
                DynamicIslandExpandedRegion(.bottom) {
                    HStack(spacing: 8) {
                        controlButton(phase: context.state.phase, activityID: context.activityID)
                        controlButton(label: LiveActivityCopy.stopLabel, action: .stop, activityID: context.activityID)
                    }
                }
            } compactLeading: {
                Text(LiveActivityCopy.title)
            } compactTrailing: {
                Text(LiveActivityCopy.visibleText(phase: context.state.phase))
            } minimal: {
                Image(systemName: context.state.phase == .paused ? "pause.fill" : "mic.fill")
            }
            .widgetURL(URL(string: "realminute://recording"))
        }
    }

    @ViewBuilder
    private func controlButton(phase: LiveActivityPhase, activityID: String) -> some View {
        if phase == .recording {
            controlButton(label: LiveActivityCopy.pauseLabel, action: .pause, activityID: activityID)
        } else {
            controlButton(label: LiveActivityCopy.resumeLabel, action: .resume, activityID: activityID)
        }
    }

    @ViewBuilder
    private func controlButton(label: String, action: RecordingIntentAction, activityID: String) -> some View {
        Button(intent: RecordingControlIntent(action: action, activityID: activityID)) {
            Text(label)
                .font(.subheadline.weight(.semibold))
                .frame(maxWidth: .infinity, minHeight: 36)
        }
        .buttonStyle(.plain)
        .background(Color.white.opacity(0.18), in: RoundedRectangle(cornerRadius: 8))
    }
}
