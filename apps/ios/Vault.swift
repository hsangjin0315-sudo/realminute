import Foundation
import Darwin

struct CompletedOnPC: Error {}

struct Vault {
    private static let warningLock = NSLock()
    private static var missing = Set<URL>()
    private static var pendingProtection = Set<URL>()

    var creationFailed: Bool {
        Self.warningLock.lock()
        defer { Self.warningLock.unlock() }
        return Self.missing.contains(folder)
    }

    func noteCreationFailure(_ failed: Bool) {
        Self.warningLock.lock()
        defer { Self.warningLock.unlock() }
        if failed { Self.missing.insert(folder) } else { Self.missing.remove(folder) }
    }

    static func noteProtectionFailure(_ url: URL, failed: Bool) {
        let key = url.standardizedFileURL
        warningLock.lock()
        defer { warningLock.unlock() }
        if failed { pendingProtection.insert(key) } else { pendingProtection.remove(key) }
    }

    static var pendingProtectionCount: Int {
        warningLock.lock()
        defer { warningLock.unlock() }
        return pendingProtection.count
    }

    @discardableResult
    func restoreClosedFileProtection(excluding activeURL: URL? = nil) -> Int {
        guard let items = try? clips() else { return 0 }
        let activeKey = activeURL?.resolvingSymlinksInPath().standardizedFileURL
        var failures = 0
        for clip in items where clip.url.resolvingSymlinksInPath().standardizedFileURL != activeKey {
            #if os(iOS)
            do {
                try FileManager.default.setAttributes(
                    [.protectionKey: FileProtectionType.complete],
                    ofItemAtPath: clip.url.path
                )
                Self.noteProtectionFailure(clip.url, failed: false)
            } catch {
                Self.noteProtectionFailure(clip.url, failed: true)
                failures += 1
            }
            #else
            Self.noteProtectionFailure(clip.url, failed: false)
            #endif
        }
        return failures
    }

    let folder: URL

    init(scope: String, root: URL? = nil) throws {
        try require(scope.utf8.count == 64 && scope.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) })
        let manager = FileManager.default
        let base = try root ?? manager.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                           appropriateFor: nil, create: true)
        var path = base.appendingPathComponent("Recordings", isDirectory: true)
        for component in ["Recordings", scope] {
            if component == scope { path.appendPathComponent(scope, isDirectory: true) }
            if !manager.fileExists(atPath: path.path) {
                try manager.createDirectory(at: path, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
            }
            let flags = try path.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
            try require(flags.isDirectory == true && flags.isSymbolicLink != true)
            #if os(iOS)
            var settings = URLResourceValues()
            settings.isExcludedFromBackup = true
            try path.setResourceValues(settings)
            try manager.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: path.path)
            #endif
        }
        folder = path
    }

    func clips() throws -> [Clip] {
        let files = try FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: [.isRegularFileKey, .isSymbolicLinkKey])
        return try files.compactMap { file in
            let flags = try file.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
            guard flags.isRegularFile == true, flags.isSymbolicLink != true else { return nil }
            return Clip(file)
        }.sorted { $0.url.lastPathComponent > $1.url.lastPathComponent }
    }
}

struct Clip {
    static let limit = 90 * 1024 * 1024 - 44
    let url: URL
    let key: String
    let date: String
    let rate: Int
    var sent: Bool { ["done", "recovered"].contains(url.pathExtension) }
    var partial: Bool { ["part", "recovered"].contains(url.pathExtension) }
    var hasUploadSidecar: Bool {
        FileManager.default.fileExists(atPath: UploadSidecar.url(for: url).path)
    }
    var gapURL: URL { url.deletingPathExtension().appendingPathExtension("gap") }
    var gapSeconds: Int {
        guard let text = try? String(contentsOf: gapURL, encoding: .utf8),
              let value = Int(text.trimmingCharacters(in: .whitespacesAndNewlines)),
              value > 0 else { return 0 }
        return value
    }

    func recordGapSeconds(_ seconds: Int) {
        guard seconds > 0 else { return }
        try? "\(seconds)".write(to: gapURL, atomically: true, encoding: .utf8)
    }

