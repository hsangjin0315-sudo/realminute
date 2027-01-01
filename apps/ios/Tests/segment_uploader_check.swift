import Foundation

private struct LegacyFakeTransport: SegmentUploadTransport {
    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        permit: PCPermit
    ) throws -> SegmentStartResult {
        throw SegmentTransportError.legacyPC
    }

    func segmentChunks(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        firstSeq: Int,
        sizes: [Int],
        payload: Data,
        permit: PCPermit
    ) throws -> SegmentChunksResult {
        fatalError("unused")
    }

    func segmentReceipts(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        permit: PCPermit
    ) throws -> SegmentReceiptsResult {
        fatalError("unused")
    }

    func segmentStop(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        chunkTotal: Int,
        durationSeconds: Double,
        interrupted: Bool,
        permit: PCPermit
    ) throws {
        fatalError("unused")
    }
}

private final class RecordingFakeTransport: SegmentUploadTransport {
    private let lock = NSLock()
    private var chunks = [Int: Data]()
    var startCalls = 0
    var chunkCalls = 0
    var stopped = false

    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        permit: PCPermit
    ) throws -> SegmentStartResult {
        lock.lock()
        startCalls += 1
        lock.unlock()
        return SegmentStartResult(sessionID: "sid-detach")
    }

    func segmentChunks(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        firstSeq: Int,
        sizes: [Int],
        payload: Data,
        permit: PCPermit
    ) throws -> SegmentChunksResult {
        lock.lock()
        defer { lock.unlock() }
        chunkCalls += 1
        var cursor = payload.startIndex
        for (idx, size) in sizes.enumerated() {
            chunks[firstSeq + idx] = Data(payload[cursor..<(cursor + size)])
            cursor += size
        }
        return SegmentChunksResult(missing: [])
    }

    func segmentReceipts(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        permit: PCPermit
    ) throws -> SegmentReceiptsResult {
        lock.lock()
        defer { lock.unlock() }
        var receipts = [Int: SegmentChunkReceipt]()
        for (seq, data) in chunks {
            receipts[seq] = SegmentChunkReceipt(len: data.count, sha: SegmentMath.sha256Hex(data))
        }
        return SegmentReceiptsResult(receipts: receipts, complete: stopped, status: stopped ? "stopped" : "recording")
    }

    func segmentStop(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        chunkTotal: Int,
        durationSeconds: Double,
        interrupted: Bool,
        permit: PCPermit
    ) throws {
        lock.lock()
        stopped = true
        lock.unlock()
    }
}

private func check(_ condition: Bool, _ label: String) {
    if !condition {
        fputs("FAIL: \(label)\n", stderr)
        exit(1)
    }
    print("PASS: \(label)")
}

