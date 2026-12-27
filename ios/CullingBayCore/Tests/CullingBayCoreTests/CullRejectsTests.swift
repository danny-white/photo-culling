import Foundation
import Testing
@testable import CullingBayCore

@MainActor
struct CullRejectsTests {
    /// Stack `id` with `frames` frames 100 × id + 1..., scored.
    private func stack(
        _ id: Int, scene: Int, reject: Bool = false, frames: Int = 1, closest: Int? = nil, rank: Int? = nil,
        suggested: Bool = false, decision: Decision? = nil
    ) -> Stack {
        let list = (0..<frames).map { cullFrame(1000 + id * 10 + $0, decision: decision) }
        return Stack(
            id: id, kind: frames > 1 ? .burst : .single, lead: list[0].id, frames: list, scene: scene,
            closest: closest, rank: rank ?? id + 1, suggested: suggested, likelyReject: reject)
    }

    private func lead(_ id: Int) -> Int { 1000 + id * 10 }

    /// Two unrelated shots (0 flagged), then a scene of eight with 4 (a burst of 3) and 9 flagged,
    /// then a scene with nothing flagged.
    private var stacks: [Stack] {
        [stack(0, scene: 0, reject: true, rank: 12), stack(1, scene: 1, rank: 2)]
            + (2..<10).map {
                stack($0, scene: 2, reject: $0 == 4 || $0 == 9, frames: $0 == 4 ? 3 : 1,
                      closest: $0 == 4 ? 7 : $0 == 9 ? 8 : nil, rank: $0 == 6 ? 1 : $0 + 3)
            }
            + [stack(10, scene: 3, rank: 4, suggested: true), stack(11, scene: 3, rank: 3)]
    }

    private func open(
        _ stacks: [Stack]? = nil, scored: Bool? = true, cursor: Int = 0, match: CullMatch? = nil
    ) async -> (CullSessionModel, CullRig) {
        let day = CullDay(
            day: "2026/2026-10-01", folder: "2026-10-01", date: "2026-10-01",
            budget: Budget(stacks: 3, perHour: 10, hours: 0.5), stacks: stacks ?? self.stacks,
            progress: CullingBayCore.Progress(pass: 2, cursor: cursor),
            precull: scored.map { Precull(scored: $0) })
        let rig = CullRig(day: day)
        let model = rig.session(match: match)
        await model.load()
        return (model, rig)
    }

    private func words(_ row: RejectRow) -> [String] {
        row.items.map { item in
            switch item {
            case .more(_, let count): "+\(count)"
            case .tile(let tile):
                (tile.side.map { $0 == .before ? "<" : ">" } ?? "") + "\(tile.stack.id)" + (tile.isMarked ? "x" : "")
            }
        }
    }

    private func decided(_ rig: CullRig) async -> [[String: Any]] {
        await rig.settle()
        return rig.server.calls("/m/api/decide").map(\.json)
    }

    // MARK: Reading the day

