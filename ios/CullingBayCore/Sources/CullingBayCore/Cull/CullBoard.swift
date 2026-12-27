import Foundation

/// Where a stack stands: the model of `status` in `app.js`.
public struct StackStatus: Sendable, Hashable {
    /// The `v` of app.js, also the name of the stack's outline.
    public enum Verdict: String, Sendable, Hashable {
        case keep, hero, reject
    }

    public enum Source: Sendable, Hashable {
        /// Decided on the phone.
        case phone
        /// Flagged or rated by hand in Lightroom.
        case lightroom
    }

    /// Nil while the stack is open.
    public let verdict: Verdict?
    public let source: Source?
    /// For a stack kept in Lightroom: the frame that was picked, else the first rated one.
    public let frame: Frame?

    public var isDone: Bool { verdict != nil }

    static let open = StackStatus(verdict: nil, source: nil, frame: nil)
}

/// One frame's mark: the phone's decision, else your Lightroom flag or stars (`frameMark`).
public struct FrameMark: Sendable, Hashable {
    public let verdict: StackStatus.Verdict
    public let stars: Int
    public let fromLightroom: Bool

    init(verdict: StackStatus.Verdict, stars: Int, fromLightroom: Bool = false) {
        self.verdict = verdict
        self.stars = stars
        self.fromLightroom = fromLightroom
    }

    public var text: String {
        let label = switch verdict {
        case .keep: "Kept"
        case .hero: "Hero"
        case .reject: "Rejected"
        }
        return label + (fromLightroom ? " · LR" : "")
    }
}

/// What you set by hand in Lightroom (`lrMark`).
enum LightroomMark: Sendable, Hashable {
    case pick, reject, rated
}

/// The stacks of one day and the phone's decisions on their frames, with the rules that turn
/// them into what the cards say. Value type and pure: the model in `app.js` is `S.stacks` and
/// `S.dec` plus these functions.
struct CullBoard: Sendable {
    var stacks: [Stack] = []
    var decisions: [Int: Decision] = [:]
    /// The day's budget of stacks to keep; 0 when there is none.
    var budget = 0

    private var framesByID: [Int: Frame] = [:]

    init() {}

    init(stacks: [Stack], decisions: [Int: Decision], budget: Int) {
        self.stacks = stacks
        self.decisions = decisions
        self.budget = budget
        for stack in stacks {
            for frame in stack.frames { framesByID[frame.id] = frame }
        }
    }

    func frame(id: Int) -> Frame? { framesByID[id] }

    // MARK: Per frame and stack

    static func isPick(_ decision: Decision?) -> Bool { decision?.flag == .pick }

    static func isSource(_ decision: Decision?) -> Bool { decision?.isMergeSource == true }

    func leadOf(_ stack: Stack) -> Frame {
        stack.frames.first { $0.id == stack.lead } ?? stack.frames[0]
    }

    /// A merged card always previews the DNG that Keep and the star row act on.
    func shown(_ stack: Stack) -> Frame {
        if stack.merged != nil || stack.frames.count == 1 { return stack.frames[0] }
        return stack.frames.first { Self.isPick(displayDecision($0)) } ?? status(stack).frame ?? leadOf(stack)
    }

    /// A flag you set in Lightroom by hand (reported back by the plug-in's catalog file). Flags
    /// the plug-in set from the phone come back as by `.phone` and are already in `decisions`.
    /// A reject flag rejects; a pick flag, or a star rating without a reject, means you have
    /// already been through the photo there.
    func lrMark(_ frame: Frame) -> LightroomMark? {
        guard let lr = frame.lr else { return nil }
        if lr.by == .you && lr.pick == -1 { return .reject }
        if lr.by == .you && lr.pick == 1 { return .pick }
        if lr.starsBy == .you && lr.rating > 0 { return .rated }
        return nil
    }

    /// A confirmed conflict means the manual flag won. Keep the original receipt in
    /// decisions for sync, Undo and the conflict list.
    private func displayDecision(_ frame: Frame) -> Decision? {
        let decision = decisions[frame.id]
        if decision?.state == .conflict, let mark = lrMark(frame), mark != .rated { return nil }
        return decision
    }

