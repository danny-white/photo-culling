import Foundation
import Testing
@testable import CullingBayCore

/// The day grid: the filter it remembers, and Keep and Reject on a held tile.
@MainActor
@Suite("Cull: day grid")
struct CullGridTests {
    private func open(_ day: CullDay) async -> (CullSessionModel, CullRig) {
        let rig = CullRig(day: day)
        let model = rig.session()
        await model.load()
        return (model, rig)
    }

    private func day() -> CullDay {
        let merged = CullMerged(id: 99, file: "M-HDR.dng", kind: "hdr", staged: true, status: "ok", sourceCount: 2)
        return cullDay([
            cullStack(0, .single, [cullFrame(1)]),
            cullStack(1, .burst, [cullFrame(10), cullFrame(11), cullFrame(12)]),
            Stack(id: 2, kind: .bracket, lead: 99,
                  frames: [Frame(id: 99, file: merged.file, isMerged: true), cullFrame(20), cullFrame(21)], merged: merged),
            cullStack(3, .single, [cullFrame(30)]),
            cullStack(4, .single, [cullFrame(40, decision: draft(.pick, stars: 3))]),
        ])
    }

    // MARK: Remembered filter

    @Test func theFilterIsKeptAndAnotherDayStartsAtAll() async {
        let (model, _) = await open(day())
        #expect(model.gridFilter == .all)
        model.gridFilter = .unflagged
        model.jump(toStackAt: 3)                     // the grid closes and opens again
        #expect(model.restoredGridFilter == .unflagged)
        let (other, _) = await open(day())
        #expect(other.restoredGridFilter == .all)
    }

    @Test func aFilterWithNothingLeftOpensOnAll() async {
        let (model, _) = await open(cullDay([cullStack(0, .single, [cullFrame(1, decision: draft(.pick))])]))
        model.gridFilter = .unflagged
        #expect(model.restoredGridFilter == .all)
        model.gridFilter = .picks
        #expect(model.restoredGridFilter == .picks)
        model.gridFilter = .likelyRejects
        #expect(model.restoredGridFilter == .all)
    }

    // MARK: Deciding on a tile

    @Test func whatAHoldOffersFollowsTheCard() async {
        let (model, _) = await open(day())
        #expect(model.gridChoices(forStackAt: 0) == [.keep, .reject])
        #expect(model.gridChoices(forStackAt: 1) == [.choose, .reject])
        #expect(model.gridChoices(forStackAt: 2) == [.keep, .choose, .reject])
        #expect(model.gridChoices(forStackAt: 4) == [.reject])                // already kept on the phone
        #expect(model.gridChoices(forStackAt: 9) == [])
    }

    @Test func keepingATileDecidesItWithoutMovingTheCard() async throws {
        let (model, rig) = await open(day())
        model.jump(toStackAt: 0)
        model.decideInGrid(.keep, stackAt: 3)
        #expect(model.cursor == 0 && model.screen == .cards)
        #expect(model.stackVerdict(at: 3) == .keep)
        #expect(model.toast?.text == "Kept DSC00030" && model.toast?.offersUndo == true)
        #expect(model.gridCounts().unflagged == 3 && model.gridCounts().picks == 2)
        await rig.settle()
        #expect(rig.server.calls("/m/api/decide").count == 1)
    }

    @Test func rejectingABurstTileRejectsAllAndUndoPutsItBack() async {
        let (model, _) = await open(day())
        model.decideInGrid(.reject, stackAt: 1)
        #expect(model.cursor == 0)
        #expect(model.stackVerdict(at: 1) == .reject)
        #expect(model.toast?.text == "Rejected all 3")
        model.undo()
        #expect(model.stackVerdict(at: 1) == nil && model.cursor == 0 && model.screen == .cards)
    }

    @Test func aMergeTileKeepsItsMergeAndSaysWhatTheCardWould() async {
        let (model, _) = await open(day())
        let before = model.card?.stack.id
        model.decideInGrid(.keep, stackAt: 2)
        #expect(model.stackVerdict(at: 2) == .keep && model.card?.stack.id == before)
        #expect(model.toast?.text.isEmpty == false)
    }

    @Test func aLightroomFlagIsMentionedJustAsOnTheCard() async {
        let (model, _) = await open(cullDay([
            cullStack(0, .burst, [cullFrame(1), cullFrame(2, lr: lrByYou(pick: 1)), cullFrame(3, lr: lrByYou(pick: 1))]),
            cullStack(1, .single, [cullFrame(4)]),
        ]))
        model.decideInGrid(.reject, stackAt: 0)
        #expect(model.toast?.text == "Rejected all 3 · Lightroom keeps your own flag on 2 of them")
    }

    @Test func chooseOpensThePickerOnThatStack() async {
        let (model, _) = await open(day())
        model.decideInGrid(.choose, stackAt: 1)
        #expect(model.screen == .picker && model.cursor == 1 && model.picker != nil)
        #expect(model.gridAnchorStackID == 1)
    }

    @Test func aBurstCannotBeKeptFromTheGridInOneTap() async {
        let (model, _) = await open(day())
        model.decideInGrid(.keep, stackAt: 1)
        #expect(model.stackVerdict(at: 1) == nil && model.toast == nil)
    }
}
