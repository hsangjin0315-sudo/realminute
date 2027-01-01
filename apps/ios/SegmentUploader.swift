import CryptoKit
import Darwin
import Foundation

enum SegmentConstants {
    static let bytesPerSecond = 32_000
    static let chunksPerRequest = 10
    static let wavHeaderSize = 44
    static let sampleRate = 16_000
    static let backoffDelays: [TimeInterval] = [1, 2, 4, 8, 16, 30]
}

enum SegmentMath {
    static func wavHeader(sampleRate: Int = SegmentConstants.sampleRate) -> Data {
        var header = Data()
        header.reserveCapacity(SegmentConstants.wavHeaderSize)
        func put<T: FixedWidthInteger>(_ value: T) {
            withUnsafeBytes(of: value.littleEndian) { header.append(contentsOf: $0) }
        }
        header.append(Data("RIFF".utf8))
        put(UInt32.max)
        header.append(Data("WAVEfmt ".utf8))
        put(UInt32(16))
        put(UInt16(1))
        put(UInt16(1))
        put(UInt32(sampleRate))
        put(UInt32(sampleRate * 2))
        put(UInt16(2))
        put(UInt16(16))
        header.append(Data("data".utf8))
        put(UInt32.max)
        return header
    }

    static func chunkCount(totalBytes: Int, finalized: Bool) -> Int {
        let evenBytes = max(0, totalBytes & ~1)
        if evenBytes == 0 { return 0 }
        if finalized {
            return (evenBytes + SegmentConstants.bytesPerSecond - 1) / SegmentConstants.bytesPerSecond
        }
        return evenBytes / SegmentConstants.bytesPerSecond
    }

    static func readChunk(
        fd: Int32,
        seq: Int,
        totalBytes: Int,
        sampleRate: Int = SegmentConstants.sampleRate
    ) throws -> Data {
        let evenBytes = totalBytes & ~1
        let offset = seq * SegmentConstants.bytesPerSecond
        guard seq >= 0, offset < evenBytes else { throw Failure.invalid }
        let length = min(SegmentConstants.bytesPerSecond, evenBytes - offset)
        guard length > 0, length % 2 == 0 else { throw Failure.invalid }
        var pcm = Data(count: length)
        let readCount = pcm.withUnsafeMutableBytes { raw -> Int in
            guard let base = raw.baseAddress else { return -1 }
            var done = 0
            while done < length {
                let n = Darwin.pread(fd, base + done, length - done, off_t(offset + done))
                if n <= 0 {
                    if n < 0 && errno == EINTR { continue }
                    return -1
                }
                done += n
            }
            return done
        }
        guard readCount == length else { throw Failure.unavailable }
        if seq == 0 {
            var framed = wavHeader(sampleRate: sampleRate)
            framed.append(pcm)
            return framed
        }
        return pcm
    }

