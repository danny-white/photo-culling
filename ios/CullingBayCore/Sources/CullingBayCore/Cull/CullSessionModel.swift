import Foundation
import Observation

/// State of one opened day in the Cull tab: the port of `S` and the functions around it in
/// `app.js` (`openDay`, `decide`, `keepFrames`, `act`, `undo`, `advance`, `go`, `saveProgress`,
/// `sendDay`, `vCull`, `vSummary`). The SwiftUI views only bind to it and call its methods.
///
/// Every tap updates the local decisions at once and is sent through the `CullWriteQueue`. Make
/// a new model per opened day, and call `load()`.
///
/// The burst picker (`openPicker`, `keepPicked`) and the 1:1 focus check (`openFocus`) are here.
/// Not yet: the grid, rescue and drop from the review, and Start over.
@MainActor
@Observable
public final class CullSessionModel {
    /// `NOTE_PREFIX`: the note on the frames a burst keep rejects, followed by the kept file stems.
    public static let notePrefix = "Burst reject · kept "
    /// How long Send waits for the queue before it gives up.
    public static let drainTimeout: Duration = .seconds(10)
    /// The wait before a position is saved, so a run of moves is one save.
    public static let progressDelay: Duration = .milliseconds(600)

    public enum Phase: Sendable, Hashable {
        case idle
        case loading
        case loaded
        case failed(String)
    }

    /// What the day shows: the cards, the burst picker, the 1:1 focus check over the cards or
    /// the picker, or the end-of-day review.
    public enum Screen: Sendable, Hashable {
        case cards
        case summary
        case picker
        case focus
        /// The Likely rejects pass: its grid, and one stack beside its neighbours.
        case rejectGrid
        case rejectCard
        /// The New merges grid: open merges whose sources were all rejected, decided together.
        case mergeGrid
    }

    /// A message for the toast, shown for about 2.8 s. It carries an Undo button when
    /// `offersUndo` is set; the button calls `undo()`.
    public struct Toast: Sendable, Hashable, Identifiable {
        /// 1, 2, ...: tells one toast from the next, even with the same text.
        public let id: Int
        public let text: String
        public let offersUndo: Bool

        /// How long the toast stays before it goes by itself; nil when it stays until a newer
        /// toast, a tap or Undo. A toast with Undo stays while VoiceOver is running, because
        /// reaching Undo takes longer than the 4 s a sighted tap does.
        public func lifetime(voiceOverRunning: Bool) -> Duration? {
            offersUndo && voiceOverRunning ? nil : .seconds(4)
        }
    }

    /// The last thing the user did, for a haptic: watch `id` and play one per change.
    public struct Feedback: Sendable, Hashable, Identifiable {
        public enum Kind: Sendable, Hashable {
            case kept, hero, rejected, undone, untagged
        }

        public let id: Int
        public let kind: Kind
    }

    /// Filter for the day contact-sheet grid.
    public enum GridFilter: String, CaseIterable, Sendable, Hashable, Identifiable {
        case all, picks, rejects, unflagged, likelyRejects

        public var id: String { rawValue }

        public var label: String {
            switch self {
            case .all: "All"
            case .picks: "Picks"
            case .rejects: "Rejects"
            case .unflagged: "Unflagged"
            case .likelyRejects: "Likely rejects"
            }
        }
    }

    /// One stack tile in the day contact-sheet grid.
    public struct GridTile: Sendable, Hashable, Identifiable {
        public let stackIndex: Int
        public let stack: Stack
        public let frame: Frame
        public let status: StackStatus
        public let stars: Int
        public let isCurrent: Bool

        public var id: Int { stack.id }
    }

    /// Stacks that matched a search, which were moved to the front.
    public struct Matches: Sendable, Hashable {
        public let count: Int
        public let label: String
    }

    public let dayID: String
    public let queue: CullWriteQueue

    public private(set) var phase: Phase = .idle
    /// Why the last `refresh()` failed while the day is on screen; nil otherwise.
    public private(set) var refreshError: String?
    public internal(set) var day: CullDay?
    public private(set) var isServedOffline = false
    public internal(set) var screen: Screen = .cards
    /// The burst picker, while `screen` is `.picker` (or `.focus` over it).
    public internal(set) var picker: CullPickerModel?
    /// The focus check, while `screen` is `.focus`.
    public internal(set) var focus: CullFocusModel?
    /// The stack on the card, an index into `stacks`.
    public internal(set) var cursor = 0 {
        didSet { if cursor != oldValue { viewedFrameID = nil } }
    }
    /// The frame of the burst on the card that a tap on its strip showed; nil for the one the card
    /// opens on. It goes with a move to another card or a decision.
    public private(set) var viewedFrameID: Int?
    /// Whether the cards were opened by tapping a photo on the review, so Back returns there
    /// instead of to the days.
    public internal(set) var openedFromReview = false
    /// Whether the burst/sources picker was opened directly from a review sub-frame tap, so its
    /// back button returns straight to the review.
    public private(set) var pickerReturnsToReview = false
    /// The photo last tapped on the review, for the view to scroll back to.
    public private(set) var reviewFrameID: Int?
    /// Trim mode on the review: a tap drops a kept stack, and a second tap puts it back.
    public internal(set) var isTrimming = false
    /// The stacks dropped since Trim opened, by position: the tap's action id, and the stack as it was kept.
    var trimDrops: [Int: (actionID: String, kept: CullSummary.Kept)] = [:]
    /// The pass the server records; always 2.
    public private(set) var pass = 2
    public private(set) var matches: Matches?
    public private(set) var toast: Toast?
    public private(set) var feedback: Feedback?
    public private(set) var isSending = false
    public private(set) var isResetting = false
    /// Where the Likely rejects pass is, `.rejectGrid` or `.rejectCard`; nil outside it. It stays
    /// set while the picker or the focus check is open over the pass.
    public internal(set) var passScreen: Screen?
    /// Counts the pass's moves, so a card that comes round to itself is drawn afresh.
    public internal(set) var passStep = 0
    /// The cards run best scene first instead of in shot order.
    public internal(set) var isBestFirst = false
    /// The day grid's filter, kept while this day is open so the grid comes back as it was.
    public var gridFilter: GridFilter = .all
    /// The stack last touched in the day grid, for it to scroll back to.
    public var gridAnchorStackID: Int?

    var rejects = RejectsPass()
    /// New merges the grid marks to keep, by `Stack.lead`; the rest of the grid's stacks are rejected.
    var keptMerges: Set<Int> = []
    var board = CullBoard()
    var history: [HistoryEntry] = []

    @ObservationIgnored private let client: CullingBayClient
    @ObservationIgnored private let match: CullMatch?
    @ObservationIgnored private let sleep: CullSleep
    @ObservationIgnored private let keepsDaysOffline: @MainActor () -> Bool
    @ObservationIgnored private let workingOffline: @MainActor () -> Bool
    /// Open on the first stack with no decision instead of the saved position (the next day Review offers).
    @ObservationIgnored private let startsAtFirstOpen: Bool
    @ObservationIgnored let warmer: CullWarmer?
    @ObservationIgnored let compareWarmer: CompareWarmer?
    @ObservationIgnored private let newActionID: @Sendable () -> String
    @ObservationIgnored private var generation = 0
    @ObservationIgnored private var edits = 0
    @ObservationIgnored private var toastCount = 0
    @ObservationIgnored private var feedbackCount = 0
    @ObservationIgnored private var progressTask: Task<Void, Never>?

    /// One tap, kept for Undo: the decisions as they were, and where the cursor was.
    struct HistoryEntry {
        let actionID: String
        let label: String
        var before: [UndoContext.FrameDecision]
        let changes: [CullChange]
        var cursor: Int
        let pass: Int
        let returnScreen: Screen
        /// The stacks a decision of the Likely rejects pass was about, by `Stack.lead`.
        var passLeads: [Int] = []
        /// "Not sure" in the pass: it decided nothing, so Undo has nothing to send.
        var isSkip = false
    }