    /// Only call out a disagreement. A matching flag needs no second badge.
    func lrBadge(_ frame: Frame) -> String? {
        guard let mark = lrMark(frame) else { return nil }
        let flag = displayDecision(frame)?.flag
        if (flag == .pick && mark == .reject) || (flag == .reject && mark != .reject) {
            return lrShort(frame)
        }
        return nil
    }

    func lrShort(_ frame: Frame) -> String {
        switch lrMark(frame) {
        case .pick: "Picked in LR"
        case .reject: "Rejected in LR"
        case .rated: "★\(frame.lr?.rating ?? 0) in LR"
        case nil: "Kept as you set it"
        }
    }

    // MARK: Merges

    /// The merged DNG of a stack whose merge nobody has decided: no decision (or an untagged one) and no
    /// mark of yours in Lightroom. Nil for any other stack.
    func undecidedMerge(_ stack: Stack) -> Frame? {
        guard stack.merged != nil, stack.frames.count > 1, let merge = stack.frames.first else { return nil }
        let d = displayDecision(merge)
        return (d == nil || d?.flag == .clear) && lrMark(merge) == nil ? merge : nil
    }

    /// An undecided merge beside a source you picked or rated in Lightroom, and no pick on the phone: the
    /// stack is open, and its card asks Keep RAW, Use merge or Keep both (DAN-542).
    func rawOrMerge(_ stack: Stack) -> CullRawOrMerge? {
        guard let merge = undecidedMerge(stack), let info = stack.merged else { return nil }
        let sources = stack.frames.dropFirst()
        if sources.contains(where: { Self.isPick(displayDecision($0)) }) { return nil }
        let picked = sources.filter {
            let d = displayDecision($0)
            guard d?.flag != .reject, !Self.isSource(d) else { return false }
            let mark = lrMark($0)
            return mark == .pick || mark == .rated
        }
        guard let raw = picked.first else { return nil }
        let word = lrMark(raw) == .rated ? "\(CullFormat.starText(raw.lr?.rating ?? 0)) in Lightroom" : "Picked in Lightroom"
        return CullRawOrMerge(
            merge: merge, raw: raw, picked: Array(picked), sourceCount: sources.count, kind: info.label,
            rawNote: word, mergeNote: "From \(CullFormat.count(sources.count, "RAW")) · not decided")
    }

    /// What you did with the sources of a merge you have not decided on, when you rejected some or all of
    /// them: `You rejected all 3 sources in Lightroom`. Nil with no merge, a decided one, or no rejected source.
    func sourcesLine(_ stack: Stack) -> CullStatusLine? {
        guard undecidedMerge(stack) != nil, rawOrMerge(stack) == nil else { return nil }
        let sources = stack.frames.dropFirst()
        let rejected = sources.filter { frameMark($0)?.verdict == .reject }
        guard !rejected.isEmpty else { return nil }
        let inLightroom = rejected.count { frameMark($0)?.fromLightroom == true }
        let where_ = inLightroom == rejected.count ? " in Lightroom" : inLightroom == 0 ? " in Culling Bay" : ""
        let what = rejected.count == sources.count
            ? (sources.count == 1 ? "its source" : "all \(sources.count) sources")
            : "\(rejected.count) of \(sources.count) sources"
        return CullStatusLine(text: "You rejected \(what)\(where_)", verdict: .reject, stars: 0)
    }

    /// Every source of an undecided merge is rejected, on the phone or in Lightroom: what the New merges grid
    /// takes. False when a source has no verdict, or you picked one.
    func allSourcesRejected(_ stack: Stack) -> Bool {
        guard undecidedMerge(stack) != nil else { return false }
        let sources = stack.frames.dropFirst()
        return !sources.isEmpty && sources.allSatisfy { frameMark($0)?.verdict == .reject }
    }