    static func readChunk(
        url: URL,
        seq: Int,
        totalBytes: Int,
        sampleRate: Int = SegmentConstants.sampleRate
    ) throws -> Data {
        let fd = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW)
        guard fd >= 0 else { throw Failure.unavailable }
        defer { Darwin.close(fd) }
        return try readChunk(fd: fd, seq: seq, totalBytes: totalBytes, sampleRate: sampleRate)
    }

    static func sha256Hex(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

struct UploadSidecar: Codable, Equatable {
    var pcID: String
    var accountScope: String
    var recordingKey: String
    var sessionID: String?
    var startedAt: String
    var confirmedSeq: Int
    var stopped: Bool
    var blockedReason: String?
    var startFields: [String: String]? = nil
    var discard: Bool? = nil
    var webFinish: Bool? = nil
    static let serverPrefix = "server:"

    static func recordingKey(from clipKey: String) -> String {
        clipKey.lowercased().replacingOccurrences(of: "-", with: "")
    }

    static func url(for clipURL: URL) -> URL {
        clipURL.deletingPathExtension().appendingPathExtension("upload")
    }

    static func load(for clipURL: URL) -> UploadSidecar? {
        let sidecarURL = url(for: clipURL)
        guard let data = try? Data(contentsOf: sidecarURL) else { return nil }
        return try? JSONDecoder().decode(UploadSidecar.self, from: data)
    }

    func save(for clipURL: URL) throws {
        let sidecarURL = Self.url(for: clipURL)
        let data = try JSONEncoder().encode(self)
        #if os(iOS)
        try data.write(to: sidecarURL, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        #else
        try data.write(to: sidecarURL, options: .atomic)
        #endif
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: sidecarURL.path)
    }

    static func relocate(from sourceClipURL: URL, to destinationClipURL: URL) {
        let oldURL = url(for: sourceClipURL)
        let newURL = url(for: destinationClipURL)
        guard let sidecar = load(for: sourceClipURL) else { return }
        try? sidecar.save(for: destinationClipURL)
        if oldURL.standardizedFileURL != newURL.standardizedFileURL {
            try? FileManager.default.removeItem(at: oldURL)
        }
    }
}

enum SegmentUploadStatus: Equatable {
    case idle
    case uploading(uploadedSeconds: Int)
    case retrying(uploadedSeconds: Int, message: String)
    case loginRequired(uploadedSeconds: Int)
    case finishing(remainingSeconds: Int)
    case completed(sessionID: String)
    case blocked(reason: String, message: String)
    case legacyPC
    case discarded
    case discardRefused
    case handedOver
}

enum RecordingClaim {
    static func state(_ sidecar: UploadSidecar, audioBytes: Int) -> [String: Any] {
        if sidecar.discard == true { return ["ok": true, "state": "discarded"] }
        if let reason = sidecar.blockedReason {
            return ["ok": true, "state": "blocked", "message": message(for: reason)]
        }
        guard sidecar.stopped, let sessionID = sidecar.sessionID else { return ["ok": true, "state": "uploading"] }
        return [
            "ok": true,
            "state": "uploaded",
            "sessionId": sessionID,
            "chunkTotal": SegmentMath.chunkCount(totalBytes: audioBytes, finalized: true),
            "durationSeconds": Double(audioBytes & ~1) / Double(SegmentConstants.bytesPerSecond)
        ]
    }

    private static func message(for reason: String) -> String {
        switch reason {
        case "trashed":
            return "회의가 휴지통에 있어 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."
        case "backup_refused":
            return "함께 녹음에 붙이지 못했습니다. 녹음은 이 iPhone에 남아 있습니다."
        default:
            return "서버로 올리지 못했습니다. 녹음은 이 iPhone에 남아 있습니다."
        }
    }
}

struct SegmentStartResult: Equatable {
    let sessionID: String
}

struct SegmentChunkReceipt: Equatable {
    let len: Int
    let sha: String
}

struct SegmentReceiptsResult: Equatable {
    let receipts: [Int: SegmentChunkReceipt]
    let complete: Bool
    let status: String
}

struct SegmentChunksResult: Equatable {
    let missing: [Int]
}

enum SegmentTransportError: Error, Equatable {
    case sessionMismatch
    case trashed
    case pcOnlyExcluded
    case legacyPC
    case chunkConflict
    case audioDamaged
    case sessionCompleted
    case chunkGap(missing: [Int])
    case revoked
    case accountMismatch
    case sessionExpired
    case backupRefused
    case transient(String)
}

protocol SegmentUploadTransport {
    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        startFields: [String: String],
        permit: PCPermit
    ) throws -> SegmentStartResult
    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        permit: PCPermit
    ) throws -> SegmentStartResult

    func segmentChunks(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        firstSeq: Int,
        sizes: [Int],
        payload: Data,
        permit: PCPermit
    ) throws -> SegmentChunksResult

    func segmentReceipts(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        permit: PCPermit
    ) throws -> SegmentReceiptsResult

    func segmentStop(
        accountScope: String,
        expectedPCID: String,
        sessionID: String,
        recordingKey: String,
        chunkTotal: Int,
        durationSeconds: Double,
        interrupted: Bool,
        permit: PCPermit
    ) throws

    /// False when the server refuses the cancel and the meeting must be saved instead.
    func segmentDiscard(accountScope: String, expectedPCID: String, sessionID: String, permit: PCPermit) throws -> Bool
}

extension SegmentUploadTransport {
    func segmentDiscard(accountScope: String, expectedPCID: String, sessionID: String, permit: PCPermit) throws -> Bool {
        false
    }
}