    /// `match` is the search hit the day was opened from: its stacks go first. `keepsDaysOffline`
    /// says whether the app keeps days on the phone: if so, a day that cannot be loaded because
    /// the PC cannot be reached is a day that was not saved. `warmer` asks the PC to decode the
    /// card on screen and the next one ahead of their 1:1 checks; nil asks for nothing.
    /// `workingOffline` says whether Work offline is on, so Send says so at once instead of
    /// waiting for the taps that cannot go. `newActionID` makes the ids of `decide`; tests pin it.
    public init(
        day: String, client: CullingBayClient, queue: CullWriteQueue, match: CullMatch? = nil,
        startsAtFirstOpen: Bool = false,
        sleep: @escaping CullSleep = CullClock.system,
        keepsDaysOffline: @escaping @MainActor () -> Bool = { false },
        workingOffline: @escaping @MainActor () -> Bool = { false },
        warmer: CullWarmer? = nil,
        newActionID: @escaping @Sendable () -> String = { CullingBayClient.newActionID() }
    ) {
        self.dayID = day
        self.client = client
        self.queue = queue
        self.match = match
        self.startsAtFirstOpen = startsAtFirstOpen
        self.sleep = sleep
        self.keepsDaysOffline = keepsDaysOffline
        self.workingOffline = workingOffline
        self.warmer = warmer
        self.compareWarmer = warmer == nil ? nil : CompareWarmer(client: client, queue: queue, sleep: sleep)
        self.newActionID = newActionID
        queue.observeDrops(
            self, onRetry: { [weak self] writes in self?.queueRetried(writes) },
            onReopen: { [weak self] reopened in self?.dayReopened(reopened) }
        ) { [weak self] drop in self?.queueDropped(drop) }
    }

    /// Call when the day's screen goes away. A position save still waiting goes out anyway.
    public func close() {
        queue.stopObservingDrops(self)
        warmer?.cancel()
        compareWarmer?.cancel()
    }

    // MARK: Opening

    /// `openDay`: loads the day, fills the decisions from it, puts the search matches first and
    /// starts on the saved stack, or the first open one after it, or on the review.
    public func load() async {
        generation += 1
        let mine = generation
        phase = .loading
        do {
            let fetched = try await client.fetchCullDay(dayID)
            guard mine == generation else { return }
            isServedOffline = fetched.servedOffline
            open(fetched.value)
        } catch {
            guard mine == generation else { return }
            if error is CancellationError || Task.isCancelled {
                phase = day == nil ? .idle : .loaded
            } else if case CullingBayError.transport = error, keepsDaysOffline() {
                phase = .failed(Self.notSavedMessage)
            } else {
                phase = .failed(GalleryMessages.failure(error, loading: "this day"))
            }
        }
    }

    /// What a day says when the PC cannot be reached and the phone has no copy of it.
    public static let notSavedMessage = "This day isn't saved on the phone."
    /// What Send and Send all say while Work offline is on.
    public static let workingOfflineSendMessage = "Turn off Work offline to send."

    /// Loads the day again for the receipts (`landed`, `conflict`, ...) and keeps the cursor on
    /// the same stack. First waits up to `waiting` for the queue to empty, so no tap is lost, and
    /// drops the answer if you decide something while it is on its way.
    public func refresh(waiting: Duration = .seconds(3)) async {
        guard day != nil else { return await load() }
        generation += 1
        let mine = generation
        let seen = edits
        guard await queue.drain(timeout: waiting, day: day?.day ?? dayID) else {
            let pending = queue.pendingTaps(for: day?.day ?? dayID)
            if let refusal = queue.refusal, !queue.isOffline {
                refreshError = "PC refused: " + refusal
            } else {
                refreshError = "Still offline: \(pending) taps waiting to save. Refresh once they are in."
            }
            return
        }
        do {
            let fetched = try await client.fetchCullDay(dayID)
            guard mine == generation, seen == edits else { return }
            isServedOffline = fetched.servedOffline
            reload(fetched.value)
            refreshError = nil
        } catch {
            guard mine == generation else { return }
            if error is CancellationError || Task.isCancelled { return }
            refreshError = GalleryMessages.failure(error, loading: "this day")
        }
    }

    private struct Arranged {
        var stacks: [Stack]
        var decisions: [Int: Decision]
        var matches: Matches?
    }

    /// The day's stacks with the search matches first, and its decisions.
    private func arrange(_ body: CullDay) -> Arranged {
        var stacks = body.stacks.filter { !$0.frames.isEmpty }
        var decisions: [Int: Decision] = [:]
        for stack in stacks {
            for frame in stack.frames {
                if let decision = frame.decision { decisions[frame.id] = decision }
            }
        }
        var matches: Matches?
        if let match {
            let ids = Set(match.ids)
            let first = stacks.filter { $0.frames.contains { ids.contains($0.id) } }
            if !first.isEmpty && first.count < stacks.count {
                let inFirst = Set(first.map(\.id))
                stacks = first + stacks.filter { !inFirst.contains($0.id) }
                matches = Matches(count: first.count, label: match.label)
            }
        }
        if isBestFirst && matches == nil { stacks = RejectsPass.bestFirst(stacks) }
        return Arranged(stacks: stacks, decisions: decisions, matches: matches)
    }

    private func open(_ body: CullDay) {
        passScreen = nil
        rejects = RejectsPass()
        isBestFirst = false
        let arranged = arrange(body)
        day = body
        var decisions = arranged.decisions
        history = []
        let queuedPosition = layQueued(queue.queuedWrites, over: &decisions, day: body.day, stacks: arranged.stacks)
        board = CullBoard(stacks: arranged.stacks, decisions: decisions, budget: body.budget.stacks)
        openedFromReview = false
        pickerReturnsToReview = false
        reviewFrameID = nil
        endTrim()
        matches = arranged.matches
        picker = nil
        focus = nil
        pass = 2        // one pass now; the server still records pass and position
        var start = 0
        if matches == nil, let saved = body.progress?.cursor {
            start = max(0, board.stacks.firstIndex { $0.id == saved } ?? 0)
        }
        // A position still in the queue is newer than the one the copy has.
        if matches == nil, let queued = queuedPosition,
           let i = queued.lead.flatMap({ lead in board.stacks.firstIndex { $0.lead == lead } })
            ?? board.stacks.firstIndex(where: { $0.id == queued.cursor }) {
            start = i
        }
        if startsAtFirstOpen, matches == nil, let first = board.firstOpen() { start = first }
        cursor = start
        if board.stacks.isEmpty {
            screen = .summary
        } else if let i = board.status(board.stacks[start]).isDone ? board.firstOpen(from: start) : start {
            cursor = i
            screen = .cards
        } else {
            screen = .summary
        }
        refreshError = nil
        phase = .loaded
        warmCards()
    }

