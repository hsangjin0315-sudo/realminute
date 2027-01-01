#!/usr/bin/env python3
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

IOS = Path(__file__).resolve().parents[1]


def source(name):
    return (IOS / f"{name}.swift").read_text()


def between(text, first, last):
    start = text.index(first)
    return text[start:text.index(last, start)]


def method(text, name):
    return re.search(r"^    (?:private )?func " + name + r"\(.*?^    }$", text, re.M | re.S)[0]


def recording_code():
    app = source("App")
    mic = source("Microphone")
    widget = source("LiveActivityWidget")
    button = between(widget, "Button(intent: ", ") {").removeprefix("Button(intent: ")
    start = method(app, "startNativeRecording")
    stop = method(app, "stopNativeRecording")
    reset = method(app, "resetAccountState")
    sync = method(app, "syncAccountFromServer")
    code = "\n".join([
        source("Tests/recording_controls_check"),
        between(app, "private let notificationHandlerName", "@main"),
        between(source("LocalNotifications"), "enum LocalNotificationPermission", "final class LocalNotificationBridge"),
        source("RecordingActivityAttributes").replace("import ActivityKit", ""),
        source("LiveActivityController").replace("import ActivityKit", "").replace("import UIKit", ""),
        source("RecordingControlIntent"),
        "func button(_ action: RecordingIntentAction, activityID: String) -> RecordingControlIntent {",
        button, "}",
        between(app, "final class App:", "final class ShellController:"),
        "extension ShellController {",
        between(app, "    @available(iOS 17.0, *)\n    func handleRecordingIntent", "    private func clearRootSubviews"),
        method(app, "teardown"),
        method(app, "isBridgeAllowed"),
        between(app, "    private func revokeNotifications", "    private func reply(id:"),
        between(app, "    func webView(_ webView: WKWebView, didStartProvisionalNavigation", "    func webViewWebContentProcessDidTerminate"),
        sync[:sync.index("            case .bindNew:")],
        '            case .bindNew: fatalError("unexpected account switch")', "            }", "        }", "    }",
        reset[:reset.index("        dismissSystemAudioConsentAlert()")],
        between(reset, "        interruptRecording()", "        for (_, entry)"), "    }",
        start[:start.index("                    if self.autoSegmentUploadEnabled")],
        '                    let startedPayload = ["ok": true]',
        start[start.index("                    completion(startedPayload)"):],
        stop[:stop.index("        let finalBytes")],
        between(stop, "        let saved = mic.stop", "        if let uploader"),
        stop[stop.index("        let result: [String: Any]"):],
        *[method(app, name) for name in (
            "recordingStateChanged", "recordingEnded", "recordingResult", "recordingBannerText",
            "resumeInterruptedRecording", "interruptRecording", "showPersonalPCHome", "recordingSnapshot"
        )], "}",
        between(mic, "enum RecordingState:", "    func setMixSamples"),
        "    var running: Bool { engine.isRunning }",
        "    func setMixSamples(_ handler: Any?) {}",
        "    func start(in vault: Vault, interrupted: @escaping () -> Void) throws {",
        "        let format = engine",
        between(mic, "            let recorder = try RecordingStream", "            installInputTap"),
        "        try engine.start()\n    }",
        between(mic, "    static func retryDelay", "    func start(in vault:"),
        between(mic, "    func pauseForControl", "    private func installInputTap"),
        "    func installInputTap(on: AVAudioEngine, format: AVAudioEngine, recorder: RecordingStream, interrupted: @escaping () -> Void) {}",
        mic[mic.index("    private func resumeEngine"):],
        "enum UploadSidecar {", between(source("SegmentUploader"), "    static func url(for clipURL:", "    static func load(for clipURL:"), "}",
    ])
    scope = between(app, "    private var boundScope:", "    private var accountEpoch")
    prompt = between(app, "    private var signInPrompt", "    private weak var signInAlert")
    return (code.replace("    var boundScope: String?", scope)
            .replace("    var signInPrompt = SignInPrompt()", prompt).replace("private ", "fileprivate "))


def check_metadata(app):
    passed = True
    for bundle in (app, app / "PlugIns/MinuteLiveActivity.appex"):
        metadata = json.loads((bundle / "Metadata.appintents/extract.actionsdata").read_bytes())
        controls = metadata["actions"]["RecordingControlIntent"]
        inputs = {p["name"] for p in controls["parameters"]}
        ok = inputs == {"action", "activityID"}
        print("PASS" if ok else "FAIL", bundle.name, "control parameters", sorted(inputs), flush=True)
        passed &= ok
    return passed


def main():
    metadata = check_metadata(Path(sys.argv[1]))
    with tempfile.TemporaryDirectory(prefix="recording-controls-") as folder:
        work = Path(folder)
        swift = work / "Controls.swift"
        swift.write_text(recording_code())
        subprocess.run(["xcrun", "swiftc", "-swift-version", "5", "-module-cache-path", str(work / "modules"),
                        "-o", str(work / "check"), str(swift), *[str(IOS / f"{name}.swift") for name in
                        ("Contract", "Bridge", "Vault", "LiveActivityModel", "QuickRecordingIntent")]], check=True)
        rc = subprocess.run([str(work / "check"), str(work)], timeout=60).returncode
        return rc or int(not metadata)


if __name__ == "__main__":
    sys.exit(main())
