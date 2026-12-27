import Foundation

/// The optional Likely rejects pass, the port of the `pre*` functions in `app.js`: a grid of the
/// day's lowest-scored stacks among their neighbours, and a card for one of them. A mark is only
/// a suggestion; nothing is rejected without a tap, and no button rejects the whole day.
extension CullSessionModel {
    /// The most frames the server takes in one tap.
    static let maxFramesPerTap = 500

    // MARK: Reading

    /// The day has enough scores for the pass, the order and the hints.
    public var isScored: Bool { day?.precull?.scored == true }

    /// A card is on screen, of the normal cull or of the pass.
    var isOnCard: Bool { screen == .cards || screen == .rejectCard }

    var shotOrder: [Stack] { board.stacks.sorted { $0.id < $1.id } }

    /// Marked for rejecting: by the scores unless you said otherwise, and not yet decided.
    func isMarked(_ stack: Stack) -> Bool {
        isScored && (rejects.marks[stack.lead] ?? (stack.likelyReject == true)) && !board.status(stack).isDone
            && board.rawOrMerge(stack) == nil
    }

    /// The marked stacks left, in shot order.
    private var pending: [Stack] { shotOrder.filter(isMarked) }

    /// How many likely rejects are left; 0 hides the way in.
    public var likelyRejectCount: Int { board.stacks.count(where: isMarked) }

    /// `28 likely rejects`, the link on the goal's line; nil when there is nothing to look at.
    public var likelyRejectsLink: String? {
        let n = likelyRejectCount
        return n == 0 ? nil : "\(n) likely reject" + (n == 1 ? "" : "s")
    }

    func scoreBadge(_ stack: Stack) -> CullBadge? {
        if passScreen != nil {
            return isMarked(stack) ? CullBadge(text: "Likely reject", style: .likelyReject) : nil
        }
        return isScored && stack.suggested == true && !board.status(stack).isDone
            ? CullBadge(text: "Suggested", style: .suggestion) : nil
    }

    /// The closest look-alike of the stack on the normal card, when a swipe would not already
    /// show it.
    public var lookAlike: Stack? {
        guard screen == .cards, isScored, let stack = currentStack, let closest = stack.closest,
              let index = board.stacks.firstIndex(where: { $0.id == closest }), abs(index - cursor) > 1
        else { return nil }
        return board.stacks[index]
    }

    public func showLookAlike() {
        guard let other = lookAlike, let index = board.stacks.firstIndex(where: { $0.id == other.id }) else { return }
        jump(toStackAt: index)
    }

    public var rejectRows: [RejectRow] {
        let shots = shotOrder
        let statuses = shots.map(board.status)
        let marked = shots.indices.map {
            !statuses[$0].isDone && (rejects.marks[shots[$0].lead] ?? (shots[$0].likelyReject == true))
        }
        func tile(_ i: Int, side: RejectTile.Side? = nil) -> RejectRow.Item {
            .tile(RejectTile(
                stack: shots[i], frame: board.shown(shots[i]), verdict: statuses[i].verdict,
                isMarked: side == nil && marked[i], side: side))
        }
        let position = Dictionary(uniqueKeysWithValues: shots.enumerated().map { ($1.id, $0) })
        // A scene decided before the pass is done with; one decided in it stays, for its Undo.
        let touched = Set(history.flatMap(\.passLeads))
        return RejectsPass.groups(shots).compactMap { group in
            guard let head = group.stacks.first, let first = position[head.id] else { return nil }
            let last = first + group.stacks.count - 1
            guard (first...last).contains(where: {
                touched.contains(shots[$0].lead)
                    || !statuses[$0].isDone && (shots[$0].likelyReject == true || marked[$0])
            }) else { return nil }
            func hot(_ i: Int) -> Bool {
                (first...last).contains(i) && (shots[i].likelyReject == true || marked[i])
            }
            func near(_ i: Int) -> Bool { hot(i) || hot(i - 1) || hot(i + 1) }
            let canFold = (first...last).contains { !near($0) }
            let isExpanded = canFold && rejects.expanded.contains(head.lead)
            let showsAll = !canFold || isExpanded

            var items: [RejectRow.Item] = []
            if first > 0, showsAll || hot(first) { items.append(tile(first - 1, side: .before)) }
            var skipped = 0
            for i in first...last {
                guard showsAll || near(i) else { skipped += 1; continue }
                if skipped > 0 { items.append(.more(id: shots[i].lead, count: skipped)) }
                skipped = 0
                items.append(tile(i))
            }
            if skipped > 0 { items.append(.more(id: -head.lead, count: skipped)) }
            if last + 1 < shots.count, showsAll || hot(last) { items.append(tile(last + 1, side: .after)) }

            let targets = (first...last).filter { marked[$0] }
            return RejectRow(
                id: head.lead, isUnrelated: group.isUnrelated, stackCount: group.stacks.count, items: items,
                canFold: canFold, isExpanded: isExpanded, markedStacks: targets.count,
                markedFrames: targets.reduce(0) { $0 + shots[$1].frames.count },
                canUndo: undoIndex(for: group.stacks) != nil)
        }
    }

