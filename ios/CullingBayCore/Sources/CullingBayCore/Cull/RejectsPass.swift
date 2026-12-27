import Foundation

/// One scene of the Likely rejects grid, or a run of single shots, with at least one stack the
/// scores put in the day's lowest (`preRow` in `app.js`).
public struct RejectRow: Sendable, Hashable, Identifiable {
    public enum Item: Sendable, Hashable, Identifiable {
        case tile(RejectTile)
        /// Stacks left out because no likely reject is beside them.
        case more(id: Int, count: Int)

        public var id: String {
            switch self {
            case .tile(let tile): "\(tile.side.map { "\($0)" } ?? "tile")-\(tile.stack.lead)"
            case .more(let id, _): "more-\(id)"
            }
        }
    }

    /// The first stack's `lead`.
    public let id: Int
    /// Single shots in a row that share no scene.
    public let isUnrelated: Bool
    public let stackCount: Int
    public let items: [Item]
    /// Some stacks can be folded away.
    public let canFold: Bool
    public let isExpanded: Bool
    public let markedStacks: Int
    public let markedFrames: Int
    /// The row's last Reject can still be taken back from here.
    public let canUndo: Bool

    public var title: String { !isUnrelated ? "Same scene" : stackCount == 1 ? "Single shot" : "Unrelated shots" }
    public var subtitle: String { "\(stackCount) stack" + (stackCount == 1 ? "" : "s") }
    /// `Reject 2`, or `Reject 2 · 5 frames` when bursts are among them.
    public var rejectLabel: String {
        markedStacks == 0 ? "None marked"
            : "Reject \(markedStacks)" + (markedFrames > markedStacks ? " · \(markedFrames) frames" : "")
    }
}

/// One stack of the grid. `side` is set on the shots just outside the row, shown for comparison.
public struct RejectTile: Sendable, Hashable {
    public enum Side: Sendable, Hashable {
        case before, after

        public var label: String { self == .before ? "Before" : "After" }
    }

    public let stack: Stack
    public let frame: Frame
    public let verdict: StackStatus.Verdict?
    public let isMarked: Bool
    public let side: Side?
}

/// A shot beside the one on the pass's card.
public struct RejectNeighbour: Sendable, Hashable, Identifiable {
    /// `Before`, `After` or `Look-alike`.
    public let label: String
    public let stack: Stack
    public let frame: Frame
    public let verdict: StackStatus.Verdict?

    public var id: String { label }
}

/// The choices made in the Likely rejects pass that are not decisions, and the rules for scenes.
/// Everything is kept by `Stack.lead`, which stays the same when the day is loaded again.
struct RejectsPass: Sendable {
    /// Stacks marked or spared by hand; the rest follow `Stack.likelyReject`.
    var marks: [Int: Bool] = [:]
    var expanded: Set<Int> = []
    /// The card the pass was opened from.
    var resumeLead: Int?

    static func scenes(_ stacks: [Stack]) -> [[Stack]] {
        var groups: [[Stack]] = []
        for stack in stacks {
            if let scene = stack.scene, scene == groups.last?.first?.scene {
                groups[groups.count - 1].append(stack)
            } else {
                groups.append([stack])
            }
        }
        return groups
    }

    /// The scene with the best single stack first; shot order inside each scene.
    static func bestFirst(_ stacks: [Stack]) -> [Stack] {
        scenes(stacks.sorted { $0.id < $1.id })
            .map { (best: $0.compactMap(\.rank).min() ?? Int.max, stacks: $0) }
            .enumerated()
            .sorted { ($0.element.best, $0.offset) < ($1.element.best, $1.offset) }
            .flatMap(\.element.stacks)
    }

    /// Scenes in shot order, with neighbouring one-stack scenes put together, where the scores
    /// flagged something.
    static func groups(_ stacks: [Stack]) -> [(isUnrelated: Bool, stacks: [Stack])] {
        var rows: [(isUnrelated: Bool, stacks: [Stack])] = []
        for group in scenes(stacks) {
            if group.count == 1, rows.last?.isUnrelated == true {
                rows[rows.count - 1].stacks += group
            } else {
                rows.append((group.count == 1, group))
            }
        }
        return rows.filter { $0.stacks.contains { $0.likelyReject == true } }
    }
}
