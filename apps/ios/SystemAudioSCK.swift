import Foundation
#if os(iOS) && canImport(ScreenCaptureKit)
import CoreMedia
import ScreenCaptureKit
import UIKit
#endif

struct SystemAudioFormat: Equatable {
    let sampleRate: Double
    let channels: Int
    let isFloat: Bool
    let bytesPerSample: Int
    let isBigEndian: Bool
    let isNonInterleaved: Bool

    var isValid: Bool {
        sampleRate.isFinite && sampleRate >= 8000 && sampleRate <= 192000
            && channels >= 1 && channels <= 8
            && (bytesPerSample == 2 || bytesPerSample == 4)
            && !(isFloat && bytesPerSample != 4)
    }

    var bytesPerFrame: Int { channels * bytesPerSample }
}

enum SystemAudioDecoder {
    static func decodeToMonoFloat(_ data: Data, format: SystemAudioFormat) -> [Float] {
        guard format.isValid, !data.isEmpty else { return [] }
        let bytesPerFrame = format.bytesPerFrame
        let frameCount = data.count / bytesPerFrame
        guard frameCount > 0 else { return [] }

        let ch = format.channels
        let bps = format.bytesPerSample
        let scale = 1.0 / Float(ch)
        var out = [Float](repeating: 0, count: frameCount)

        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return }
            func readSample(at byteOffset: Int) -> Float {
                if format.isFloat && bps == 4 {
                    var bits = UInt32()
                    memcpy(&bits, base.advanced(by: byteOffset), 4)
                    bits = format.isBigEndian ? UInt32(bigEndian: bits) : UInt32(littleEndian: bits)
                    let value = Float(bitPattern: bits)
                    return value.isFinite ? value : 0
                } else if !format.isFloat && bps == 2 {
                    var bits = UInt16()
                    memcpy(&bits, base.advanced(by: byteOffset), 2)
                    bits = format.isBigEndian ? UInt16(bigEndian: bits) : UInt16(littleEndian: bits)
                    return Float(Int16(bitPattern: bits)) / 32768.0
                } else if !format.isFloat && bps == 4 {
                    var bits = UInt32()
                    memcpy(&bits, base.advanced(by: byteOffset), 4)
                    bits = format.isBigEndian ? UInt32(bigEndian: bits) : UInt32(littleEndian: bits)
                    return Float(Int32(bitPattern: bits)) / 2147483648.0
                }
                return 0
            }

            if format.isNonInterleaved {
                let planeBytes = frameCount * bps
                for frame in 0..<frameCount {
                    var sum: Float = 0
                    for c in 0..<ch {
                        sum += readSample(at: c * planeBytes + frame * bps)
                    }
                    out[frame] = sum * scale
                }
            } else {
                for frame in 0..<frameCount {
                    var sum: Float = 0
                    let frameBase = frame * bytesPerFrame
                    for c in 0..<ch {
                        sum += readSample(at: frameBase + c * bps)
                    }
                    out[frame] = sum * scale
                }
            }
        }
        return out
    }
}

final class SystemAudioMixBuffer {
    static let defaultTargetRate = 16000
    static let defaultCapacitySeconds = 5

    private let lock = NSLock()
    private let targetRate: Double
    private let capacity: Int
    private var ring: [Float]
    private var readIndex = 0
    private var writeIndex = 0
    private var count = 0
    private var resampleRate: Double?
    private var resamplePosition = 0.0
    private var pendingInput: [Float] = []
    private var activeGeneration: UInt64 = 0
    private var _droppedCount = 0
    private var _receivedFrames = 0
    private var _hasNonZeroSample = false

    init(targetRate: Int = SystemAudioMixBuffer.defaultTargetRate,
         capacitySeconds: Int = SystemAudioMixBuffer.defaultCapacitySeconds) {
        self.targetRate = Double(max(8000, targetRate))
        let cap = max(1024, max(8000, targetRate) * max(1, capacitySeconds))
        self.capacity = cap
        self.ring = [Float](repeating: 0, count: cap)
    }

    var bufferedCount: Int {
        lock.lock(); defer { lock.unlock() }
        return count
    }

