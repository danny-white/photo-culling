import Foundation

/// Going through the unnamed groups one after another: the keys in the order the People list showed
/// them when Danny opened the first one. Deciding a group (naming it, adding it to someone, "Not
/// someone I know") takes it out of the walk; skipping leaves it for later (it is still in the list)
/// and moves on. Either way the next group is the one after it in the list's order, and there is
/// none after the last.
public struct GroupWalk: Sendable, Hashable {
    public private(set) var keys: [Int]
    private var decided: Set<Int> = []
    public private(set) var skipped: Set<Int> = []

    public init(keys: [Int]) {
        self.keys = keys
    }

    /// The group after `key` in the list's order that has not been decided; nil after the last.
    /// A group that is not in the walk (opened some other way) has no next.
    public func next(after key: Int) -> Int? {
        guard let index = keys.firstIndex(of: key) else { return nil }
        return keys[(index + 1)...].first { !decided.contains($0) }
    }

    /// `key` was named, added to someone or hidden. Returns the group to open next.
    public mutating func decide(_ key: Int) -> Int? {
        decided.insert(key)
        skipped.remove(key)
        return next(after: key)
    }

    /// Skip: `key` stays undecided. Returns the group to open next.
    public mutating func skip(_ key: Int) -> Int? {
        skipped.insert(key)
        return next(after: key)
    }

    /// Said when the walk runs out of groups.
    public var finishedText: String {
        let left = skipped.count
        if left == 0 { return "No more groups to name." }
        return left == 1 ? "No more groups. 1 skipped is still in the list." : "No more groups. \(left) skipped are still in the list."
    }
}
