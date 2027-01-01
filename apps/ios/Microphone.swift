import AVFoundation
import Foundation
import UIKit

enum DiagLog {
    private static let queue = DispatchQueue(label: "realminute.bg.diag")
    private static let maxBytes = 256 * 1024
    private static let formatter: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return f
    }()

    static var fileURL: URL? {
        FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first?
            .appendingPathComponent("bg-record-diag.log")
    }

    static func appStateName() -> String {
        switch UIApplication.shared.applicationState {
        case .active: return "active"
        case .inactive: return "inactive"
        case .background: return "background"
        @unknown default: return "unknown"
        }
    }

    static func record(_ event: String, _ fields: [String: String] = [:]) {
        let stamp = formatter.string(from: Date())
        let details = fields.keys.sorted().map { "\($0)=\(fields[$0]!)" }.joined(separator: " ")
        let line = details.isEmpty ? "\(stamp) \(event)\n" : "\(stamp) \(event) \(details)\n"
        queue.async {
            guard let url = fileURL, let data = line.data(using: .utf8) else { return }
            let fm = FileManager.default
            func protect(_ targetURL: URL) {
                try? fm.setAttributes(
                    [.posixPermissions: 0o600, .protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
                    ofItemAtPath: targetURL.path
                )
                var target = targetURL
                var values = URLResourceValues()
                values.isExcludedFromBackup = true
                try? target.setResourceValues(values)
            }
            if !fm.fileExists(atPath: url.path) {
                fm.createFile(
                    atPath: url.path,
                    contents: nil,
                    attributes: [.posixPermissions: 0o600, .protectionKey: FileProtectionType.completeUntilFirstUserAuthentication]
                )
                protect(url)
            } else if let size = (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize), size > maxBytes {
                try? data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
                protect(url)
                return
            }
            guard let handle = try? FileHandle(forWritingTo: url) else { return }
            defer { try? handle.close() }
            do {
                try handle.seekToEnd()
                try handle.write(contentsOf: data)
            } catch {}
        }
    }
}

final class RecordingStream {
    static let seconds = 45 * 60
    static let rate = 16000
    private var converter: AVAudioConverter
    let writer: PCMWriter
    private let mixLock = NSLock()
    private var mixSamples: ((UnsafeMutableBufferPointer<Float>) -> Void)?
    private var mixScratch: [Float] = []
    var clipURL: URL { writer.clip.url }

    func setMixSamples(_ handler: ((UnsafeMutableBufferPointer<Float>) -> Void)?) {
        mixLock.lock()
        mixSamples = handler
        mixLock.unlock()
    }

    private func currentMixSamples() -> ((UnsafeMutableBufferPointer<Float>) -> Void)? {
        mixLock.lock()
        let handler = mixSamples
        mixLock.unlock()
        return handler
    }
    private let output: AVAudioPCMBuffer
    private var rate: Int
    private var expected: AVAudioFramePosition?
    private var frames = 0
    private var written = 0
    private var failed = false
    private var finished = false
    var hasPartialSamples: Bool {
        let size = try? writer.clip.url.resourceValues(forKeys: [.fileSizeKey]).fileSize
        return (size ?? 0) >= 2
    }
    var atLimit: Bool { written >= Self.seconds * Self.rate }
    var remaining: Int { max(0, Self.seconds - written / Self.rate) }

    func resetTimeline() {
        expected = nil
    }

    func reconfigureInput(rate newRate: Int) throws {
        guard !finished, !failed, (8000...192000).contains(newRate),
              let input = AVAudioFormat(standardFormatWithSampleRate: Double(newRate), channels: 1),
              let target = AVAudioFormat(standardFormatWithSampleRate: Double(Self.rate), channels: 1),
              let nextConverter = AVAudioConverter(from: input, to: target) else { throw Failure.invalid }
        converter = nextConverter
        rate = newRate
        expected = nil
        frames = Int(Int64(written) * Int64(newRate) / Int64(Self.rate))
    }

    init(in vault: Vault, rate: Int) throws {
        guard (8000...192000).contains(rate),
              let input = AVAudioFormat(standardFormatWithSampleRate: Double(rate), channels: 1),
              let target = AVAudioFormat(standardFormatWithSampleRate: Double(Self.rate), channels: 1),
              let converter = AVAudioConverter(from: input, to: target),
              let output = AVAudioPCMBuffer(pcmFormat: target, frameCapacity: 4096) else { throw Failure.invalid }
        self.converter = converter
        self.output = output
        self.rate = rate
        writer = try PCMWriter(vault, rate: Self.rate)
    }

