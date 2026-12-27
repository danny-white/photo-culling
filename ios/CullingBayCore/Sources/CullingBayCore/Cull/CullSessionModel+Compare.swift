import Foundation

extension CullSessionModel {
    /// The HDR-and-RAW comparisons of this card and the next few, which the PC makes in the background so that they
    /// are there when the card comes up (DAN-554). Nothing for a card that is not that question.
    func warmCompare() {
        guard let compareWarmer, isOnCard, passScreen == nil else { return }
        var pairs: [CompareWarmer.Pair] = []
        for index in cursor...(cursor + Self.compareAhead) where board.stacks.indices.contains(index) {
            guard let subject = board.rawOrMerge(board.stacks[index])?.compareSubject, let raw = subject.raws.first
            else { continue }
            pairs.append(CompareWarmer.Pair(merge: subject.merge.id, raw: raw.id))
        }
        compareWarmer.warm(pairs)
    }

    /// How many cards after the one on screen are asked for.
    static var compareAhead: Int { 3 }
}