    /// Taps for this day still in the queue (made offline, or not saved yet): the copy just
    /// loaded, from the PC or from the phone's offline store, doesn't have them, so they are laid
    /// over it in order, an undo taking back its decide, as `apply` and `undo` did at the time.
    /// Returns the newest position still queued for the day.
    private func layQueued(
        _ writes: [CullWrite], over decisions: inout [Int: Decision], day: String, stacks: [Stack]
    ) -> (cursor: Int, lead: Int?)? {
        var position: (cursor: Int, lead: Int?)?
        for write in writes {
            switch write {
            case .decide(let actionID, let writeDay, let label, let changes) where writeDay == day || writeDay == dayID:
                let ids = Set(changes.map(\.id))
                let cursor = stacks.firstIndex { $0.frames.contains { ids.contains($0.id) } } ?? 0
                history.append(HistoryEntry(
                    actionID: actionID, label: label,
                    before: changes.map { .init(id: $0.id, decision: decisions[$0.id]) },
                    changes: changes, cursor: cursor, pass: 2, returnScreen: .cards))
                for change in changes { decisions[change.id] = change.decision }
            case .undo(let actionID, let context):
                let entry = history.firstIndex { $0.actionID == actionID }.map { history.remove(at: $0) }
                let restore = entry?.before ?? (context?.day == day || context?.day == dayID ? context?.before : nil)
                for frame in restore ?? [] { decisions[frame.id] = frame.decision }
            case .progress(let writeDay, _, let cursor, _, let lead) where writeDay == day || writeDay == dayID:
                position = (cursor, lead)
            default:
                break
            }
        }
        return position
    }

    private func reload(_ body: CullDay) {
        let lead = currentStack?.lead
        let arranged = arrange(body)
        day = body
        board = CullBoard(stacks: arranged.stacks, decisions: arranged.decisions, budget: body.budget.stacks)
        matches = arranged.matches
        if let lead, let i = board.stacks.firstIndex(where: { $0.lead == lead }) {
            cursor = i
        } else {
            cursor = max(0, min(cursor, board.stacks.count - 1))
        }
        if board.stacks.isEmpty { screen = .summary }
        // The picker and the focus view hold frames of the day as it was.
        if screen == .picker || screen == .focus {
            picker = nil
            focus = nil
            pickerReturnsToReview = false
            screen = board.stacks.isEmpty ? .summary : passScreen ?? .cards
        }
        warmCards()
    }

    // MARK: Reading

    public var stacks: [Stack] { board.stacks }
    /// The phone's decision on each frame, by `Frame.id`.
    public var decisions: [Int: Decision] { board.decisions }
    /// The effective mark for review thumbnails and the large reject viewer. Never queued.
    public func frameMark(_ frame: Frame) -> FrameMark? { board.frameMark(frame) }

    /// The stack the cursor is on.
    public var currentStack: Stack? {
        board.stacks.indices.contains(cursor) ? board.stacks[cursor] : nil
    }
    public var canUndo: Bool { !history.isEmpty }

    /// The screen whose view is on show: the one under the focus check while it is open.
    public var baseScreen: Screen { screen == .focus ? focus?.returnScreen ?? .cards : screen }

    /// `dayTitle`: `Sat, 17 Oct 2026`.
    public var title: String {
        day.map { CullFormat.dayTitle(date: $0.date, folder: $0.folder) }
            ?? String(dayID.split(separator: "/").last ?? "")
    }

    /// Stacks not yet decided.
    public var stacksLeft: Int { board.stacks.count - board.doneCount }

    /// `3 stacks to go`.
    public var toGoText: String { "\(stacksLeft) stack" + (stacksLeft == 1 ? "" : "s") + " to go" }

    /// `2 matches first`, the chip in the top bar for a day opened from a search; nil otherwise.
    /// Tapping it calls `explainMatches()`.
    public var matchesChip: String? {
        matches.map { "\($0.count) match" + ($0.count == 1 ? "" : "es") + " first" }
    }

    /// The share of stacks decided, 0 to 1.
    public var progressFraction: Double {
        board.stacks.isEmpty ? 0 : Double(board.doneCount) / Double(board.stacks.count)
    }

    /// The budget bar (the goal, as the app says); nil when the day has no budget.
    public var budgetBar: CullBudgetBar? {
        guard let budget = day?.budget, budget.stacks > 0 else { return nil }
        let kept = board.keptCount
        let over = kept - budget.stacks
        let hourly = "\(budget.perHour) stacks an hour of shooting (\(CullFormat.number(budget.hours)) h)"
        let basis = Self.basis(of: budget)
        return CullBudgetBar(
            kept: kept, limit: budget.stacks,
            text: over > 0 ? "Kept \(kept) · \(over) over \(budget.stacks)" : "Kept \(kept) of \(budget.stacks)",
            fraction: min(1, Double(kept) / Double(budget.stacks)),
            detail: basis.map { "Goal \(budget.stacks): \($0)" } ?? hourly,
            explanation: "Goal \(budget.stacks): \(basis ?? hourly). A pano or bracket counts as one.")
    }

    /// What set the goal, when the server says; nil from an older server or for an empty basis.
    private static func basis(of budget: Budget) -> String? {
        guard let basis = budget.basis, !basis.isEmpty else { return nil }
        return basis
    }

    /// A tap on the goal's bar: a toast that says what the goal is based on. It decides and moves
    /// nothing.
    public func explainGoal() {
        guard let bar = budgetBar else { return }
        showToast(bar.explanation)
    }

    /// `vCull`: the card for the stack under the cursor; nil when there is none.
    public var card: CullCard? {
        guard let stack = currentStack else { return nil }
        let frame = cardFrame(stack)
        let st = board.status(stack)
        let isBurst = stack.merged == nil && stack.frames.count > 1

        var badges: [CullBadge] = []
        switch stack.kind {
        case _ where stack.merged != nil: break
        case .pano: badges.append(CullBadge(text: "Looks like a panorama", style: .hint))
        case .bracket: badges.append(CullBadge(text: "Looks like a bracket", style: .hint))
        default:
            // The pass asks whether to keep any of the burst, not which frame.
            if isBurst && frame.id == stack.lead && passScreen == nil {
                badges.append(CullBadge(text: "Sharpest", style: .hint))
            }
        }
        if let scores = scoreBadge(stack) { badges.insert(scores, at: 0) }
        badges += frame.badges.map { CullBadge(text: $0, style: .measured) }
        if let word = board.lrBadge(frame) {
            badges.append(CullBadge(text: word, style: .lightroom))
        } else if !st.isDone, let mark = board.frameMark(frame), mark.fromLightroom {
            badges.append(CullBadge(text: mark.text, style: .lightroom))
        }

        let chip: CullChip? = isBurst
            ? .burst(count: stack.frames.count)
            : frame.partners.isEmpty ? nil
            : .partners("RAW + " + frame.partners.map {
                ($0.split(separator: ".", omittingEmptySubsequences: false).last.map(String.init) ?? $0)
                    .uppercased()
            }.joined(separator: " + "))

        // The button that made the decision shows pressed when you come back to the stack.
        let kept = stack.frames.count { board.markOf($0) == .pick }
        func pressed(_ button: PressedButton) -> Bool {
            guard let verdict = st.verdict else { return false }
            if button == .reject { return verdict == .reject }
            if verdict == .reject { return false }
            switch button {
            case .hero: return verdict == .hero
            case .keepAll: return kept == stack.frames.count
            default: return verdict != .hero && (!isBurst || kept < stack.frames.count)
            }
        }
        let keepPressed: Bool
        var choosePressed = false
        if stack.merged != nil {
            keepPressed = board.markOf(frame) == .pick && kept == 1
        } else if isBurst {
            keepPressed = st.isDone && st.verdict != .reject && kept == 1 && board.markOf(frame) == .pick
            choosePressed = pressed(.keep) && !keepPressed
        } else {
            keepPressed = pressed(.keep) || pressed(.hero)
        }

        let n = board.stacks.count
        return CullCard(
            stack: stack, frame: frame, status: st, isBurst: isBurst,
            suggestsKeepAll: stack.merged == nil && (stack.kind == .pano || stack.kind == .bracket) && !st.isDone,
            badges: badges, chip: chip, statusLine: board.statusLine(stack) ?? board.sourcesLine(stack),
            strip: isBurst
                ? stack.frames.map { CullStripItem(frame: $0, mark: board.markOf($0), isViewed: $0.id == frame.id) } : [],
            scene: isBurst ? [] : sceneStrip(),
            pressed: CullPressed(
                reject: pressed(.reject), keepAll: isBurst && pressed(.keepAll), keep: keepPressed,
                choose: choosePressed),
            stars: !isBurst && st.isDone && st.verdict != .reject ? board.frameMark(frame)?.stars ?? 0 : 0,
            keepAllLabel: stack.merged.map { "Sources (\($0.sourceCount))" } ?? "Keep all \(stack.frames.count)",
            keepLabel: isBurst ? "Keep this" : "Keep",
            fileLine: ([frame.file] + frame.partners).joined(separator: " + ") + " · \(cursor + 1)/\(n)",
            rawOrMerge: board.rawOrMerge(stack))
    }

