import Foundation

private var failures = 0

private func check(_ condition: Bool, _ name: String) {
    print("\(condition ? "PASS" : "FAIL") \(name)")
    if !condition { failures += 1 }
}

private final class FakeTransport: SegmentUploadTransport {
    var calls = [String]()
    var chunks = [Int: Data]()
    var discardAnswer: Result<Bool, SegmentTransportError> = .success(true)
    var startFailure: SegmentTransportError?

    func segmentStart(accountScope: String, expectedPCID: String, recordingKey: String, startedAt: String,
                      meetingDate: String, permit: PCPermit) throws -> SegmentStartResult {
        if let startFailure { throw startFailure }
        return SegmentStartResult(sessionID: "synthetic-meeting")
    }

    func segmentChunks(accountScope: String, expectedPCID: String, sessionID: String, recordingKey: String,
                       firstSeq: Int, sizes: [Int], payload: Data, permit: PCPermit) throws -> SegmentChunksResult {
        var offset = 0
        for (index, size) in sizes.enumerated() {
            chunks[firstSeq + index] = payload.subdata(in: offset..<offset + size)
            offset += size
        }
        calls.append("chunks")
        return SegmentChunksResult(missing: [])
    }

    func segmentReceipts(accountScope: String, expectedPCID: String, sessionID: String, recordingKey: String,
                         permit: PCPermit) throws -> SegmentReceiptsResult {
        let receipts = chunks.mapValues { SegmentChunkReceipt(len: $0.count, sha: SegmentMath.sha256Hex($0)) }
        return SegmentReceiptsResult(receipts: receipts, complete: calls.contains { $0.hasPrefix("stop") }, status: "recording")
    }

    func segmentStop(accountScope: String, expectedPCID: String, sessionID: String, recordingKey: String,
                     chunkTotal: Int, durationSeconds: Double, interrupted: Bool, permit: PCPermit) throws {
        calls.append(interrupted ? "stop-interrupted" : "stop")
    }

    func segmentDiscard(accountScope: String, expectedPCID: String, sessionID: String, permit: PCPermit) throws -> Bool {
        calls.append("discard")
        return try discardAnswer.get()
    }
}

private let scope = String(repeating: "d", count: 64)

private func run(_ url: URL, _ transport: FakeTransport, request: Bool) -> (SegmentUploadStatus?, Bool) {
    let done = DispatchSemaphore(value: 0)
    var last: SegmentUploadStatus?
    var completed = false
    let uploader = SegmentUploader(
        clipURL: url, meetingDate: "2026-12-01", sidecar: UploadSidecar.load(for: url)!, transport: transport,
        permitProvider: { PCPermit(accountScope: scope) }, finalized: true, isPartial: false,
        onStatus: { status in
            last = status
            switch status {
            case .retrying, .blocked: done.signal()
            default: break
            }
        },
        onComplete: { _, _ in completed = true; done.signal() }
    )
    if request { uploader.requestDiscard() }
    uploader.start()
    _ = done.wait(timeout: .now() + 10)
    uploader.cancel()
    return (last, completed)
}