    func status(_ stack: Stack) -> StackStatus {
        let ds = stack.frames.map(displayDecision)
        if ds.contains(where: Self.isPick) {
            let hero = stack.frames.contains { frameMark($0)?.verdict == .hero }
            return StackStatus(verdict: hero ? .hero : .keep, source: .phone, frame: nil)
        }
        if ds.allSatisfy({ $0?.flag == .reject }) {
            return StackStatus(verdict: .reject, source: .phone, frame: nil)
        }
        // A source you picked in Lightroom does not decide a merge that has arrived since.
        if rawOrMerge(stack) != nil { return .open }
        let marks = stack.frames.map { frame -> LightroomMark? in
            let d = displayDecision(frame)
            return d?.flag == .reject || Self.isSource(d) ? nil : lrMark(frame)
        }
        if let index = marks.firstIndex(of: .pick) ?? marks.firstIndex(of: .rated) {
            let frame = stack.frames[index]
            let hero = stack.frames.contains { frameMark($0)?.verdict == .hero }
            return StackStatus(verdict: hero ? .hero : .keep, source: .lightroom, frame: frame)
        }
        if marks.contains(.reject) && stack.frames.allSatisfy({ markOf($0) == .reject }) {
            return StackStatus(verdict: .reject, source: .lightroom, frame: nil)
        }
        // Sources whose merge is no longer in their stack: nothing here is waiting for a decision.
        if ds.allSatisfy({ $0?.flag == .reject || Self.isSource($0) }) {
            return StackStatus(verdict: .keep, source: .phone, frame: nil)
        }
        return .open
    }

    /// A source you picked or rated in Lightroom that the phone has not touched: its flag is Lightroom's.
    func isProtectedSource(_ frame: Frame) -> Bool {
        let d = displayDecision(frame)
        guard d == nil || (d?.flag == .clear && !Self.isSource(d)) else { return false }
        let mark = lrMark(frame)
        return mark == .pick || mark == .rated
    }

    /// One frame's decision for the marks on a photo.
    func frameMark(_ frame: Frame) -> FrameMark? {
        let d = displayDecision(frame)
        if Self.isSource(d) { return nil }
        let lrStars = frame.lr?.rating ?? 0
        if d?.flag == .reject { return FrameMark(verdict: .reject, stars: 0) }
        if let d, d.flag == .pick {
            let stars = (d.stars ?? 0) > 0 ? d.stars ?? 0 : lrStars
            return FrameMark(verdict: stars == 5 ? .hero : .keep, stars: stars)
        }
        switch lrMark(frame) {
        case .reject: return FrameMark(verdict: .reject, stars: 0, fromLightroom: true)
        case .pick, .rated:
            return FrameMark(verdict: lrStars == 5 ? .hero : .keep, stars: lrStars, fromLightroom: true)
        case nil: return nil
        }
    }

    /// The decision's flag for the strip under a burst card, `.clear` for none (`markOf`).
    func markOf(_ frame: Frame) -> CullFlag {
        guard let mark = frameMark(frame) else { return .clear }
        return mark.verdict == .reject ? .reject : .pick
    }

    // MARK: Whole day

    /// The first stack that is not done, looking from `from` and wrapping round; nil when all are.
    func firstOpen(from: Int = 0) -> Int? {
        let n = stacks.count
        for k in 0..<n {
            let i = (from + k) % n
            if !status(stacks[i]).isDone { return i }
        }
        return nil
    }

    var doneCount: Int { stacks.filter { status($0).isDone }.count }

    /// Stacks you had already flagged or rated in Lightroom.
    var lrDone: Int { stacks.filter { status($0).source == .lightroom }.count }

    /// Stacks kept, Lightroom's included (they count towards the budget). Saved sources alone are not a keep.
    var keptCount: Int {
        stacks.filter {
            let st = status($0)
            guard st.isDone, st.verdict != .reject else { return false }
            return st.source == .lightroom || $0.frames.contains { Self.isPick(decisions[$0.id]) }
        }.count
    }

    // MARK: Lightroom clashes and the budget

    /// How many of these changes disagree with a flag you set in Lightroom (that flag will
    /// win). Only flags clash: Lightroom keeps a flag you set by hand.
    func lrClashes(_ changes: [CullChange]) -> Int {
        changes.filter { c in
            guard let frame = frame(id: c.id) else { return false }
            let mark = lrMark(frame)
            return (mark == .pick && c.flag != .clear && c.flag != .pick)
                || (mark == .reject && c.flag != .clear && c.flag != .reject)
        }.count
    }

    /// A reject lands on a photo you rated in Lightroom; the stars stay.
    func lrRatedRejects(_ changes: [CullChange]) -> Int {
        changes.filter { c in
            c.flag == .reject && frame(id: c.id).flatMap(lrMark) == .rated
        }.count
    }