    private enum PressedButton { case reject, keepAll, hero, keep }

    /// The frame the card shows: the one a tap on the burst's strip chose, else the one it opens on.
    func cardFrame(_ stack: Stack) -> Frame {
        if stack.merged == nil, let id = viewedFrameID, let frame = stack.frames.first(where: { $0.id == id }) {
            return frame
        }
        return board.shown(stack)
    }

    /// How many stacks either side the strip shows for a photo alone in its scene.
    static let sceneNeighbours = 3
    /// The most stacks of one scene either side of the card that the strip lists.
    static let sceneReach = 24

    /// The strip under a single or merged card: the stacks of its scene in shot order, each with
    /// its verdict, the card's own marked. A photo alone in its scene (or in none) shows the
    /// stacks either side, so the strip is never empty. Reading it decides and moves nothing.
    func sceneStrip() -> [CullSceneItem] {
        let stacks = board.stacks
        guard stacks.indices.contains(cursor) else { return [] }
        var first = cursor, last = cursor
        if let scene = stacks[cursor].scene {
            while first > 0, stacks[first - 1].scene == scene, cursor - first < Self.sceneReach { first -= 1 }
            while last < stacks.count - 1, stacks[last + 1].scene == scene, last - cursor < Self.sceneReach { last += 1 }
        }
        if first == last {
            first = max(0, cursor - Self.sceneNeighbours)
            last = min(stacks.count - 1, cursor + Self.sceneNeighbours)
        }
        return (first...last).map { index in
            let stack = stacks[index]
            let st = board.status(stack)
            return CullSceneItem(
                stackIndex: index, stack: stack, frame: board.shown(stack), verdict: st.verdict,
                isLightroom: st.source == .lightroom, isCurrent: index == cursor)
        }
    }

    /// A tap on a frame of the burst's strip: it shows on the card, and Keep this keeps it. Nothing
    /// is decided.
    public func showFrame(id: Int) {
        guard isOnCard, let stack = currentStack, stack.merged == nil, stack.frames.count > 1,
              stack.frames.contains(where: { $0.id == id })
        else { return }
        viewedFrameID = id
        warmCards()
    }

    /// `vSummary`: the end-of-day review.
    public var summary: CullSummary {
        let all = board.stacks.flatMap(\.frames)
        let mergeLabels = Dictionary(
            board.stacks.compactMap(\.merged).map { ($0.id, $0.label) }, uniquingKeysWith: { first, _ in first })
        var kept = 0, hero = 0, rejected = 0
        var unflagged: [CullSummary.Unflagged] = [], sources: [Frame] = []
        var burstRejects: [Frame] = [], mergeRejects: [Frame] = [], outright: [Frame] = []
        for stack in board.stacks {
            let hasPick = stack.frames.contains { board.markOf($0) == .pick }
            for frame in stack.frames {
                let decision = board.decisions[frame.id]
                switch board.frameMark(frame)?.verdict {
                case .keep: kept += 1
                case .hero: hero += 1
                case .reject:
                    rejected += 1
                    // Conflicts have their own review section and must not offer Rescue.
                    if decision?.state == .conflict { continue }
                    if stack.merged != nil {
                        mergeRejects.append(frame)
                    } else if hasPick || decision?.note.isEmpty == false {
                        burstRejects.append(frame)
                    } else {
                        outright.append(frame)
                    }
                case nil:
                    if CullBoard.isSource(decision) {
                        sources.append(frame)
                    } else {
                        let label = frame.isMerged == true ? mergeLabels[frame.id] : nil
                        unflagged.append(CullSummary.Unflagged(frame: frame, label: label))
                    }
                }
            }
        }
        let won = all.filter { board.decisions[$0.id]?.state == .conflict }
        let decided = all.compactMap { board.decisions[$0.id] }
        func by(_ state: DecisionState) -> Int { decided.filter { $0.state == state }.count }
        let missing = by(.missing)
        let unsent = decided.count(where: \.isUnsent)
        let overdue = decided.count(where: \.receiptOverdue)
        let queued = by(.queued) - overdue, landed = by(.landed), conflicts = by(.conflict)

        var lines: [String] = []
        if landed > 0 { lines.append("\(landed) in Lightroom") }
        if queued > 0 { lines.append("\(queued) waiting for the next Sync AI Cull Data") }
        if overdue > 0 { lines.append("\(overdue) with overdue receipts, ready to send again") }
        if missing > 0 { lines.append("\(missing) not found in the last sync, will go again") }

        let limit = board.budget
        let keptStacks = board.keptCount
        let over = limit > 0 ? keptStacks - limit : 0
        var heading: String?
        var note: String?
        var trimLabel: String?
        let basis = day.flatMap { Self.basis(of: $0.budget) }
        if over > 0, let budget = day?.budget {
            heading = "Kept stacks · \(keptStacks)"
            trimLabel = "\(over) over goal · Trim"
            note = "\(over) over this shoot’s goal of \(limit) (\(basis ?? "\(budget.perHour) stacks an hour of shooting"))."
        } else if limit > 0 {
            note = "Kept \(keptStacks) of this shoot’s goal of \(limit)" + (basis.map { " (\($0))." } ?? ".")
        }

        let keptList: [CullSummary.Kept] = board.stacks.enumerated().compactMap { index, stack in
            let st = board.status(stack)
            guard st.isDone, st.verdict != .reject else { return nil }
            let picks = stack.frames.filter {
                board.markOf($0) == .pick && board.decisions[$0.id]?.state != .conflict
            }
            let representative = st.frame ?? board.shown(stack)
            guard let shown = picks.first(where: { $0.id == representative.id }) ?? picks.first else { return nil }
            let label: String?
            if picks.contains(where: { board.frameMark($0)?.verdict == .hero }) {
                label = "Hero"
            } else if stack.frames.count > 1 {
                label = "\(picks.count) of \(stack.frames.count)"
            } else {
                label = nil
            }
            return CullSummary.Kept(
                stackIndex: index, frame: shown, label: label,
                lightroomPicked: stack.frames.contains { board.lrMark($0) == .pick })
        }
        let isFinished = board.firstOpen() == nil
        let openStacks = board.stacks.count - board.doneCount
        let sendLabel = unsent > 0 ? "Send \(unsent) to Lightroom" : queued > 0 ? "Waiting for Lightroom"
            : landed > 0 || (decided.isEmpty && board.lrDone > 0) ? "In Lightroom" : "Send to Lightroom"
        return CullSummary(
            kept: kept, hero: hero, rejected: rejected, unflagged: unflagged.count,
            subtitle: isFinished ? "Day finished" : "Rejects so far", isFinished: isFinished,
            daySummary: day?.summary.flatMap { $0.isEmpty ? nil : $0 },
            unsent: unsent, missing: missing, queued: queued, landed: landed, conflicts: conflicts,
            lightroomLines: lines,
            won: won.map { CullSummary.Won(frame: $0, label: board.lrShort($0)) },
            wonNote: won.isEmpty ? nil
                : "The phone said otherwise, but you had flagged " + (won.count > 1 ? "these" : "this")
                + " in Lightroom yourself, so Lightroom kept your flag. Change it there if the phone was right.",
            keptStacks: keptList, unflaggedFrames: unflagged, mergeSources: sources,
            rejectsFromBursts: burstRejects, rejectsFromMerges: mergeRejects, rejectsOutright: outright,
            overBudget: max(0, over), budgetHeading: heading, trimLabel: trimLabel, budgetNote: note,
            sendLabel: sendLabel, canSend: unsent > 0, openStacks: openStacks,
            goToOpenLabel: openStacks > 0 ? "Go to the \(openStacks) left" : nil,
            statusText: openStacks > 0 || unsent > 0 ? nil
                : sendLabel == "In Lightroom" ? "This day is in Lightroom."
                : sendLabel == "Waiting for Lightroom" ? "Waiting for Lightroom’s next sync." : "Nothing to send.")
    }