    var droppedCount: Int {
        lock.lock(); defer { lock.unlock() }
        return _droppedCount
    }

    var receivedFrames: Int {
        lock.lock(); defer { lock.unlock() }
        return _receivedFrames
    }

    var hasNonZeroSample: Bool {
        lock.lock(); defer { lock.unlock() }
        return _hasNonZeroSample
    }

    func reset() {
        lock.lock(); defer { lock.unlock() }
        activeGeneration = 0
        clearSamplesLocked()
    }

    func clearSamples() {
        lock.lock(); defer { lock.unlock() }
        clearSamplesLocked()
    }

    func setActiveGeneration(_ generation: UInt64) {
        lock.lock(); defer { lock.unlock() }
        activeGeneration = generation
        clearSamplesLocked()
    }

    private func clearSamplesLocked() {
        readIndex = 0
        writeIndex = 0
        count = 0
        resampleRate = nil
        resamplePosition = 0.0
        pendingInput.removeAll(keepingCapacity: false)
    }

    @discardableResult
    func push(rawData: Data, format: SystemAudioFormat, generation: UInt64? = nil) -> Int {
        let mono = SystemAudioDecoder.decodeToMonoFloat(rawData, format: format)
        guard !mono.isEmpty else { return 0 }
        return pushMono(mono, sampleRate: format.sampleRate, generation: generation)
    }

    @discardableResult
    func pushMono(_ samples: [Float], sampleRate: Double, generation: UInt64? = nil) -> Int {
        guard !samples.isEmpty, sampleRate.isFinite, sampleRate >= 8000, sampleRate <= 192000 else { return 0 }
        lock.lock(); defer { lock.unlock() }
        if let generation, generation != activeGeneration {
            return 0
        }

        _receivedFrames += samples.count
        if !_hasNonZeroSample && samples.contains(where: { $0.isFinite && $0 != 0 }) {
            _hasNonZeroSample = true
        }

        if resampleRate != sampleRate {
            resampleRate = sampleRate
            resamplePosition = 0.0
            pendingInput.removeAll(keepingCapacity: true)
        }

        let ratio = sampleRate / targetRate
        var pushed = 0
        if abs(ratio - 1.0) < 0.0001 {
            for s in samples {
                appendLocked(s.isFinite ? s : 0)
                pushed += 1
            }
            return pushed
        }

        pendingInput.append(contentsOf: samples)
        while true {
            let idx = Int(resamplePosition)
            guard idx + 1 < pendingInput.count else { break }
            let frac = Float(resamplePosition - Double(idx))
            let a = pendingInput[idx].isFinite ? pendingInput[idx] : 0
            let b = pendingInput[idx + 1].isFinite ? pendingInput[idx + 1] : 0
            appendLocked(a * (1.0 - frac) + b * frac)
            pushed += 1
            resamplePosition += ratio
        }
        let consumed = Int(resamplePosition)
        if consumed > 0 {
            let drop = min(consumed, pendingInput.count)
            pendingInput.removeFirst(drop)
            resamplePosition -= Double(drop)
        }
        return pushed
    }

    private func appendLocked(_ value: Float) {
        if count == capacity {
            readIndex = (readIndex + 1) % capacity
            count -= 1
            _droppedCount += 1
        }
        ring[writeIndex] = value
        writeIndex = (writeIndex + 1) % capacity
        count += 1
    }

    func mix(into micSamples: UnsafeMutableBufferPointer<Float>) {
        guard micSamples.count > 0 else { return }
        lock.lock(); defer { lock.unlock() }
        let n = micSamples.count
        for i in 0..<n {
            var sample = micSamples[i].isFinite ? micSamples[i] : 0
            if count > 0 {
                sample += ring[readIndex]
                readIndex = (readIndex + 1) % capacity
                count -= 1
            }
            if !sample.isFinite {
                sample = 0
            } else if sample > 1.0 {
                sample = 1.0
            } else if sample < -1.0 {
                sample = -1.0
            }
            micSamples[i] = sample
        }
    }

    func mix(into micSamples: inout [Float]) {
        micSamples.withUnsafeMutableBufferPointer { mix(into: $0) }
    }
}

