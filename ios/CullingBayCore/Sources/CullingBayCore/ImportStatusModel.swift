import Foundation
import Observation

public struct ImportStatus: Decodable, Sendable {
    public enum State: String, Decodable, Sendable {
        case running, idle, stalled
        case waitingCopy = "waiting_copy"
    }

    public struct Last: Decodable, Sendable {
        public let folder: String
        public let finishedAt: String
        public let photoCount: Int

        private enum CodingKeys: String, CodingKey {
            case folder
            case finishedAt = "finished_at"
            case photoCount = "photo_count"
        }
    }

    public let state: State
    public let folder: String?
    public let step: String?
    public let stepNumber: Int?
    public let stepTotal: Int?
    public let done: Int?
    public let total: Int?
    public let startedAt: String?
    public let updatedAt: String?
    public let last: Last?

    private enum CodingKeys: String, CodingKey {
        case state, folder, step, done, total, last
        case stepNumber = "step_number"
        case stepTotal = "step_total"
        case startedAt = "started_at"
        case updatedAt = "updated_at"
    }
}

@MainActor
@Observable
public final class ImportStatusModel {
    public private(set) var status: ImportStatus?
    private var last: ImportStatus.Last?

    private let client: CullingBayClient
    private let link: ServerLink
    private let sleep: CullSleep
    private let timeZone: TimeZone

    public init(
        client: CullingBayClient, link: ServerLink, timeZone: TimeZone = .current,
        sleep: @escaping CullSleep = CullClock.system
    ) {
        self.client = client
        self.link = link
        self.timeZone = timeZone
        self.sleep = sleep
    }

    /// Start on launch, foreground entry or reconnection. The app cancels the task when it leaves
    /// the foreground or the link goes offline.
    public func monitor() async {
        while link.isOnline && !Task.isCancelled {
            do {
                let fresh = try await client.ingestStatus()
                guard link.isOnline, !Task.isCancelled else { return }
                status = fresh
                last = fresh.last
                guard fresh.state == .running else { return }
                try await sleep(.seconds(10))
            } catch {
                if !Task.isCancelled { status = nil }
                return
            }
        }
    }

    public var banner: String? {
        guard link.isOnline, let status, let folder = status.folder else { return nil }
        let title = Self.folderTitle(folder)
        switch status.state {
        case .running:
            var parts = ["Importing \(title)"]
            if let step = status.step { parts.append(step) }
            if let done = status.done, let total = status.total { parts.append("\(done)/\(total)") }
            return parts.joined(separator: " · ")
        case .waitingCopy:
            return "Waiting for the card copy to finish: \(title)"
        case .idle, .stalled:
            return nil
        }
    }

    public var lastImportText: String {
        guard let last else { return "Last import: unavailable" }
        let title = Self.folderTitle(last.folder)
        guard let finished = ISO8601DateFormatter().date(from: last.finishedAt) else {
            return "Last import: \(title) shoot"
        }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = timeZone
        formatter.dateFormat = "d MMM HH:mm"
        return "Last import: \(title) shoot, finished \(formatter.string(from: finished))"
    }

    private static func folderTitle(_ folder: String) -> String {
        guard let parts = parseISODate(folder), let day = parts.day, let month = parts.month else {
            return folder
        }
        return "\(day) \(GalleryFormat.monthAbbreviations[month - 1])"
    }
}