    // MARK: Moving

    /// `go`: browse to the next (`1`) or previous (`-1`) stack and save the position. Going on
    /// from the last stack opens the review.
    public func go(_ delta: Int) {
        guard screen == .cards, !board.stacks.isEmpty else { return }
        let n = board.stacks.count
        if delta > 0 && cursor == n - 1 {
            screen = .summary
            return
        }
        cursor = max(0, min(n - 1, cursor + delta))
        saveProgress(browsing: true)
        warmCards()
    }

    /// From the review, the cards at one stack (a kept one, or the one a reject is in), to look
    /// again or change it. Nothing is decided or saved; browsing on from there saves as usual.
    /// `frameID` is the photo that was tapped: when it names a sub-frame of a multi-frame stack
    /// other than the card's shown frame (such as a rejected burst frame, merge source, or
    /// unflagged sub-frame), opens the picker directly on that frame.
    public func open(stackAt index: Int, frameID: Int? = nil) {
        guard board.stacks.indices.contains(index) else { return }
        endTrim()
        cursor = index
        openedFromReview = true
        reviewFrameID = frameID
        focus = nil
        let stack = board.stacks[index]
        if let frameID, stack.frames.count > 1, frameID != board.shown(stack).id,
           stack.frames.contains(where: { $0.id == frameID }) {
            picker = CullPickerModel(
                stack: stack, board: board, fromStart: false, initialFrameID: frameID, warmer: warmer)
            pickerReturnsToReview = true
            screen = .picker
            return
        }
        picker = nil
        pickerReturnsToReview = false
        screen = .cards
        warmCards()
    }

    /// Jumps directly to stack `index` from the day grid or filmstrip scrubber. When `frameID`
    /// names a sub-frame other than the card's shown frame on a multi-frame stack, opens the
    /// picker focused on that frame.
    public func jump(toStackAt index: Int, frameID: Int? = nil) {
        guard board.stacks.indices.contains(index) else { return }
        cursor = index
        pickerReturnsToReview = false
        focus = nil
        let stack = board.stacks[index]
        if let frameID, stack.frames.count > 1, frameID != board.shown(stack).id,
           stack.frames.contains(where: { $0.id == frameID }) {
            picker = CullPickerModel(
                stack: stack, board: board, fromStart: false, initialFrameID: frameID, warmer: warmer)
            screen = .picker
            saveProgress(browsing: true)
            return
        }
        picker = nil
        screen = .cards
        saveProgress(browsing: true)
        warmCards()
    }

    /// From the review, the cards at the first stack with no decision.
    public func goToFirstOpen() {
        guard screen == .summary, let i = board.firstOpen() else { return }
        endTrim()
        cursor = i
        openedFromReview = false
        pickerReturnsToReview = false
        reviewFrameID = nil
        screen = .cards
        saveProgress(browsing: true)
        warmCards()
    }

    /// Opens the day review from the cards at any time (mid-day review).
    public func openReview() {
        guard screen == .cards else { return }
        picker = nil
        focus = nil
        pickerReturnsToReview = false
        screen = .summary
    }

    /// Closes transient focus/picker overlays when a deep link re-targets the currently open day.
    public func dismissOverlaysForDeepLink() {
        if screen == .focus { closeFocus() }
        if screen == .picker { closePicker() }
        if passScreen != nil {
            endPass()
            screen = .cards
        }
    }

    /// Verdict of stack `index` for lightweight scrubber rendering.
    public func stackVerdict(at index: Int) -> StackStatus.Verdict? {
        guard board.stacks.indices.contains(index) else { return nil }
        return board.status(board.stacks[index]).verdict
    }

    /// Shown frame of stack `index` for lightweight scrubber previews.
    public func shownFrame(at index: Int) -> Frame? {
        guard board.stacks.indices.contains(index) else { return nil }
        return board.shown(board.stacks[index])
    }

    /// Stacks for the day contact-sheet grid under `filter`.
    public func gridItems(filter: GridFilter = .all) -> [GridTile] {
        board.stacks.enumerated().compactMap { index, stack in
            let st = board.status(stack)
            switch filter {
            case .all: break
            case .picks: guard st.isDone, st.verdict != .reject else { return nil }
            case .rejects: guard st.verdict == .reject else { return nil }
            case .unflagged: guard !st.isDone else { return nil }
            case .likelyRejects: guard isMarked(stack) else { return nil }
            }
            let frame = board.shown(stack)
            let stars = st.isDone && st.verdict != .reject ? board.frameMark(frame)?.stars ?? 0 : 0
            return GridTile(
                stackIndex: index, stack: stack, frame: frame, status: st, stars: stars,
                isCurrent: index == cursor)
        }
    }

    /// Counts for each filter chip of the day contact-sheet grid.
    public func gridCounts() -> (all: Int, picks: Int, rejects: Int, unflagged: Int) {
        var picks = 0, rejects = 0, unflagged = 0
        for stack in board.stacks {
            let st = board.status(stack)
            if !st.isDone {
                unflagged += 1
            } else if st.verdict == .reject {
                rejects += 1
            } else {
                picks += 1
            }
        }
        return (board.stacks.count, picks, rejects, unflagged)
    }

    /// The position of the stack a frame is in, for a review thumbnail of a reject.
    public func stackIndex(of frameID: Int) -> Int? {
        board.stacks.firstIndex { $0.frames.contains { $0.id == frameID } }
    }

    /// `back-cull`: from the review back to the cards, on the first stack still open.
    public func backToCards() {
        endTrim()
        openedFromReview = false
        pickerReturnsToReview = false
        reviewFrameID = nil
        if let i = board.firstOpen(from: cursor) { cursor = i }
        screen = .cards
        warmCards()
    }

    /// Back from a card that was opened from the review. Nothing is decided or saved.
    public func backToReview() {
        guard screen == .cards, openedFromReview else { return }
        screen = .summary
    }

    /// The toast for the "N matches first" chip.
    public func explainMatches() {
        guard let matches else { return }
        showToast(
            "\(matches.count) stack" + (matches.count == 1 ? "" : "s") + " matched \(matches.label), "
                + "so they come first. The rest of the day follows.")
    }

    public func dismissToast() { toast = nil }

    // MARK: Deciding

    /// Rejects every frame of the stack and moves on. From the picker this is Reject all.
    public func reject() {
        guard isOnCard || screen == .picker, let stack = currentStack else { return }
        picker = nil
        pickerReturnsToReview = false
        rejectStack(stack, moving: true)
    }

    /// Rejects every frame of `stack`; the card moves on unless `moving` is false (the day grid).
    func rejectStack(_ stack: Stack, moving: Bool) {
        let label = stack.frames.count > 1
            ? "Rejected all \(stack.frames.count)" : "Rejected " + CullFormat.stem(stack.frames[0].file)
        commit(
            stack.merged?.rejectedText ?? label,
            stack.frames.map { CullChange(id: $0.id, flag: .reject, note: "", via: .card) }, moving: moving)
    }

    // MARK: Untagging

