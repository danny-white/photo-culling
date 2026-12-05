import Foundation

/// One write to the server, in a form that can be sent again exactly: a `decide` keeps its
/// `action_id`, so a resend after a dropped answer changes nothing.
public enum CullWrite: Codable, Sendable, Hashable {
    case decide(actionID: String, day: String, label: String, changes: [CullChange])
    case undo(actionID: String, context: UndoContext? = nil)
    /// `lead` is the `Stack.lead` of the cursor's stack, so the server can keep the cursor on the
    /// same stack after photos are added.
    case progress(day: String, pass: Int, cursor: Int, finished: Bool, lead: Int?)
}

public struct UndoContext: Codable, Sendable, Hashable {
    public struct FrameDecision: Codable, Sendable, Hashable {
        let id: Int
        let decision: Decision?
    }

    let day: String
    let before: [FrameDecision]
    let changes: [CullChange]
}

extension CullWrite {
    var isTap: Bool {
        if case .progress = self { return false }
        return true
    }

    var frameIDs: [Int] {
        switch self {
        case .decide(_, _, _, let changes): changes.map(\.id)
        case .undo(_, let context): context?.changes.map(\.id) ?? []
        case .progress: []
        }
    }

    var day: String? {
        switch self {
        case .decide(_, let day, _, _), .progress(let day, _, _, _, _): day
        case .undo(_, let context): context?.day
        }
    }
}

/// Where `CullWriteQueue` keeps its items, so taps survive the app being closed. It runs on the
/// main actor, as the queue does; a conforming type needs no locking.
@MainActor
public protocol CullWriteStore: AnyObject {
    /// What was saved; empty when nothing was or it cannot be read.
    func load() -> [CullWrite]
    func save(_ writes: [CullWrite])
    var recoveryWarning: String? { get }
    var failure: CullSaveFailure? { get set }
}

extension CullWriteStore {
    public var recoveryWarning: String? { nil }
}

public struct CullSaveFailure: Codable, Sendable, Equatable {
    public let taps: Int
    public let reason: String
}

/// A store in memory, for tests and previews. Sharing one between two queues stands in for a
/// relaunch.
@MainActor
public final class InMemoryCullWriteStore: CullWriteStore {
    public private(set) var writes: [CullWrite]
    public var failure: CullSaveFailure?

    public init(writes: [CullWrite] = []) {
        self.writes = writes
    }

    public func load() -> [CullWrite] { writes }
    public func save(_ writes: [CullWrite]) { self.writes = writes }
}

/// A store in one JSON file inside `directory` (the app passes its Application Support or
/// Caches folder), written atomically so a crash mid-save leaves the old file.
@MainActor
public final class FileCullWriteStore: CullWriteStore {
    public let fileURL: URL
    public private(set) var recoveryWarning: String?
    public var failure: CullSaveFailure?
    private var canReplace = true

    private struct Snapshot: Codable {
        let schemaVersion: Int
        let writes: RecoverableItems<CullWrite>
        let failure: CullSaveFailure?
    }

    public init(directory: URL, fileName: String = "cull-write-queue.json") {
        fileURL = directory.appendingPathComponent(fileName)
    }

    public func load() -> [CullWrite] {
        let decoder = JSONDecoder()
        var items = RecoverableItems<CullWrite>([])
        if FileManager.default.fileExists(atPath: fileURL.path) {
            do {
                let data = try Data(contentsOf: fileURL)
                if let snapshot = try? decoder.decode(Snapshot.self, from: data), snapshot.schemaVersion == 1 {
                    items = snapshot.writes
                    failure = snapshot.failure
                } else {
                    items = try decoder.decode(RecoverableItems<CullWrite>.self, from: data)
                }
                if items.skipped > 0 {
                    archive()
                    save(items.items)
                }
            } catch {
                archive()
            }
        }
        if UnreadableFile.hasBackup(of: fileURL) {
            recoveryWarning = "Some saved taps could not be read. The original queue file was kept."
        }
        return items.items
    }

    private func archive() {
        do {
            try UnreadableFile.preserve(fileURL)
        } catch {
            canReplace = false
            recoveryWarning = "The saved tap queue could not be read or replaced."
        }
    }

    /// Best effort, like the web app's `localStorage`: a failed save leaves the queue in memory.
    public func save(_ writes: [CullWrite]) {
        let encoder = JSONEncoder()
        encoder.outputFormatting = .sortedKeys
        guard canReplace,
              let data = try? encoder.encode(Snapshot(
                schemaVersion: 1, writes: RecoverableItems(writes), failure: failure))
        else { return }
        try? FileManager.default.createDirectory(
            at: fileURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? data.write(to: fileURL, options: .atomic)
    }
}

extension CullChange {
    var decision: Decision {
        let stars = flag == .pick ? stars.flatMap { $0 > 0 ? $0 : nil } : nil
        return Decision(flag: flag, stars: stars, note: note ?? "", state: .draft, outcome: nil)
    }
}