    /// The shots beside the one on the pass's card: the ones before and after it, and its closest
    /// look-alike when that is neither.
    public var rejectNeighbours: [RejectNeighbour] {
        guard let stack = currentStack else { return [] }
        let shots = shotOrder
        guard let at = shots.firstIndex(where: { $0.id == stack.id }) else { return [] }
        func neighbour(_ label: String, _ i: Int) -> RejectNeighbour? {
            guard shots.indices.contains(i) else { return nil }
            return RejectNeighbour(
                label: label, stack: shots[i], frame: board.shown(shots[i]), verdict: board.status(shots[i]).verdict)
        }
        let closest = stack.closest.flatMap { id in shots.firstIndex { $0.id == id } }
        return [
            neighbour("Before", at - 1), neighbour("After", at + 1),
            closest.flatMap { abs($0 - at) > 1 ? neighbour("Look-alike", $0) : nil },
        ].compactMap(\.self)
    }

    /// `DSC05040.ARW · 2 of 24 · ranked 165 of 190`.
    public var rejectFileLine: String {
        guard let stack = currentStack else { return "" }
        let left = pending
        return ([board.shown(stack).file]
            + (left.firstIndex { $0.id == stack.id }.map { ["\($0 + 1) of \(left.count)"] } ?? [])
            + (stack.rank.map { ["ranked \($0) of \(board.stacks.count)"] } ?? []))
            .joined(separator: " · ")
    }

    /// The stack on the pass's card is marked, so Not sure has something to take off.
    public var canSkip: Bool { screen == .rejectCard && currentStack.map(isMarked) == true }

    /// The marked stack that comes after `stack`, wrapping round; nil when it is the only one.
    func nextPending(after stack: Stack) -> Stack? {
        let others = pending.filter { $0.id != stack.id }
        return others.first { $0.id > stack.id } ?? others.first
    }

    // MARK: Moving

    /// The link on the goal's line: opens the grid. Nothing is decided or saved.
    public func openRejects() {
        guard screen == .cards, likelyRejectCount > 0 else { return }
        rejects.resumeLead = currentStack?.lead
        openedFromReview = false
        dismissToast()
        passScreen = .rejectGrid
        screen = .rejectGrid
    }

    public func showRejectGrid() {
        guard screen == .rejectCard else { return }
        passScreen = .rejectGrid
        screen = .rejectGrid
    }

    /// The Cards side of the switch: the first likely reject left.
    public func showRejectCards() {
        guard screen == .rejectGrid, let first = pending.first else { return }
        showRejectCard(first)
    }

    /// A tile's Open: that stack's card, or the burst picker for a burst, which must be looked at
    /// before it is rejected.
    public func openReject(lead: Int) {
        guard screen == .rejectGrid, let index = board.stacks.firstIndex(where: { $0.lead == lead }),
              !board.status(board.stacks[index]).isDone
        else { return }
        let stack = board.stacks[index]
        if stack.frames.count > 1 {
            cursor = index
            picker = CullPickerModel(stack: stack, board: board, fromStart: true, warmer: warmer)
            screen = .picker
        } else {
            showRejectCard(stack)
        }
    }

    private func showRejectCard(_ stack: Stack) {
        guard let index = board.stacks.firstIndex(where: { $0.id == stack.id }) else { return }
        cursor = index
        passStep += 1
        passScreen = .rejectCard
        screen = .rejectCard
        warmCards()
    }

    /// To the next (`1`) or previous (`-1`) likely reject, wrapping round, or the grid when none
    /// is left.
    public func stepReject(_ delta: Int) {
        guard let stack = currentStack else { return }
        let left = pending
        let next = delta > 0
            ? left.first { $0.id > stack.id } ?? left.first
            : left.last { $0.id < stack.id } ?? left.last
        if let next {
            showRejectCard(next)
        } else {
            passScreen = .rejectGrid
            screen = .rejectGrid
        }
    }

    /// Back to the normal cull, on the first open stack from where the pass was opened, or to the
    /// review when the pass decided the last ones.
    public func leaveRejects() {
        guard passScreen != nil else { return }
        endPass()
        let resume = board.stacks.firstIndex { $0.lead == rejects.resumeLead } ?? 0
        cursor = resume
        if let open = board.firstOpen(from: resume) {
            cursor = open
            screen = .cards
            saveProgress()
            warmCards()
        } else {
            screen = .summary
            saveProgress(finished: true)
        }
    }

    /// Outside the pass, Undo has no "Not sure" to take back.
    func endPass() {
        passScreen = nil
        picker = nil
        focus = nil
        history.removeAll(where: \.isSkip)
    }

    // MARK: Marking and deciding

    public func toggleMark(lead: Int) {
        guard screen == .rejectGrid, let stack = board.stacks.first(where: { $0.lead == lead }),
              !board.status(stack).isDone
        else { return }
        rejects.marks[lead] = !isMarked(stack)
    }

    public func toggleRow(_ id: Int) {
        if rejects.expanded.remove(id) == nil { rejects.expanded.insert(id) }
    }