    func accept(_ samples: [Float], position: AVAudioFramePosition) throws {
        guard !finished, !failed else { throw Failure.unavailable }
        if atLimit { return }
        do {
            try require(expected == nil || expected == position)
            let count = min(samples.count, rate * Self.seconds - frames)
            try require(count > 0)
            expected = position + Int64(count)
            frames += count
            try convert(samples.prefix(count))
        } catch {
            failed = true
            throw error
        }
    }

    private func convert(_ samples: ArraySlice<Float>) throws {
        var offset = 0
        let flushing = samples.isEmpty
        let format = converter.inputFormat
        while true {
            var error: NSError?
            var inputError = false
            output.frameLength = 0
            let previous = offset
            let status = converter.convert(to: output, error: &error) { requested, state in
                let n = min(Int(requested), samples.count - offset)
                guard n > 0 else {
                    state.pointee = flushing ? .endOfStream : .noDataNow
                    return nil
                }
                guard let input = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n)),
                      let data = input.floatChannelData else {
                    inputError = true
                    state.pointee = .noDataNow
                    return nil
                }
                samples.withUnsafeBufferPointer { data[0].assign(from: $0.baseAddress! + offset, count: n) }
                input.frameLength = AVAudioFrameCount(n)
                offset += n
                state.pointee = .haveData
                return input
            }
            guard !inputError, error == nil, status != .error, let data = output.floatChannelData else { throw Failure.invalid }
            let n = min(Int(output.frameLength), Self.seconds * Self.rate - written)
            if n > 0 {
                if let mixer = currentMixSamples() {
                    if mixScratch.count < n { mixScratch = [Float](repeating: 0, count: n) }
                    for i in 0..<n { mixScratch[i] = data[0][i] }
                    let encoded: Data = mixScratch.withUnsafeMutableBufferPointer { buf in
                        let slice = UnsafeMutableBufferPointer(start: buf.baseAddress, count: n)
                        mixer(slice)
                        return PCMWriter.encode(UnsafeBufferPointer(slice))
                    }
                    try writer.append(encoded)
                } else {
                    try writer.append(PCMWriter.encode(UnsafeBufferPointer(start: data[0], count: n)))
                }
                written += n
            }
            if written == Self.seconds * Self.rate { return }
            if status == .endOfStream { try require(flushing); return }
            if status == .inputRanDry && offset == samples.count && !flushing { return }
            try require(n > 0 || previous != offset)
        }
    }

    func finish(interrupted: Bool) throws {
        try require(!finished)
        finished = true
        do { try convert([]) } catch { failed = true }
        if atLimit && written != Self.seconds * Self.rate { failed = true }
        try writer.finish(interrupted: failed || (interrupted && !atLimit))
    }
}

enum RecordingState: String, Equatable {
    case recording
    case interrupted
    case resumed
}

enum InterruptionAction: Equatable {
    case pause
    case resume
    case stop
    case ignore
}

final class Microphone {
    private let engine = AVAudioEngine()
    private let queue = DispatchQueue(label: "phone.pcm")
    private let slots = DispatchSemaphore(value: 16)
    private var stream: RecordingStream?
    private var observers = [NSObjectProtocol]()
    private var accepting = true
    private var failed = false
    private enum PauseReason { case manual, interruption }
    private var pauseReason: PauseReason?
    var manuallyPaused: Bool { pauseReason == .manual }
    private var onInterrupted: (() -> Void)?
    private var retryWorkItem: DispatchWorkItem?
    private var retryAttempt = 0
    private var interruptionBeganAt: Date?
    private var totalGapSeconds: TimeInterval = 0
    private var waitingForFirstBuffer = true
    private var firstBufferTag = "first_buffer_after_start"
    private(set) var retainedPart = false
    var activeClipURL: URL? { stream?.clipURL }
    var activeWriter: PCMWriter? { stream?.writer }
    var missedSeconds: Int {
        let ongoing = interruptionBeganAt.map { max(0, Date().timeIntervalSince($0)) } ?? 0
        return Int((totalGapSeconds + ongoing).rounded())
    }
    var progress: ((Int) -> Void)?
    var stateChanged: ((RecordingState) -> Void)?
    var silence: ((Bool) -> Void)?
    private var silenceWatch = MicSilence()

    func setMixSamples(_ handler: ((UnsafeMutableBufferPointer<Float>) -> Void)?) {
        stream?.setMixSamples(handler)
    }

