import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

/// The burst picker: `openPicker`, `vStrip` and the picker's part of the click switch.
@MainActor
@Suite("Cull: burst picker")
struct CullPickerModelTests {
    /// A burst of `count` frames, ids `base + 1...`, files `B<id>.ARW`, then a single to move on to.
    private func day(
        _ count: Int, base: Int = 100, lead: Int? = nil, decisions: [Int: Decision] = [:],
        badges: [Int: [String]] = [:], lr: [Int: LightroomState] = [:]
    ) -> CullDay {
        let frames = (1...count).map { i -> Frame in
            let id = base + i
            return cullFrame(id, file: "B\(id).ARW", lr: lr[id], decision: decisions[id], badges: badges[id] ?? [])
        }
        return cullDay([
            cullStack(0, .burst, frames, lead: lead ?? frames[0].id),
            cullStack(1, .single, [cullFrame(900, file: "S900.ARW")]),
        ])
    }

    private func open(_ day: CullDay) async -> (CullSessionModel, CullRig) {
        let rig = CullRig(day: day)
        let model = rig.session()
        await model.load()
        return (model, rig)
    }

    private func decided(_ rig: CullRig) -> [RecordedCall] { rig.server.calls("/m/api/decide") }

    private func sentChanges(_ call: RecordedCall) -> [[String: Any]] {
        (call.json["changes"] as? [[String: Any]]) ?? []
    }

    private func picker(_ model: CullSessionModel) throws -> CullPickerModel {
        try #require(model.picker)
    }

    // MARK: Opening

    @Test func everyBurstOpensAsAStripEvenABigOne() async throws {
        let (big, _) = await open(day(15, lead: 108))
        big.openPicker()
        #expect(big.screen == .picker)
        let p = try picker(big)
        #expect(p.frames.count == 15)
        #expect(p.viewIndex == 7 && p.viewed.isSharpest)                 // opens on the sharpest, not the first
        #expect(p.subtitle == "Tick the keepers")
        #expect(p.keepLabel == "Tick a keeper" && !p.canKeep)
        p.show(14)
        p.tick()
        #expect(p.keepLabel == "Keep 1 · reject 14")
        let (two, _) = await open(day(2))
        two.openPicker()
        #expect(try picker(two).frames.count == 2)
    }

    @Test func comingBackToADecidedBigBurstTicksTheFramesThatWereKept() async throws {
        let decisions: [Int: Decision] = [
            101: draft(.reject, note: "n"), 102: draft(.pick), 103: draft(.reject, note: "n"),
            104: draft(.reject, note: "n"), 105: draft(.pick, stars: 4), 106: draft(.reject, note: "n"),
            107: draft(.reject, note: "n"),
        ]
        let (model, _) = await open(day(7, decisions: decisions))
        model.go(-1)
        model.openPicker()
        let p = try picker(model)
        #expect(p.selected == [102, 105])
        #expect(p.rates == [105: 4])
        #expect(p.keeps.map(\.id) == [102, 105])
        #expect(p.keepLabel == "Keep 2 · reject 5")
    }

    @Test func aSingleDoesNotOpenAPickerAndNeitherDoesAScreenOtherThanTheCards() async {
        let single = cullDay([cullStack(0, .single, [cullFrame(1)]), cullStack(1, .single, [cullFrame(2)])])
        let (model, _) = await open(single)
        model.openPicker()
        #expect(model.screen == .cards && model.picker == nil)
        let (summary, _) = await open(cullDay([cullStack(0, .burst, [cullFrame(1, decision: draft(.pick)), cullFrame(2)])]))
        #expect(summary.screen == .summary)
        summary.openPicker()
        #expect(summary.screen == .summary && summary.picker == nil)
    }

    @Test func aSwipeUpAndChooseOpenOnTheSharpestFrameAndSoDoesTheStripUnderTheCard() async throws {
        let (model, _) = await open(day(5, lead: 103))
        model.openPicker()                                                 // swipe up, Choose
        #expect(try picker(model).viewIndex == 2)                          // the sharpest
        #expect(try picker(model).viewed.isSharpest)
        model.closePicker()
        model.openPicker(fromStart: false)                                 // the strip under the card
        #expect(try picker(model).viewIndex == 2)                          // the lead is what the card shows
    }