enum SystemAudioState: Equatable {
    case idle
    case picking
    case active
    case cancelled
    case stoppedOnLock
    case stoppedBySystem(code: Int)
    case failed(reason: String)

    var canRestart: Bool {
        switch self {
        case .cancelled, .stoppedOnLock, .stoppedBySystem, .failed:
            return true
        case .idle, .picking, .active:
            return false
        }
    }

    var userMessage: String {
        switch self {
        case .idle:
            return ""
        case .picking:
            return "화면 공유 창에서 「전체 화면 공유」를 누르면 다른 앱 소리도 함께 녹음합니다. 화면 영상은 저장하지 않습니다."
        case .active:
            return "마이크와 다른 앱 소리를 함께 녹음하고 있습니다. 화면 영상은 저장하지 않습니다. 화면을 잠그면 다른 앱 소리만 멈추고 마이크 녹음은 계속됩니다."
        case .cancelled:
            return "다른 앱 소리 공유를 취소했습니다. 마이크 녹음은 계속되고 있습니다."
        case .stoppedOnLock:
            return "화면을 잠가 다른 앱 소리만 멈췄습니다. 마이크 녹음은 끊기지 않고 계속되고 있습니다. 잠금을 푼 뒤 아래 버튼으로 다른 앱 소리를 다시 켤 수 있습니다."
        case .stoppedBySystem:
            return "다른 앱 소리 공유가 멈췄습니다. 마이크 녹음은 계속되고 있습니다. 필요하면 아래 버튼으로 다시 켤 수 있습니다."
        case .failed(let reason):
            return "\(reason) 마이크 녹음은 계속되고 있습니다."
        }
    }
}

enum SystemAudioStopClassifier {
    static let streamErrorDomain = "com.apple.ScreenCaptureKit.SCStreamErrorDomain"
    static let userStoppedCode = -3817
    static let systemStoppedCode = -3821
    static let insufficientStorageCode = -3822
    static let notSupportedCode = -3823
    static let missingBackgroundModeCode = -3824

    static func classify(domain: String, code: Int, deviceLocked: Bool) -> SystemAudioState {
        let isStreamDomain = domain == streamErrorDomain || domain == "SCStreamErrorDomain"
        if isStreamDomain && code == userStoppedCode {
            return deviceLocked ? .stoppedOnLock : .stoppedBySystem(code: code)
        }
        if isStreamDomain {
            switch code {
            case systemStoppedCode:
                return .stoppedBySystem(code: code)
            case insufficientStorageCode:
                return .failed(reason: "저장 공간이 부족해 다른 앱 소리를 멈췄습니다.")
            case notSupportedCode:
                return .failed(reason: "이 기기에서는 다른 앱 소리 녹음을 지원하지 않습니다.")
            case missingBackgroundModeCode:
                return .failed(reason: "앱 설정 문제로 다른 앱 소리를 시작하지 못했습니다.")
            default:
                return .stoppedBySystem(code: code)
            }
        }
        return .failed(reason: "다른 앱 소리를 가져오지 못했습니다.")
    }

    static func shouldPromoteToLockStop(current: SystemAudioState, elapsedSinceStop: TimeInterval) -> Bool {
        guard case .stoppedBySystem(let code) = current else { return false }
        return code == userStoppedCode && elapsedSinceStop >= 0 && elapsedSinceStop <= 1.5
    }
}

final class SystemAudioSessionGate {
    private let lock = NSLock()
    private var generation: UInt64 = 0
    private var active = false
    private var picking = false
    private var capturing = false

    var currentGeneration: UInt64 {
        lock.lock(); defer { lock.unlock() }
        return generation
    }

    func beginPicking() -> UInt64 {
        lock.lock(); defer { lock.unlock() }
        generation &+= 1
        active = true
        picking = true
        capturing = false
        return generation
    }

