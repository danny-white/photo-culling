import Foundation

/// One day folder in the library (`GET /m/api/days`).
public struct Day: Codable, Sendable, Hashable, Identifiable {
    /// Library-relative folder, e.g. `2026/2026-10-01`. The id used in other routes.
    public let day: String
    /// Last path part, e.g. `2026-10-01`.
    public let folder: String
    /// ISO date `YYYY-MM-DD`; nil for an undated folder.
    public let date: String?
    public let frames: Int
    public let stacks: Int
    /// Up to 3 photo ids for the day's row.
    public let thumbs: [Int]
    /// Latest capture time, epoch seconds (a float on the wire).
    public let lastTs: Double
    /// The town most photos were near, lower case, `town, region, country`.
    public let place: String?
    public let places: [String]
    public let gpsFrames: Int
    public let summary: String?
    public let decided: Int
    public let sent: Int
    public let landed: Int
    public let conflicts: Int
    public let lrDone: Int
    public internal(set) var finished: Bool
    public let sentAt: String?
    /// Decisions ready to send to Lightroom (draft, missing, or overdue); nil from a
    /// server older than the Send all sheet.
    public let unsent: Int?
    /// For a started day that is not finished: its stacks that still have no decision. Nil
    /// otherwise, and from a server older than that.
    public internal(set) var openStacks: Int?
    /// How many of the stacks with no decision are merges, on a finished day too: a merge can arrive
    /// after it was finished. Nil for a day with no merge, and from a server older than that.
    public internal(set) var openMerges: Int?
    /// How many of the day's photos Lightroom doesn't have. Nil when the server can't tell, and from a
    /// server older than that.
    public let notInLightroom: Int?
    /// How many of those were asked for (`addToLightroom(day:)`) and are waiting for the plug-in.
    public let addingToLightroom: Int?
    /// Why Lightroom couldn't add one that was asked for.
    public let lightroomError: String?

    public var id: String { day }

    /// A started cull stays open until the PC confirms it is finished. Lightroom alone
    /// can finish an untouched day. Delivery state and rounded percentages do not count.
    public var isCullComplete: Bool {
        (finished && !hasMergesToDecide) || (decided == 0 && stacks > 0 && lrDone >= stacks)
    }

    /// A finished day that got merges since, or that has one the app did not ask about at the time.
    var hasMergesToDecide: Bool { (openMerges ?? 0) > 0 }

    /// Started, not finished, and with a stack still undecided (an older list that doesn't count them
    /// counts as having some). A day whose stacks are all decided is out of In progress.
    var cullInProgress: Bool { !isCullComplete && (decided > 0 || lrDone > 0) && openStacks != 0 }

    /// Stacks with no decision yet. The server counts them once the app has decided something on the
    /// day; before that, Lightroom's own are the only decisions. Nil when neither can say.
    /// On a finished day only the merges count: what else has no decision was left that way.
    var stacksLeft: Int? {
        openStacks ?? (finished ? openMerges : decided == 0 ? max(0, stacks - lrDone) : nil)
    }

    /// Stacks are still waiting for a decision, as far as the list can tell.
    var hasOpenStacks: Bool { (stacksLeft ?? 0) > 0 }

    /// Every stack of a started day is decided, though the day is not marked finished.
    var allStacksDecided: Bool { !isCullComplete && openStacks == 0 }

    /// The day screen advances by stack. For mixed days the server already reconciles
    /// overlapping decisions in open_stacks. Older lists only provide separate totals.
    var cullFraction: Double {
        if isCullComplete { return 1 }
        guard stacks > 0 else { return 0 }
        if let left = finished ? openMerges : openStacks {
            return 1 - Double(min(stacks, max(0, left))) / Double(stacks)
        }
        let lr = Double(lrDone) / Double(stacks)
        let app = frames > 0 ? Double(decided) / Double(frames) : 0
        return min(1, max(lr, app))
    }

    /// `date` parsed into year, month and day; nil when absent or malformed.
    public var isoDate: DateComponents? { parseISODate(date) }

    public init(
        day: String, folder: String, date: String? = nil, frames: Int, stacks: Int,
        thumbs: [Int], lastTs: Double, place: String? = nil, places: [String],
        gpsFrames: Int, summary: String? = nil, decided: Int, sent: Int, landed: Int,
        conflicts: Int, lrDone: Int, finished: Bool, sentAt: String? = nil, unsent: Int? = nil,
        openStacks: Int? = nil, openMerges: Int? = nil, notInLightroom: Int? = nil,
        addingToLightroom: Int? = nil, lightroomError: String? = nil
    ) {
        self.day = day
        self.folder = folder
        self.date = date
        self.frames = frames
        self.stacks = stacks
        self.thumbs = thumbs
        self.lastTs = lastTs
        self.place = place
        self.places = places
        self.gpsFrames = gpsFrames
        self.summary = summary
        self.decided = decided
        self.sent = sent
        self.landed = landed
        self.conflicts = conflicts
        self.lrDone = lrDone
        self.finished = finished
        self.sentAt = sentAt
        self.unsent = unsent
        self.openStacks = openStacks
        self.openMerges = openMerges
        self.notInLightroom = notInLightroom
        self.addingToLightroom = addingToLightroom
        self.lightroomError = lightroomError
    }