extension SegmentUploadTransport {
    func segmentStart(
        accountScope: String,
        expectedPCID: String,
        recordingKey: String,
        startedAt: String,
        meetingDate: String,
        startFields: [String: String],
        permit: PCPermit
    ) throws -> SegmentStartResult {
        try segmentStart(accountScope: accountScope, expectedPCID: expectedPCID, recordingKey: recordingKey,
                         startedAt: startedAt, meetingDate: meetingDate, permit: permit)
    }
}

final class SegmentUploader {
    private let queue = DispatchQueue(label: "realminute.segment.uploader")
    private let lock = NSLock()
    private let transport: SegmentUploadTransport
    private let permitProvider: () -> PCPermit?
    private let sampleRate: Int
    private let meetingDate: String
    private var clipURL: URL
    private var sidecar: UploadSidecar
    private var activeWriter: PCMWriter?
    private var detaching = false
    private var finalized: Bool
    private var isPartial: Bool
    private var totalBytesOverride: Int?
    private var cancelled = false
    private var running = false
    private var retryWork: DispatchWorkItem?
    private var retryAttempt = 0 {
        didSet {
            lock.lock()
            waiting = retryAttempt > 0
            lock.unlock()
        }
    }
    private var waiting = false
    private let onStatus: (SegmentUploadStatus) -> Void
    private let onComplete: (URL, Bool) -> Void

    init(
        clipURL: URL,
        meetingDate: String,
        sampleRate: Int = SegmentConstants.sampleRate,
        sidecar: UploadSidecar,
        transport: SegmentUploadTransport,
        permitProvider: @escaping () -> PCPermit?,
        activeWriter: PCMWriter? = nil,
        finalized: Bool = false,
        isPartial: Bool = false,
        onStatus: @escaping (SegmentUploadStatus) -> Void,
        onComplete: @escaping (URL, Bool) -> Void
    ) {
        self.clipURL = clipURL
        self.meetingDate = meetingDate
        self.sampleRate = sampleRate
        self.sidecar = sidecar
        self.transport = transport
        self.permitProvider = permitProvider
        self.activeWriter = activeWriter
        self.finalized = finalized
        self.isPartial = isPartial
        self.onStatus = onStatus
        self.onComplete = onComplete
    }

    var recordingKey: String {
        lock.lock()
        defer { lock.unlock() }
        return sidecar.recordingKey
    }

    var isWaiting: Bool {
        lock.lock()
        defer { lock.unlock() }
        return waiting
    }

    func claimFinish() {
        lock.lock()
        sidecar.webFinish = true
        lock.unlock()
        saveSidecar()
    }

    var currentClipURL: URL {
        lock.lock()
        defer { lock.unlock() }
        return clipURL
    }

    func start() {
        wake()
    }

    func wake() {
        lock.lock()
        guard !cancelled, !detaching else {
            lock.unlock()
            return
        }
        retryWork?.cancel()
        retryWork = nil
        if running {
            lock.unlock()
            return
        }
        running = true
        lock.unlock()
        queue.async { [weak self] in
            self?.runLoop()
        }
    }

    func detachWriter() {
        lock.lock()
        activeWriter = nil
        detaching = true
        retryWork?.cancel()
        retryWork = nil
        lock.unlock()
    }

    func markFinalized(newClipURL: URL? = nil, totalBytes: Int, isPartial: Bool) {
        lock.lock()
        if let newClipURL {
            self.clipURL = newClipURL
        }
        self.activeWriter = nil
        self.detaching = false
        self.finalized = true
        self.isPartial = isPartial
        self.totalBytesOverride = totalBytes
        lock.unlock()
        wake()
    }

    func requestDiscard() {
        lock.lock()
        sidecar.discard = true
        lock.unlock()
        saveSidecar()
    }

    func cancel() {
        lock.lock()
        cancelled = true
        retryWork?.cancel()
        retryWork = nil
        lock.unlock()
    }

