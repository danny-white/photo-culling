import Foundation

/// A badge on the card's photo.
public struct CullBadge: Sendable, Hashable {
    public enum Style: Sendable, Hashable {
        /// With a dot: `Looks like a panorama`, `Looks like a bracket`, `Sharpest`.
        case hint
        /// A measured hint from the server: `Blown`, `Dark`, `Softer`.
        case measured
        /// An opposing Lightroom mark, such as `Rejected in LR`.
        case lightroom
        /// The day's scores: `Suggested`.
        case suggestion
        /// The day's lowest scores, in the Likely rejects pass.
        case likelyReject
    }

    public let text: String
    public let style: Style
}

/// The chip on the card's photo.
public enum CullChip: Sendable, Hashable {
    /// A burst; opens the picker.
    case burst(count: Int)
    /// A RAW with its partners: `RAW + JPG`. Not a button.
    case partners(String)

    public var text: String {
        switch self {
        case .burst(let count): String(count)
        case .partners(let text): text
        }
    }
}

/// A merge that arrived after you picked one of its source RAWs in Lightroom: the card shows the two side by
/// side and asks Keep RAW, Use merge or Keep both.
public struct CullRawOrMerge: Sendable, Hashable {
    /// The merged DNG.
    public let merge: Frame
    /// The source you picked (the first, if you picked more).
    public let raw: Frame
    /// Every source you picked.
    let picked: [Frame]
    public let sourceCount: Int
    /// `HDR` or `Pano`.
    public let kind: String
    /// `Picked in Lightroom`, or `★3 in Lightroom` for a rating.
    public let rawNote: String
    /// `From 3 RAWs · not decided`.
    public let mergeNote: String

    /// `You picked this RAW. An HDR of it has arrived since.`
    public var title: String {
        let article = kind == "HDR" ? "An" : "A"
        return picked.count > 1
            ? "You picked \(picked.count) of its RAWs. \(article) \(kind) of them has arrived since."
            : "You picked this RAW. \(article) \(kind) of it has arrived since."
    }
}

/// Which buttons show pressed on a decided card.
public struct CullPressed: Sendable, Hashable {
    public let reject: Bool
    public let keepAll: Bool
    /// Keep on a single card, which also shows pressed for a hero; Keep this on a burst card
    /// when the frame on the card is the only one kept.
    public let keep: Bool
    /// Choose on a burst card whose decision is some other selection than Keep this or Keep all.
    public var choose = false
}

/// One thumbnail of the strip under a burst card.
public struct CullStripItem: Sendable, Hashable, Identifiable {
    public let frame: Frame
    /// `.pick`, `.reject`, or `.clear` for no decision (the outline).
    public let mark: CullFlag
    /// The frame the card shows.
    public let isViewed: Bool

    public var id: Int { frame.id }
}

/// One stack of the strip under a single or merged card: the stacks of its scene in shot order,
/// or, for a photo alone in its scene, the stacks either side of it.
public struct CullSceneItem: Sendable, Hashable, Identifiable {
    /// Its position in the day, what `CullSessionModel.jump(toStackAt:)` takes.
    public let stackIndex: Int
    public let stack: Stack
    /// The frame to show for the stack: the merged DNG, the kept frame or the lead.
    public let frame: Frame
    /// Nil while the stack is open.
    public let verdict: StackStatus.Verdict?
    /// Decided in Lightroom rather than in the app.
    public let isLightroom: Bool
    public let isCurrent: Bool

    public var id: Int { stack.id }

    /// `Kept`, `Hero`, `Rejected` or `Not decided`, with ` · LR` for Lightroom's own.
    public var verdictText: String {
        let word = switch verdict {
        case .keep: "Kept"
        case .hero: "Hero"
        case .reject: "Rejected"
        case nil: "Not decided"
        }
        return word + (isLightroom && verdict != nil ? " · LR" : "")
    }

    /// What a hold on it says: `DSC00541.ARW · Kept`.
    public var label: String { frame.file + " · " + verdictText }
}

