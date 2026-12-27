import Foundation

extension CullSessionModel {
    /// Opens Trim on the review. Only a day over its goal has one.
    public func startTrim() {
        guard screen == .summary, summary.overBudget > 0 else { return }
        trimDrops = [:]
        isTrimming = true
    }

    /// Done: back to the plain review. What was dropped stays dropped.
    public func endTrim() {
        isTrimming = false
        trimDrops = [:]
    }

    /// A tap in Trim: drops a kept stack, or puts back one dropped since Trim opened. A stack
    /// picked in Lightroom does nothing here.
    public func trimTap(stackAt index: Int) {
        guard isTrimming, screen == .summary else { return }
        if let drop = trimDrops.removeValue(forKey: index),
           let at = history.firstIndex(where: { $0.actionID == drop.actionID }) {
            undo(entryAt: at)
            return
        }
        guard let kept = summary.keptStacks.first(where: { $0.stackIndex == index }),
              !kept.lightroomPicked else { return }
        dropFromReview(stackAt: index)
        if let entry = history.last { trimDrops[index] = (entry.actionID, kept) }
    }

    /// The stacks Trim shows; nil outside Trim.
    public var trim: CullTrim? {
        guard isTrimming else { return nil }
        let summary = self.summary
        let live = trimDrops.filter { _, drop in history.contains { $0.actionID == drop.actionID } }
        var items = summary.keptStacks.filter { !$0.lightroomPicked }
            .map { CullTrim.Item(kept: $0, isDropped: false) }
        items += live.values.map { CullTrim.Item(kept: $0.kept, isDropped: true) }
        items.sort { $0.kept.stackIndex < $1.kept.stackIndex }
        let kept = summary.keptStacks.count
        let over = summary.overBudget
        return CullTrim(
            subtitle: "\(kept) kept · " + (over > 0 ? "\(over) over goal" : "within goal"),
            droppable: items, lightroomPicked: summary.keptStacks.filter(\.lightroomPicked))
    }
}
