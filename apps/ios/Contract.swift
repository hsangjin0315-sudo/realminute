import Foundation
import CryptoKit

enum Failure: Error { case invalid, disconnected, unavailable, denied, conflict }

func require(_ valid: Bool) throws {
    if !valid { throw Failure.invalid }
}

struct MicSilence {
    static let warning = "마이크로 소리가 들어오지 않습니다. 마이크가 꺼져 있거나 다른 장치가 잡혔을 수 있습니다. 이대로면 소리 없는 녹음이 됩니다."
    static let silentPeak: Float = 1e-4
    static let zeroSeconds = 5.0
    static let quietSeconds = 20.0

    private var zero = 0.0
    private var quiet = 0.0
    var silent: Bool { zero >= Self.zeroSeconds || quiet >= Self.quietSeconds }

    mutating func feed(_ samples: [Float], rate: Double) {
        let peak = samples.reduce(Float(0)) { max($0, abs($1)) }
        let seconds = Double(samples.count) / rate
        zero = peak == 0 ? zero + seconds : 0
        quiet = peak <= Self.silentPeak ? quiet + seconds : 0
    }
}