    enum CodingKeys: String, CodingKey {
        case day, folder, date, frames, stacks, thumbs
        case lastTs = "last_ts"
        case place, places
        case gpsFrames = "gps_frames"
        case summary, decided, sent, landed, conflicts
        case lrDone = "lr_done"
        case finished
        case sentAt = "sent_at"
        case unsent
        case openStacks = "open_stacks"
        case openMerges = "open_merges"
        case notInLightroom = "not_in_lightroom"
        case addingToLightroom = "adding_to_lightroom"
        case lightroomError = "lightroom_error"
    }
}

/// One photo as the gallery routes return it.
public struct Photo: Codable, Sendable, Hashable, Identifiable {
    public let id: Int
    /// Its day id, e.g. `2026/2026-10-01`.
    public let day: String
    /// ISO date `YYYY-MM-DD`.
    public let date: String?
    /// Capture time in epoch seconds. The server read the camera's clock as local time on the PC
    /// (Pacific), so formatting `captureDate` in the phone's own time zone shows the time the
    /// camera displayed. Formatting it in UTC would be off by 7 or 8 hours.
    public let ts: Double?
    /// File name, e.g. `DSC05040.ARW`. Not unique: camera numbers wrap.
    public let file: String
    /// Size of the original file.
    public let bytes: Int?
    public let camera: String?
    public let lens: String?
    /// Machine caption; not always right.
    public let caption: String?
    /// Nearest town, as in `Day.place`.
    public let place: String?
    /// 0 to 5, the higher of Lightroom and phone. Best counts it; the app shows no stars.
    public let stars: Int
    public let picked: Bool
    public let rejected: Bool
    /// The original is a RAW (ARW, NEF, CR2, CR3, DNG, ...).
    public let raw: Bool
    /// The stack this photo stands for in a grid of one per burst; nil for a photo that stands for itself.
    public let stack: PhotoStack?

    /// `ts` as a `Date` (see `ts` for what the instant means).
    public var captureDate: Date? { ts.map { Date(timeIntervalSince1970: $0) } }

    /// `date` parsed into year, month and day; nil when absent or malformed.
    public var isoDate: DateComponents? { parseISODate(date) }

    public init(
        id: Int, day: String, date: String? = nil, ts: Double? = nil, file: String,
        bytes: Int? = nil, camera: String? = nil, lens: String? = nil, caption: String? = nil,
        place: String? = nil, stars: Int, picked: Bool, rejected: Bool, raw: Bool,
        stack: PhotoStack? = nil
    ) {
        self.id = id
        self.day = day
        self.date = date
        self.ts = ts
        self.file = file
        self.bytes = bytes
        self.camera = camera
        self.lens = lens
        self.caption = caption
        self.place = place
        self.stars = stars
        self.picked = picked
        self.rejected = rejected
        self.raw = raw
        self.stack = stack
    }
}

/// The stack behind one tile of the Gallery: a burst or bracket shown by one of its frames, or the
/// sources of a merge shown by the merge.
public struct PhotoStack: Codable, Sendable, Hashable {
    /// All its photos, a merge included.
    public let count: Int
    /// `hdr` or `pano`; nil for frames nobody has merged.
    public let merged: String?

    public init(count: Int, merged: String? = nil) {
        self.count = count
        self.merged = merged
    }

    /// `HDR` or `Pano`; nil for frames nobody has merged.
    public var mergedLabel: String? {
        switch merged {
        case "hdr": "HDR"
        case "pano": "Pano"
        default: nil
        }
    }

    /// `HDR of 3 photos`, or `3 frames`.
    public var summary: String {
        mergedLabel.map { "\($0) of \(count - 1) photos" } ?? "\(count) frames"
    }
}

/// Result of `gallery/search` and `gallery/like`. `query` is only present for a search.
public struct PhotoList: Codable, Sendable, Hashable {
    public let query: String?
    /// Matches before the Best and bursts filters.
    public let total: Int
    /// What matched: `words`, `captions`, `pictures`, `dates`.
    public let signals: [String]
    /// Sentences to show when part of search is unavailable.
    public let notes: [String]
    public let photos: [Photo]

    public init(query: String? = nil, total: Int, signals: [String], notes: [String], photos: [Photo]) {
        self.query = query
        self.total = total
        self.signals = signals
        self.notes = notes
        self.photos = photos
    }
}

/// Result of `gallery/day/<day>`.
public struct GalleryDay: Codable, Sendable, Hashable {
    public let day: String
    public let date: String?
    public let summary: String?
    public let photos: [Photo]

    public init(day: String, date: String? = nil, summary: String? = nil, photos: [Photo]) {
        self.day = day
        self.date = date
        self.summary = summary
        self.photos = photos
    }
}

/// Parses `YYYY-MM-DD` into date components, or nil if it is not a real calendar date.
func parseISODate(_ string: String?) -> DateComponents? {
    guard let string else { return nil }
    let parts = string.split(separator: "-", omittingEmptySubsequences: false)
    guard parts.count == 3,
          parts[0].count == 4, parts[1].count == 2, parts[2].count == 2,
          parts.allSatisfy({ $0.allSatisfy { ("0"..."9").contains($0) } }),
          let year = Int(parts[0]), let month = Int(parts[1]), let day = Int(parts[2]),
          (1...12).contains(month)
    else { return nil }
    let isLeap = (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
    let daysInMonth = [31, isLeap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    guard (1...daysInMonth).contains(day) else { return nil }
    return DateComponents(year: year, month: month, day: day)
}