    func canStart(generation candidate: UInt64) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return active && picking && candidate == generation && candidate != 0
    }

    func markStarted(generation candidate: UInt64) -> Bool {
        lock.lock(); defer { lock.unlock() }
        guard active && candidate == generation && candidate != 0 else { return false }
        picking = false
        capturing = true
        return true
    }

    func isCurrent(generation candidate: UInt64) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return active && candidate == generation && candidate != 0
    }

    func isCapturing(generation candidate: UInt64) -> Bool {
        lock.lock(); defer { lock.unlock() }
        return active && capturing && candidate == generation && candidate != 0
    }

    func capturingGeneration() -> UInt64? {
        lock.lock(); defer { lock.unlock() }
        return (active && capturing && generation != 0) ? generation : nil
    }

    @discardableResult
    func invalidate() -> UInt64 {
        lock.lock(); defer { lock.unlock() }
        generation &+= 1
        active = false
        picking = false
        capturing = false
        return generation
    }
}

#if os(iOS) && canImport(ScreenCaptureKit)
final class SystemAudioCoordinator: NSObject {
    static var isAvailable: Bool {
        if #available(iOS 27.0, *) {
            return SCContentSharingPicker.shared.isAvailable
        }
        return false
    }

    let mixBuffer = SystemAudioMixBuffer()
    private let gate = SystemAudioSessionGate()
    var onStateChange: ((SystemAudioState) -> Void)?
    private(set) var state: SystemAudioState = .idle {
        didSet {
            guard state != oldValue else { return }
            let next = state
            DispatchQueue.main.async { [weak self] in
                self?.onStateChange?(next)
            }
        }
    }

    private var impl: AnyObject?
    private var observers: [NSObjectProtocol] = []
    private var deviceLocked = false
    private var lastStopTime: Date?

    override init() {
        super.init()
        let center = NotificationCenter.default
        let lockToken = center.addObserver(
            forName: UIApplication.protectedDataWillBecomeUnavailableNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            guard let self else { return }
            self.deviceLocked = true
            self.promoteStopIfLocking()
        }
        let unlockToken = center.addObserver(
            forName: UIApplication.protectedDataDidBecomeAvailableNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            self?.deviceLocked = false
        }
        observers = [lockToken, unlockToken]
    }

    deinit {
        for token in observers { NotificationCenter.default.removeObserver(token) }
        teardown()
    }

    func startPicker() {
        guard #available(iOS 27.0, *) else {
            state = .failed(reason: "iOS 27 이상에서만 다른 앱 소리를 함께 녹음할 수 있습니다.")
            return
        }
        let engine = ensureImpl()
        let gen = gate.beginPicking()
        lastStopTime = nil
        mixBuffer.setActiveGeneration(gen)
        state = .picking
        engine.presentPicker(generation: gen)
    }

    func stop() {
        lastStopTime = nil
        gate.invalidate()
        mixBuffer.reset()
        if #available(iOS 27.0, *), let engine = impl as? SystemAudioSCKImpl {
            engine.stop()
        }
        state = .idle
    }

    func teardown() {
        lastStopTime = nil
        gate.invalidate()
        mixBuffer.reset()
        if #available(iOS 27.0, *), let engine = impl as? SystemAudioSCKImpl {
            engine.teardown()
        }
        impl = nil
        state = .idle
    }

    private func promoteStopIfLocking() {
        guard let stoppedAt = lastStopTime else { return }
        let elapsed = Date().timeIntervalSince(stoppedAt)
        if SystemAudioStopClassifier.shouldPromoteToLockStop(current: state, elapsedSinceStop: elapsed) {
            state = .stoppedOnLock
            DiagLog.record("sck_promoted_to_lock", ["elapsedMs": String(Int(elapsed * 1000))])
        }
    }

    @available(iOS 27.0, *)
    private func ensureImpl() -> SystemAudioSCKImpl {
        if let existing = impl as? SystemAudioSCKImpl {
            return existing
        }
        let created = SystemAudioSCKImpl(mixBuffer: mixBuffer, gate: gate) { [weak self] gen, event in
            guard let self else { return }
            switch event {
            case .started:
                guard self.gate.markStarted(generation: gen) else { return }
                self.lastStopTime = nil
                self.state = .active
            case .cancelled:
                guard self.gate.isCurrent(generation: gen) else { return }
                self.gate.invalidate()
                self.lastStopTime = nil
                self.mixBuffer.reset()
                self.state = .cancelled
            case .stopped(let domain, let code):
                guard self.gate.isCurrent(generation: gen) else { return }
                self.gate.invalidate()
                self.lastStopTime = Date()
                self.mixBuffer.reset()
                let classified = SystemAudioStopClassifier.classify(
                    domain: domain,
                    code: code,
                    deviceLocked: self.deviceLocked
                )
                self.state = classified
                DiagLog.record("sck_stopped", [
                    "domain": domain,
                    "code": String(code),
                    "locked": String(self.deviceLocked)
                ])
            case .failed(let reason):
                guard self.gate.isCurrent(generation: gen) else { return }
                self.gate.invalidate()
                self.lastStopTime = nil
                self.mixBuffer.reset()
                self.state = .failed(reason: reason)
            }
        }
        impl = created
        return created
    }
}