    @Test func theServersFieldsAreRead() throws {
        let json = #"{"id":3,"kind":"single","lead":9,"frames":[],"scene":2,"closest":null,"rank":7,"score":-1.5,"suggested":false,"likely_reject":true}"#
        let read = try JSONDecoder().decode(Stack.self, from: Data(json.utf8))
        #expect(read.scene == 2 && read.closest == nil && read.rank == 7 && read.likelyReject == true)
        let old = try JSONDecoder().decode(Stack.self, from: Data(#"{"id":3,"kind":"single","lead":9,"frames":[]}"#.utf8))
        #expect(old.scene == nil && old.likelyReject == nil)
    }

    @Test func aDayWithoutScoresShowsNothing() async {
        for scored in [nil, false] {
            let (model, _) = await open(scored: scored)
            #expect(model.likelyRejectsLink == nil && !model.canOrderByScore)
            model.openRejects()
            #expect(model.screen == .cards)
            model.look(at: 10)
            #expect(model.card?.badges.isEmpty == true)
        }
    }

    // MARK: The grid

    @Test func rowsShowEachRejectBetweenItsNeighbours() async {
        let (model, _) = await open()
        #expect(model.likelyRejectsLink == "3 likely rejects")
        model.openRejects()
        #expect(model.screen == .rejectGrid)
        let rows = model.rejectRows
        #expect(rows.map(\.title) == ["Unrelated shots", "Same scene"])
        #expect(words(rows[0]) == ["0x", "1", ">2"])
        #expect(words(rows[1]) == ["+1", "3", "4x", "5", "+2", "8", "9x", ">10"])
        #expect(rows[1].rejectLabel == "Reject 2 · 4 frames")
        model.toggleRow(rows[1].id)
        #expect(words(model.rejectRows[1]) == ["<1", "2", "3", "4x", "5", "6", "7", "8", "9x", ">10"])
        #expect(Set(rows[1].items.map(\.id)).count == rows[1].items.count)
    }

    /// A scene whose likely rejects were all decided before the pass is not listed again; one
    /// decided in the pass stays, so it can be undone.
    @Test func scenesDecidedEarlierAreLeftOut() async {
        var early = stacks
        early[0] = stack(0, scene: 0, reject: true, rank: 12, decision: Decision(flag: .reject, state: .draft))
        let (model, _) = await open(early)
        model.openRejects()
        #expect(model.rejectRows.map(\.id) == [lead(2)])
        model.rejectRow(lead(2))
        #expect(model.likelyRejectCount == 0 && model.rejectRows.map(\.id) == [lead(2)])
        #expect(model.rejectRows.first?.canUndo == true)
    }

    @Test func markingAndSparingDecideNothing() async {
        let (model, rig) = await open()
        model.openRejects()
        model.toggleMark(lead: lead(0))
        model.toggleMark(lead: lead(1))
        #expect(words(model.rejectRows[0]) == ["0", "1x", ">2"])
        model.toggleMark(lead: lead(1))
        #expect(model.rejectRows[0].rejectLabel == "None marked")
        #expect(await decided(rig).isEmpty)
    }

    @Test func aRowIsOneTapWithItsOwnUndo() async throws {
        let (model, rig) = await open()
        model.openRejects()
        let scene = lead(2)
        model.rejectRow(scene)
        #expect(model.screen == .rejectGrid && model.likelyRejectCount == 1)
        #expect(model.toast?.text == "Rejected 4 frames")
        model.rejectRow(lead(0))
        #expect(model.rejectRows.map(\.canUndo) == [true, true])

        model.undoRow(scene)                                // the older of the two
        #expect(model.screen == .rejectGrid)
        #expect(model.decisions[lead(4)] == nil && model.decisions[lead(0)]?.flag == .reject)
        #expect(words(model.rejectRows[1]).contains("4x") && !model.rejectRows[1].canUndo)

        let sent = await decided(rig)
        #expect(sent.count == 2)
        let changes = try #require(sent[0]["changes"] as? [[String: Any]])
        #expect(changes.count == 4)
        #expect(changes.allSatisfy { $0["via"] as? String == "precull" && $0["flag"] as? String == "reject" })
        #expect(rig.server.calls("/m/api/undo").first?.json["action_id"] as? String == sent[0]["action_id"] as? String)
    }

    @Test func aRowCannotBeUndoneOverALaterDecision() async {
        let (model, _) = await open()
        model.openRejects()
        model.rejectRow(lead(0))
        model.leaveRejects()
        model.look(at: 0)
        model.keep()
        model.openRejects()
        #expect(!model.rejectRows[0].canUndo)
    }

    @Test func aRowOverTheServersLimitIsRefused() async {
        let (model, rig) = await open([stack(0, scene: 0, reject: true, frames: 501), stack(1, scene: 1)])
        model.openRejects()
        model.rejectRow(lead(0))
        #expect(model.likelyRejectCount == 1 && model.toast != nil)
        #expect(await decided(rig).isEmpty)
    }

    @Test func aBurstOpensInThePickerAndComesBackToTheGrid() async {
        let (model, rig) = await open()
        model.openRejects()
        model.openReject(lead: lead(4))
        #expect(model.screen == .picker && model.picker?.frames.count == 3)
        model.closePicker()
        #expect(model.screen == .rejectGrid)
        model.openReject(lead: lead(4))
        model.picker?.tick()
        model.keepPicked()
        #expect(model.screen == .rejectGrid && model.likelyRejectCount == 2)
        let changes = await decided(rig).first?["changes"] as? [[String: Any]]
        #expect(changes?.map { $0["flag"] as? String } == ["pick", "reject", "reject"])
        #expect(changes?.allSatisfy { $0["via"] as? String == "precull" } == true)
    }

    // MARK: The cards

    @Test func aCardStandsBetweenItsNeighbours() async {
        let (model, _) = await open()
        model.openRejects()
        model.showRejectCards()
        #expect(model.currentStack?.id == 0)
        #expect(model.rejectNeighbours.map(\.label) == ["After"])
        #expect(model.card?.badges.first == CullBadge(text: "Likely reject", style: .likelyReject))
        model.stepReject(1)
        #expect(model.currentStack?.id == 4)
        #expect(model.rejectNeighbours.map(\.stack.id) == [3, 5, 7])
        #expect(model.rejectFileLine.hasSuffix(" · 2 of 3 · ranked 7 of 12"))
        #expect(model.card?.badges.contains { $0.text == "Sharpest" } == false)
        model.stepReject(1)
        #expect(model.rejectNeighbours.map(\.stack.id) == [8, 10])      // the look-alike is the one before
        model.stepReject(1)
        #expect(model.currentStack?.id == 0)
        model.stepReject(-1)
        #expect(model.currentStack?.id == 9)
    }

    @Test func decidingMovesOnAndUndoComesBack() async {
        let (model, rig) = await open()
        model.openRejects()
        model.showRejectCards()
        model.tapReject()
        #expect(model.screen == .rejectCard && model.currentStack?.id == 4)
        model.reject()
        #expect(model.currentStack?.id == 9)
        model.undo()
        #expect(model.screen == .rejectCard && model.currentStack?.id == 4)
        model.reject()
        model.tapKeep()
        #expect(model.screen == .rejectGrid && model.likelyRejectCount == 0)
        let vias = await decided(rig).flatMap { ($0["changes"] as? [[String: Any]]) ?? [] }.map { $0["via"] as? String }
        #expect(vias.allSatisfy { $0 == "precull" })
    }

    @Test func theLastOneLeftIsDrawnAfreshWhenItComesRound() async {
        let (model, _) = await open([stack(0, scene: 0, reject: true), stack(1, scene: 1)])
        model.openRejects()
        model.showRejectCards()
        let step = model.passStep
        model.stepReject(1)
        #expect(model.currentStack?.id == 0 && model.passStep == step + 1)
    }

    @Test func notSureLeavesItForTheNormalCull() async {
        let (model, rig) = await open()
        model.openRejects()
        model.showRejectCards()
        model.skipReject()
        #expect(model.currentStack?.id == 4 && model.likelyRejectCount == 2)
        model.undo()
        #expect(model.currentStack?.id == 0 && model.likelyRejectCount == 3)
        model.skipReject()
        model.leaveRejects()
        #expect(!model.canUndo && model.currentStack?.id == 0)
        #expect(await decided(rig).isEmpty)
        #expect(rig.server.calls("/m/api/undo").isEmpty)
    }

    @Test func focusAndAChoiceStayInThePass() async {
        let (model, _) = await open()
        model.openRejects()
        model.showRejectCards()
        model.openFocus()
        #expect(model.baseScreen == .rejectCard)
        model.rejectFromFocus()
        #expect(model.screen == .rejectCard && model.currentStack?.id == 4)
        model.openPicker()
        model.closePicker()
        #expect(model.screen == .rejectCard && model.currentStack?.id == 4)
    }

    // MARK: Leaving

    @Test func leavingGoesOnWhereYouWere() async {
        let (model, rig) = await open(cursor: 4)
        model.openRejects()
        model.rejectRow(lead(2))
        model.leaveRejects()
        #expect(model.passScreen == nil && model.screen == .cards && model.currentStack?.id == 5)
        model.undo()
        #expect(model.screen == .cards && model.currentStack?.id == 4 && model.decisions[lead(4)] == nil)
        await rig.settle()
    }

    @Test func theLastDecisionsFinishTheDayOnLeaving() async {
        let (model, rig) = await open([stack(0, scene: 0, reject: true), stack(1, scene: 1, decision: draft(.pick))])
        model.openRejects()
        model.rejectRow(lead(0))
        #expect(model.screen == .rejectGrid)
        model.leaveRejects()
        #expect(model.screen == .summary)
        await rig.settle()
        #expect(rig.server.calls("/progress").last?.json["finished"] as? Bool == true)
    }

    @Test func undoingAnEarlierTapLeavesThePass() async {
        let (model, _) = await open(cursor: 1)
        model.keep()
        model.openRejects()
        model.undo()
        #expect(model.passScreen == nil && model.screen == .cards && model.currentStack?.id == 1)
    }

    // MARK: The normal cull

    @Test func theNormalCullHasAHintAndALookAlike() async {
        let (model, _) = await open()
        model.look(at: 10)
        #expect(model.card?.badges.map(\.text) == ["Suggested"])
        model.keep()
        model.look(at: 10)
        #expect(model.card?.badges.contains { $0.text == "Suggested" } == false)
        model.look(at: 9)
        #expect(model.lookAlike == nil)                     // a swipe away
        model.look(at: 4)
        #expect(model.lookAlike?.id == 7)
        model.showLookAlike()
        #expect(model.currentStack?.id == 7)
    }

    @Test func bestScenesFirstKeepsTheCardAndUndo() async {
        let (model, _) = await open()
        model.look(at: 1)
        model.keep()                                        // on to 2
        model.setBestFirst(true)
        #expect(model.stacks.map(\.id) == [2, 3, 4, 5, 6, 7, 8, 9, 1, 10, 11, 0])
        #expect(model.currentStack?.id == 2)
        model.undo()
        #expect(model.currentStack?.id == 1)
        model.openRejects()
        #expect(words(model.rejectRows[0]) == ["0x", "1", ">2"])  // the pass is always in shot order
        model.leaveRejects()
        model.setBestFirst(false)
        #expect(model.stacks.map(\.id) == Array(0..<12) && model.currentStack?.id == 1)
    }

    @Test func aSearchKeepsItsOwnOrder() async {
        let (model, _) = await open(match: CullMatch(ids: [lead(5)], label: "“boat”"))
        #expect(!model.canOrderByScore)
        model.setBestFirst(true)
        #expect(!model.isBestFirst && model.stacks.first?.id == 5)
    }

    @Test func theDayGridFiltersLikelyRejects() async {
        let (model, _) = await open()
        #expect(model.gridItems(filter: .likelyRejects).map(\.stack.id) == [0, 4, 9])
    }
}