    /// The card's Reject, Keep and Keep all buttons: the one that is already on takes its
    /// decision back. Swipes call `reject()` and `keep()`, which never untag.
    public func tapReject() {
        if card?.pressed.reject == true, untag() { return }
        reject()
    }

    /// Keep on a single, Keep this on a burst: the frame on the card is the one kept and the
    /// others are rejected, as Choose, tick, Keep 1 does. Pressed, it takes the decision back.
    public func tapKeep() {
        if card?.pressed.keep == true, untag() { return }
        keep()
    }

    public func tapKeepAll() {
        if card?.pressed.keepAll == true, untag() { return }
        keepAll()
    }

    /// Every frame of the stack back to untagged; the card stays. False when the decision is
    /// Lightroom's, which is not ours to clear.
    private func untag() -> Bool {
        guard screen == .cards, let stack = currentStack, board.status(stack).source == .phone else { return false }
        let label = "Untagged " + (stack.frames.count > 1
            ? "all \(stack.frames.count)" : CullFormat.stem(stack.frames[0].file))
        act(label, stack.frames.map { CullChange(id: $0.id, flag: .clear, note: "", via: .card) })
        saveProgress()
        showToast(label, offersUndo: true)
        signal(.untagged)
        return true
    }

    /// Keeps every frame of the stack and moves on.
    public func keepAll() {
        guard screen == .cards, let stack = currentStack, stack.merged == nil else { return }
        commit(
            "Kept all \(stack.frames.count)"
                + (stack.kind == .pano ? " · panorama" : stack.kind == .bracket ? " · bracket" : ""),
            stack.frames.map { CullChange(id: $0.id, flag: .pick, note: "", via: .card) })
    }

    private var panoramaSources: [Frame] { currentStack.map(panoramaSources(in:)) ?? [] }

    func panoramaSources(in stack: Stack) -> [Frame] {
        guard stack.merged?.kind == "pano" else { return [] }
        return stack.frames.dropFirst().filter {
            guard let mark = board.frameMark($0) else { return false }
            return mark.verdict != .reject
        }
    }

    public var panoramaNote: String? {
        guard let merge = currentStack?.merged, merge.kind == "pano" else { return nil }
        let kept = panoramaSources.count
        let saved = merge.sourceCount - kept
        var note = "Keep or rate saves the panorama"
        if kept > 0 { note += " and \(kept) selected RAW\(kept == 1 ? "" : "s")" }
        if saved > 0 { note += " · Saves \(saved) source RAW\(saved == 1 ? "" : "s"), unflagged" }
        return note
    }

    /// Keeps the frame on the card, with `stars` (1 to 5) if given, and moves on. On a burst
    /// the other frames are rejected with a note naming the kept one.
    public func keep(stars: Int? = nil) {
        guard isOnCard, let stack = currentStack else { return }
        keepStack(stack, frame: cardFrame(stack), stars: stars, moving: true)
    }

    /// Keeps `frame` of `stack` (and a panorama's selected sources): the frame on the card, or the
    /// one the day grid shows. The card moves on unless `moving` is false (the day grid).
    func keepStack(_ stack: Stack, frame: Frame, stars: Int?, moving: Bool) {
        let sources = panoramaSources(in: stack)
        var rates: [Int: Int] = [:]
        for source in sources {
            if let rating = board.frameMark(source)?.stars, rating > 0 { rates[source.id] = rating }
        }
        if let stars, (1...5).contains(stars) { rates[frame.id] = stars }
        keepFrames(of: stack, [frame] + sources, rates: rates, via: .card, moving: moving)
    }

    // MARK: Burst picker

    /// `openPicker`: the burst picker for the stack on the card. A swipe up and Choose open it
    /// on the first frame; the strip under the card, on the frame the card shows
    /// (`fromStart: false`). Nothing is decided or saved by opening it. A single does not open.
    public func openPicker(fromStart: Bool = true, initialFrameID: Int? = nil) {
        guard isOnCard, let stack = currentStack, stack.frames.count > 1 else { return }
        picker = CullPickerModel(
            stack: stack, board: board, fromStart: fromStart, initialFrameID: initialFrameID, warmer: warmer)
        pickerReturnsToReview = false
        screen = .picker
    }

    /// `close-picker`: back to the card (or straight to the review when opened directly from a
    /// review sub-frame tap) with nothing decided.
    public func closePicker() {
        guard screen == .picker else { return }
        let returnToReview = pickerReturnsToReview
        pickerReturnsToReview = false
        picker = nil
        if returnToReview {
            screen = .summary
        } else {
            screen = passScreen ?? .cards
            warmCards()
        }
    }

    /// Commit the whole selection as one action. Only a source tray can confirm an empty selection.
    public func keepPicked() {
        guard screen == .picker, let picker, let stack = currentStack, picker.canKeep else { return }
        if picker.selected.isEmpty {
            reject()
            return
        }
        self.picker = nil
        pickerReturnsToReview = false
        keepFrames(of: stack, picker.keeps, rates: picker.keepRates, via: .burst)
    }

    // MARK: Focus

    /// `openFocus`: the 1:1 focus check, over the card or the picker.
    ///
    /// From the card it is on the frame the card shows. From the picker it is on frame
    /// `frameIndex` (the one on the big picture by default) and the burst's other frames can be
    /// stepped to. It starts at the camera's AF point, or at `tapped` (fractions of the frame,
    /// from `CullFocusModel.imagePoint`) when the frame has none, else the middle.
    public func openFocus(frameIndex: Int? = nil, tapped: Point? = nil, region: HDRInspection.Region? = nil) {
        guard let stack = currentStack else { return }
        let frames: [Frame]
        let index: Int
        switch screen {
        case .cards, .rejectCard:
            frames = [cardFrame(stack)]
            index = 0
        case .picker:
            guard let picker else { return }
            frames = stack.frames
            index = frameIndex ?? picker.viewIndex
        default:
            return
        }
        guard frames.indices.contains(index) else { return }
        let linked = picker?.linkedFocus ?? false
        var compareBaseIDs: [Int: Int] = [:]
        if let merged = stack.merged, merged.kind == "hdr", let dng = stack.frames.first {
            let baseID = merged.hdrValue?.baseID ?? stack.frames.dropFirst().first?.id
            if let baseID, baseID != dng.id {
                compareBaseIDs[dng.id] = baseID
            }
        }
        let inspection = stack.merged?.hdrValue?.inspection
        let target = region.flatMap { inspection?.point(for: $0) }
        focus = CullFocusModel(
            frames: frames, index: index, point: target ?? frames[index].afPoint ?? tapped ?? frames[index].focusSpot,
            returnScreen: screen, linked: linked,
            marks: Dictionary(uniqueKeysWithValues: frames.compactMap { f in board.frameMark(f).map { (f.id, $0) } }),
            compareBaseIDs: compareBaseIDs, inspection: inspection, initialShift: target == nil ? 0 : (region?.shift ?? 0))
        screen = .focus
    }

    /// `closeFocus`: back to where the check was opened. In the picker, the big picture is on
    /// the frame last looked at, and the Linked setting stays for next time.
    public func closeFocus() {
        guard screen == .focus, let focus else { return }
        if focus.returnScreen == .picker, let picker {
            picker.show(focus.index)
            picker.linkedFocus = focus.linked
        }
        screen = focus.returnScreen
        self.focus = nil
    }

    public var focusRejectLabel: String {
        guard let stack = currentStack else { return "Reject" }
        let count = stack.frames.count
        return count > 1 ? "Reject all \(count)" : "Reject"
    }

    /// Keep on a single, Keep this on a burst card (the frame it shows, which is the one checked).
    public func keepFromFocus() {
        guard screen == .focus, focus?.returnScreen != .picker else { return }
        closeFocus()
        tapKeep()
    }

