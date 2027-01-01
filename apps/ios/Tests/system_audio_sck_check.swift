import Foundation

private var failures = 0
private var passed = 0

private func check(_ condition: Bool, _ name: String) {
    if condition {
        passed += 1
        print("PASS: \(name)")
    } else {
        failures += 1
        print("FAIL: \(name)")
    }
}

private func appendLE<T: FixedWidthInteger>(_ value: T, to data: inout Data) {
    withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) }
}

private func appendBE<T: FixedWidthInteger>(_ value: T, to data: inout Data) {
    withUnsafeBytes(of: value.bigEndian) { data.append(contentsOf: $0) }
}

private func appendFloatLE(_ value: Float, to data: inout Data) {
    appendLE(value.bitPattern, to: &data)
}

private func approx(_ a: Float, _ b: Float, tol: Float = 0.002) -> Bool {
    abs(a - b) <= tol
}

@main
struct SystemAudioSCKCheck {
    static func main() {
        runChecks()
    }
}

private func runChecks() {
do {
    var d16le = Data()
    appendLE(Int16(16384), to: &d16le)
    appendLE(Int16(-16384), to: &d16le)
    let fmt16le = SystemAudioFormat(sampleRate: 16000, channels: 1, isFloat: false, bytesPerSample: 2, isBigEndian: false, isNonInterleaved: false)
    let out16le = SystemAudioDecoder.decodeToMonoFloat(d16le, format: fmt16le)
    check(out16le.count == 2 && approx(out16le[0], 0.5) && approx(out16le[1], -0.5), "decode_int16_le")

    var d16be = Data()
    appendBE(Int16(8192), to: &d16be)
    let fmt16be = SystemAudioFormat(sampleRate: 16000, channels: 1, isFloat: false, bytesPerSample: 2, isBigEndian: true, isNonInterleaved: false)
    let out16be = SystemAudioDecoder.decodeToMonoFloat(d16be, format: fmt16be)
    check(out16be.count == 1 && approx(out16be[0], 0.25), "decode_int16_be")

    var d32i = Data()
    appendLE(Int32(1073741824), to: &d32i)
    let fmt32i = SystemAudioFormat(sampleRate: 16000, channels: 1, isFloat: false, bytesPerSample: 4, isBigEndian: false, isNonInterleaved: false)
    let out32i = SystemAudioDecoder.decodeToMonoFloat(d32i, format: fmt32i)
    check(out32i.count == 1 && approx(out32i[0], 0.5), "decode_int32_le")

    var df32 = Data()
    appendFloatLE(0.25, to: &df32)
    appendFloatLE(.nan, to: &df32)
    appendFloatLE(.infinity, to: &df32)
    let fmtf32 = SystemAudioFormat(sampleRate: 16000, channels: 1, isFloat: true, bytesPerSample: 4, isBigEndian: false, isNonInterleaved: false)
    let outf32 = SystemAudioDecoder.decodeToMonoFloat(df32, format: fmtf32)
    check(outf32.count == 3 && approx(outf32[0], 0.25) && outf32[1] == 0 && outf32[2] == 0, "decode_float32_sanitizes_nonfinite")

    var stereo = Data()
    appendFloatLE(0.6, to: &stereo)
    appendFloatLE(0.2, to: &stereo)
    let fmtStereo = SystemAudioFormat(sampleRate: 16000, channels: 2, isFloat: true, bytesPerSample: 4, isBigEndian: false, isNonInterleaved: false)
    let outStereo = SystemAudioDecoder.decodeToMonoFloat(stereo, format: fmtStereo)
    check(outStereo.count == 1 && approx(outStereo[0], 0.4), "decode_interleaved_stereo_downmix")

    var planar = Data()
    appendFloatLE(0.8, to: &planar)
    appendFloatLE(0.0, to: &planar)
    appendFloatLE(0.2, to: &planar)
    appendFloatLE(0.4, to: &planar)
    let fmtPlanar = SystemAudioFormat(sampleRate: 16000, channels: 2, isFloat: true, bytesPerSample: 4, isBigEndian: false, isNonInterleaved: true)
    let outPlanar = SystemAudioDecoder.decodeToMonoFloat(planar, format: fmtPlanar)
    check(outPlanar.count == 2 && approx(outPlanar[0], 0.5) && approx(outPlanar[1], 0.2), "decode_planar_stereo_downmix")

    let bad = SystemAudioFormat(sampleRate: 100, channels: 1, isFloat: true, bytesPerSample: 2, isBigEndian: false, isNonInterleaved: false)
    check(!bad.isValid && SystemAudioDecoder.decodeToMonoFloat(d16le, format: bad).isEmpty, "reject_invalid_format")
}

do {
    let mix = SystemAudioMixBuffer(targetRate: 16000, capacitySeconds: 2)
    let input = [Float](repeating: 0.3, count: 4800)
    let pushed = mix.pushMono(input, sampleRate: 48000)
    check(pushed >= 1598 && pushed <= 1600, "resample_48k_to_16k_count")
    check(mix.hasNonZeroSample && mix.receivedFrames == 4800, "resample_tracks_stats")
    var mic = [Float](repeating: 0.2, count: pushed)
    mix.mix(into: &mic)
    check(mic.allSatisfy { approx($0, 0.5) }, "mix_adds_resampled_system_audio")
    check(mix.bufferedCount == 0, "mix_drains_buffer")
}

do {
    let mix = SystemAudioMixBuffer(targetRate: 16000, capacitySeconds: 1)
    mix.pushMono([0.8, -0.8], sampleRate: 16000)
    var mic: [Float] = [0.7, -0.7, 0.33, -0.44]
    mix.mix(into: &mic)
    check(approx(mic[0], 1.0) && approx(mic[1], -1.0), "mix_clamps_to_unit_range")
    check(approx(mic[2], 0.33) && approx(mic[3], -0.44), "mix_preserves_mic_when_system_empty")

    mix.reset()
    var micOnly: [Float] = [0.15, -0.25]
    mix.mix(into: &micOnly)
    check(approx(micOnly[0], 0.15) && approx(micOnly[1], -0.25), "mix_after_reset_passes_mic_untouched")
}

do {
    let mix = SystemAudioMixBuffer(targetRate: 16000, capacitySeconds: 1)
    let first = [Float](repeating: 0.1, count: 16000)
    let second = [Float](repeating: 0.9, count: 4000)
    mix.pushMono(first, sampleRate: 16000)
    mix.pushMono(second, sampleRate: 16000)
    check(mix.bufferedCount == 16000, "ring_caps_at_capacity")
    check(mix.droppedCount == 4000, "ring_drops_oldest_count")
    var out = [Float](repeating: 0, count: 16000)
    mix.mix(into: &out)
    check(approx(out[0], 0.1) && approx(out[15999], 0.9), "ring_keeps_newest_samples")
}

do {
    let domain = SystemAudioStopClassifier.streamErrorDomain
    let locked = SystemAudioStopClassifier.classify(domain: domain, code: -3817, deviceLocked: true)
    check(locked == .stoppedOnLock, "classify_3817_locked_is_stoppedOnLock")

    let unlocked = SystemAudioStopClassifier.classify(domain: domain, code: -3817, deviceLocked: false)
    check(unlocked == .stoppedBySystem(code: -3817), "classify_3817_unlocked_is_stoppedBySystem")

    check(SystemAudioStopClassifier.shouldPromoteToLockStop(current: unlocked, elapsedSinceStop: 0.008), "promote_3817_within_lock_window")
    check(!SystemAudioStopClassifier.shouldPromoteToLockStop(current: unlocked, elapsedSinceStop: 2.0), "do_not_promote_3817_after_window")

    let shortDomain = SystemAudioStopClassifier.classify(domain: "SCStreamErrorDomain", code: -3817, deviceLocked: true)
    check(shortDomain == .stoppedOnLock, "classify_short_domain_3817_locked")

    let sysStop = SystemAudioStopClassifier.classify(domain: domain, code: -3821, deviceLocked: false)
    check(sysStop == .stoppedBySystem(code: -3821), "classify_3821_is_stoppedBySystem")

    let noSpace = SystemAudioStopClassifier.classify(domain: domain, code: -3822, deviceLocked: false)
    if case .failed = noSpace { check(true, "classify_3822_is_failed") } else { check(false, "classify_3822_is_failed") }

    let missingMode = SystemAudioStopClassifier.classify(domain: domain, code: -3824, deviceLocked: false)
    if case .failed = missingMode { check(true, "classify_3824_is_failed") } else { check(false, "classify_3824_is_failed") }

    let unknown = SystemAudioStopClassifier.classify(domain: "OtherDomain", code: 99, deviceLocked: false)
    if case .failed = unknown { check(true, "classify_unknown_domain_is_failed") } else { check(false, "classify_unknown_domain_is_failed") }
}

do {
    check(SystemAudioState.stoppedOnLock.canRestart, "lock_stop_can_restart")
    check(SystemAudioState.cancelled.canRestart, "cancelled_can_restart")
    check(!SystemAudioState.active.canRestart, "active_cannot_restart")
    check(!SystemAudioState.picking.canRestart, "picking_cannot_restart")

    let retired = ["클라우드 서버", "회의 서버", "클라우드 접수", "신호 끊김", "신호가 끊", "녹음 신호"]
    let states: [SystemAudioState] = [
        .picking,
        .active,
        .cancelled,
        .stoppedOnLock,
        .stoppedBySystem(code: -3821),
        .failed(reason: "다른 앱 소리를 가져오지 못했습니다.")
    ]
    let allMessages = states.map(\.userMessage).joined(separator: "\n")
    check(!retired.contains { allMessages.contains($0) }, "no_retired_words_in_messages")
    check(SystemAudioState.stoppedOnLock.userMessage.contains("잠") &&
          SystemAudioState.stoppedOnLock.userMessage.contains("마이크"), "lock_message_mentions_lock_and_mic")
    check(SystemAudioState.picking.userMessage.contains("저장하지 않습니다"), "picking_message_mentions_no_video_saved")
}

do {
    let mix = SystemAudioMixBuffer(targetRate: 16000, capacitySeconds: 2)
    let group = DispatchGroup()
    group.enter()
    DispatchQueue.global().async {
        for _ in 0..<200 {
            mix.pushMono([Float](repeating: 0.2, count: 480), sampleRate: 48000)
        }
        group.leave()
    }
    group.enter()
    DispatchQueue.global().async {
        for _ in 0..<200 {
            var buf = [Float](repeating: 0.1, count: 160)
            mix.mix(into: &buf)
        }
        group.leave()
    }
    group.wait()
    check(mix.receivedFrames == 200 * 480, "concurrent_push_and_mix_completes")
}

do {
    let gate = SystemAudioSessionGate()
    let gen1 = gate.beginPicking()
    check(gate.canStart(generation: gen1), "gate_allows_start_for_current_pick")
    check(gate.capturingGeneration() == nil, "gate_not_capturing_while_picking")
    gate.invalidate()
    check(!gate.canStart(generation: gen1), "gate_blocks_late_filter_after_stop")
    check(!gate.markStarted(generation: gen1), "gate_blocks_late_started_after_stop")
    check(!gate.isCurrent(generation: gen1), "gate_invalidates_old_generation")

    let gen2 = gate.beginPicking()
    check(gen2 != gen1 && !gate.canStart(generation: gen1), "gate_isolates_new_pick_from_old")
    check(gate.markStarted(generation: gen2), "gate_marks_current_started")
    check(gate.capturingGeneration() == gen2, "gate_reports_capturing_generation")
    gate.invalidate()
    check(gate.capturingGeneration() == nil && !gate.isCapturing(generation: gen2), "gate_stops_capturing_on_invalidate")
}

do {
    let mix = SystemAudioMixBuffer(targetRate: 16000, capacitySeconds: 1)
    mix.setActiveGeneration(1)
    let pushed1 = mix.pushMono([Float](repeating: 0.4, count: 160), sampleRate: 16000, generation: 1)
    check(pushed1 == 160 && mix.bufferedCount == 160, "gen_buffer_accepts_active_generation")

    mix.reset()
    let late = mix.pushMono([Float](repeating: 0.9, count: 160), sampleRate: 16000, generation: 1)
    check(late == 0 && mix.bufferedCount == 0, "gen_buffer_rejects_residual_after_reset")

    mix.setActiveGeneration(2)
    let staleInNext = mix.pushMono([Float](repeating: 0.9, count: 160), sampleRate: 16000, generation: 1)
    check(staleInNext == 0 && mix.bufferedCount == 0, "gen_buffer_rejects_stale_in_next_recording")

    let fresh = mix.pushMono([Float](repeating: 0.25, count: 160), sampleRate: 16000, generation: 2)
    check(fresh == 160 && mix.bufferedCount == 160, "gen_buffer_accepts_new_generation")
}

do {
    let mix = SystemAudioMixBuffer(targetRate: 16000, capacitySeconds: 1)
    mix.setActiveGeneration(7)
    mix.pushMono([Float](repeating: 0.8, count: 8000), sampleRate: 16000, generation: 7)
    mix.clearSamples()
    check(mix.bufferedCount == 0, "clear_samples_drops_interruption_backlog")
    let afterResume = mix.pushMono([Float](repeating: 0.2, count: 160), sampleRate: 16000, generation: 7)
    check(afterResume == 160 && mix.bufferedCount == 160, "clear_samples_keeps_generation_active")
    var mic = [Float](repeating: 0.1, count: 160)
    mix.mix(into: &mic)
    check(mic.allSatisfy { approx($0, 0.3) }, "clear_samples_mixes_only_fresh_audio")
}

print("SUMMARY: passed=\(passed) failed=\(failures)")
exit(failures == 0 ? 0 : 1)
}
