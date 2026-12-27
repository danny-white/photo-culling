import Foundation

/// A merge that arrives after its sources were decided (DAN-541, DAN-542): the card that asks Keep RAW, Use merge
/// or Keep both when you picked a source in Lightroom, and the New merges grid for the ones whose sources were
/// all rejected. Merge sources are saved unflagged and tagged, never rejected (DAN-508); a source you picked or
/// rated in Lightroom is left as it is, because Lightroom keeps your flag.

/// One new merge on the grid.
public struct NewMergeTile: Sendable, Hashable, Identifiable {
    public let stack: Stack
    /// The merged DNG.
    public let frame: Frame
    /// Marked to keep; the rest are rejected with the grid's button.
    public let isKept: Bool

    public var id: Int { stack.id }
}

/// The New merges grid: the open merges whose sources were all rejected, and what its one button does.
public struct NewMergesGrid: Sendable, Hashable {
    public let tiles: [NewMergeTile]
    /// `All sources rejected in Lightroom · 22`.
    public let heading: String
    /// `Tap the ones worth keeping. A hold shows it large.`
    public let hint = "Tap the ones worth keeping. A hold shows it large."
    public let kept: Int
    public var rejected: Int { tiles.count - kept }
    /// `Keep 1 · reject 21`, `Reject 22` with none marked, `Keep all 22` with all.
    public var buttonLabel: String {
        kept == 0 ? "Reject \(tiles.count)"
            : rejected == 0 ? "Keep all \(tiles.count)" : "Keep \(kept) · reject \(rejected)"
    }
}

extension CullSessionModel {
    public enum RawOrMergeAnswer: Sendable, Hashable {
        case keepRaw, useMerge, keepBoth
    }

    // MARK: The RAW or the merge

    /// Keep RAW: the merge is rejected, the RAW stays as you picked it in Lightroom.
    public func keepRaw() { answerCurrent(.keepRaw) }
    /// Use merge: the merge is kept and its sources are saved unflagged, as for any kept merge.
    public func useMerge() { answerCurrent(.useMerge) }
    /// Keep both: the merge is kept and the RAW is left alone.
    public func keepBoth() { answerCurrent(.keepBoth) }

    private func answerCurrent(_ answer: RawOrMergeAnswer) {
        guard screen == .cards, passScreen == nil, let stack = currentStack else { return }
        answerRawOrMerge(answer, stack, moving: true)
    }

    func answerRawOrMerge(_ answer: RawOrMergeAnswer, _ stack: Stack, moving: Bool) {
        guard let question = board.rawOrMerge(stack), let info = stack.merged else { return }
        let dng = question.merge.id
        var changes: [CullChange]
        let label: String
        switch answer {
        case .keepRaw:
            changes = [CullChange(id: dng, flag: .reject, note: "Merged rejected · kept source RAW(s)", via: .card)]
            label = "Kept the RAW · \(info.label) rejected"
        case .useMerge:
            changes = [CullChange(id: dng, flag: .pick, note: "", via: .card)]
            // Lightroom keeps a flag you set by hand, so those sources are not touched, nor said to be.
            let others = stack.frames.dropFirst().filter { !board.isProtectedSource($0) }
            changes += others.map {
                CullChange(id: $0.id, flag: .clear, note: Decision.sourcePrefix + info.file, via: .card)
            }
            label = others.isEmpty
                ? "Kept \(info.label) · your Lightroom pick stays"
                : "Kept \(info.label) · \(CullFormat.count(others.count, "source RAW")) saved · your Lightroom pick stays"
        case .keepBoth:
            changes = [CullChange(id: dng, flag: .pick, note: "", via: .card)]
            label = "Kept \(info.label) and the RAW you picked"
        }
        commit(label, changes, moving: moving)
    }

    // MARK: New merges

    /// The open merges whose sources are all rejected, in the day's order.
    var newMergeStacks: [Stack] {
        board.stacks.filter { board.allSourcesRejected($0) && !board.status($0).isDone }
    }

    /// `22 new merges · sources rejected`, the way into the grid from the cards; nil when there is none.
    public var newMergesLink: String? {
        guard screen == .cards, passScreen == nil else { return nil }
        let n = newMergeStacks.count
        return n == 0 ? nil : CullFormat.newMerges(n) + " · sources rejected"
    }

    public var newMergesGrid: NewMergesGrid {
        let stacks = newMergeStacks
        let tiles = stacks.map {
            NewMergeTile(stack: $0, frame: $0.frames[0], isKept: keptMerges.contains($0.lead))
        }
        let sources = stacks.flatMap { $0.frames.dropFirst() }
        let inLightroom = !sources.isEmpty && sources.allSatisfy { board.frameMark($0)?.fromLightroom == true }
        return NewMergesGrid(
            tiles: tiles,
            heading: "All sources rejected" + (inLightroom ? " in Lightroom" : "") + " · \(tiles.count)",
            kept: tiles.count { $0.isKept })
    }

    /// The link on the cards: opens the grid with nothing marked. Nothing is decided.
    public func openNewMerges() {
        guard screen == .cards, passScreen == nil, !newMergeStacks.isEmpty else { return }
        keptMerges = []
        dismissToast()
        screen = .mergeGrid
    }

    /// A tap on a tile marks the merge to keep, or takes the mark off.
    public func toggleKeepMerge(stackID: Int) {
        guard screen == .mergeGrid, let stack = newMergeStacks.first(where: { $0.id == stackID }) else { return }
        if keptMerges.remove(stack.lead) == nil { keptMerges.insert(stack.lead) }
    }

    /// One by one: back to the cards, at the first stack with no decision.
    public func leaveNewMerges() {
        guard screen == .mergeGrid else { return }
        keptMerges = []
        screen = .cards
        if let i = board.firstOpen(from: cursor) { cursor = i }
        warmCards()
    }

    /// The grid's button: the marked merges are kept (their sources saved unflagged, as for any kept merge)
    /// and every other one is rejected with its sources, as one tap with one Undo. Nothing is rejected before it.
    public func applyNewMerges() {
        guard screen == .mergeGrid else { return }
        let grid = newMergesGrid
        guard !grid.tiles.isEmpty else { return }
        var changes: [CullChange] = []
        for tile in grid.tiles {
            let stack = tile.stack
            if tile.isKept, let info = stack.merged {
                changes.append(CullChange(id: stack.frames[0].id, flag: .pick, note: "", via: .card))
                changes += stack.frames.dropFirst().map {
                    CullChange(id: $0.id, flag: .clear, note: Decision.sourcePrefix + info.file, via: .card)
                }
            } else {
                changes += stack.frames.map { CullChange(id: $0.id, flag: .reject, note: "", via: .card) }
            }
        }
        guard changes.count <= Self.maxFramesPerTap else {
            showToast("That is over \(Self.maxFramesPerTap) frames. Keep or reject some one by one first.")
            return
        }
        let first = board.stacks.firstIndex { $0.id == grid.tiles[0].stack.id } ?? cursor
        let label = grid.kept == 0 ? "Rejected \(CullFormat.newMerges(grid.rejected))"
            : grid.rejected == 0 ? "Kept \(CullFormat.newMerges(grid.kept))"
            : "Kept \(grid.kept) · rejected \(grid.rejected) new merges"
        keptMerges = []
        act(label, changes, cursor: first)
        showToast(label, offersUndo: true)
        signal(grid.kept > 0 ? .kept : .rejected)
        if let open = board.firstOpen(from: first) {
            cursor = open
            screen = .cards
            saveProgress()
            warmCards()
        } else {
            screen = .summary
            saveProgress(finished: true)
        }
    }
}