    init?(_ file: URL) {
        let parts = file.deletingPathExtension().lastPathComponent.components(separatedBy: "_")
        guard ["part", "ready", "done", "recovered"].contains(file.pathExtension),
              parts.count == 3, parts[0].range(of: "^[0-9]{4}-[0-9]{2}-[0-9]{2}$", options: .regularExpression) != nil,
              let hz = Int(parts[1]), (8000...192000).contains(hz),
              let id = UUID(uuidString: parts[2]), id.uuidString.lowercased() == parts[2] else { return nil }
        url = file
        key = parts[2]
        date = parts[0]
        rate = hz
    }

    func move(to suffix: String) throws {
        try FileManager.default.moveItem(at: url, to: url.deletingPathExtension().appendingPathExtension(suffix))
    }
}

final class PCMWriter {
    let clip: Clip
    private let file: FileHandle
    private let lock = NSLock()
    private var failed = false
    private var closed = false
    private var count = 0

    var byteCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return count
    }

    func readBytes(offset: Int, length: Int) -> Data? {
        lock.lock()
        defer { lock.unlock() }
        guard !closed, offset >= 0, length > 0, offset + length <= count else { return nil }
        var data = Data(count: length)
        let fd = file.fileDescriptor
        let readCount = data.withUnsafeMutableBytes { raw -> Int in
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
        return readCount == length ? data : nil
    }

    init(_ vault: Vault, rate: Int) throws {
        let date = DateFormatter()
        date.locale = Locale(identifier: "en_US_POSIX")
        date.dateFormat = "yyyy-MM-dd"
        let name = "\(date.string(from: Date()))_\(rate)_\(UUID().uuidString.lowercased()).part"
        guard let item = Clip(vault.folder.appendingPathComponent(name)) else { throw Failure.invalid }
        clip = item
        let fd = Darwin.open(item.url.path, O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_EXLOCK | O_NONBLOCK, 0o600)
        guard fd >= 0 else {
            vault.noteCreationFailure(true)
            throw Failure.unavailable
        }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        #if os(iOS)
        do {
            try FileManager.default.setAttributes(
                [.protectionKey: FileProtectionType.completeUnlessOpen],
                ofItemAtPath: item.url.path
            )
        } catch {
            try? handle.close()
            throw error
        }
        #endif
        file = handle
    }

    func append(_ data: Data) throws {
        lock.lock()
        defer { lock.unlock() }
        guard !closed, !failed else { throw Failure.unavailable }
        do {
            try require(data.count % 2 == 0 && data.count <= Clip.limit - count)
            try file.write(contentsOf: data)
            count += data.count
        } catch {
            failed = true
            throw error
        }
    }

    func finish(interrupted: Bool) throws {
        lock.lock()
        defer { lock.unlock() }
        guard !closed else { throw Failure.unavailable }
        closed = true
        var finalPath = clip.url.path
        var closedHandle = false
        defer {
            if closedHandle {
                let targetURL = URL(fileURLWithPath: finalPath)
                #if os(iOS)
                do {
                    try FileManager.default.setAttributes(
                        [.protectionKey: FileProtectionType.complete],
                        ofItemAtPath: finalPath
                    )
                    Vault.noteProtectionFailure(targetURL, failed: false)
                } catch {
                    Vault.noteProtectionFailure(targetURL, failed: true)
                }
                #else
                Vault.noteProtectionFailure(targetURL, failed: false)
                #endif
            }
        }
        do { try file.synchronize() }
        catch {
            try? file.close()
            closedHandle = true
            throw error
        }
        try file.close()
        closedHandle = true
        guard !failed, count > 0, !interrupted else { throw Failure.unavailable }
        try clip.move(to: "ready")
        finalPath = clip.url.deletingPathExtension().appendingPathExtension("ready").path
    }
}

extension PCMWriter {
    static func encode(_ samples: UnsafeBufferPointer<Float>) -> Data {
        let values = samples.map { sample -> Int16 in
            guard sample.isFinite else { return 0 }
            return Int16(max(-32768, min(32767, sample * 32768))).littleEndian
        }
        return values.withUnsafeBytes { Data($0) }
    }
}