    @Test func comingBackToADecidedBurstTicksTheFramesThatWereKept() async throws {
        let decisions = [
            101: draft(.reject, note: "n"), 102: draft(.pick, stars: 3), 103: draft(.reject, note: "n"),
            104: draft(.pick), 105: draft(.reject, note: "n"),
        ]
        let (model, _) = await open(day(5, decisions: decisions))
        #expect(model.cursor == 1)                                         // the burst is done: the single is open
        model.go(-1)
        model.openPicker()
        let p = try picker(model)
        #expect(p.selected == [102, 104])
        #expect(p.viewIndex == 0)                                          // the lead (101) is the first here
        #expect(p.rates == [102: 3])                                       // the star row shows 3, so a keep saves 3
        #expect(p.keeps.map(\.id) == [102, 104])
        model.closePicker()
        model.openPicker(fromStart: false)
        #expect(try picker(model).viewIndex == 1)                          // the strip: the first kept frame, as the card shows
    }

    @Test func openingAndClosingThePickerSavesAndDecidesNothing() async throws {
        let (model, rig) = await open(day(4))
        model.openPicker()
        let p = try picker(model)
        p.tick()
        p.rate(stars: 4)
        model.closePicker()
        #expect(model.screen == .cards && model.picker == nil && model.cursor == 0)
        #expect(model.decisions.isEmpty && !model.canUndo)
        #expect(model.feedback == nil && model.toast == nil)
        await rig.settle()
        #expect(decided(rig).isEmpty)
        #expect(rig.server.calls("/progress").isEmpty)
        #expect(await rig.sleeper.requested.isEmpty)                       // no position save was even asked for
    }

    // MARK: The strip

    @Test func theStripShowsTheSharpestBadgeTheMeasuredHintAndTheMarkOfEachFrame() async throws {
        let (model, _) = await open(day(3, lead: 102, badges: [102: ["Dark"]], lr: [103: lrByYou(pick: 1)]))
        model.go(-1)                                                       // the Lightroom pick makes the burst done
        model.openPicker()
        let p = try picker(model)
        #expect(p.frames[0].badges.isEmpty && p.frames[0].mark == nil && !p.frames[0].isSharpest)
        #expect(p.frames[1].badges == [CullBadge(text: "Sharpest", style: .hint), CullBadge(text: "Dark", style: .measured)])
        #expect(p.frames[1].isSharpest)
        #expect(p.frames[2].mark?.text == "Picked in Lightroom")
        #expect(p.title == "Burst of 3" && p.subtitle == "Tick the keepers")
        #expect(p.note.hasPrefix("A dot marks the sharpest frame."))
    }

    @Test func aLightroomFlagIsBadgedOnlyWhenTheMarkDoesNotSayItAlready() async throws {
        // Frame 1: the mark says "Rejected in Lightroom". Frame 2 was kept on the phone, so its
        // mark says "Kept", and the badge adds that you had picked it in Lightroom too.
        let (model, _) = await open(day(3, decisions: [102: draft(.pick)], lr: [101: lrByYou(pick: -1), 102: lrByYou(pick: 1)]))
        model.go(-1)
        model.openPicker()
        let p = try picker(model)
        #expect(p.frames[0].mark?.text == "Rejected in Lightroom")
        #expect(p.frames[0].badges == [CullBadge(text: "Sharpest", style: .hint)])
        #expect(p.frames[1].mark?.text == "Kept")
        #expect(p.frames[1].badges == [CullBadge(text: "Picked in Lightroom", style: .lightroom)])
    }