private enum SystemAudioSCKEvent {
    case started
    case cancelled
    case stopped(domain: String, code: Int)
    case failed(reason: String)
}

@available(iOS 27.0, *)
private final class SystemAudioSCKImpl: NSObject, SCContentSharingPickerObserver, SCStreamDelegate, SCStreamOutput, @unchecked Sendable {
    private let mixBuffer: SystemAudioMixBuffer
    private let gate: SystemAudioSessionGate
    private let onEvent: (UInt64, SystemAudioSCKEvent) -> Void
    private let sampleQueue = DispatchQueue(label: "realminute.systemaudio.sck")
    private var stream: SCStream?
    private var pickerGeneration: UInt64 = 0
    private var streamGeneration: UInt64 = 0
    private var observed = false

    init(mixBuffer: SystemAudioMixBuffer, gate: SystemAudioSessionGate, onEvent: @escaping (UInt64, SystemAudioSCKEvent) -> Void) {
        self.mixBuffer = mixBuffer
        self.gate = gate
        self.onEvent = onEvent
        super.init()
    }

    deinit {
        teardown()
    }

    private func emit(_ generation: UInt64, _ event: SystemAudioSCKEvent) {
        DispatchQueue.main.async { [weak self] in
            self?.onEvent(generation, event)
        }
    }

    func presentPicker(generation: UInt64) {
        stop()
        pickerGeneration = generation
        let picker = SCContentSharingPicker.shared
        if !observed {
            picker.add(self)
            observed = true
        }
        var configuration = SCContentSharingPickerConfiguration()
        configuration.showsMicrophoneControl = false
        picker.defaultConfiguration = configuration
        picker.isActive = true
        picker.present()
        DiagLog.record("sck_picker_presented")
    }

    func stop() {
        let current = stream
        stream = nil
        pickerGeneration = 0
        streamGeneration = 0
        SCContentSharingPicker.shared.isActive = false
        current?.stopCapture { error in
            if let error {
                let ns = error as NSError
                DiagLog.record("sck_stop_capture_error", ["domain": ns.domain, "code": String(ns.code)])
            }
        }
    }

    func teardown() {
        stop()
        if observed {
            SCContentSharingPicker.shared.remove(self)
            observed = false
        }
    }

    func contentSharingPicker(_ picker: SCContentSharingPicker, didCancelFor stream: SCStream?) {
        let gen = pickerGeneration
        pickerGeneration = 0
        SCContentSharingPicker.shared.isActive = false
        DiagLog.record("sck_picker_cancelled")
        emit(gen, .cancelled)
    }

    func contentSharingPickerStartDidFailWithError(_ error: any Error) {
        let gen = pickerGeneration
        pickerGeneration = 0
        SCContentSharingPicker.shared.isActive = false
        let ns = error as NSError
        DiagLog.record("sck_picker_failed", ["domain": ns.domain, "code": String(ns.code)])
        emit(gen, .failed(reason: "화면 공유 창을 열지 못했습니다."))
    }

    func contentSharingPicker(_ picker: SCContentSharingPicker, didUpdateWith filter: SCContentFilter, for current: SCStream?) {
        let gen = pickerGeneration
        DispatchQueue.main.async { [weak self] in
            self?.startStream(filter: filter, generation: gen)
        }
    }