    /// Opened from the picker, the 1:1 check ticks or unticks the frame on screen. The picker
    /// keeps the ticks, so going back shows them. Nothing is decided.
    public func tickFromFocus() {
        guard screen == .focus, let focus, focus.returnScreen == .picker, let picker else { return }
        picker.tick(frameID: focus.frame.id)
    }

    /// Whether the frame in the 1:1 check, opened from the picker, is ticked.
    public var focusIsTicked: Bool {
        guard screen == .focus, focus?.returnScreen == .picker, let focus, let picker else { return false }
        return picker.isTicked(focus.frame.id)
    }

    /// The picker's Keep all: every frame kept, as ticking them all and Keep would.
    public func keepAllFromPicker() {
        guard screen == .picker, let picker, picker.stack.merged == nil else { return }
        picker.selectAll()
        keepPicked()
    }

    /// The Reject button of a focus check opened from the card.
    public func rejectFromFocus() {
        guard screen == .focus, focus?.returnScreen != .picker else { return }
        closeFocus()
        tapReject()
    }

    /// Moves the cursor to stack `index` without saving the position or deciding anything. For
    /// the simulator's launch arguments, which look at a screen and write nothing.
    public func look(at index: Int) {
        guard screen == .cards, board.stacks.indices.contains(index) else { return }
        cursor = index
        warmCards()
    }

    /// `keepFrames`: keeps `keeps` and rejects the rest of the stack with the burst note. A kept merge
    /// saves its other source RAWs instead: no flag, and a note that tags them in Lightroom.
    /// `rates` has the stars for a kept frame.
    private func keepFrames(
        of stack: Stack, _ keeps: [Frame], rates: [Int: Int]?, via: CullVia, moving: Bool = true
    ) {
        let rates = rates ?? [:]
        var changes = keeps.map {
            CullChange(id: $0.id, flag: .pick, stars: rates[$0.id], note: "", via: via)
        }
        let keepIDs = Set(keeps.map(\.id))
        let others = stack.frames.filter { !keepIDs.contains($0.id) }
        if let merged = stack.merged {
            let dng = stack.frames[0].id
            let mergedOnly = keepIDs == [dng]
            changes += others.map { frame in
                if keepIDs.contains(dng) {
                    return CullChange(id: frame.id, flag: .clear, note: Decision.sourcePrefix + merged.file, via: via)
                }
                let note = frame.id == dng ? "Merged rejected · kept source RAW(s)" : ""
                return CullChange(id: frame.id, flag: .reject, note: note, via: via)
            }
            let label = mergedOnly ? merged.keptText
                : CullFormat.customSelection(kept: keeps.count, total: stack.frames.count)
            commit(label, changes, moving: moving)
            return
        }
        let note = Self.notePrefix + keeps.map { CullFormat.stem($0.file) }.joined(separator: ", ")
        changes += others.map { CullChange(id: $0.id, flag: .reject, note: note, via: via) }
        let head = "Kept " + (keeps.count > 1
            ? "\(keeps.count) frames"
            : CullFormat.stem(keeps[0].file) + (rates[keeps[0].id].map { " " + CullFormat.starText($0) } ?? ""))
        commit(others.isEmpty ? head : head + " · \(others.count) rejected with a note", changes, moving: moving)
    }

    /// `commit`: saves the tap, says what happened (with the Lightroom and budget notes), moves on.
    func commit(_ label: String, _ changes: [CullChange], moving: Bool = true) {
        if passScreen != nil {
            if let stack = currentStack { commitInPass(label, changes, stacks: [stack]) }
            return
        }
        act(label, changes)
        showToast(
            label + CullBoard.clashNote(board.lrClashes(changes), board.lrRatedRejects(changes))
                + (changes.contains { $0.flag == .pick } ? board.overNote : ""),
            offersUndo: true)
        let hero = changes.contains { $0.flag == .pick && $0.stars == 5 }
        signal(changes.contains { $0.flag == .pick } ? (hero ? .hero : .kept) : .rejected)
        if moving {
            advance()
        } else {
            saveProgress(finished: board.firstOpen() == nil)
        }
    }

    /// Drops a kept stack from the end-of-day review (trimming over budget): rejects every frame
    /// in the stack as one undoable action and stays on the review.
    public func dropFromReview(stackAt index: Int) {
        guard screen == .summary, board.stacks.indices.contains(index) else { return }
        let stack = board.stacks[index]
        let changes = stack.frames.map { CullChange(id: $0.id, flag: .reject, note: "", via: .card) }
        let label = stack.frames.count > 1
            ? "Dropped all \(stack.frames.count)"
            : "Dropped " + CullFormat.stem(stack.frames[0].file)
        act(label, changes, cursor: index)
        showToast(
            label + CullBoard.clashNote(board.lrClashes(changes), board.lrRatedRejects(changes)),
            offersUndo: true)
        signal(.rejected)
        saveProgress(finished: board.firstOpen() == nil)
    }

    /// Pulls a rejected frame back from the reject pile as a pick (`via: .rescue`) and stays on
    /// the review so you can keep stepping through rejects.
    public func rescue(frameID: Int) {
        guard board.decisions[frameID]?.flag == .reject, board.decisions[frameID]?.state != .conflict,
              let index = stackIndex(of: frameID), let frame = board.frame(id: frameID)
        else { return }
        let label = "Rescued " + CullFormat.stem(frame.file)
        let change = CullChange(id: frame.id, flag: .pick, note: "", via: .rescue)
        act(label, [change], cursor: index)
        showToast(
            label + CullBoard.clashNote(board.lrClashes([change]), board.lrRatedRejects([change]))
                + board.overNote,
            offersUndo: true)
        signal(.kept)
        saveProgress(finished: board.firstOpen() == nil)
    }

    /// Starts this day over on the phone: drains pending taps, calls `POST /m/api/day/<day>/reset`,
    /// clears local decisions and history, and returns to the first open card.
    @discardableResult
    public func resetDay() async -> Bool {
        guard let day, !isResetting, !isSending else { return false }
        guard !workingOffline() else {
            showToast("Turn off Work offline to start over.")
            return false
        }
        isResetting = true
        defer { isResetting = false }
        guard await queue.drain(timeout: Self.drainTimeout, day: day.day) else {
            let pending = queue.pendingTaps(for: day.day)
            if let refusal = queue.refusal, !queue.isOffline {
                showToast("PC refused: " + refusal)
            } else {
                showToast("Still offline: \(pending) taps waiting to save. Try again once they are in.")
            }
            return false
        }
        do {
            let result = try await client.reset(day: day.day)
            edits += 1
            board.decisions = [:]
            history = []
            openedFromReview = false
            pickerReturnsToReview = false
            reviewFrameID = nil
            picker = nil
            focus = nil
            passScreen = nil
            rejects = RejectsPass()
            cursor = board.firstOpen() ?? 0
            screen = board.stacks.isEmpty ? .summary : .cards
            warmCards()
            showToast(
                result.cleared > 0
                    ? "Started over · cleared \(result.cleared) decision\(result.cleared == 1 ? "" : "s")"
                    : "Started over")
            return true
        } catch {
            showToast("Couldn’t start over: " + CullFormat.errorText(error))
            return false
        }
    }

    /// `act`: one tap. The decisions change at once; the write goes to the queue.
    func act(_ label: String, _ changes: [CullChange], cursor entryCursor: Int? = nil, passLeads: [Int] = []) {
        viewedFrameID = nil
        let returnScreen: Screen = screen == .summary ? .summary : .cards
        history.append(HistoryEntry(
            actionID: newActionID(), label: label,
            before: changes.map { .init(id: $0.id, decision: board.decisions[$0.id]) }, changes: changes,
            cursor: entryCursor ?? cursor, pass: pass, returnScreen: returnScreen, passLeads: passLeads))
        apply(changes)
        queue.enqueue(.decide(
            actionID: history[history.count - 1].actionID, day: day?.day ?? dayID, label: label,
            changes: changes))
    }