    @Test func swipingMovesBetweenFramesAndStopsAtTheEnds() async throws {
        let (model, _) = await open(day(3))
        model.openPicker()
        let p = try picker(model)
        p.step(-1)
        #expect(p.viewIndex == 0)
        p.step(1); p.step(1); p.step(1)
        #expect(p.viewIndex == 2)
        p.show(0)
        #expect(p.viewIndex == 0)
        p.show(99)
        #expect(p.viewIndex == 2)
        p.show(-4)
        #expect(p.viewIndex == 0)
    }

    @Test func aTickKeepsOrDropsTheFrameOnShow() async throws {
        let (model, _) = await open(day(3))
        model.openPicker()
        let p = try picker(model)
        p.tick()
        p.step(1); p.step(1)
        p.tick()
        #expect(p.selected == [101, 103])
        #expect(p.isTicked(101) && !p.isTicked(102))
        #expect(p.keepLabel == "Keep 2 · reject 1")
        p.tick()
        #expect(p.selected == [101])
    }

    @Test func aStarRatesTheFrameOnShowAndTicksIt() async throws {
        let (model, _) = await open(day(3))
        model.openPicker()
        let p = try picker(model)
        p.step(1)
        #expect(p.viewedStars == 0)
        p.rate(stars: 4)
        #expect(p.rates == [102: 4] && p.selected == [102] && p.viewedStars == 4)
        p.rate(stars: 2)
        #expect(p.rates == [102: 2])
        p.rate(stars: 0)
        p.rate(stars: 6)
        #expect(p.rates == [102: 2])                                        // not ratings
        p.tick()                                                            // unticking leaves the rating but not the keep
        #expect(p.selected.isEmpty && p.keeps.isEmpty)
        #expect(p.keepRates == [102: 2])
    }

    @Test func theKeepButtonSaysWhatItWillDo() async throws {
        let (model, _) = await open(day(5))
        model.openPicker()
        let p = try picker(model)
        #expect(p.keepLabel == "Tick a keeper" && !p.canKeep)
        p.tick()
        #expect(p.keepLabel == "Keep 1 · reject 4" && p.canKeep)
        #expect(p.rejectAllLabel == "Reject all 5")
    }

    // MARK: Keeping

    @Test func keepingTickedFramesSavesPicksWithStarsAndRejectsTheRestWithTheNoteByBurst() async throws {
        let (model, rig) = await open(day(5))
        model.openPicker()
        let p = try picker(model)
        p.step(3); p.tick()                                                 // B104, no stars
        p.show(0); p.rate(stars: 5)                                         // B101 hero
        model.keepPicked()
        let note = "Burst reject · kept B101, B104"
        #expect(model.decisions[101] == draft(.pick, stars: 5))
        #expect(model.decisions[104] == draft(.pick))
        #expect([102, 103, 105].allSatisfy { model.decisions[$0] == draft(.reject, note: note) })
        #expect(model.toast?.text == "Kept 2 frames · 3 rejected with a note" && model.toast?.offersUndo == true)
        #expect(model.feedback?.kind == .hero)
        #expect(model.screen == .cards && model.picker == nil && model.cursor == 1)   // on to the single
        await rig.settle()
        let call = try #require(decided(rig).first)
        #expect(call.json["label"] as? String == "Kept 2 frames · 3 rejected with a note")
        let changes = sentChanges(call)
        #expect(changes.map { $0["id"] as? Int } == [101, 104, 102, 103, 105])   // keepers in shot order, then the rest
        #expect(changes.map { $0["flag"] as? String } == ["pick", "pick", "reject", "reject", "reject"])
        #expect(changes[0]["stars"] as? Int == 5 && changes[1]["stars"] == nil)
        #expect(changes.prefix(2).allSatisfy { $0["note"] as? String == "" })
        #expect(changes.suffix(3).allSatisfy { $0["note"] as? String == note && $0["stars"] == nil })
        #expect(changes.allSatisfy { $0["via"] as? String == "burst" })
    }

    @Test func keepingOneRatedFrameNamesItAndItsStarsInTheLabel() async throws {
        let (model, rig) = await open(day(3))
        model.openPicker()
        let p = try picker(model)
        p.step(2)
        p.rate(stars: 3)
        model.keepPicked()
        #expect(model.toast?.text == "Kept B103 ★★★ · 2 rejected with a note")
        #expect(model.feedback?.kind == .kept)
        await rig.settle()
        #expect(decided(rig).count == 1)
    }

