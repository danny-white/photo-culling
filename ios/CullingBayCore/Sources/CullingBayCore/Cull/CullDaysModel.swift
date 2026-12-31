import Foundation
import Observation

/// The stacks a search found in a day, which come first when the day opens. `label` finishes
/// "N stacks matched …" (`“sunset”`).
public struct CullMatch: Sendable, Hashable {
    public let ids: [Int]
    public let label: String

    public init(ids: [Int], label: String) {
        self.ids = ids
        self.label = label
    }
}

/// One day in the Cull tab's list: what `dayRow` in `app.js` shows.
public struct CullDayRow: Sendable, Hashable, Identifiable {
    /// The small label at the end of the row.
    public struct Tag: Sendable, Hashable {
        public enum Style: Sendable, Hashable {
            /// `3 conflicts`.
            case warn
            /// `Synced`, `Sent`, `Done`, `In Lightroom`, `Resting`.
            case quiet
            /// The percent decided.
            case normal
        }

        public let text: String
        public let style: Style
    }

    public let day: Day
    /// `Sat, 17 Oct 2026`, or the folder for an undated day.
    public let title: String
    /// `120 frames · 84 stacks · 50 done in Lightroom`; an undated day adds its id.
    public let meta: String
    /// The first two parts of the place as stored, such as `greenwood, washington`; nil without one.
    public let place: String?
    /// Up to three photos for the row. For a search hit its matching photos come first.
    public let thumbs: [Int]
    public internal(set) var tag: Tag?
    /// Percent of the cull decided, 0 to 100: on the PC and, once `CullDaysModel.row(_:pending:)` has
    /// laid them over the row, on the phone.
    public internal(set) var percent: Int
    /// Whether any cull progress is visible.
    public internal(set) var showsBar: Bool
    /// Confirmed progress across both apps, 0 to 1: the bar's green part.
    public internal(set) var pcFraction: Double
    /// The share of frames decided on this phone and not saved to the PC yet, 0 to 1: the orange
    /// part that follows the green one. Zero until `CullDaysModel.row(_:pending:)`.
    public internal(set) var phoneFraction: Double
    /// For a search hit, its one line (`3 photos · “a chick in a burrow”`); it replaces `summary`.
    public let why: String?
    /// The day's summary, lines separated by `\n`; nil when `why` is shown.
    public let summary: String?
    /// For a search hit with matching photos: what to give the session so they come first.
    public let match: CullMatch?

    public var id: String { day.day }

    /// VoiceOver distinguishes pending offline work from the combined confirmed progress.
    public var barDescription: String {
        let pc = Int((pcFraction * 100).rounded())
        guard phoneFraction > 0 else { return "\(percent)% decided" }
        let phone = Int((phoneFraction * 100).rounded())
        return "\(pc)% decided, \(phone)% pending on this phone, \(percent)% in all"
    }
}

/// The started day Review offers when a day is finished.
public struct CullNextDay: Sendable, Hashable {
    /// The `Day.day` to open, at its first undecided stack.
    public let day: String
    public let stacksLeft: Int
    /// `Next: Tue, 7 Oct · 5 stacks left`.
    public let text: String
}

/// A month in a year of the day list.
public struct CullMonth: Sendable, Hashable, Identifiable {
    /// `October`, or `Other folders` for undated days.
    public let name: String
    public let rows: [CullDayRow]
    /// `October · 5`.
    public let title: String
    public let id: String
}

/// A year in the day list: a header you can open, and its months.
public struct CullYear: Sendable, Hashable, Identifiable {
    /// The first four characters of the day id: `2026`.
    public let year: String
    /// `5 days · 1,234 frames · 2 done`.
    public let subtitle: String
    public let months: [CullMonth]

    public var id: String { year }
}

/// One place group in the Place view of the day list.
public struct CullPlaceGroup: Sendable, Hashable, Identifiable {
    /// Place name (such as `greenwood, washington`) or `No location`.
    public let name: String
    /// `5 days · 1,234 frames · 2 done`.
    public let subtitle: String
    public let rows: [CullDayRow]