private func checkDiscardUpload() throws {
    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("rm-discard-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    let audio = Data(repeating: 3, count: 48_000)
    func recorded(_ name: String) throws -> URL {
        let url = folder.appendingPathComponent("\(name).ready")
        try audio.write(to: url)
        try UploadSidecar(pcID: "synthetic-pc", accountScope: scope, recordingKey: name, sessionID: nil,
                          startedAt: "2026-12-01T01:00:00Z", confirmedSeq: -1, stopped: false,
                          blockedReason: nil).save(for: url)
        return url
    }

    let cancelled = try recorded("cancelled")
    let pc = FakeTransport()
    let (status, completed) = run(cancelled, pc, request: true)
    check(pc.calls == ["chunks", "discard"] && pc.chunks.count == 2,
          "a cancelled recording sends all its audio and is trashed instead of finished")
    check(status == .discarded && completed && UploadSidecar.load(for: cancelled)?.stopped == true
        && (try? Data(contentsOf: cancelled)) == audio, "and keeps the file on the phone")

    let offline = try recorded("offline")
    let away = FakeTransport()
    away.startFailure = .transient("offline")
    _ = run(offline, away, request: true)
    check(UploadSidecar.load(for: offline)?.discard == true, "a cancel while offline is remembered")
    let back = FakeTransport()
    back.discardAnswer = .failure(.transient("lost"))
    _ = run(offline, back, request: false)
    check(UploadSidecar.load(for: offline)?.stopped == false, "a failed move to the trash is tried again")
    back.discardAnswer = .success(true)
    _ = run(offline, back, request: false)
    check(back.calls.last == "discard" && !back.calls.contains("stop"), "after the app restarts too")

    let refused = try recorded("refused")
    let no = FakeTransport()
    no.discardAnswer = .success(false)
    let (kept, _) = run(refused, no, request: true)
    check(no.calls == ["chunks", "discard", "stop-interrupted"] && kept == .discardRefused,
          "a refused cancel finishes and saves the meeting")
}

private func checkWebFinish() throws {
    let key = String(repeating: "0123456789abcdef", count: 2)
    let claim = BridgeRequest.parse(["id": "1", "action": "claimRecording", "key": key])?.action
    check(claim == .claimRecording(key), "a page can claim the finish of a recording")
    check(BridgeRequest.parse(["id": "1", "action": "claimRecording", "key": "../x"]) == nil,
          "but only with a recording key")
    check(BridgeRequest.parse(["id": "1", "action": "setSystemAudio", "on": true])?.action == .setSystemAudio(true)
          && BridgeRequest.parse(["id": "1", "action": "setSystemAudio"]) == nil, "a page turns system audio on or off")
    let start = BridgeRequest.parse(["id": "1", "action": "startRecording", "withSystemAudio": true,
                                     "startFields": ["backup_of": "synthetic-meeting"]])?.action
    check(start == .startRecording(["backup_of": "synthetic-meeting"], withSystemAudio: true),
          "a joint recording starts with system audio")

    let folder = FileManager.default.temporaryDirectory.appendingPathComponent("rm-claim-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: folder) }
    let url = folder.appendingPathComponent("claimed.ready")
    let audio = Data(repeating: 3, count: 48_000)
    try audio.write(to: url)
    var sidecar = UploadSidecar(pcID: "synthetic-pc", accountScope: scope, recordingKey: key, sessionID: nil,
                                startedAt: "2026-12-01T01:00:00Z", confirmedSeq: -1, stopped: false,
                                blockedReason: nil)
    sidecar.webFinish = true
    try sidecar.save(for: url)
    check(RecordingClaim.state(sidecar, audioBytes: audio.count)["state"] as? String == "uploading",
          "a claimed recording is uploading until the server has it")
    let pc = FakeTransport()
    let (status, completed) = run(url, pc, request: false)
    check(status == .handedOver && completed && pc.calls == ["chunks"], "its audio is sent and the page stops it")
    let state = RecordingClaim.state(UploadSidecar.load(for: url)!, audioBytes: audio.count)
    check(state["state"] as? String == "uploaded" && state["sessionId"] as? String == "synthetic-meeting"
          && state["chunkTotal"] as? Int == 2 && state["durationSeconds"] as? Double == 1.5,
          "and the page is told what to stop")
}

private func isSaved(_ value: Any?) -> Bool {
    (value as? [String: Any])?["saved"] as? Bool == true
}

@main
struct RecordingHandoffCheck {
    static func main() throws {
        check(BridgeRequest.parse(["id": "1", "action": "getRecordingState"])?.action == .getRecordingState,
              "a page can ask for the recording")

        let live: [String: Any] = ["state": "recording", "startedAt": 1000]
        let saved: [String: Any] = ["saved": true]

        var same = RecordingHandoff()
        same.shownOnCurrentPage()
        same.ended(saved)
        check(same.handOver(recording: nil)["finished"] == nil, "a result its page received is not shown again")

        var reloaded = RecordingHandoff()
        reloaded.shownOnCurrentPage()
        reloaded.pageReplaced()
        let taken = reloaded.handOver(recording: live)
        check(taken["active"] as? Bool == true && taken["startedAt"] as? Int == 1000,
              "a new page is told about the recording")
        reloaded.ended(saved)
        check(reloaded.handOver(recording: nil)["finished"] == nil, "the page that took over receives the result")

        var gone = RecordingHandoff()
        gone.shownOnCurrentPage()
        gone.pageReplaced()
        gone.ended(saved)
        let late = gone.handOver(recording: nil)
        check(late["active"] as? Bool == false && isSaved(late["finished"]),
              "a result no page received reaches the next page")
        check(gone.handOver(recording: nil)["finished"] == nil, "and only once")

        var other = RecordingHandoff()
        other.ended(saved)
        other.forget()
        check(other.handOver(recording: nil)["finished"] == nil, "an account reset drops the undelivered result")

        check(BridgeRequest.parse(["id": "1", "action": "discardRecording"])?.action == .discardRecording,
              "a page can ask to discard the recording")
        try checkDiscardUpload()
        try checkWebFinish()

        print("failures: \(failures)")
        exit(failures == 0 ? 0 : 1)
    }
}