    @Test func keepingEveryFrameRejectsNothingAndSaysFrames() async throws {
        let (model, rig) = await open(day(2))
        model.openPicker()
        let p = try picker(model)
        p.tick(); p.step(1); p.tick()
        model.keepPicked()
        #expect(model.toast?.text == "Kept 2 frames")
        #expect(model.decisions.values.allSatisfy { $0.flag == .pick })
        await rig.settle()
        #expect(sentChanges(decided(rig)[0]).count == 2)
    }

    @Test func aKeepAgainstAFlagYouSetInLightroomSaysSo() async throws {
        let one = cullDay([
            cullStack(0, .burst, [cullFrame(1, file: "B1.ARW", lr: lrByYou(pick: -1)), cullFrame(2, file: "B2.ARW")]),
            cullStack(1, .single, [cullFrame(3)]),
        ])
        let (model, _) = await open(one)
        #expect(model.cursor == 0)                                          // one frame rejected in Lightroom is not a decision
        model.openPicker()
        try picker(model).tick()                                            // pick the frame you rejected in Lightroom
        model.keepPicked()
        #expect(model.toast?.text == "Kept B1 · 1 rejected with a note · Lightroom keeps your own flag on it")
    }

    @Test func aKeepOverTheBudgetSaysHowFarOver() async throws {
        let stacks = (0..<3).map { cullStack($0, .burst, [cullFrame(10 * $0 + 1, file: "B\(10 * $0 + 1).ARW"), cullFrame(10 * $0 + 2)]) }
        let (model, _) = await open(cullDay(stacks, budget: 1))
        for i in 0..<2 {
            model.openPicker()
            try picker(model).tick()
            model.keepPicked()
            #expect(model.toast?.text == (i == 0 ? "Kept B1 · 1 rejected with a note" : "Kept B11 · 1 rejected with a note · 1 over this shoot’s 1"))
        }
    }

    @Test func reKeepingARatedFrameKeepsItsStars() async throws {
        let decisions: [Int: Decision] = [
            101: draft(.pick, stars: 4), 102: draft(.reject, note: "x"), 103: draft(.reject, note: "x"),
        ]
        let (model, rig) = await open(day(3, decisions: decisions))
        model.go(-1)
        model.openPicker(fromStart: false)
        let p = try picker(model)
        #expect(p.viewedStars == 4)
        p.step(1); p.tick()                                                 // add B102 as well
        model.keepPicked()
        #expect(model.decisions[101] == draft(.pick, stars: 4))
        #expect(model.decisions[102] == draft(.pick))
        #expect(model.decisions[103]?.flag == .reject)
        await rig.settle()
        #expect(sentChanges(decided(rig)[0])[0]["stars"] as? Int == 4)
    }

    @Test func nothingTickedCannotBeKept() async throws {
        let (model, rig) = await open(day(4))
        model.openPicker()
        model.keepPicked()
        #expect(model.screen == .picker && model.picker != nil)
        #expect(model.decisions.isEmpty && !model.canUndo)
        await rig.settle()
        #expect(decided(rig).isEmpty)
    }

    @Test func keepingOutsideThePickerDoesNothing() async throws {
        let (model, rig) = await open(day(4))
        model.keepPicked()
        #expect(model.screen == .cards && model.decisions.isEmpty)
        await rig.settle()
        #expect(decided(rig).isEmpty)
    }

    @Test func rejectAllFromThePickerRejectsTheBurstAndMovesOn() async throws {
        let (model, rig) = await open(day(4))
        model.openPicker()
        model.reject()
        #expect(model.toast?.text == "Rejected all 4")
        #expect(model.screen == .cards && model.picker == nil && model.cursor == 1)
        #expect((101...104).allSatisfy { model.decisions[$0] == draft(.reject) })
        await rig.settle()
        #expect(sentChanges(decided(rig)[0]).allSatisfy { $0["via"] as? String == "card" })
    }