    private func startStream(filter: SCContentFilter, generation: UInt64) {
        guard stream == nil, gate.canStart(generation: generation) else { return }
        pickerGeneration = 0
        let configuration = SCStreamConfiguration()
        configuration.capturesAudio = true
        configuration.excludesCurrentProcessAudio = true
        configuration.sampleRate = 48_000
        configuration.channelCount = 1
        configuration.width = 2
        configuration.height = 2

        let created = SCStream(filter: filter, configuration: configuration, delegate: self)
        do {
            try created.addStreamOutput(self, type: .audio, sampleHandlerQueue: sampleQueue)
        } catch {
            let ns = error as NSError
            DiagLog.record("sck_add_output_failed", ["domain": ns.domain, "code": String(ns.code)])
            SCContentSharingPicker.shared.isActive = false
            emit(generation, .failed(reason: "다른 앱 소리 연결을 준비하지 못했습니다."))
            return
        }
        stream = created
        streamGeneration = generation
        created.startCapture { [weak self] error in
            guard let self else { return }
            if let error {
                let ns = error as NSError
                DiagLog.record("sck_start_failed", ["domain": ns.domain, "code": String(ns.code)])
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.stream === created, self.gate.isCurrent(generation: generation) else { return }
                    self.stop()
                    self.onEvent(generation, .stopped(domain: ns.domain, code: ns.code))
                }
            } else {
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.stream === created, self.gate.isCurrent(generation: generation) else {
                        created.stopCapture { _ in }
                        return
                    }
                    DiagLog.record("sck_capturing")
                    self.onEvent(generation, .started)
                }
            }
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of type: SCStreamOutputType) {
        guard type == .audio,
              let activeGen = gate.capturingGeneration(),
              let description = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(description)?.pointee else {
            return
        }
        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        let isBigEndian = (asbd.mFormatFlags & kAudioFormatFlagIsBigEndian) != 0
        let isNonInterleaved = (asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0
        let format = SystemAudioFormat(
            sampleRate: asbd.mSampleRate,
            channels: Int(asbd.mChannelsPerFrame),
            isFloat: isFloat,
            bytesPerSample: Int(asbd.mBitsPerChannel) / 8,
            isBigEndian: isBigEndian,
            isNonInterleaved: isNonInterleaved
        )
        guard format.isValid else { return }

        do {
            try sampleBuffer.withAudioBufferList { list, _ in
                if format.isNonInterleaved && list.count > 1 {
                    let expectedSize = list[0].mDataByteSize
                    guard expectedSize > 0 else { return }
                    var combined = Data()
                    combined.reserveCapacity(Int(expectedSize) * list.count)
                    for buffer in list {
                        guard let ptr = buffer.mData, buffer.mDataByteSize == expectedSize else { return }
                        combined.append(Data(bytes: ptr, count: Int(buffer.mDataByteSize)))
                    }
                    let planarFormat = SystemAudioFormat(
                        sampleRate: format.sampleRate,
                        channels: list.count,
                        isFloat: format.isFloat,
                        bytesPerSample: format.bytesPerSample,
                        isBigEndian: format.isBigEndian,
                        isNonInterleaved: true
                    )
                    mixBuffer.push(rawData: combined, format: planarFormat, generation: activeGen)
                } else {
                    for buffer in list {
                        guard let ptr = buffer.mData, buffer.mDataByteSize > 0 else { continue }
                        let raw = Data(bytes: ptr, count: Int(buffer.mDataByteSize))
                        mixBuffer.push(rawData: raw, format: format, generation: activeGen)
                    }
                }
            }
        } catch {
            return
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: any Error) {
        let ns = error as NSError
        DispatchQueue.main.async { [weak self] in
            guard let self, self.stream === stream else { return }
            let gen = self.streamGeneration
            self.stream = nil
            self.streamGeneration = 0
            SCContentSharingPicker.shared.isActive = false
            self.onEvent(gen, .stopped(domain: ns.domain, code: ns.code))
        }
    }
}
#endif