    static func clashNote(_ clashes: Int, _ rated: Int) -> String {
        (clashes > 0
            ? " · Lightroom keeps your own flag on " + (clashes > 1 ? "\(clashes) of them" : "it") : "")
            + (rated > 0 ? " · " + (rated > 1 ? "\(rated) had" : "it had") + " your stars in Lightroom" : "")
    }

    /// `overNote`: how far over the budget the kept stacks are, as a tail for a toast.
    var overNote: String {
        let over = keptCount - budget
        return budget > 0 && over > 0 ? " · \(over) over this shoot’s \(budget)" : ""
    }

    // MARK: Status line

    /// What a decided stack shows when you come back to it (`stLine`).
    func statusLine(_ stack: Stack) -> CullStatusLine? {
        let st = status(stack)
        guard let verdict = st.verdict else { return nil }
        let n = stack.frames.count
        let f = shown(stack)
        var text: String
        var stars = 0
        if st.source == .lightroom {
            let count = stack.frames.count { markOf($0) == .pick }
            if verdict == .reject {
                text = n > 1 ? "Rejected · all \(n) frames" : "Rejected"
            } else if let merged = stack.merged, decisions[stack.frames[0].id]?.flag == .reject {
                text = "Kept the RAW you picked · \(merged.label) rejected"
            } else if n > 1 {
                text = count == n ? "Kept all \(n)" : "Kept \(count) of \(n)"
            } else {
                text = verdict == .hero ? "Hero" : "Kept"
            }
            text += " · LR"
            stars = st.frame.flatMap(frameMark)?.stars ?? 0
        } else if let merged = stack.merged {
            if verdict == .reject {
                text = merged.rejectedText
            } else {
                let kept = stack.frames.filter { Self.isPick(decisions[$0.id]) }
                let sources = stack.frames.dropFirst().map { decisions[$0.id] }
                let keptMerge = Self.isPick(decisions[f.id])
                let protectedRAWs = stack.frames.dropFirst().filter { isProtectedSource($0) }
                let saved = sources.count(where: Self.isSource)
                text = keptMerge && sources.allSatisfy(Self.isSource) ? merged.keptText
                    : keptMerge && !protectedRAWs.isEmpty
                        && stack.frames.dropFirst().allSatisfy({
                            isProtectedSource($0) || Self.isSource(decisions[$0.id]) || decisions[$0.id] == nil })
                        ? (saved > 0
                            ? "Kept \(merged.label) · \(CullFormat.count(saved, "source RAW")) saved · your Lightroom pick stays"
                            : "Kept \(merged.label) and the RAW you picked in Lightroom")
                    : keptMerge && sources.allSatisfy { $0?.flag == .reject } ? merged.keptRejectingText
                    : CullFormat.customSelection(kept: kept.count, total: n)
                stars = kept.first.flatMap(frameMark)?.stars ?? 0
            }
        } else if verdict == .reject {
            text = n > 1 ? "Rejected · all \(n) frames" : "Rejected"
        } else {
            let k = stack.frames.count { markOf($0) == .pick }
            let rejected = stack.frames.count { markOf($0) == .reject }
            if k == 0 {
                text = n == 1 ? "Merge source" : "Merge sources"
            } else if n == 1 {
                text = verdict == .hero ? "Hero" : "Kept"
            } else if k == n {
                text = "Kept all \(n)"
                    + (stack.kind == .bracket ? " · bracket" : stack.kind == .pano ? " · panorama" : "")
            } else if rejected != n - k {
                text = "Kept \(k) of \(n)"
            } else if k > 1 {
                text = "Kept \(k) of \(n) · \(n - k) rejected"
            } else {
                text = "Kept \(CullFormat.stem(f.file)) · \(n - 1) other" + (n > 2 ? "s" : "") + " rejected"
            }
            stars = frameMark(f)?.stars ?? 0
        }
        if stack.frames.contains(where: { decisions[$0.id]?.state == .conflict }) {
            text += " · your Lightroom flag won"
        }
        return CullStatusLine(text: text, verdict: verdict, stars: stars)
    }
}

/// The line on a decided card's photo.
public struct CullStatusLine: Sendable, Hashable {
    public let text: String
    /// Colours the line: a reject is red, the rest green.
    public let verdict: StackStatus.Verdict
    /// Stars to show beside the text; 0 for none.
    public let stars: Int
}
