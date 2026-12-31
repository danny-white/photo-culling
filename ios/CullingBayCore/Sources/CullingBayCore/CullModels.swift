import Foundation

/// A string-valued enum whose values are closed on today's server but may grow. Each has an
/// `.other(String)` case, so a value added later decodes (and encodes back unchanged) instead
/// of failing the whole day. Build one from a raw string with `init(rawValue:)`: a known string
/// always gives the named case, never `.other`.
public protocol OpenStringEnum: RawRepresentable, Codable, Sendable, Hashable where RawValue == String {
    init(rawValue: String)
}

extension OpenStringEnum {
    public init(from decoder: any Decoder) throws {
        self.init(rawValue: try decoder.singleValueContainer().decode(String.self))
    }

    public func encode(to encoder: any Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(rawValue)
    }
}

/// How a stack was formed (`Stack.kind`).
public enum StackKind: OpenStringEnum {
    case single
    case burst
    /// An exposure bracket; suggests Keep all.
    case bracket
    /// A panorama sweep, confirmed from pixels; suggests Keep all.
    case pano
    case other(String)

    public init(rawValue: String) {
        switch rawValue {
        case "single": self = .single
        case "burst": self = .burst
        case "bracket": self = .bracket
        case "pano": self = .pano
        default: self = .other(rawValue)
        }
    }

    public var rawValue: String {
        switch self {
        case .single: "single"
        case .burst: "burst"
        case .bracket: "bracket"
        case .pano: "pano"
        case .other(let value): value
        }
    }
}

/// A decision's flag (`Decision.flag`, and `CullChange.flag` when deciding).
public enum CullFlag: OpenStringEnum {
    case pick
    case reject
    /// Takes a flag back off. On the wire it is `"none"`; it is not named `.none` so it can't be
    /// mistaken for an absent `CullFlag?`.
    case clear
    case other(String)

    public init(rawValue: String) {
        switch rawValue {
        case "pick": self = .pick
        case "reject": self = .reject
        case "none": self = .clear
        default: self = .other(rawValue)
        }
    }

    public var rawValue: String {
        switch self {
        case .pick: "pick"
        case .reject: "reject"
        case .clear: "none"
        case .other(let value): value
        }
    }
}

/// Where a decision was made (`CullChange.via`). The server accepts only these.
public enum CullVia: OpenStringEnum {
    /// The web app no longer sends it.
    case sweep
    /// A decision on the card.
    case card
    /// From the burst picker.
    case burst
    /// A photo pulled back from the reject pile.
    case rescue
    /// From the Likely rejects pass.
    case precull
    case other(String)

    public init(rawValue: String) {
        switch rawValue {
        case "sweep": self = .sweep
        case "card": self = .card
        case "burst": self = .burst
        case "rescue": self = .rescue
        case "precull": self = .precull
        default: self = .other(rawValue)
        }
    }

    public var rawValue: String {
        switch self {
        case .sweep: "sweep"
        case .card: "card"
        case .burst: "burst"
        case .rescue: "rescue"
        case .precull: "precull"
        case .other(let value): value
        }
    }
}

/// Where a decision has got to on its way to Lightroom (`Decision.state`).
public enum DecisionState: OpenStringEnum {
    /// Saved on the phone only. Every decide sets it back to this.
    case draft
    /// Sent: waiting for the Mac's next Lightroom sync.
    case queued
    /// The plug-in applied it.
    case landed
    /// Your own flag in Lightroom was kept instead.
    case conflict
    /// The photo was not in the Lightroom selection; the next send includes it again.
    case missing
    case other(String)

    public init(rawValue: String) {
        switch rawValue {
        case "draft": self = .draft
        case "queued": self = .queued
        case "landed": self = .landed
        case "conflict": self = .conflict
        case "missing": self = .missing
        default: self = .other(rawValue)
        }
    }

    public var rawValue: String {
        switch self {
        case .draft: "draft"
        case .queued: "queued"
        case .landed: "landed"
        case .conflict: "conflict"
        case .missing: "missing"
        case .other(let value): value
        }
    }
}

