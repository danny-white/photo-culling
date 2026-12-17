import Foundation

/// How the server's status codes read, one place so a test can pin every sentence.
public enum FindInLightroomStatus: String, Sendable, CaseIterable {
    case inPicked = "in_picked"
    case pickedNotMirrored = "picked_not_mirrored"
    case pickedMirrorUnknown = "picked_mirror_unknown"
    case unpickedPendingRemoval = "unpicked_pending_removal"
    case notPicked = "not_picked"
    case rejected
    case notImported = "not_imported"
    case ambiguous
    case unmatched
    case unknown
}

/// One thing to do next, with the words for it.
public struct FindInLightroomStep: Sendable, Hashable, Identifiable {
    public enum Action: String, Sendable, Hashable {
        case useCull = "use_cull"
        case reconcile
        case importPhoto = "import"
        case checkSync = "check_sync"
        case openMac = "open_mac"
        case identifyManually = "identify_manually"
    }

    public let action: Action
    public let text: String
    public var id: String { action.rawValue }
}

/// What the "Find in Lightroom" sheet shows for one photo, from the server's answer, or from the photo's
/// own file name when the server cannot be reached. Pure: nothing here asks anything of the network,
/// Lightroom or the pasteboard. Wording promises only what is verified: a file-name search, never a
/// link to the photo (Lightroom on the phone has none), and never that the photo has reached the cloud.
public struct FindInLightroomModel: Sendable, Hashable {
    public let result: FindInLightroomResult?
    private let offlineFile: String?
    private let offlineDate: String?

    public init(result: FindInLightroomResult) {
        self.result = result
        offlineFile = nil
        offlineDate = nil
    }

    private init(offlineFile: String, offlineDate: String?) {
        result = nil
        self.offlineFile = offlineFile
        self.offlineDate = offlineDate
    }

    /// From the photo alone, when the PC did not answer: the file name still searches. A published
    /// file's `YYYYMMDD-` prefix is dropped, as Lightroom's own name has none.
    public static func offline(file: String, date: String?) -> FindInLightroomModel {
        FindInLightroomModel(offlineFile: file, offlineDate: date)
    }

    public static let searchHelp =
        "In Lightroom on the phone, open the album or All Photos, tap the search icon and paste the name. "
        + "If it finds nothing, sort by capture date and look for the time shown here."

    // MARK: Which photo

    /// The photo is known, so there is something to search for.
    public var canSearch: Bool { !queryText.isEmpty }

    /// What to paste into Lightroom's search: the whole file name, extension included (`DSC03308.ARW`),
    /// because Lightroom mobile's search is far more specific with it: the bare stem `DSC06034` found 32
    /// photos on 2026-12-16.
    public var queryText: String {
        if let query = result?.query { return query.text }
        guard let file = offlineFile else { return "" }
        return Self.unprefixed(file)
    }

    /// Set only when the search text came from a published file name, which is all there is when the PC
    /// did not answer. Culling Bay can see that copy's extension but not which extension Lightroom
    /// Classic imported, so the sheet says so rather than guessing one.
    public var extensionNote: String? {
        guard result == nil, offlineFile?.isEmpty == false else { return nil }
        return "That name is the published copy's. If Lightroom Classic imported the RAW, its file name has "
            + "a different extension."
    }

    /// The file name, as Lightroom Classic holds it (`DSC03308.ARW`); a published JPEG's name when only
    /// that is known.
    public var fileName: String? { result?.query?.file ?? result?.photo?.file ?? offlineFile.map(Self.unprefixed) }

    /// `"Sat, Jan 18 2025 · 13:13:02"`; the time is left off when it is not known.
    public var captureLine: String? {
        let date = result?.query?.date ?? offlineDate
        guard let day = date.flatMap({ GalleryFormat.longDate($0) }), parseISODate(date) != nil else { return nil }
        if let time = result?.query?.time { return "\(day) · \(time)" }
        return day
    }

    /// The whole text for the pasteboard: the search name, then the date and time to look for.
    public var copyPayload: String { queryText }

    /// What `Share` or a note would carry: name, capture time, file.
    public var detailText: String {
        [queryText, captureLine, fileName.flatMap { $0 == queryText ? nil : $0 }].compactMap { $0 }
            .joined(separator: " · ")
    }

    // MARK: What Lightroom said

    public var status: FindInLightroomStatus {
        guard let result else { return .unknown }
        return FindInLightroomStatus(rawValue: result.status) ?? .unknown
    }

    public var title: String {
        switch status {
        case .inPicked: return "In your Picked album"
        case .pickedNotMirrored: return "Picked, not in Picked yet"
        case .pickedMirrorUnknown: return "Picked, mirror not confirmed"
        case .unpickedPendingRemoval: return "No longer picked"
        case .notPicked: return "Not picked"
        case .rejected: return "Rejected"
        case .notImported: return "Not in Lightroom Classic"
        case .ambiguous: return "More than one photo fits"
        case .unmatched: return "Couldn't identify this photo"
        case .unknown: return result == nil ? "Can't reach Culling Bay" : "Nothing known about it yet"
        }
    }