/// The soft limit of stacks to keep, as the bar on the card shows it (`budgetBar`).
public struct CullBudgetBar: Sendable, Hashable {
    public let kept: Int
    public let limit: Int
    /// `Kept 4 of 5`, or `Kept 7 · 2 over 5`.
    public let text: String
    /// Going over shows in amber.
    public var isOver: Bool { kept > limit }
    /// How full the bar is, 0 to 1.
    public let fraction: Double
    /// `Goal 11: a third of 33 stacks`, or from an older server, which does not say what set the
    /// goal, `10 stacks an hour of shooting (0.19 h)`.
    public let detail: String
    /// What a tap on the bar shows: `Goal 11: a third of 33 stacks. A pano or bracket counts as one.`
    public let explanation: String
}

/// Everything the Cull card shows for the stack the cursor is on, ported from `vCull`. The photo
/// itself is `frame`: load `CullingBayClient.imageURL(id:size:)` for it. Make a new one with
/// `CullSessionModel.card` whenever the model changes.
public struct CullCard: Sendable, Hashable {
    public let stack: Stack
    /// The merged DNG, otherwise the kept frame or the lead.
    public let frame: Frame
    public let status: StackStatus
    /// Keep opens the burst picker. Merged stacks have a separate Sources button.
    public let isBurst: Bool
    /// A bracket or panorama that is still open: Keep all is suggested.
    public let suggestsKeepAll: Bool
    public let badges: [CullBadge]
    public let chip: CullChip?
    /// The line on the photo of a decided stack; nil while it is open.
    public let statusLine: CullStatusLine?
    /// The strip under a burst: all its frames, the one on the card marked. Empty for a single.
    public let strip: [CullStripItem]
    /// The strip under a single or merged card: its scene. Empty for a burst.
    public let scene: [CullSceneItem]
    public let pressed: CullPressed
    /// Stars lit on the star row of a single card (a burst has none).
    public let stars: Int
    /// The secondary stack action, Keep all or Sources.
    public let keepAllLabel: String
    /// `Keep this` on a burst card, `Keep` on a single.
    public let keepLabel: String
    /// A burst card whose strip carries its own Choose, because Keep all takes the third button.
    public var choosesInStrip: Bool { isBurst && suggestsKeepAll }
    /// `DSC05040.ARW + DSC05040.JPG · 3/84`.
    public let fileLine: String
    /// Set on a merge that asks Keep RAW, Use merge or Keep both; the card is then laid out by that
    /// question, not by the photo and the four buttons.
    public var rawOrMerge: CullRawOrMerge?
}

/// The end-of-day review, ported from `vSummary`.
public struct CullSummary: Sendable, Hashable {
    /// A frame of the day and what the Lightroom label under it says.
    public struct Won: Sendable, Hashable, Identifiable {
        public let frame: Frame
        /// `Picked in LR`, `Rejected in LR`, `★3 in LR`, or `Kept as you set it`.
        public let label: String

        public var id: Int { frame.id }
    }

    /// Frames kept, hero (5 stars), rejected, and unflagged across both apps.
    public let kept: Int
    public let hero: Int
    public let rejected: Int
    public let unflagged: Int
    /// `Day finished`, or `Rejects so far` while stacks are open.
    public let subtitle: String
    /// Whether every stack is decided.
    public let isFinished: Bool
    /// The day's own summary, lines separated by `\n`.
    public let daySummary: String?

    /// Decisions by where they have got to. Missing ones go again with the next Send.
    public let unsent: Int
    public let missing: Int
    public let queued: Int
    public let landed: Int
    public let conflicts: Int
    /// `12 in Lightroom`, `3 waiting for the next Sync AI Cull Data`, `1 not found in the last
    /// sync, will go again`.
    public let lightroomLines: [String]

    /// "Your Lightroom flag won": frames whose decision lost to your own flag in Lightroom.
    public let won: [Won]
    /// `The phone said otherwise, but you had flagged these in Lightroom yourself, so …`; nil
    /// when `won` is empty.
    public let wonNote: String?