    @Test func theCardsDecisionsAreOffWhileThePickerIsOpen() async throws {
        let (model, rig) = await open(day(4))
        model.openPicker()
        model.keep()
        model.keepAll()
        model.go(1)
        model.openPicker()                                                  // already open
        #expect(model.decisions.isEmpty && model.cursor == 0 && model.screen == .picker)
        await rig.settle()
        #expect(decided(rig).isEmpty)
    }

    @Test func closingLeavesTheCardAsItWas() async throws {
        let (model, _) = await open(day(4))
        model.openPicker()
        try picker(model).tick()
        model.closePicker()
        #expect(model.screen == .cards && model.picker == nil)
        model.closePicker()                                                 // nothing to close
        #expect(model.screen == .cards)
        model.openPicker()
        #expect(try picker(model).selected.isEmpty)                         // a fresh picker
    }

    // MARK: Undo

    @Test func undoAfterAPickerKeepBringsBackTheBurstAndItsCard() async throws {
        let (model, rig) = await open(day(5))
        model.openPicker()
        let p = try picker(model)
        p.step(1); p.rate(stars: 2)
        model.keepPicked()
        #expect(model.cursor == 1 && model.canUndo)
        model.undo()
        #expect(model.decisions.isEmpty)
        #expect(model.cursor == 0 && model.screen == .cards && model.picker == nil)
        #expect(model.toast?.text == "Undone: Kept B102 ★★ · 4 rejected with a note")
        #expect(model.feedback?.kind == .undone)
        await rig.settle()
        #expect(rig.server.calls("/m/api/undo").first?.json["action_id"] as? String == "A-1")
    }

    @Test func undoAfterAKeepFromAReopenedBurstPutsBackWhatItHad() async throws {
        let decisions: [Int: Decision] = [101: draft(.pick, stars: 2), 102: draft(.reject, note: "x"), 103: draft(.reject, note: "x")]
        let (model, _) = await open(day(3, decisions: decisions))
        model.go(-1)
        model.openPicker()
        let p = try picker(model)
        p.show(2); p.tick()
        model.keepPicked()
        #expect(model.decisions[103]?.flag == .pick)
        model.undo()
        #expect(model.decisions[103] == draft(.reject, note: "x"))
        #expect(model.decisions[101] == draft(.pick, stars: 2))
    }

    // MARK: The card

    @Test func aBurstCardsKeepButtonIsChooseAndASingleCardsIsKeep() async throws {
        let (model, _) = await open(day(3))
        #expect(try #require(model.card).keepLabel == "Choose")
        model.openPicker()
        model.reject()
        #expect(try #require(model.card).keepLabel == "Keep")
    }

    @Test func hdrKeyAppliesOnlyToMergedDNGAndBaseFrame() async throws {
        let json = """
        {"verdict":"worth","summary":"Check merge","base_id":2,
         "inspection":{"key":"rev-hdr","recovered_pct":3.6,"shadow_pct":48.1,
          "shadow_stops":2.6,"protected_pct":6.2,"remaining_pct":0,"excluded_count":0}}
        """
        let hv = try JSONDecoder().decode(CullHDRValue.self, from: Data(json.utf8))
        let merged = CullMerged(
            id: 99, file: "A-HDR.dng", kind: "hdr", staged: true, status: "ok", sourceCount: 3, hdrValue: hv)
        let stack = Stack(
            id: 0, kind: .bracket, lead: 99,
            frames: [Frame(id: 99, file: "A-HDR.dng", isMerged: true), cullFrame(1), cullFrame(2), cullFrame(3)],
            merged: merged)
        let (model, _) = await open(cullDay([stack]))
        model.openPicker()
        let p = try picker(model)
        #expect(p.hdrKey(for: 0) == "rev-hdr")
        #expect(p.hdrKey(for: 1) == nil)
        #expect(p.hdrKey(for: 2) == "rev-hdr")
        #expect(p.hdrKey(for: 3) == nil)
    }
}