    private func isCancelled() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }

    private func scheduleRetry(delay: TimeInterval) {
        lock.lock()
        guard !cancelled else {
            running = false
            lock.unlock()
            return
        }
        retryWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.lock.lock()
            self.retryWork = nil
            guard !self.cancelled else {
                self.running = false
                self.lock.unlock()
                return
            }
            self.running = true
            self.lock.unlock()
            self.runLoop()
        }
        retryWork = work
        running = false
        lock.unlock()
        queue.asyncAfter(deadline: .now() + delay, execute: work)
    }

    private func currentTotalBytes() -> Int {
        lock.lock()
        let writer = activeWriter
        let overrideBytes = totalBytesOverride
        let url = clipURL
        lock.unlock()
        if let writer {
            return writer.byteCount
        }
        if let overrideBytes {
            return overrideBytes
        }
        return (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
    }

    private func readChunk(seq: Int, totalBytes: Int) throws -> Data {
        lock.lock()
        let writer = activeWriter
        let url = clipURL
        lock.unlock()
        if let writer {
            let evenBytes = totalBytes & ~1
            let offset = seq * SegmentConstants.bytesPerSecond
            guard seq >= 0, offset < evenBytes else { throw Failure.invalid }
            let length = min(SegmentConstants.bytesPerSecond, evenBytes - offset)
            guard length > 0, length % 2 == 0 else { throw Failure.invalid }
            if let pcm = writer.readBytes(offset: offset, length: length) {
                if seq == 0 {
                    var framed = SegmentMath.wavHeader(sampleRate: sampleRate)
                    framed.append(pcm)
                    return framed
                }
                return pcm
            }
        }
        return try SegmentMath.readChunk(url: url, seq: seq, totalBytes: totalBytes, sampleRate: sampleRate)
    }

    private func saveSidecar() {
        lock.lock()
        let copy = sidecar
        let url = clipURL
        lock.unlock()
        try? copy.save(for: url)
    }

    private func finishUpload(chunkCount: Int, url: URL, partial: Bool, status: SegmentUploadStatus) {
        lock.lock()
        sidecar.stopped = true
        sidecar.confirmedSeq = max(sidecar.confirmedSeq, chunkCount - 1)
        let finalSidecar = sidecar
        cancelled = true
        running = false
        lock.unlock()
        try? finalSidecar.save(for: url)
        onStatus(status)
        onComplete(url, partial)
    }

    private func finishBlocked(reason: String, message: String) {
        lock.lock()
        sidecar.blockedReason = reason
        let copy = sidecar
        let url = clipURL
        running = false
        cancelled = true
        lock.unlock()
        try? copy.save(for: url)
        onStatus(.blocked(reason: reason, message: message))
    }

    private func isDetaching() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        return detaching
    }

    private func runLoop() {
        defer {
            lock.lock()
            if retryWork == nil {
                running = false
            }
            lock.unlock()
        }
        guard !isCancelled(), !isDetaching() else { return }
        lock.lock()
        let sidecarSnapshot = sidecar
        lock.unlock()
        if sidecarSnapshot.stopped, let sid = sidecarSnapshot.sessionID {
            onStatus(.completed(sessionID: sid))
            return
        }
        if let reason = sidecarSnapshot.blockedReason {
            onStatus(.blocked(reason: reason, message: Self.blockedMessage(for: reason)))
            return
        }
        guard let permit = permitProvider(), permit.isValid else {
            return
        }
        guard permit.accountScope == sidecarSnapshot.accountScope else {
            onStatus(.blocked(reason: "account_mismatch", message: "다른 계정으로 바뀌어 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."))
            return
        }

        do {
            let startResult = try transport.segmentStart(
                accountScope: sidecarSnapshot.accountScope,
                expectedPCID: sidecarSnapshot.pcID,
                recordingKey: sidecarSnapshot.recordingKey,
                startedAt: sidecarSnapshot.startedAt,
                meetingDate: meetingDate,
                startFields: sidecarSnapshot.startFields ?? [:],
                permit: permit
            )
            guard !isCancelled() else { return }
            lock.lock()
            let existingSID = sidecar.sessionID
            if existingSID == nil {
                sidecar.sessionID = startResult.sessionID
            }
            lock.unlock()
            if let existingSID, existingSID != startResult.sessionID {
                finishBlocked(
                    reason: "session_mismatch",
                    message: "PC의 회의 연결이 달라져 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."
                )
                return
            }
            if existingSID == nil {
                saveSidecar()
            }
            let sessionID = startResult.sessionID

            let initialReceipts = try transport.segmentReceipts(
                accountScope: sidecarSnapshot.accountScope,
                expectedPCID: sidecarSnapshot.pcID,
                sessionID: sessionID,
                recordingKey: sidecarSnapshot.recordingKey,
                permit: permit
            )
            guard !isCancelled(), !isDetaching() else { return }

            let totalBytes = currentTotalBytes()
            lock.lock()
            let isFinal = finalized
            let partial = isPartial
            let urlSnapshot = clipURL
            lock.unlock()
            let available = SegmentMath.chunkCount(totalBytes: totalBytes, finalized: isFinal)

            var missing: [Int] = []
            for seq in 0..<available {
                if initialReceipts.receipts[seq] == nil {
                    missing.append(seq)
                }
            }

            var idx = 0
            while idx < missing.count {
                guard !isCancelled(), !isDetaching(), permit.isValid else { return }
                let firstSeq = missing[idx]
                var batchSeqs = [firstSeq]
                idx += 1
                while idx < missing.count
                        && batchSeqs.count < SegmentConstants.chunksPerRequest
                        && missing[idx] == batchSeqs.last! + 1 {
                    batchSeqs.append(missing[idx])
                    idx += 1
                }
                var payload = Data()
                var sizes: [Int] = []
                for seq in batchSeqs {
                    let chunk = try readChunk(seq: seq, totalBytes: totalBytes)
                    sizes.append(chunk.count)
                    payload.append(chunk)
                }
                _ = try transport.segmentChunks(
                    accountScope: sidecar.accountScope,
                    expectedPCID: sidecar.pcID,
                    sessionID: sessionID,
                    recordingKey: sidecar.recordingKey,
                    firstSeq: firstSeq,
                    sizes: sizes,
                    payload: payload,
                    permit: permit
                )
                lock.lock()
                let uploadedCount = max(sidecar.confirmedSeq + 1, batchSeqs.last! + 1)
                sidecar.confirmedSeq = uploadedCount - 1
                lock.unlock()
                saveSidecar()
                retryAttempt = 0
                if isFinal {
                    onStatus(.finishing(remainingSeconds: max(0, available - uploadedCount)))
                } else {
                    onStatus(.uploading(uploadedSeconds: uploadedCount))
                }
            }

            if isFinal {
                let latestTotal = currentTotalBytes()
                let latestCount = SegmentMath.chunkCount(totalBytes: latestTotal, finalized: true)
                if latestCount > available {
                    scheduleRetry(delay: 0.2)
                    return
                }
                lock.lock()
                let discard = sidecar.discard == true
                let handOver = !discard && sidecar.webFinish == true
                lock.unlock()
                if discard, try transport.segmentDiscard(
                    accountScope: sidecar.accountScope,
                    expectedPCID: sidecar.pcID,
                    sessionID: sessionID,
                    permit: permit
                ) {
                    finishUpload(chunkCount: latestCount, url: urlSnapshot, partial: partial, status: .discarded)
                    return
                }
                if !handOver { try transport.segmentStop(
                    accountScope: sidecar.accountScope,
                    expectedPCID: sidecar.pcID,
                    sessionID: sessionID,
                    recordingKey: sidecar.recordingKey,
                    chunkTotal: latestCount,
                    durationSeconds: Double(latestTotal & ~1) / Double(SegmentConstants.bytesPerSecond),
                    interrupted: discard || sidecar.pcID.hasPrefix(UploadSidecar.serverPrefix),
                    permit: permit
                ) }
                guard !isCancelled() else { return }
                let verified = try transport.segmentReceipts(
                    accountScope: sidecar.accountScope,
                    expectedPCID: sidecar.pcID,
                    sessionID: sessionID,
                    recordingKey: sidecar.recordingKey,
                    permit: permit
                )
                guard handOver || verified.complete, verified.receipts.count >= latestCount else {
                    throw SegmentTransportError.transient("receipt_incomplete")
                }
                for seq in 0..<latestCount {
                    let local = try readChunk(seq: seq, totalBytes: latestTotal)
                    let expectedSha = SegmentMath.sha256Hex(local)
                    guard let receipt = verified.receipts[seq],
                          receipt.len == local.count,
                          receipt.sha == expectedSha else {
                        finishBlocked(
                            reason: "chunk_conflict",
                            message: "PC의 저장 내용과 iPhone 녹음이 맞지 않아 완료 표시를 보류했습니다. 녹음은 이 iPhone에 남아 있습니다."
                        )
                        return
                    }
                }
                finishUpload(chunkCount: latestCount, url: urlSnapshot, partial: partial,
                             status: discard ? .discardRefused : handOver ? .handedOver : .completed(sessionID: sessionID))
                return
            }

            retryAttempt = 0
            onStatus(.uploading(uploadedSeconds: max(0, available)))
            scheduleRetry(delay: TimeInterval(SegmentConstants.chunksPerRequest))
        } catch SegmentTransportError.legacyPC {
            lock.lock()
            sidecar.blockedReason = "legacy_pc"
            let copy = sidecar
            let url = clipURL
            cancelled = true
            running = false
            lock.unlock()
            try? copy.save(for: url)
            onStatus(.legacyPC)
        } catch SegmentTransportError.backupRefused {
            finishBlocked(reason: "backup_refused", message: Self.blockedMessage(for: "backup_refused"))
        } catch SegmentTransportError.sessionCompleted {
            finishBlocked(reason: "session_completed", message: Self.blockedMessage(for: "session_completed"))
        } catch SegmentTransportError.pcOnlyExcluded {
            finishBlocked(reason: "pc_only_excluded", message: Self.blockedMessage(for: "pc_only_excluded"))
        } catch SegmentTransportError.trashed {
            finishBlocked(reason: "trashed", message: Self.blockedMessage(for: "trashed"))
        } catch SegmentTransportError.chunkConflict {
            finishBlocked(reason: "chunk_conflict", message: Self.blockedMessage(for: "chunk_conflict"))
        } catch SegmentTransportError.audioDamaged {
            finishBlocked(reason: "audio_damaged", message: Self.blockedMessage(for: "audio_damaged"))
        } catch SegmentTransportError.revoked {
            finishBlocked(reason: "revoked", message: Self.blockedMessage(for: "revoked"))
        } catch SegmentTransportError.accountMismatch {
            onStatus(.blocked(reason: "account_mismatch", message: Self.blockedMessage(for: "account_mismatch")))
        } catch SegmentTransportError.chunkGap {
            scheduleRetry(delay: 1)
        } catch SegmentTransportError.sessionExpired {
            guard !isCancelled(), !isDetaching() else { return }
            let delay = SegmentConstants.backoffDelays[min(retryAttempt, SegmentConstants.backoffDelays.count - 1)]
            retryAttempt += 1
            onStatus(.loginRequired(uploadedSeconds: max(0, sidecar.confirmedSeq + 1)))
            scheduleRetry(delay: delay)
        } catch {
            guard !isCancelled(), !isDetaching() else { return }
            let delay = SegmentConstants.backoffDelays[min(retryAttempt, SegmentConstants.backoffDelays.count - 1)]
            retryAttempt += 1
            let uploaded = max(0, sidecar.confirmedSeq + 1)
            onStatus(.retrying(uploadedSeconds: uploaded, message: "PC에 닿지 않아 iPhone에 모으고 있습니다. 녹음은 계속됩니다."))
            scheduleRetry(delay: delay)
        }
    }

    static func blockedMessage(for reason: String) -> String {
        switch reason {
        case "pc_only_excluded":
            return "PC에서 ‘PC 전용’으로 설정된 회의라 더 올리지 않습니다. 녹음은 이 iPhone에 남아 있습니다."
        case "trashed":
            return "PC에서 회의가 휴지통으로 이동해 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."
        case "chunk_conflict":
            return "PC에 같은 번호의 다른 음성이 있어 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."
        case "audio_damaged":
            return "PC에서 녹음 손상이 확인돼 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."
        case "revoked":
            return "PC에서 이 기기 연결이 해제됐습니다. 다시 연결하세요. 녹음은 이 iPhone에 남아 있습니다."
        case "account_mismatch":
            return "PC의 계정이 달라 올리기를 멈췄습니다. 녹음은 이 iPhone에 남아 있습니다."
        case "session_completed":
            return "PC에서 이미 끝난 회의입니다. 녹음은 이 iPhone에 남아 있습니다."
        case "backup_refused":
            return "함께 녹음에 붙이지 못했습니다. 녹음은 이 iPhone에 남아 있습니다."
        default:
            return "PC로 올리지 못했습니다. 녹음은 이 iPhone에 남아 있습니다."
        }
    }
}