    static func retryDelay(forAttempt attempt: Int) -> TimeInterval {
        let delays: [TimeInterval] = [0.5, 1.0, 2.0, 4.0, 8.0]
        return delays[min(max(0, attempt), delays.count - 1)]
    }

    static func interruptionAction(typeRaw: UInt?, optionsRaw: UInt?) -> InterruptionAction {
        guard let typeRaw, let type = AVAudioSession.InterruptionType(rawValue: typeRaw) else {
            return .ignore
        }
        switch type {
        case .began:
            return .pause
        case .ended:
            return .resume
        @unknown default:
            return .ignore
        }
    }

    func start(in vault: Vault, interrupted: @escaping () -> Void) throws {
        let audio = AVAudioSession.sharedInstance()
        try audio.setCategory(.playAndRecord, mode: .default, options: [.mixWithOthers, .defaultToSpeaker])
        try audio.setActive(true)
        do {
            let input = engine.inputNode
            let format = input.outputFormat(forBus: 0)
            guard format.channelCount > 0, format.commonFormat == .pcmFormatFloat32,
                  !format.isInterleaved, (8000...192000).contains(format.sampleRate),
                  format.sampleRate.rounded() == format.sampleRate else { throw Failure.unavailable }
            let recorder = try RecordingStream(in: vault, rate: Int(format.sampleRate))
            stream = recorder
            onInterrupted = interrupted
            waitingForFirstBuffer = true
            firstBufferTag = "first_buffer_after_start"
            installInputTap(on: input, format: format, recorder: recorder, interrupted: interrupted)
            let interruptionToken = NotificationCenter.default.addObserver(
                forName: AVAudioSession.interruptionNotification,
                object: nil,
                queue: .main
            ) { [weak self] note in
                guard let self = self else { return }
                let typeRaw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
                let optionsRaw = note.userInfo?[AVAudioSessionInterruptionOptionKey] as? UInt
                let reasonRaw: UInt?
                if #available(iOS 14.5, *) {
                    reasonRaw = note.userInfo?[AVAudioSessionInterruptionReasonKey] as? UInt
                } else {
                    reasonRaw = nil
                }
                self.handleInterruption(typeRaw: typeRaw, optionsRaw: optionsRaw, reasonRaw: reasonRaw, interrupted: interrupted)
            }
            let resetToken = NotificationCenter.default.addObserver(
                forName: AVAudioSession.mediaServicesWereResetNotification,
                object: nil,
                queue: .main
            ) { _ in
                DiagLog.record("media_services_reset", ["appState": DiagLog.appStateName()])
                interrupted()
            }
            let configToken = NotificationCenter.default.addObserver(
                forName: .AVAudioEngineConfigurationChange,
                object: nil,
                queue: .main
            ) { [weak self] _ in
                self?.handleConfigurationChange(interrupted: interrupted)
            }
            let routeToken = NotificationCenter.default.addObserver(
                forName: AVAudioSession.routeChangeNotification,
                object: nil,
                queue: .main
            ) { note in
                let reasonRaw = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt
                let inputs = AVAudioSession.sharedInstance().currentRoute.inputs.map { $0.portType.rawValue }.joined(separator: ",")
                let outputs = AVAudioSession.sharedInstance().currentRoute.outputs.map { $0.portType.rawValue }.joined(separator: ",")
                DiagLog.record("route_change", [
                    "reason": reasonRaw.map(String.init) ?? "nil",
                    "inputs": inputs.isEmpty ? "none" : inputs,
                    "outputs": outputs.isEmpty ? "none" : outputs,
                    "appState": DiagLog.appStateName()
                ])
            }
            observers = [interruptionToken, resetToken, configToken, routeToken]
            try engine.start()
            DiagLog.record("start", [
                "rate": String(Int(format.sampleRate)),
                "channels": String(format.channelCount),
                "isRunning": String(engine.isRunning),
                "category": audio.category.rawValue,
                "mode": audio.mode.rawValue,
                "appState": DiagLog.appStateName()
            ])
        } catch {
            _ = stop(interrupted: true)
            throw error
        }
    }

    func pauseForControl() {
        guard stream != nil, !manuallyPaused else { return }
        pause(.manual)
    }

    func resumeForControl() {
        if manuallyPaused { pauseReason = .interruption }
        retryResumeIfNeeded()
    }

    private func pause(_ reason: PauseReason) {
        retryWorkItem?.cancel()
        retryWorkItem = nil
        retryAttempt = 0
        if interruptionBeganAt == nil {
            interruptionBeganAt = Date()
        }
        pauseReason = reason
        engine.pause()
        stateChanged?(.interrupted)
    }

    private func handleInterruption(typeRaw: UInt?, optionsRaw: UInt?, reasonRaw: UInt? = nil, interrupted: @escaping () -> Void) {
        guard stream != nil else { return }
        let hasShouldResume = AVAudioSession.InterruptionOptions(rawValue: optionsRaw ?? 0).contains(.shouldResume)
        let action = Self.interruptionAction(typeRaw: typeRaw, optionsRaw: optionsRaw)
        switch action {
        case .pause:
            DiagLog.record("interruption_began", [
                "type": typeRaw.map(String.init) ?? "nil",
                "options": optionsRaw.map(String.init) ?? "nil",
                "reason": reasonRaw.map(String.init) ?? "nil",
                "isRunning": String(engine.isRunning),
                "appState": DiagLog.appStateName()
            ])
            if !manuallyPaused { pause(.interruption) }
        case .resume:
            DiagLog.record("interruption_ended", [
                "type": typeRaw.map(String.init) ?? "nil",
                "options": optionsRaw.map(String.init) ?? "nil",
                "shouldResume": String(hasShouldResume),
                "reason": reasonRaw.map(String.init) ?? "nil",
                "isRunning": String(engine.isRunning),
                "appState": DiagLog.appStateName()
            ])
            retryResumeIfNeeded()
        case .stop:
            interrupted()
        case .ignore:
            DiagLog.record("interruption_ignored", [
                "type": typeRaw.map(String.init) ?? "nil",
                "options": optionsRaw.map(String.init) ?? "nil",
                "reason": reasonRaw.map(String.init) ?? "nil",
                "appState": DiagLog.appStateName()
            ])
        }
    }

    private func handleConfigurationChange(interrupted: @escaping () -> Void) {
        guard stream != nil else { return }
        let fmt = engine.inputNode.outputFormat(forBus: 0)
        DiagLog.record("config_change", [
            "paused": String(pauseReason != nil),
            "isRunning": String(engine.isRunning),
            "rate": String(Int(fmt.sampleRate)),
            "channels": String(fmt.channelCount),
            "appState": DiagLog.appStateName()
        ])
        if pauseReason != nil || !engine.isRunning {
            retryResumeIfNeeded()
        }
    }

    func retryResumeIfNeeded() {
        retryWorkItem?.cancel()
        retryWorkItem = nil
        guard stream != nil, let interrupted = onInterrupted else { return }
        let perm = AVAudioSession.sharedInstance().recordPermission
        DiagLog.record("retry_resume", [
            "paused": String(pauseReason != nil),
            "isRunning": String(engine.isRunning),
            "perm": String(perm.rawValue),
            "attempt": String(retryAttempt),
            "appState": DiagLog.appStateName()
        ])
        guard pauseReason != nil || !engine.isRunning else { return }
        if perm == .denied {
            DiagLog.record("retry_resume_perm_denied", ["appState": DiagLog.appStateName()])
            interrupted()
            return
        }
        guard !manuallyPaused else { return }
        resumeEngine(interrupted: interrupted)
    }

    private func scheduleRetry() {
        guard stream != nil, pauseReason != nil else { return }
        retryWorkItem?.cancel()
        let delay = Self.retryDelay(forAttempt: retryAttempt)
        retryAttempt += 1
        let work = DispatchWorkItem { [weak self] in
            self?.retryResumeIfNeeded()
        }
        retryWorkItem = work
        DiagLog.record("retry_scheduled", [
            "attempt": String(retryAttempt),
            "delay": String(delay),
            "appState": DiagLog.appStateName()
        ])
        DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: work)
    }

    private func installInputTap(
        on input: AVAudioInputNode,
        format: AVAudioFormat,
        recorder: RecordingStream,
        interrupted: @escaping () -> Void
    ) {
        input.installTap(onBus: 0, bufferSize: 4096, format: format) { [weak self] buffer, time in
            guard let owner = self else { return }
            guard let channel = buffer.floatChannelData, buffer.format == format, time.isSampleTimeValid,
                  time.sampleRate == format.sampleRate, owner.slots.wait(timeout: .now()) == .success else {
                owner.queue.async { owner.fail(interrupted) }
                return
            }
            let samples = Array(UnsafeBufferPointer(start: channel[0], count: Int(buffer.frameLength)))
            let position = time.sampleTime
            owner.queue.async {
                defer { owner.slots.signal() }
                guard owner.accepting else { return }
                if owner.waitingForFirstBuffer {
                    owner.waitingForFirstBuffer = false
                    DiagLog.record(owner.firstBufferTag, [
                        "frames": String(samples.count),
                        "sampleTime": String(position),
                        "rate": String(Int(format.sampleRate)),
                        "isRunning": String(owner.engine.isRunning)
                    ])
                }
                let remaining = recorder.remaining
                do {
                    try recorder.accept(samples, position: position)
                    let next = recorder.remaining
                    if recorder.atLimit { owner.accepting = false }
                    owner.silenceWatch.feed(samples, rate: format.sampleRate)
                    if remaining != next {
                        let silent = owner.silenceWatch.silent
                        DispatchQueue.main.async {
                            owner.silence?(silent)
                            owner.progress?(next)
                        }
                    }
                } catch { owner.fail(interrupted) }
            }
        }
    }

    private func resumeEngine(interrupted: @escaping () -> Void) {
        guard let recorder = stream else { return }
        var step = "set_active"
        do {
            try AVAudioSession.sharedInstance().setActive(true)
            DiagLog.record("resume_set_active_ok", ["appState": DiagLog.appStateName()])
            step = "tap_format"
            let input = engine.inputNode
            input.removeTap(onBus: 0)
            let format = input.outputFormat(forBus: 0)
            DiagLog.record("resume_format", [
                "rate": String(Int(format.sampleRate)),
                "channels": String(format.channelCount),
                "commonFormat": String(format.commonFormat.rawValue),
                "interleaved": String(format.isInterleaved)
            ])
            guard format.channelCount > 0, format.commonFormat == .pcmFormatFloat32,
                  !format.isInterleaved, (8000...192000).contains(format.sampleRate),
                  format.sampleRate.rounded() == format.sampleRate else {
                throw Failure.unavailable
            }
            step = "reconfigure"
            try queue.sync {
                recorder.resetTimeline()
                silenceWatch = MicSilence()
                try recorder.reconfigureInput(rate: Int(format.sampleRate))
            }
            step = "install_tap"
            waitingForFirstBuffer = true
            firstBufferTag = "first_buffer_after_resume"
            installInputTap(on: input, format: format, recorder: recorder, interrupted: interrupted)
            step = "engine_start"
            try engine.start()
            pauseReason = nil
            retryWorkItem?.cancel()
            retryWorkItem = nil
            retryAttempt = 0
            if let began = interruptionBeganAt {
                totalGapSeconds += max(0, Date().timeIntervalSince(began))
                interruptionBeganAt = nil
            }
            DiagLog.record("resume_engine_start_ok", [
                "isRunning": String(engine.isRunning),
                "gapSeconds": String(missedSeconds),
                "appState": DiagLog.appStateName()
            ])
            stateChanged?(.resumed)
        } catch {
            let ns = error as NSError
            DiagLog.record("resume_err", [
                "step": step,
                "domain": ns.domain,
                "code": String(ns.code),
                "isRunning": String(engine.isRunning),
                "appState": DiagLog.appStateName()
            ])
            pauseReason = .interruption
            stateChanged?(.interrupted)
            scheduleRetry()
        }
    }

    private func fail(_ interrupted: @escaping () -> Void) {
        guard accepting else { return }
        failed = true
        accepting = false
        DispatchQueue.main.async(execute: interrupted)
    }

    func stop(interrupted: Bool) -> Bool {
        retryWorkItem?.cancel()
        retryWorkItem = nil
        retryAttempt = 0
        if let began = interruptionBeganAt {
            totalGapSeconds += max(0, Date().timeIntervalSince(began))
            interruptionBeganAt = nil
        }
        for token in observers { NotificationCenter.default.removeObserver(token) }
        observers.removeAll()
        defer { try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation) }
        guard let recorder = stream else { return false }
        stream = nil
        onInterrupted = nil
        let endedWhileInterrupted = pauseReason == .interruption
        pauseReason = nil
        let wasRunning = engine.isRunning
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        return queue.sync {
            accepting = false
            do {
                try recorder.finish(interrupted: interrupted || failed || endedWhileInterrupted)
                DiagLog.record("stop", [
                    "interrupted": String(interrupted),
                    "endedWhileInterrupted": String(endedWhileInterrupted),
                    "saved": "true",
                    "wasRunning": String(wasRunning)
                ])
                return true
            } catch {
                retainedPart = recorder.hasPartialSamples
                DiagLog.record("stop", [
                    "interrupted": String(interrupted),
                    "endedWhileInterrupted": String(endedWhileInterrupted),
                    "saved": "false",
                    "retainedPart": String(retainedPart),
                    "wasRunning": String(wasRunning)
                ])
                return false
            }
        }
    }
}