/// Who set a flag or a star rating in Lightroom (`LightroomState.by`, `.starsBy`).
public enum LightroomSource: OpenStringEnum {
    /// By hand in Lightroom. Only this counts as "already culled in Lightroom".
    case you
    /// The plug-in, applying a Send.
    case phone
    /// Nobody (`""` on the wire).
    case unset
    case other(String)

    public init(rawValue: String) {
        switch rawValue {
        case "you": self = .you
        case "phone": self = .phone
        case "": self = .unset
        default: self = .other(rawValue)
        }
    }

    public var rawValue: String {
        switch self {
        case .you: "you"
        case .phone: "phone"
        case .unset: ""
        case .other(let value): value
        }
    }
}

/// One day for culling (`GET /m/api/day/<day>`).
public struct CullDay: Codable, Sendable, Hashable, Identifiable {
    /// Library-relative folder, e.g. `2026/2026-10-01`.
    public let day: String
    public let folder: String
    /// ISO date `YYYY-MM-DD`; nil for an undated folder.
    public let date: String?
    public let summary: String?
    public let budget: Budget
    /// In shot order.
    public let stacks: [Stack]
    /// Where the last session stopped; nil until the first progress save.
    public let progress: Progress?
    /// What the scores say about the day; nil from an older server or saved copy.
    public let precull: Precull?

    public var id: String { day }

    /// `date` parsed into year, month and day; nil when absent or malformed.
    public var isoDate: DateComponents? { parseISODate(date) }

    public init(
        day: String, folder: String, date: String? = nil, summary: String? = nil,
        budget: Budget, stacks: [Stack], progress: Progress? = nil, precull: Precull? = nil
    ) {
        self.day = day
        self.folder = folder
        self.date = date
        self.summary = summary
        self.budget = budget
        self.stacks = stacks
        self.progress = progress
        self.precull = precull
    }
}

/// Whether a day has enough scores for Likely rejects (`precull` of a day).
public struct Precull: Codable, Sendable, Hashable {
    /// At least half of the day's stacks have scores.
    public let scored: Bool

    public init(scored: Bool) { self.scored = scored }
}

/// The soft limit of stacks to keep in a day: the goal, as the app calls it.
public struct Budget: Codable, Sendable, Hashable {
    /// Stacks to keep: a third of the day's stacks, but no more than `perHour` an hour of
    /// shooting (a cap never below 5).
    public let stacks: Int
    public let perHour: Int
    /// Shooting time in hours (pauses over 10 minutes count as 10), 2 decimals.
    public let hours: Double
    /// What set the goal, for the words around it: `a third of 33 stacks`, `10 an hour for 2.2 h
    /// of shooting`. Nil from a server older than 25 Nov 2026, and empty for a day with no stacks.
    public let basis: String?

    public init(stacks: Int, perHour: Int, hours: Double, basis: String? = nil) {
        self.stacks = stacks
        self.perHour = perHour
        self.hours = hours
        self.basis = basis
    }

    /// `basis` is optional: an older server does not send it.
    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        stacks = try container.decode(Int.self, forKey: .stacks)
        perHour = try container.decode(Int.self, forKey: .perHour)
        hours = try container.decode(Double.self, forKey: .hours)
        basis = try container.decodeIfPresent(String.self, forKey: .basis)
    }

    enum CodingKeys: String, CodingKey {
        case stacks
        case perHour = "per_hour"
        case hours
        case basis
    }
}

/// Where the last culling session stopped. Both are nil after a Send that came before any
/// progress save.
public struct Progress: Codable, Sendable, Hashable {
    /// 1 or 2.
    public let pass: Int?
    /// A `Stack.id`.
    public let cursor: Int?

    public init(pass: Int? = nil, cursor: Int? = nil) {
        self.pass = pass
        self.cursor = cursor
    }
}

/// Measurement coordinates are upright fractions in the reference frame.
public struct HDRInspection: Hashable, Codable, Sendable {
    public let key: String
    public let recoveredPct, shadowPct, shadowStops, protectedPct, remainingPct: Double
    public let excludedCount: Int
    public let highlights, shadows, motion, remaining: [Double]?