@main
struct SegmentUploaderCheck {
    static func main() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("rm-seg-check-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let scope = String(repeating: "a", count: 64)
        let vault = try Vault(scope: scope, root: root)

        // 1. Sidecar relocate keeps .upload intact across .part -> .ready -> .done
        let partURL = vault.folder.appendingPathComponent("2026-12-23_16000_00000000-0000-0000-0000-000000000001.part")
        let readyURL = partURL.deletingPathExtension().appendingPathExtension("ready")
        let doneURL = partURL.deletingPathExtension().appendingPathExtension("done")
        let sidecar = UploadSidecar(
            pcID: "pc-test",
            accountScope: scope,
            recordingKey: String(repeating: "1", count: 32),
            sessionID: "sid-1",
            startedAt: "2026-12-23T00:00:00Z",
            confirmedSeq: 0,
            stopped: false,
            blockedReason: nil
        )
        try sidecar.save(for: partURL)
        UploadSidecar.relocate(from: partURL, to: readyURL)
        check(UploadSidecar.load(for: readyURL)?.sessionID == "sid-1", "sidecar survives .part -> .ready relocate")
        UploadSidecar.relocate(from: readyURL, to: doneURL)
        check(UploadSidecar.load(for: doneURL)?.sessionID == "sid-1", "sidecar survives .ready -> .done relocate")

        // 2. PCMWriter.readBytes is lock-safe across finish() and concurrent reads
        let writer = try PCMWriter(vault, rate: 16000)
        let sampleData = Data((0..<32000).map { UInt8($0 & 0xFF) })
        try writer.append(sampleData)
        check(writer.readBytes(offset: 0, length: 32000) == sampleData, "readBytes returns committed PCM while open")

        let group = DispatchGroup()
        let readerQueue = DispatchQueue(label: "test.reader", attributes: .concurrent)
        for _ in 0..<4 {
            group.enter()
            readerQueue.async {
                for _ in 0..<200 {
                    if let chunk = writer.readBytes(offset: 0, length: 32000) {
                        if chunk.count != 32000 {
                            fputs("FAIL: truncated read\n", stderr)
                            exit(1)
                        }
                    }
                }
                group.leave()
            }
        }
        try writer.finish(interrupted: false)
        group.wait()
        check(writer.readBytes(offset: 0, length: 32000) == nil, "readBytes returns nil cleanly after finish()")

        // 3. legacy_pc is persisted to disk
        let legacyURL = vault.folder.appendingPathComponent("2026-12-23_16000_00000000-0000-0000-0000-000000000002.ready")
        try sampleData.write(to: legacyURL)
        let legacySidecar = UploadSidecar(
            pcID: "pc-test",
            accountScope: scope,
            recordingKey: String(repeating: "2", count: 32),
            sessionID: nil,
            startedAt: "2026-12-23T00:00:00Z",
            confirmedSeq: -1,
            stopped: false,
            blockedReason: nil
        )
        try legacySidecar.save(for: legacyURL)
        let done = DispatchSemaphore(value: 0)
        let permit = PCPermit(accountScope: scope)
        let uploader = SegmentUploader(
            clipURL: legacyURL,
            meetingDate: "2026-12-23",
            sidecar: legacySidecar,
            transport: LegacyFakeTransport(),
            permitProvider: { permit },
            finalized: true,
            onStatus: { status in
                if status == .legacyPC { done.signal() }
            },
            onComplete: { _, _ in }
        )
        uploader.start()
        check(done.wait(timeout: .now() + 3) == .success, "uploader emits .legacyPC")
        check(UploadSidecar.load(for: legacyURL)?.blockedReason == "legacy_pc", "legacy_pc persisted to sidecar on disk")

        let detachWriter = try PCMWriter(vault, rate: 16000)
        try detachWriter.append(sampleData)
        let detachPartURL = detachWriter.clip.url
        let detachReadyURL = detachPartURL.deletingPathExtension().appendingPathExtension("ready")
        let detachSidecar = UploadSidecar(
            pcID: "pc-test",
            accountScope: scope,
            recordingKey: String(repeating: "3", count: 32),
            sessionID: nil,
            startedAt: "2026-12-23T00:00:00Z",
            confirmedSeq: -1,
            stopped: false,
            blockedReason: nil
        )
        try detachSidecar.save(for: detachPartURL)
        let detachTransport = RecordingFakeTransport()
        let statusLock = NSLock()
        var sawRetryDuringDetach = false
        var completed = false
        let finishSem = DispatchSemaphore(value: 0)
        let detachUploader = SegmentUploader(
            clipURL: detachPartURL,
            meetingDate: "2026-12-23",
            sidecar: detachSidecar,
            transport: detachTransport,
            permitProvider: { permit },
            activeWriter: detachWriter,
            finalized: false,
            onStatus: { status in
                statusLock.lock()
                if case .retrying = status { sawRetryDuringDetach = true }
                if case .completed = status {
                    completed = true
                    finishSem.signal()
                }
                statusLock.unlock()
            },
            onComplete: { _, _ in }
        )
        detachUploader.detachWriter()
        try detachWriter.finish(interrupted: false)
        UploadSidecar.relocate(from: detachPartURL, to: detachReadyURL)
        detachUploader.wake()
        Thread.sleep(forTimeInterval: 0.25)
        check(detachTransport.startCalls == 0 && detachTransport.chunkCalls == 0, "no start or stale .part read between detachWriter and markFinalized")
        statusLock.lock()
        let retried = sawRetryDuringDetach
        statusLock.unlock()
        check(!retried, "no retrying status emitted between detachWriter and markFinalized")
        detachUploader.markFinalized(newClipURL: detachReadyURL, totalBytes: sampleData.count, isPartial: false)
        check(finishSem.wait(timeout: .now() + 3) == .success && completed, "uploader completes cleanly after markFinalized")
    }
}