    /// A kept stack, for the review's small cards: tap one to go back to its card.
    public struct Kept: Sendable, Hashable, Identifiable {
        /// Its position in the day, what `CullSessionModel.open(stackAt:)` takes.
        public let stackIndex: Int
        /// The frame to show: the pick that represents the stack.
        public let frame: Frame
        /// `Hero`, `2 of 6` for a burst; nil for a single.
        public let label: String?
        /// A frame of the stack is picked in Lightroom by you, so dropping the stack here would
        /// change nothing there: Lightroom's flag wins.
        public let lightroomPicked: Bool

        public var id: Int { stackIndex }
    }

    /// The kept stacks (Lightroom's included, as the budget counts them), in the day's order.
    public let keptStacks: [Kept]

    /// An undecided frame, for the "Unflagged" section.
    public struct Unflagged: Sendable, Hashable, Identifiable {
        public let frame: Frame
        /// `HDR` or `Pano` for a merge, nil for any other photo.
        public let label: String?

        public var id: Int { frame.id }
    }

    /// The frames `unflagged` counts, in the day's order. A finished day can have some: a merge
    /// made after its RAWs were kept joins a stack that is already decided.
    public let unflaggedFrames: [Unflagged]
    /// Source RAWs saved with their merge: not flagged, and not counted in `unflagged`.
    public let mergeSources: [Frame]

    /// Rejected frames (not those Lightroom overruled) that were rejected with a burst note:
    /// "From bursts · similar frame kept".
    public let rejectsFromBursts: [Frame]
    /// Rejected DNGs and source RAWs from merged stacks.
    public let rejectsFromMerges: [Frame]
    /// The other rejects: "Rejected outright".
    public let rejectsOutright: [Frame]

    /// How many stacks are kept beyond the budget; 0 when within it or without one.
    public let overBudget: Int
    /// `Kept stacks · 7` over the stacks to trim; nil unless over budget.
    public let budgetHeading: String?
    /// `2 over goal · Trim`, the button beside that heading; nil unless over budget.
    public let trimLabel: String?
    /// `2 over this shoot’s goal of 11 (a third of 33 stacks).` when over, else `Kept 4 of this
    /// shoot’s goal of 11 (a third of 33 stacks).`; from a server that does not say what set the
    /// goal, `2 over this shoot’s goal of 5 (10 stacks an hour of shooting).` and `Kept 4 of this
    /// shoot’s goal of 5.`; nil without a budget.
    public let budgetNote: String?

    /// `Send 3 to Lightroom`, `Waiting for Lightroom`, `In Lightroom` or `Send to Lightroom`.
    public let sendLabel: String
    /// Whether there is anything to send. The button is also off while a send is running.
    public let canSend: Bool
    /// Stacks with no decision yet.
    public let openStacks: Int
    /// `Go to the 5 left`: the way to the first of them; nil when none is left.
    public let goToOpenLabel: String?
    /// Plain text for a finished day with nothing to send (`This day is in Lightroom.`, `Nothing to send.`);
    /// nil while stacks are open or there is something to send.
    public let statusText: String?
}

/// Trim mode on the review: the kept stacks that can be dropped one tap at a time, and the ones
/// picked in Lightroom, which stay.
public struct CullTrim: Sendable, Hashable {
    /// A kept stack, or one dropped since Trim opened (a second tap puts it back).
    public struct Item: Sendable, Hashable, Identifiable {
        public let kept: CullSummary.Kept
        public let isDropped: Bool

        public var id: Int { kept.stackIndex }
    }

    /// `51 kept · 1 over goal`.
    public let subtitle: String
    public let droppable: [Item]
    /// Stacks picked in Lightroom: shown, not tappable.
    public let lightroomPicked: [CullSummary.Kept]
    /// `Tap a photo to drop it. Tap again to put it back.`
    public let hint = "Tap a photo to drop it. Tap again to put it back."
    /// Under the Lightroom section; nil when it is empty.
    public var lightroomNote: String? {
        lightroomPicked.isEmpty ? nil
            : "Dropping these here wouldn’t change Lightroom, so unflag them there instead."
    }
}