    enum CodingKeys: String, CodingKey {
        case key, highlights, shadows, motion, remaining
        case recoveredPct = "recovered_pct"
        case shadowPct = "shadow_pct"
        case shadowStops = "shadow_stops"
        case protectedPct = "protected_pct"
        case remainingPct = "remaining_pct"
        case excludedCount = "excluded_count"
    }

    public enum Region: String, Sendable {
        case highlights, shadows, motion, remaining
        public var shift: Double {
            switch self {
            case .highlights, .remaining: -2
            case .shadows: 2.5
            case .motion: 0
            }
        }
    }

    public func point(for region: Region) -> Point? {
        let xy = switch region {
        case .highlights: highlights
        case .shadows: shadows
        case .motion: motion
        case .remaining: remaining
        }
        guard let xy, xy.count == 2, xy.allSatisfy({ (0...1).contains($0) }) else { return nil }
        return Point(x: xy[0], y: xy[1])
    }
}

/// Summary of whether an HDR merge meaningfully recovers highlights/shadows vs. the 0 EV RAW.
public struct CullHDRValue: Codable, Sendable, Hashable {
    public let verdict: String
    public let summary: String
    public let baseID: Int?
    public let baseBlownPct: Double?
    public let baseCrushedPct: Double?
    public let hdrMax: Double?
    public let maxMotionPct: Double?
    public let inspection: HDRInspection?
    public let warning: Bool?

    public init(
        verdict: String, summary: String, baseID: Int? = nil,
        baseBlownPct: Double? = nil, baseCrushedPct: Double? = nil,
        hdrMax: Double? = nil, maxMotionPct: Double? = nil,
        inspection: HDRInspection? = nil, warning: Bool? = nil
    ) {
        self.verdict = verdict
        self.summary = summary
        self.baseID = baseID
        self.baseBlownPct = baseBlownPct
        self.baseCrushedPct = baseCrushedPct
        self.hdrMax = hdrMax
        self.maxMotionPct = maxMotionPct
        self.inspection = inspection
        self.warning = warning
    }

    enum CodingKeys: String, CodingKey {
        case verdict, summary, inspection, warning
        case baseID = "base_id"
        case baseBlownPct = "base_blown_pct"
        case baseCrushedPct = "base_crushed_pct"
        case hdrMax = "hdr_max"
        case maxMotionPct = "max_motion_pct"
    }
}

/// Projection, coverage and normalized coordinates for one DNG revision.
public struct PanoramaReview: Codable, Sendable, Hashable {
    public let revision: String
    public let width: Int?
    public let height: Int?
    public let crop: [Double]?
    public let seams: [[[Double]]]
    public let weak: [Int]
    public let included: [Int]
    public let used: Int?
    public let projection: String?
    public let fallback: Bool
    public let full: Bool
    public let retry: Bool
    public let job: String

    public var safeCrop: Rect? {
        guard let c = crop, c.count == 4, c[0] >= 0, c[1] >= 0, c[2] > 0, c[3] > 0,
              c[0] + c[2] <= 1.00001, c[1] + c[3] <= 1.00001 else { return nil }
        return Rect(x: c[0], y: c[1], width: c[2], height: c[3])
    }
}

/// The merged DNG that precedes its source RAWs in a stack.
public struct CullMerged: Codable, Sendable, Hashable {
    public let id: Int
    public let file: String
    public let kind: String
    public let staged: Bool
    public let status: String
    public let sourceCount: Int
    public let hdrValue: CullHDRValue?
    public let pano: PanoramaReview?

    public init(
        id: Int, file: String, kind: String, staged: Bool, status: String, sourceCount: Int,
        hdrValue: CullHDRValue? = nil, pano: PanoramaReview? = nil
    ) {
        self.id = id
        self.file = file
        self.kind = kind
        self.staged = staged
        self.status = status
        self.sourceCount = sourceCount
        self.hdrValue = hdrValue
        self.pano = pano
    }

    enum CodingKeys: String, CodingKey {
        case id, file, kind, staged, status, pano
        case sourceCount = "source_count"
        case hdrValue = "hdr_value"
    }
}