    private func apply(_ changes: [CullChange]) {
        edits += 1
        for change in changes { board.decisions[change.id] = change.decision }
    }

    /// `advance`: on to the first open stack after this one, or to the review, saving the
    /// position (and the day as finished when none is left).
    private func advance() {
        if let i = board.firstOpen(from: cursor + 1) {
            cursor = i
            screen = .cards
            saveProgress()
            warmCards()
        } else {
            screen = .summary
            saveProgress(finished: true)
        }
    }

    /// Takes back the last tap. The decisions return at once; if the server refuses (the tap
    /// already reached Lightroom) they are put back and a toast says so.
    public func undo() {
        guard !history.isEmpty else {
            showToast("Nothing to undo")
            return
        }
        undo(entryAt: history.count - 1)
    }

    /// Takes back one tap. Only the newest, or one whose frames no later tap touched, may go.
    func undo(entryAt index: Int) {
        let entry = history.remove(at: index)
        if entry.isSkip { return unskip(entry) }
        edits += 1
        for frame in entry.before { board.decisions[frame.id] = frame.decision }
        queue.enqueue(.undo(actionID: entry.actionID, context: UndoContext(
            day: day?.day ?? dayID, before: entry.before, changes: entry.changes)))
        pass = entry.pass
        showToast("Undone: " + entry.label)
        signal(.undone)
        picker = nil
        focus = nil
        pickerReturnsToReview = false
        if passScreen != nil, let lead = entry.passLeads.first {
            returnToPass(at: lead)
            return
        }
        if passScreen != nil { endPass() }
        cursor = max(0, min(entry.cursor, board.stacks.count - 1))
        screen = entry.returnScreen
        saveProgress(finished: entry.returnScreen == .summary && board.firstOpen() == nil)
        warmCards()
    }

    /// The server took the finished mark off this day after an Undo: say why, as the web app does.
    private func dayReopened(_ reopened: CullWriteQueue.Reopened) {
        guard reopened.day == day?.day || reopened.day == dayID else { return }
        showToast(CullFormat.dayReopened(openStacks: reopened.openStacks))
    }

    private func queueRetried(_ writes: [CullWrite]) {
        guard let day else { return }
        var decisions = board.decisions
        _ = layQueued(writes, over: &decisions, day: day.day, stacks: board.stacks)
        guard decisions != board.decisions else { return }
        board.decisions = decisions
        edits += 1
        if screen == .summary, let i = board.firstOpen(from: cursor) {
            cursor = i
            screen = .cards
            warmCards()
        }
    }

    private func queueDropped(_ drop: CullWriteQueue.Drop) {
        guard let day, drop.write.day == day.day || drop.write.day == dayID else { return }
        switch drop.write {
        case .decide(let actionID, _, _, _):
            if let index = history.firstIndex(where: { $0.actionID == actionID }) {
                if index == history.count - 1, toast?.offersUndo == true { dismissToast() }
                let entry = history.remove(at: index)
                for frame in entry.before { restore(frame, from: index) }
                edits += 1
                if passScreen == nil, board.stacks.indices.contains(entry.cursor),
                   !board.status(board.stacks[entry.cursor]).isDone {
                    cursor = entry.cursor
                    picker = nil
                    focus = nil
                    screen = .cards
                    saveProgress()
                    warmCards()
                }
            }
        case .undo(_, let context):
            guard let context else { return }
            let laterActions = Set(queue.queuedWrites.compactMap { write -> String? in
                guard case .decide(let id, _, _, _) = write else { return nil }
                return id
            })
            let index = history.firstIndex { laterActions.contains($0.actionID) } ?? history.count
            for change in context.changes { restore(.init(id: change.id, decision: change.decision), from: index) }
            edits += 1
            showToast("Not undone: " + CullFormat.errorText(drop.error))
        case .progress:
            break
        }
    }

    /// Rebase a later tap's Undo snapshot on the decision that actually survived.
    private func restore(_ frame: UndoContext.FrameDecision, from index: Int) {
        for later in history.indices.dropFirst(index) {
            if let affected = history[later].before.firstIndex(where: { $0.id == frame.id }) {
                history[later].before[affected] = frame
                return
            }
        }
        board.decisions[frame.id] = frame.decision
    }

    // MARK: Decode-ahead

    /// Asks the PC to decode what the 1:1 check will want: the frame the card on screen shows
    /// (the one `openFocus` opens) and the same for the next card in browse order. Nothing to ask
    /// when no card is on screen; the picker asks for its own frames.
    func warmCards() {
        warmCompare()
        guard let warmer, isOnCard, let stack = currentStack else { return }
        var frames = [cardFrame(stack)]
        if passScreen != nil {
            if let next = nextPending(after: stack) { frames.append(board.shown(next)) }
        } else if board.stacks.indices.contains(cursor + 1) { frames.append(board.shown(board.stacks[cursor + 1])) }
        warmer.warm(frames)
    }

    // MARK: Progress

    /// `saveProgress`: the position is saved 600 ms after the last move, or at once for the move
    /// that finishes the day. The save goes to the queue with the stack's `lead`.
    ///
    /// A day opened from a search starts on its matches, not on where the last session stopped, so
    /// browsing through them (`browsing`) must not replace that saved place. A decision still
    /// saves it, as in any day.
    func saveProgress(finished: Bool = false, browsing: Bool = false) {
        guard day != nil, !(browsing && matches != nil) else { return }
        progressTask?.cancel()
        progressTask = nil
        let stack = currentStack
        let write = CullWrite.progress(
            day: day?.day ?? dayID, pass: pass, cursor: stack?.id ?? 0, finished: finished,
            lead: stack?.lead)
        if finished {
            queue.enqueue(write)
            return
        }
        let queue = self.queue, sleep = self.sleep
        progressTask = Task {
            do { try await sleep(Self.progressDelay) } catch { return }
            guard !Task.isCancelled else { return }
            queue.enqueue(write)
        }
    }

    // MARK: Send

    /// `sendDay`: waits up to 10 s for every tap to reach the server, then sends the day to
    /// Lightroom. Unsent decisions become `queued` here; `refresh()` brings the real receipts.
    public func send() async {
        guard let day, !isSending else { return }
        guard !workingOffline() else {
            showToast(Self.workingOfflineSendMessage)
            return
        }
        isSending = true
        defer { isSending = false }
        guard await queue.drain(timeout: Self.drainTimeout, day: day.day) else {
            let pending = queue.pendingTaps(for: day.day)
            if let refusal = queue.refusal, !queue.isOffline {
                showToast("PC refused: " + refusal)
            } else {
                showToast("Still offline: \(pending) taps waiting to save. Send once they are in.")
            }
            return
        }
        do {
            let submitted = board.decisions.filter { $0.value.isUnsent }
            let result = try await client.send(day: day.day)
            edits += 1
            for (id, d) in submitted where board.decisions[id] == d {
                board.decisions[id] = Decision(
                    flag: d.flag, stars: d.stars, note: d.note, state: .queued, outcome: d.outcome)
            }
            showToast(
                result.queued > 0
                    ? "Queued \(result.queued) for Lightroom. On the Mac: Sync AI Cull Data."
                    : "Nothing new to send.")
        } catch {
            showToast("Not sent: " + CullFormat.errorText(error))
        }
    }

    // MARK: Toast and feedback

    func showToast(_ text: String, offersUndo: Bool = false) {
        toastCount += 1
        toast = Toast(id: toastCount, text: text, offersUndo: offersUndo)
    }

    func signal(_ kind: Feedback.Kind) {
        feedbackCount += 1
        feedback = Feedback(id: feedbackCount, kind: kind)
    }
}