    public var id: String { name }
}

/// The days a search found, in the order the server ranked them.
public struct CullSearchResult: Sendable, Hashable {
    /// The trimmed query this answers.
    public let query: String
    /// `3 days · 12 photos, by words and captions.` or `No days match.`
    public let summary: String
    /// Notes to show under the summary, such as a failure or part of search being unavailable.
    public let notes: [String]
    public let rows: [CullDayRow]
}

/// The Cull tab keeps the complete server list for Send and builds the visible sections from it.
@MainActor
@Observable
public final class CullDaysModel {
    public enum Phase: Sendable, Hashable {
        case idle
        case loading
        case loaded
        case failed(String)
    }

    public enum Grouping: String, CaseIterable, Sendable, Hashable {
        case date
        case place
    }

    /// Filter chips for the Cull tab's Days list (Option A): `all` shows the chronological
    /// timeline immediately; the other chips surface focused queues on demand.
    public enum DaysFilter: String, CaseIterable, Sendable, Hashable, Identifiable {
        case all
        case inProgress
        case nearlyDone
        case favorites
        case notInLightroom
        case onThisDay
        case completed

        public var id: String { rawValue }
    }

    public private(set) var phase: Phase = .idle
    private static let favoritesKey = "cullFavoriteDays"
    private static let completedKey = "cullShowCompleted"
    @ObservationIgnored private let defaults: UserDefaults?
    public private(set) var favoriteIDs: Set<String>
    public private(set) var favorites: [CullDayRow] = []
    public var showCompleted: Bool {
        didSet {
            defaults?.set(showCompleted, forKey: Self.completedKey)
            rebuildSections()
        }
    }

    public func toggleFavorite(_ id: String) {
        if !favoriteIDs.insert(id).inserted { favoriteIDs.remove(id) }
        defaults?.set(favoriteIDs.sorted(), forKey: Self.favoritesKey)
        rebuildFavorites()
    }

    /// Days started but not finished, newest first.
    public private(set) var inProgress: [CullDayRow] = []
    /// The most stacks a day can have left and still be in Nearly done.
    public static let nearlyDoneLimit = 5

    /// Started days with 1 to 5 stacks left, fewest first, then newest. They also stay in their other
    /// groups. Without the PC only the days saved on the phone are offered.
    public var nearlyDone: [CullDayRow] {
        startedDays(limit: Self.nearlyDoneLimit).map { row($0) }
    }