/// Frames reviewed together, or a single shot.
public struct Stack: Codable, Sendable, Hashable, Identifiable {
    /// Position in this response (0, 1, 2, ...). What `Progress.cursor` refers to. It isn't
    /// stable if photos are added to the day.
    public let id: Int
    public let kind: StackKind
    /// The `Frame.id` to show first: the sharpest frame, or a bracket's base exposure.
    public let lead: Int
    /// In shot order, preceded by the merged DNG when present.
    public let frames: [Frame]
    public let merged: CullMerged?
    /// Consecutive stacks of one scene share a number. This and the four below are nil from a
    /// server, or a day saved on the phone, older than Likely rejects.
    public let scene: Int?
    /// The `Stack.id` of the closest look-alike shot around the same time.
    public let closest: Int?
    /// 1 for the day's best score; nil when the day isn't scored.
    public let rank: Int?
    /// Inside the day's goal by score. A hint only.
    public let suggested: Bool?
    /// In the day's lowest scores. A hint only: nothing is rejected without a tap.
    public let likelyReject: Bool?

    public init(
        id: Int, kind: StackKind, lead: Int, frames: [Frame], merged: CullMerged? = nil,
        scene: Int? = nil, closest: Int? = nil, rank: Int? = nil, suggested: Bool? = nil,
        likelyReject: Bool? = nil
    ) {
        self.id = id
        self.kind = kind
        self.lead = lead
        self.frames = frames
        self.merged = merged
        self.scene = scene
        self.closest = closest
        self.rank = rank
        self.suggested = suggested
        self.likelyReject = likelyReject
    }

    enum CodingKeys: String, CodingKey {
        case id, kind, lead, frames, merged, scene, closest, rank, suggested
        case likelyReject = "likely_reject"
    }
}

/// One frame of a stack. A RAW with a same-name JPEG is one frame (the RAW).
public struct Frame: Codable, Sendable, Hashable, Identifiable {
    /// Photo id for every picture route and for deciding.
    public let id: Int
    /// File name, e.g. `DSC05040.ARW`.
    public let file: String
    /// File names that ride along (the JPEG of a RAW+JPEG pair).
    public let partners: [String]
    /// Their photo ids, same order.
    public let partnerIDs: [Int]
    /// Higher is sharper; only comparable inside one burst.
    public let sharpness: Double?
    /// `[u, v]`: the autofocus point as fractions of the upright frame; nil if not recorded.
    public let af: [Double]?
    /// Measured hints, at most one: `Blown`, `Dark` or `Softer`. Always empty inside a bracket.
    public let badges: [String]
    /// What Lightroom held at the last sync that covered the photo.
    public let lr: LightroomState?
    /// The phone's decision.
    public let decision: Decision?
    public let lens: String?
    /// Machine caption; not always right.
    public let caption: String?
    /// Share of pure-white pixels, 0 to 100.
    public let blownPct: Double?
    /// Mean brightness, 0 to 255.
    public let meanLum: Double?
    /// Nearest town, as in `Day.place`.
    public let place: String?
    public let isMerged: Bool?
    public let ev: Double?
    public let evOffset: Double?
    public let evLabel: String?

    public init(
        id: Int, file: String, partners: [String] = [], partnerIDs: [Int] = [],
        sharpness: Double? = nil, af: [Double]? = nil, badges: [String] = [],
        lr: LightroomState? = nil, decision: Decision? = nil, lens: String? = nil,
        caption: String? = nil, blownPct: Double? = nil, meanLum: Double? = nil,
        place: String? = nil, isMerged: Bool? = nil,
        ev: Double? = nil, evOffset: Double? = nil, evLabel: String? = nil
    ) {
        self.id = id
        self.file = file
        self.partners = partners
        self.partnerIDs = partnerIDs
        self.sharpness = sharpness
        self.af = af
        self.badges = badges
        self.lr = lr
        self.decision = decision
        self.lens = lens
        self.caption = caption
        self.blownPct = blownPct
        self.meanLum = meanLum
        self.place = place
        self.isMerged = isMerged
        self.ev = ev
        self.evOffset = evOffset
        self.evLabel = evLabel
    }

