import Foundation

/// The day grid's own decisions: Keep and Reject on a held tile, which go through the same
/// writes, Undo, toasts and Lightroom notes as the card but leave the card where it is.
extension CullSessionModel {
    /// What a held tile can do.
    public enum GridChoice: String, Sendable, Hashable, Identifiable {
        case keep, reject, choose
        /// The three answers of a merge that arrived beside a RAW you picked in Lightroom.
        case keepRaw, useMerge, keepBoth

        public var id: String { rawValue }
    }

    /// The filter the grid opens on: the one kept from last time, or All when nothing is left in it.
    public var restoredGridFilter: GridFilter {
        gridFilter != .all && gridItems(filter: gridFilter).isEmpty ? .all : gridFilter
    }

    /// The choices a hold offers on stack `index`, as its card would: a single has Keep and Reject, a
    /// burst Choose (the picker) and Reject all, a merge Keep, Reject and Sources. A choice that
    /// is already the phone's decision is left out; Lightroom's marks can still be overruled.
    public func gridChoices(forStackAt index: Int) -> [GridChoice] {
        guard board.stacks.indices.contains(index) else { return [] }
        let stack = board.stacks[index]
        let status = board.status(stack)
        let mine = status.source == .phone
        if board.rawOrMerge(stack) != nil { return [.keepRaw, .useMerge, .keepBoth] }
        var choices: [GridChoice] = []
        let isBurst = stack.merged == nil && stack.frames.count > 1
        if isBurst {
            choices.append(.choose)
        } else if !(mine && status.verdict != nil && status.verdict != .reject) {
            choices.append(.keep)
        }
        if stack.merged != nil { choices.append(.choose) }
        if !(mine && status.verdict == .reject) { choices.append(.reject) }
        return choices
    }

    /// Keeps or rejects stack `index` without moving the card, or opens it in the picker.
    public func decideInGrid(_ choice: GridChoice, stackAt index: Int) {
        guard screen == .cards, passScreen == nil, board.stacks.indices.contains(index) else { return }
        let stack = board.stacks[index]
        gridAnchorStackID = stack.id
        switch choice {
        case .choose:
            guard stack.frames.count > 1 else { return }
            jump(toStackAt: index)
            openPicker()
        case .reject:
            rejectStack(stack, moving: false)
        case .keep:
            guard stack.merged != nil || stack.frames.count == 1 else { return }
            keepStack(stack, frame: board.shown(stack), stars: nil, moving: false)
        case .keepRaw: answerRawOrMerge(.keepRaw, stack, moving: false)
        case .useMerge: answerRawOrMerge(.useMerge, stack, moving: false)
        case .keepBoth: answerRawOrMerge(.keepBoth, stack, moving: false)
        }
    }
}