    /// The started day with the fewest stacks left (newest on a tie) other than `current`, to
    /// offer when a day is finished; nil when there is none that can be opened.
    public func nextDay(after current: String) -> CullNextDay? {
        guard let day = startedDays(limit: nil).first(where: { $0.day != current }),
              let left = day.stacksLeft else { return nil }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        // The year only when it is an earlier one: the days left over go back years.
        let title = CullFormat.dayTitle(date: day.date, folder: day.folder)
        let short = day.isoDate?.year == calendar.component(.year, from: now())
            ? title.replacingOccurrences(of: #" \d{4}$"#, with: "", options: .regularExpression) : title
        return CullNextDay(
            day: day.day, stacksLeft: left,
            text: "Next: \(short) · \(CullFormat.left(stacks: left, merges: day.openMerges ?? 0)) left")
    }

    /// Days started and not finished that this phone can open, fewest stacks left first.
    private func startedDays(limit: Int?) -> [Day] {
        let offline = isServedOffline || isOffline()
        return days.enumerated()
            .filter { _, day in
                guard day.cullInProgress, let left = day.stacksLeft, left > 0, left <= (limit ?? .max)
                else { return false }
                return !offline || savedDecisions(day.day) != nil
            }
            .sorted { ($0.element.stacksLeft ?? 0, $0.offset) < ($1.element.stacksLeft ?? 0, $1.offset) }
            .map(\.element)
    }

    /// Unculled days from this week in earlier years, at most four.
    public private(set) var onThisDay: [CullDayRow] = []
    /// Days with any photo that isn't in Lightroom, newest first, whether or not they are culled.
    public private(set) var notInLightroom: [CullDayRow] = []
    /// Completed days, newest first, for the Completed filter chip.
    public private(set) var completedDays: [CullDayRow] = []
    /// All visible days, by year and then month, in the order the server lists them.
    public private(set) var years: [CullYear] = []
    /// All visible days, grouped by place (most days first, `No location` last).
    public private(set) var places: [CullPlaceGroup] = []
    /// Years that are open. The newest starts open; keep it between launches if you like.
    public private(set) var openYears: Set<String>
    /// Why the last `refresh()` failed while an earlier result is still on screen; nil otherwise.
    public private(set) var refreshError: String?
    /// The list on screen is the copy saved on the phone, because the PC could not be reached.
    public private(set) var isServedOffline = false
    /// The search box. Setting it runs a search 280 ms after the last change.
    public var searchText: String {
        didSet { searchTextChanged() }
    }
    /// The last search that was answered. It can be of an older query: see `isSearching`.
    public var searchResult: CullSearchResult? { found.map(makeResult) }

    @ObservationIgnored private let client: CullingBayClient
    @ObservationIgnored private let savedDecisions: @MainActor (String) -> Set<Int>?
    @ObservationIgnored private let onOpenYearsChanged: (@MainActor (Set<String>) -> Void)?
    /// What the saved copy of each day says is decided, read once per days list.
    @ObservationIgnored private var savedDecided: [String: Set<Int>?] = [:]
    @ObservationIgnored private let now: () -> Date
    @ObservationIgnored private let isOffline: @MainActor () -> Bool
    @ObservationIgnored private let timeZone: TimeZone
    @ObservationIgnored private let sleep: CullSleep
    @ObservationIgnored private var generation = 0
    @ObservationIgnored private var hasLoaded = false
    @ObservationIgnored private var hasOpenState: Bool
    @ObservationIgnored private var days: [Day] = []
    private var dayByID: [String: Day] = [:]
    private var found: (query: String, answer: DaySearchResult)?
    @ObservationIgnored private var searchTask: Task<Void, Never>?
    @ObservationIgnored private var searchSeq = 0

    static let searchDelay: Duration = .milliseconds(280)

    /// `openYears` restores which years were open; nil opens the newest. `now` and `timeZone`
    /// decide what On this day and Resting mean; tests pin them. `savedDecisions` gives, for a day
    /// saved on the phone, the frames its saved copy shows decided (`OfflineStore.decidedFrames`),
    /// and nil for a day that is not saved.
    public init(
        client: CullingBayClient, openYears: Set<String>? = nil,
        defaults: UserDefaults? = nil, initialFavorites: Set<String> = [],
        now: @escaping () -> Date = { Date() }, timeZone: TimeZone = .current,
        sleep: @escaping CullSleep = CullClock.system,
        savedDecisions: @escaping @MainActor (String) -> Set<Int>? = { _ in nil },
        onOpenYearsChanged: (@MainActor (Set<String>) -> Void)? = nil,
        isOffline: @escaping @MainActor () -> Bool = { false }
    ) {
        self.isOffline = isOffline
        self.client = client
        self.defaults = defaults
        // A saved empty array means the last heart was cleared. Never re-import it.
        if let saved = defaults?.stringArray(forKey: Self.favoritesKey) {
            self.favoriteIDs = Set(saved)
        } else {
            self.favoriteIDs = initialFavorites
            if !initialFavorites.isEmpty { defaults?.set(initialFavorites.sorted(), forKey: Self.favoritesKey) }
        }
        self.showCompleted = defaults?.bool(forKey: Self.completedKey) ?? false
        self.savedDecisions = savedDecisions
        self.onOpenYearsChanged = onOpenYearsChanged
        self.now = now
        self.timeZone = timeZone
        self.sleep = sleep
        self.openYears = openYears ?? []
        self.hasOpenState = openYears != nil
        self.searchText = ""
    }

    // MARK: Loading

    /// Loads the days. Shows `.loading` unless a result is already on screen.
    public func load() async {
        if !hasLoaded { phase = .loading }
        await fetch()
    }

    /// A newly committed Undo may clear the server's completion marker. Update the local list
    /// before any subsequent fetch, including when the phone goes offline right after Undo.
    /// `stillFinished` is the server's answer: true keeps the mark, false clears it, and nil (a
    /// server that does not say) clears it, as every Undo once did. `openStacks` is the reason.
    public func clearFinished(_ day: String, stillFinished: Bool? = nil, openStacks: Int? = nil) {
        guard stillFinished != true, let i = days.firstIndex(where: { $0.day == day }),
              days[i].finished else { return }
        generation += 1
        var updated = days
        updated[i].finished = false
        updated[i].openStacks = openStacks
        updated[i].openMerges = nil
        apply(updated)
    }

    /// Fetches again (a 304 makes it cheap). The current result stays on screen meanwhile and,
    /// if the fetch fails, afterwards; `refreshError` says why.
    public func refresh() async {
        await fetch()
    }

    public func isYearOpen(_ year: String) -> Bool { openYears.contains(year) }

    public func toggleYear(_ year: String) {
        if !openYears.insert(year).inserted { openYears.remove(year) }
        hasOpenState = true
        onOpenYearsChanged?(openYears)
    }

    /// Opens `year` if it is currently closed (used by the year jump pills bar).
    public func openYear(_ year: String) {
        let changed = openYears.insert(year).inserted
        hasOpenState = true
        if changed { onOpenYearsChanged?(openYears) }
    }

    /// Rows for a non-`all` filter chip.
    public func rows(for filter: DaysFilter) -> [CullDayRow] {
        switch filter {
        case .all: []
        case .inProgress: inProgress
        case .nearlyDone: nearlyDone
        case .favorites: favorites
        case .notInLightroom: notInLightroom
        case .onThisDay: onThisDay
        case .completed: completedDays
        }
    }

    /// Badge count for a filter chip; nil for `all`.
    public func count(for filter: DaysFilter) -> Int? {
        switch filter {
        case .all: nil
        default: rows(for: filter).count
        }
    }

    /// Filters with rows to show, always starting with `all`.
    public var availableFilters: [DaysFilter] {
        var result: [DaysFilter] = [.all]
        for filter in [DaysFilter.inProgress, .nearlyDone, .favorites, .notInLightroom, .onThisDay, .completed] {
            if !rows(for: filter).isEmpty { result.append(filter) }
        }
        return result
    }

    // MARK: Coming back from a day

    /// A part of the list that holds day rows.
    public enum ListSection: Sendable, Hashable {
        case favorites
        case nearlyDone
        case inProgress
        case notInLightroom
        case onThisDay
        case completed
        /// The months of one year (`2026`).
        case year(String)
        /// One place group (`greenwood, washington` or `No location`).
        case place(String)
    }

    /// What the list should do when it comes back from a day.
    public enum ReturnTarget: Sendable, Hashable {
        /// The row is where it was: leave the list as it is.
        case stay
        /// The row is gone from the list, or hidden: go to the top.
        case top
        /// Show the row, which is now in this part of the list.
        case row(ListSection)
    }

    /// Where to take the list after a day opened from a row in `section`. Culling moves a day
    /// into In progress, and finishing it moves it out again, so the row may have gone from where
    /// the list was left. A row that is still in the same part stays where it is.
    public func returnTarget(for day: String, openedFrom section: ListSection) -> ReturnTarget {
        if hasRow(day, in: section) { return .stay }
        if hasRow(day, in: .inProgress) { return .row(.inProgress) }
        let year = String(day.prefix(4))
        if isYearOpen(year), hasRow(day, in: .year(year)) { return .row(.year(year)) }
        return .top
    }

    private func hasRow(_ day: String, in section: ListSection) -> Bool {
        switch section {
        case .favorites: favorites.contains { $0.id == day }
        case .nearlyDone: nearlyDone.contains { $0.day.day == day }
        case .inProgress: inProgress.contains { $0.day.day == day }
        case .notInLightroom: notInLightroom.contains { $0.id == day }
        case .onThisDay: onThisDay.contains { $0.day.day == day }
        case .completed: completedDays.contains { $0.day.day == day }
        case .year(let year):
            years.first { $0.year == year }?.months.contains { $0.rows.contains { $0.day.day == day } } ?? false
        case .place(let name):
            places.first { $0.name == name }?.rows.contains { $0.day.day == day } ?? false
        }
    }

    private func fetch() async {
        generation += 1
        let mine = generation
        do {
            let fetched = try await client.fetchDays()
            guard mine == generation else { return }
            isServedOffline = fetched.servedOffline
            apply(fetched.value)
        } catch {
            guard mine == generation else { return }
            if error is CancellationError || Task.isCancelled {
                if !hasLoaded { phase = .idle }
                return
            }
            let message = GalleryMessages.failure(error, loading: "the days")
            if hasLoaded {
                refreshError = message
            } else {
                phase = .failed(message)
            }
        }
    }

    /// Asks for the day's missing photos to be added to Lightroom and loads the list again, so its chip
    /// says they are waiting. Returns what went wrong, or nil.
    public func addToLightroom(_ day: String) async -> String? {
        do {
            try await client.addToLightroom(day: day)
        } catch {
            return CullFormat.errorText(error)
        }
        await refresh()
        return nil
    }

    private func apply(_ list: [Day]) {
        days = list
        savedDecided = [:]
        dayByID = Dictionary(list.map { ($0.day, $0) }, uniquingKeysWith: { first, _ in first })
        inProgress = list.filter(\.cullInProgress).map { row($0) }
        onThisDay = earlierYears().map { row($0) }
        notInLightroom = list.filter { CullLightroomGap($0) != nil }.map { row($0) }
        completedDays = list.filter(\.isCullComplete).map { row($0) }
        rebuildSections()
        hasLoaded = true
        refreshError = nil
        phase = .loaded
    }

    private func rebuildFavorites() {
        favorites = days.filter { favoriteIDs.contains($0.id) && (showCompleted || !$0.isCullComplete) }
            .map { row($0) }
    }

    private func rebuildSections() {
        rebuildFavorites()
        // In progress is a shortcut. Partially culled trips remain browsable by date and place.
        let visible = showCompleted ? days : days.filter { !$0.isCullComplete }
        years = group(visible)
        places = groupByPlace(visible)
        if !hasOpenState, let newest = years.first {
            openYears = [newest.year]
            hasOpenState = true
        }
    }

    // MARK: Grouping

    private func yearOf(_ day: Day) -> String { String(day.day.prefix(4)) }

    /// `daysByDate`: years in the order they first appear, each with its months likewise.
    private func group(_ list: [Day]) -> [CullYear] {
        var order: [String] = []
        for day in list {
            let year = yearOf(day)
            if !order.contains(year) { order.append(year) }
        }
        return order.map { year in
            let ofYear = list.filter { yearOf($0) == year }
            let frames = ofYear.reduce(0) { $0 + $1.frames }
            let done = ofYear.filter { $0.isCullComplete }.count
            var subtitle = "\(ofYear.count) day" + (ofYear.count > 1 ? "s" : "")
                + " · \(CullFormat.grouped(frames)) frames"
            if done > 0 { subtitle += " · \(done) done" }
            var names: [String] = []
            for day in ofYear {
                let name = monthName(day)
                if !names.contains(name) { names.append(name) }
            }
            let months = names.map { name in
                let inMonth = ofYear.filter { monthName($0) == name }
                return CullMonth(
                    name: name, rows: inMonth.map { row($0) }, title: "\(name) · \(inMonth.count)",
                    id: year + "/" + name)
            }
            return CullYear(year: year, subtitle: subtitle, months: months)
        }
    }

    public static let noLocationName = "No location"

    /// Groups days by place (first two comma-separated parts), sorted by most days first then
    /// newest day first, with `No location` last.
    private func groupByPlace(_ list: [Day]) -> [CullPlaceGroup] {
        var buckets: [String: [Day]] = [:]
        for day in list {
            let key = day.place.flatMap(Self.placeLine) ?? Self.noLocationName
            buckets[key, default: []].append(day)
        }
        let ordered = buckets.keys.sorted { lhs, rhs in
            if lhs == Self.noLocationName { return false }
            if rhs == Self.noLocationName { return true }
            let leftDays = buckets[lhs] ?? []
            let rightDays = buckets[rhs] ?? []
            if leftDays.count != rightDays.count { return leftDays.count > rightDays.count }
            let leftNewest = leftDays.map(\.lastTs).max() ?? 0
            let rightNewest = rightDays.map(\.lastTs).max() ?? 0
            if leftNewest != rightNewest { return leftNewest > rightNewest }
            return lhs < rhs
        }
        return ordered.map { name in
            let groupDays = buckets[name] ?? []
            let frames = groupDays.reduce(0) { $0 + $1.frames }
            let done = groupDays.filter { $0.isCullComplete }.count
            var subtitle = "\(groupDays.count) day" + (groupDays.count > 1 ? "s" : "")
                + " · \(CullFormat.grouped(frames)) frames"
            if done > 0 { subtitle += " · \(done) done" }
            return CullPlaceGroup(name: name, subtitle: subtitle, rows: groupDays.map { row($0) })
        }
    }

    private func monthName(_ day: Day) -> String {
        guard let month = day.isoDate?.month else { return "Other folders" }
        return LibraryIndex.monthNames[month - 1]
    }

    /// `resting`: shot under 48 hours ago and not started.
    private func resting(_ day: Day) -> Bool {
        day.decided == 0 && !day.finished && day.lastTs != 0
            && now().timeIntervalSince1970 - day.lastTs < 48 * 3600
    }

    /// `onThisDay`: unculled days within three days of today's month and day in earlier years.
    private func earlierYears() -> [Day] {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = timeZone
        let today = calendar.dateComponents([.year, .month, .day], from: now())
        guard let thisYear = today.year, let month = today.month, let dayOfMonth = today.day else { return [] }
        let target = Self.ordinal(month: month, day: dayOfMonth)
        let found = days.filter { day in
            guard let parts = day.isoDate, let y = parts.year, let m = parts.month, let d = parts.day,
                  y < thisYear, !day.cullInProgress, !day.allStacksDecided, !day.isCullComplete
            else { return false }
            let gap = abs(Self.ordinal(month: m, day: d) - target)
            return min(gap, 366 - gap) <= 3
        }
        return Array(found.prefix(4))
    }

    /// The day's place in a leap year (1...366).
    private static func ordinal(month: Int, day: Int) -> Int {
        let lengths = [31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
        return lengths.prefix(month - 1).reduce(0, +) + day
    }

    // MARK: Rows

    /// The days with decisions not yet sent to Lightroom, newest first: Send all's list.
    public var unsentDays: [Day] { days.filter { CullSendAllModel.unsent($0) > 0 } }

    /// `row` with the decisions only the phone has so far laid over it, for the bar and the
    /// percent. `pending` is the day's frames with a decision waiting in the write queue
    /// (`CullWriteQueue.pendingFramesByDay`). A frame the PC already counts is not counted twice:
    /// with the day saved on the phone, the frames its saved copy shows decided are left out;
    /// without one, the phone's part is capped at what the PC's leaves.
    public func row(_ row: CullDayRow, pending: Set<Int>) -> CullDayRow {
        guard !pending.isEmpty || row.phoneFraction > 0 else { return row }
        var counted = pending
        if !pending.isEmpty, let decided = savedCopyDecided(row.day.day) { counted.subtract(decided) }
        var laid = row
        let progress = progress(row.day, phoneFrames: counted.count)
        laid.pcFraction = progress.pc
        laid.phoneFraction = progress.phone
        laid.percent = progress.percent
        laid.showsBar = progress.pc > 0 || progress.phone > 0
        laid.tag = tag(row.day, percent: progress.percent, onPhone: progress.phone > 0)
        return laid
    }

    private func savedCopyDecided(_ day: String) -> Set<Int>? {
        if let known = savedDecided[day] { return known }
        let decided = savedDecisions(day)
        savedDecided[day] = decided
        return decided
    }

    /// Confirmed stack progress plus the existing orange estimate for pending frames.
    /// The server reconciles those frames into stacks once the writes arrive.
    private func progress(_ day: Day, phoneFrames: Int) -> (pc: Double, phone: Double, percent: Int) {
        guard day.frames > 0 else { return (0, 0, 0) }
        let pc = day.cullFraction
        let phone = min(Double(phoneFrames) / Double(day.frames), 1 - pc)
        let percent = Int(((pc + phone) * 100).rounded())
        return (pc, phone, pc + phone < 1 ? min(99, percent) : 100)
    }

    /// The tag at the end of a row. Decisions on the phone count like the PC's for the percent.
    private func tag(_ day: Day, percent: Int, onPhone: Bool) -> CullDayRow.Tag? {
        // Synced and Sent say there is nothing left to do: no open stacks, nothing waiting to go.
        let waiting = (day.unsent ?? 0) > 0 || onPhone
        let settled = !day.hasOpenStacks && !waiting
        if day.conflicts > 0 {
            return .init(text: "\(day.conflicts) conflict" + (day.conflicts > 1 ? "s" : ""), style: .warn)
        } else if settled && day.landed > 0 {
            return .init(text: "Synced", style: .quiet)
        } else if settled, let sentAt = day.sentAt, !sentAt.isEmpty {
            return .init(text: "Sent", style: .quiet)
        } else if day.isCullComplete || (day.allStacksDecided && settled) {
            return .init(text: "Done", style: .quiet)
        } else if day.cullInProgress || onPhone || day.allStacksDecided {
            return .init(text: "\(percent)%", style: .normal)
        } else if resting(day) {
            return .init(text: "Resting", style: .quiet)
        }
        return nil
    }

    private func row(_ day: Day, hit: DayMatch? = nil, query: String = "") -> CullDayRow {
        let progress = progress(day, phoneFrames: 0)
        let percent = progress.percent
        let tag = tag(day, percent: percent, onPhone: false)
        var meta = [CullFormat.count(day.frames, "frame"), CullFormat.count(day.stacks, "stack")]
        if day.cullInProgress, let remaining = day.stacksLeft, remaining > 0 {
            meta.append(CullFormat.needDecision(remaining, merges: day.openMerges ?? 0))
        }
        if day.date?.isEmpty ?? true { meta.append(day.day) }
        // A search hit shows its matching photos first, topped up from the day's own.
        var thumbs = day.thumbs
        if let hit, !hit.ids.isEmpty {
            thumbs = hit.ids + day.thumbs.filter { !hit.ids.contains($0) }
        }
        let why = hit.flatMap { $0.why.isEmpty ? nil : $0.why }
        let summary = why == nil ? day.summary.flatMap { $0.isEmpty ? nil : $0 } : nil
        let match = hit.flatMap { $0.matchIDs.isEmpty ? nil : CullMatch(ids: $0.matchIDs, label: "“\(query)”") }
        return CullDayRow(
            day: day, title: CullFormat.dayTitle(date: day.date, folder: day.folder),
            meta: meta.joined(separator: " · "), place: day.place.flatMap(Self.placeLine),
            thumbs: Array(thumbs.prefix(3)), tag: tag, percent: percent, showsBar: progress.pc > 0,
            pcFraction: progress.pc, phoneFraction: 0, why: why, summary: summary, match: match)
    }

    /// `town` in app.js: the first two comma-separated parts, as stored.
    static func placeLine(_ place: String) -> String? {
        let parts = place.components(separatedBy: ", ").prefix(2).joined(separator: ", ")
        return parts.isEmpty ? nil : parts
    }

    // MARK: Search

    /// The box holds something: show the search result in place of the list.
    public var isShowingSearch: Bool { !trimmedQuery.isEmpty }

    /// The query is on its way, or the result on screen answers an older one.
    public var isSearching: Bool {
        !trimmedQuery.isEmpty && found?.query != trimmedQuery
    }

    private var trimmedQuery: String { searchText.trimmingCharacters(in: .whitespacesAndNewlines) }

    /// `runSearch`: ask 280 ms after the last keystroke; an answer to an older query is dropped.
    private func searchTextChanged() {
        searchTask?.cancel()
        searchTask = nil
        let query = trimmedQuery
        guard !query.isEmpty else { return }
        let sleep = self.sleep
        searchTask = Task {
            do { try await sleep(Self.searchDelay) } catch { return }
            guard !Task.isCancelled else { return }
            searchSeq += 1
            let mine = searchSeq
            let answer: DaySearchResult
            do {
                answer = try await client.daySearch(query)
            } catch {
                if error is CancellationError { return }
                answer = DaySearchResult(
                    days: [], photos: 0, signals: [],
                    notes: ["Search failed: " + CullFormat.errorText(error)])
            }
            guard mine == searchSeq, trimmedQuery == query else { return }
            found = (query, answer)
        }
    }

    private static let signalNames = [
        "words": "words", "captions": "captions", "pictures": "what’s in the pictures",
    ]

    /// `hitsHTML`: only days the list holds are shown.
    private func makeResult(_ found: (query: String, answer: DaySearchResult)) -> CullSearchResult {
        let known = found.answer.days.filter { dayByID[$0.day] != nil }
        let hits = showCompleted ? known : known.filter { dayByID[$0.day]?.isCullComplete == false }
        let hidden = known.count - hits.count
        let photos = hidden == 0 ? found.answer.photos : hits.reduce(0) { $0 + $1.n }
        let signals = found.answer.signals.compactMap { Self.signalNames[$0] }
        var summary = "No days match."
        if !hits.isEmpty {
            summary = "\(hits.count) day" + (hits.count == 1 ? "" : "s")
            if photos > 0 {
                summary += " · \(CullFormat.grouped(photos)) photo"
                    + (photos == 1 ? "" : "s")
            }
            if !signals.isEmpty { summary += ", by " + Self.andList(signals) }
            summary += "."
        }
        if hidden > 0 {
            let note = "\(hidden) completed day" + (hidden == 1 ? "" : "s") + " hidden."
            summary = hits.isEmpty ? note : summary + " " + note
        }
        return CullSearchResult(
            query: found.query, summary: summary, notes: found.answer.notes,
            rows: hits.compactMap { hit in dayByID[hit.day].map { row($0, hit: hit, query: found.query) } })
    }

    private static func andList(_ items: [String]) -> String {
        items.count > 1 ? items.dropLast().joined(separator: ", ") + " and " + items[items.count - 1]
            : items.first ?? ""
    }
}

extension OfflineStore {
    /// The frames the saved copy of `day` shows decided (with their partners, which are decided
    /// with them), so the Days list does not count a re-decision on the phone twice. Nil when the
    /// day is not saved or its copy cannot be read.
    public func decidedFrames(in day: String) -> Set<Int>? {
        guard isSaved(day), let data = readDay(day),
              let saved = try? JSONDecoder().decode(CullDay.self, from: data)
        else { return nil }
        var decided = Set<Int>()
        let frames = saved.stacks.flatMap(\.frames)
        let decisions = Dictionary(frames.compactMap { f in f.decision.map { (f.id, $0) } },
                                   uniquingKeysWith: { first, _ in first })
        let board = CullBoard(stacks: saved.stacks, decisions: decisions, budget: 0)
        for stack in saved.stacks {
            let done = board.status(stack).isDone
            for frame in stack.frames where done || board.frameMark(frame) != nil {
                decided.insert(frame.id)
                decided.formUnion(frame.partnerIDs)
            }
        }
        return decided
    }
}