    /// Why the editable photo is or is not on the phone.
    public var explanation: String {
        switch status {
        case .inPicked:
            return "Lightroom Classic has it in the Picked album, which syncs to the phone. Culling Bay can't see "
                + "whether Adobe has finished syncing it."
        case .pickedNotMirrored:
            return "It is picked in Lightroom Classic and in Smart Picked, but not in the regular Picked album "
                + "that syncs to the phone."
        case .pickedMirrorUnknown:
            return "It was picked at the last sync, but the Picked mirror has not reported it, so Culling Bay "
                + "can't say whether it is in Picked."
        case .unpickedPendingRemoval:
            return "It is no longer picked, and the mirror has not yet taken it out of the Picked album. The "
                + "RAW and its edits stay in Lightroom Classic."
        case .notPicked:
            return "Only picked photos go to Lightroom on the phone, and this one isn't picked."
        case .rejected:
            return "It is rejected in Lightroom Classic, so it will not go to the phone."
        case .notImported:
            return "Lightroom Classic's last report doesn't include this file, so there is no RAW to edit on the phone yet."
        case .ambiguous:
            return "More than one library photo fits this file name on that day. Choose the right one; Culling Bay "
                + "won't guess."
        case .unmatched:
            return "No photo in the Culling Bay library matches this one by name and day."
        case .unknown:
            return result == nil
                ? "Searching by the file name below still works in Lightroom on the phone."
                : "Lightroom Classic hasn't reported to Culling Bay yet."
        }
    }

    /// `"Picked ★3"` and similar facts, only those Lightroom reported. Cloud is not one of them.
    public var facts: [String] {
        guard let lr = result?.lightroom, lr.catalog == "in" else { return [] }
        var out: [String] = []
        if let pick = lr.pick {
            out.append(pick == 1 ? "Picked" : pick == -1 ? "Rejected" : "Not flagged")
        }
        if let rating = lr.rating, rating > 0 { out.append(CullFormat.starText(rating)) }
        if lr.inSmart == true { out.append("In Smart Picked") }
        if let inPicked = lr.inPicked { out.append(inPicked ? "In Picked" : "Not in Picked") }
        let n = lr.virtualCopies.count
        if n > 0 { out.append(n == 1 ? "1 virtual copy" : "\(n) virtual copies") }
        return out
    }

    /// Set when the photo has virtual copies, which share the file name: look for the right one.
    public var virtualCopyNote: String? {
        let n = result?.lightroom?.virtualCopies.count ?? 0
        guard n > 0 else { return nil }
        return "Lightroom has \(n == 1 ? "a virtual copy" : "\(n) virtual copies") with the same file name. "
            + "The original is the one without a copy name; edits stay on the one you open."
    }

    /// `"Lightroom Classic last reported 4 min ago."`, `"…3 h ago, so this may be out of date."`, or what
    /// it means that nothing was reported.
    public var freshnessLine: String {
        guard let freshness = result?.freshness else { return "Not checked: the PC didn't answer." }
        switch freshness.state {
        case "fresh": return "Lightroom Classic last reported \(Self.age(freshness.ageS))."
        case "stale":
            return "Lightroom Classic last reported \(Self.age(freshness.ageS)), so this may be out of date. "
                + "The Mac may be off or Lightroom closed."
        default: return "Lightroom Classic hasn't reported to Culling Bay."
        }
    }

    public var isStale: Bool { result?.freshness.state == "stale" }

    /// Steps in the server's order, worded; an unknown code is left out. A PC that didn't answer gets the
    /// Mac step alone.
    public var steps: [FindInLightroomStep] {
        guard let result else { return [Self.step(.openMac)] }
        var seen = Set<FindInLightroomStep.Action>()
        return result.nextSteps.compactMap { code in
            guard let action = FindInLightroomStep.Action(rawValue: code), seen.insert(action).inserted else { return nil }
            return Self.step(action, hint: result.hint)
        }
    }

    public static func step(_ action: FindInLightroomStep.Action, hint: FindInLightroomResult.Hint? = nil) -> FindInLightroomStep {
        let text: String
        switch action {
        case .useCull:
            text = "To send it to the phone, pick it in the Cull tab or in Lightroom Classic, then sync."
        case .reconcile:
            text = "On the Mac, choose Library, Plug-in Extras, Mirror Picked now. With the automatic mirror on, "
                + "it follows within about five minutes while Lightroom Classic is open."
        case .importPhoto:
            text = "Import the day's folder into Lightroom Classic the usual way, then pick it."
        case .checkSync:
            text = "If it is not on the phone yet, check that Lightroom Classic's sync is running, then pull to "
                + "refresh Albums on the phone."
        case .openMac:
            text = "Open Lightroom Classic on the Mac and let it sync; the last known state is shown above."
        case .identifyManually:
            if let hint {
                text = "Search by the name below. Lightroom Classic has \(hint.file) with the same capture time; if "
                    + "that is this photo it was renamed."
            } else {
                text = "Find it by hand with the name and time below; Culling Bay can't tell which photo it is."
            }
        }
        return FindInLightroomStep(action: action, text: text)
    }

    // MARK: Names

    /// Drops a published file's `YYYYMMDD-` prefix.
    static func unprefixed(_ file: String) -> String {
        let name = file.split(separator: "/").last.map(String.init) ?? file
        let parts = name.split(separator: "-", maxSplits: 1, omittingEmptySubsequences: false)
        if parts.count == 2, parts[0].count == 8, parts[0].allSatisfy(\.isNumber) { return String(parts[1]) }
        return name
    }

    static func age(_ seconds: Int?) -> String {
        guard let seconds else { return "at an unknown time" }
        if seconds < 90 { return "just now" }
        if seconds < 3600 { return "\(seconds / 60) min ago" }
        if seconds < 172_800 { return "\(seconds / 3600) h ago" }
        return "\(seconds / 86400) days ago"
    }
}