    /// Rejects every frame of the row's marked stacks as one tap.
    public func rejectRow(_ id: Int) {
        guard screen == .rejectGrid, let row = groupStacks(id) else { return }
        let targets = row.filter(isMarked)
        let frames = targets.flatMap(\.frames)
        guard !targets.isEmpty else { return }
        guard frames.count <= Self.maxFramesPerTap else {
            showToast("That is over \(Self.maxFramesPerTap) frames. Spare some stacks and reject the rest first.")
            return
        }
        commitInPass(
            "Rejected \(frames.count) frame" + (frames.count == 1 ? "" : "s"),
            frames.map { CullChange(id: $0.id, flag: .reject, note: "", via: .precull) }, stacks: targets)
    }

    public func undoRow(_ id: Int) {
        guard screen == .rejectGrid, let row = groupStacks(id), let index = undoIndex(for: row) else { return }
        undo(entryAt: index)
    }

    /// Not sure: takes the mark off and leaves the stack for the normal cull.
    public func skipReject() {
        guard canSkip, let stack = currentStack else { return }
        history.append(HistoryEntry(
            actionID: "", label: "Not sure", before: [], changes: [], cursor: cursor, pass: pass,
            returnScreen: .cards, passLeads: [stack.lead], isSkip: true))
        rejects.marks[stack.lead] = false
        showToast("Left for the normal cull", offersUndo: true)
        stepReject(1)
    }

    func unskip(_ entry: HistoryEntry) {
        for lead in entry.passLeads { rejects.marks[lead] = true }
        showToast("Undone: " + entry.label)
        signal(.undone)
        picker = nil
        focus = nil
        if passScreen != nil, let lead = entry.passLeads.first { returnToPass(at: lead) }
    }

    /// After an Undo in the pass: the grid stays the grid, a card goes back to the stack.
    func returnToPass(at lead: Int) {
        if passScreen == .rejectCard, let stack = board.stacks.first(where: { $0.lead == lead }) {
            showRejectCard(stack)
        } else {
            passScreen = .rejectGrid
            screen = .rejectGrid
        }
    }

    /// `preDecide`: a decision made in the pass. The position is saved when the pass is left.
    func commitInPass(_ label: String, _ changes: [CullChange], stacks: [Stack]) {
        let at = stacks.first.flatMap { stack in board.stacks.firstIndex { $0.id == stack.id } }
        let changes = changes.map {
            CullChange(id: $0.id, flag: $0.flag, stars: $0.stars, note: $0.note, via: .precull)
        }
        act(label, changes, cursor: at, passLeads: stacks.map(\.lead))
        let keeps = changes.contains { $0.flag == .pick }
        showToast(
            label + CullBoard.clashNote(board.lrClashes(changes), board.lrRatedRejects(changes))
                + (keeps ? board.overNote : ""),
            offersUndo: true)
        signal(keeps ? (changes.contains { $0.stars == 5 } ? .hero : .kept) : .rejected)
        if passScreen == .rejectGrid { screen = .rejectGrid } else { stepReject(1) }
    }

    private func groupStacks(_ id: Int) -> [Stack]? {
        RejectsPass.groups(shotOrder).first { $0.stacks.first?.lead == id }?.stacks
    }

    /// The history entry a row's Undo takes back: the last one about its stacks only, unless a
    /// later tap changed any of the same frames (`rowUndo`).
    private func undoIndex(for stacks: [Stack]) -> Int? {
        let leads = Set(stacks.map(\.lead))
        guard let index = history.lastIndex(where: { !$0.isSkip && $0.passLeads.contains(where: leads.contains) })
        else { return nil }
        let entry = history[index], ids = Set(entry.changes.map(\.id))
        func same(_ change: CullChange) -> Bool {
            guard let now = board.decisions[change.id] else { return false }
            return now.flag == change.flag && (now.stars ?? 0) == (change.stars ?? 0) && now.note == change.note ?? ""
        }
        guard entry.passLeads.allSatisfy(leads.contains), entry.changes.allSatisfy(same),
              !history[(index + 1)...].contains(where: { $0.changes.contains { ids.contains($0.id) } })
        else { return nil }
        return index
    }

    // MARK: Order

    /// Best scenes first is for a scored day that no search has already put in order.
    public var canOrderByScore: Bool { isScored && matches == nil }

    /// Puts the cards best scene first, or back in shot order. The card on screen stays.
    public func setBestFirst(_ on: Bool) {
        guard canOrderByScore, on != isBestFirst else { return }
        isBestFirst = on
        let old = board.stacks
        board.stacks = on ? RejectsPass.bestFirst(old) : shotOrder
        let position = Dictionary(uniqueKeysWithValues: board.stacks.enumerated().map { ($1.id, $0) })
        func moved(_ index: Int) -> Int {
            old.indices.contains(index) ? position[old[index].id] ?? index : index
        }
        cursor = moved(cursor)
        for i in history.indices { history[i].cursor = moved(history[i].cursor) }
        warmCards()
    }
}