    enum CodingKeys: String, CodingKey {
        case id, file, partners
        case partnerIDs = "partner_ids"
        case sharpness, af, badges, lr, decision, lens, caption
        case blownPct = "blown_pct"
        case meanLum = "mean_lum"
        case place
        case isMerged = "is_merged"
        case ev
        case evOffset = "ev_offset"
        case evLabel = "ev_label"
    }
}

/// What Lightroom held for a photo at the last sync that covered it.
public struct LightroomState: Codable, Sendable, Hashable {
    /// 1 picked, 0 unflagged, -1 rejected.
    public let pick: Int
    /// 0 to 5.
    public let rating: Int
    /// Who set the flag.
    public let by: LightroomSource
    /// Who set the stars.
    public let starsBy: LightroomSource

    public var isPicked: Bool { pick == 1 }
    public var isRejected: Bool { pick == -1 }

    public init(pick: Int, rating: Int, by: LightroomSource, starsBy: LightroomSource) {
        self.pick = pick
        self.rating = rating
        self.by = by
        self.starsBy = starsBy
    }

    enum CodingKeys: String, CodingKey {
        case pick, rating, by
        case starsBy = "stars_by"
    }
}

/// The phone's decision about a frame.
public struct Decision: Codable, Sendable, Hashable {
    public let flag: CullFlag
    /// 1 to 5 or nil; only a pick has any.
    public let stars: Int?
    /// `""` when empty.
    public let note: String
    public let state: DecisionState
    /// What the Lightroom sync reported: for `.landed` nil or `your N kept`, for `.missing`
    /// `not in the Lightroom selection`, for `.conflict` the plug-in's text for what it kept.
    public let outcome: String?
    /// A queued decision whose Lightroom receipt is overdue and can be sent again.
    public let resendable: Bool?

    public init(
        flag: CullFlag, stars: Int? = nil, note: String = "", state: DecisionState,
        outcome: String? = nil, resendable: Bool? = nil
    ) {
        self.flag = flag
        self.stars = stars
        self.note = note
        self.state = state
        self.outcome = outcome
        self.resendable = resendable
    }

    /// How a merged photo's source RAW is noted (`Merged into DSC05040-HDR.dng`). The plug-in reads it too.
    static let sourcePrefix = "Merged into "

    /// A RAW saved because its merge was kept: no flag, only the note. It is settled, not waiting for a decision.
    public var isMergeSource: Bool { flag == .clear && note.hasPrefix(Self.sourcePrefix) }

    var receiptOverdue: Bool { state == .queued && resendable == true }
    var isUnsent: Bool { state == .draft || state == .missing || receiptOverdue }
}

/// One day of a day search (`GET /m/api/search`, `GET /m/api/like/<id>`).
public struct DayMatch: Codable, Sendable, Hashable, Identifiable {
    /// Day id, e.g. `2026/2026-10-01`.
    public let day: String
    /// Matching photos in the day; 0 when it matched by its summary, a town or a date only.
    public let n: Int
    /// Up to 4 matching photo ids, best first, for thumbnails.
    public let ids: [Int]
    /// Up to 400 matching photo ids: the stacks that contain one come first when the day opens.
    public let matchIDs: [Int]
    /// One line to show, e.g. `3 photos · “a chick in a burrow”`; `""` for a date-only match.
    public let why: String

    public var id: String { day }

    public init(day: String, n: Int, ids: [Int], matchIDs: [Int], why: String) {
        self.day = day
        self.n = n
        self.ids = ids
        self.matchIDs = matchIDs
        self.why = why
    }

    enum CodingKeys: String, CodingKey {
        case day, n, ids
        case matchIDs = "match_ids"
        case why
    }
}

/// Result of `GET /m/api/search` and `GET /m/api/like/<id>`: days to open, best first.
/// `query` is only present for a search.
public struct DaySearchResult: Codable, Sendable, Hashable {
    public let query: String?
    public let days: [DayMatch]
    /// Matching photos.
    public let photos: Int
    /// What matched: `words`, `captions`, `pictures`, `dates`.
    public let signals: [String]
    /// Sentences to show when part of search is unavailable.
    public let notes: [String]

    public init(query: String? = nil, days: [DayMatch], photos: Int, signals: [String], notes: [String]) {
        self.query = query
        self.days = days
        self.photos = photos
        self.signals = signals
        self.notes = notes
    }
}

/// One frame's new decision, as `decide` sends it.
public struct CullChange: Codable, Sendable, Hashable {
    /// A `Frame.id` (or a `partnerIDs` entry) of the day being decided.
    public let id: Int
    public let flag: CullFlag
    /// 1 to 5. The app no longer sets it (ratings are Lightroom's); a tap an older build queued may carry one.
    public let stars: Int?
    public let note: String?
    public let via: CullVia

    public init(id: Int, flag: CullFlag, stars: Int? = nil, note: String? = nil, via: CullVia) {
        self.id = id
        self.flag = flag
        self.stars = stars
        self.note = note
        self.via = via
    }
}

/// The answer to `decide`, `undo` and `saveProgress`.
public struct CullAck: Codable, Sendable, Hashable {
    public let ok: Bool
    /// The server had already seen this action id and did nothing.
    public let replay: Bool
    /// An Undo's answer: whether the day is still marked finished afterwards. Nil from a server
    /// older than that, which clears the mark on every Undo.
    public let finished: Bool?
    /// An Undo's answer: this Undo took the finished mark off the day.
    public let reopened: Bool
    /// An Undo's answer when it reopened the day: the stacks with no decision, nil if unknown.
    public let openStacks: Int?

    public init(
        ok: Bool = true, replay: Bool = false, finished: Bool? = nil, reopened: Bool = false,
        openStacks: Int? = nil
    ) {
        self.ok = ok
        self.replay = replay
        self.finished = finished
        self.reopened = reopened
        self.openStacks = openStacks
    }

    public init(from decoder: any Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        ok = try container.decode(Bool.self, forKey: .ok)
        replay = try container.decodeIfPresent(Bool.self, forKey: .replay) ?? false
        finished = try container.decodeIfPresent(Bool.self, forKey: .finished)
        reopened = try container.decodeIfPresent(Bool.self, forKey: .reopened) ?? false
        openStacks = try container.decodeIfPresent(Int.self, forKey: .openStacks)
    }

    enum CodingKeys: String, CodingKey {
        case ok, replay, finished, reopened
        case openStacks = "open_stacks"
    }
}

/// The answer to `send`.
/// `POST /m/api/send`: Send to Lightroom for several days at once.
public struct SendAllResult: Codable, Sendable, Hashable {
    public struct DayResult: Codable, Sendable, Hashable {
        public let day: String
        public let queued: Int
    }

    public let ok: Bool
    /// Decisions queued, all days together; 0 when nothing was new.
    public let queued: Int
    /// Rows written to the inbox file, counting pair partners.
    public let fileRows: Int
    public let days: [DayResult]

    enum CodingKeys: String, CodingKey {
        case ok, queued, days
        case fileRows = "file_rows"
    }
}

public struct AddToLightroomResult: Codable, Sendable, Hashable {
    public let ok: Bool
    /// The photos asked for, a RAW and its JPEG as one.
    public let photos: Int
}

public struct SendResult: Codable, Sendable, Hashable {
    public let ok: Bool
    /// Decisions queued for the next Lightroom sync; 0 when nothing was new.
    public let queued: Int
    /// Rows written to the inbox file, counting pair partners.
    public let fileRows: Int

    public init(ok: Bool = true, queued: Int, fileRows: Int) {
        self.ok = ok
        self.queued = queued
        self.fileRows = fileRows
    }

    enum CodingKeys: String, CodingKey {
        case ok, queued
        case fileRows = "file_rows"
    }
}

/// The answer to `reset`.
public struct ResetResult: Codable, Sendable, Hashable {
    public let ok: Bool
    /// Decisions removed.
    public let cleared: Int
    /// Rows taken back out of the inbox file.
    public let withdrawn: Int

    public init(ok: Bool = true, cleared: Int, withdrawn: Int) {
        self.ok = ok
        self.cleared = cleared
        self.withdrawn = withdrawn
    }
}
