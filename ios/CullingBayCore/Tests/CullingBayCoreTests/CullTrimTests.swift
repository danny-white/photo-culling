import Foundation
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Cull: review Trim")
struct CullTrimTests {
    /// Three kept stacks (the middle one picked in Lightroom, the last a three-frame burst) over a goal of 1.
    private func overDay() -> CullDay {
        cullDay([
            cullStack(0, .single, [cullFrame(100, decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(101, lr: lrByYou(pick: 1))]),
            cullStack(2, .burst, [
                cullFrame(102, decision: draft(.pick)), cullFrame(103, decision: draft(.pick)),
                cullFrame(104, decision: draft(.pick)),
            ]),
        ], budget: 1)
    }

    private func open(_ day: CullDay) async -> CullSessionModel {
        let model = CullRig(day: day).session()
        await model.load()
        return model
    }

    @Test func aTapOnAKeptPhotoOpensItAndDecidesNothing() async {
        let model = await open(overDay())
        #expect(model.screen == .summary && model.summary.overBudget == 2)
        #expect(model.summary.trimLabel == "2 over goal · Trim")
        model.open(stackAt: 2, frameID: 102)
        #expect(model.screen == .cards && model.cursor == 2 && model.openedFromReview)
        #expect(model.decisions[102]?.flag == .pick && !model.canUndo)
        model.backToReview()
        #expect(model.screen == .summary && model.reviewFrameID == 102 && !model.isTrimming)
    }

    @Test func trimDropsAStackAndASecondTapPutsItBack() async {
        let model = await open(overDay())
        model.startTrim()
        #expect(model.isTrimming)
        let before = model.trim
        #expect(before?.subtitle == "3 kept · 2 over goal")
        #expect(before?.droppable.map(\.kept.stackIndex) == [0, 2])
        #expect(before?.lightroomPicked.map(\.stackIndex) == [1])
        #expect(before?.lightroomNote != nil)

        model.trimTap(stackAt: 2)
        #expect([102, 103, 104].allSatisfy { model.decisions[$0]?.flag == .reject })
        #expect(model.screen == .summary && model.isTrimming)
        var now = model.trim
        #expect(now?.droppable.map(\.isDropped) == [false, true])
        #expect(now?.subtitle == "2 kept · 1 over goal")

        model.trimTap(stackAt: 2)
        #expect([102, 103, 104].allSatisfy { model.decisions[$0]?.flag == .pick })
        now = model.trim
        #expect(now?.droppable.map(\.isDropped) == [false, false])
        #expect(model.screen == .summary && model.isTrimming)
    }

    @Test func aStackPickedInLightroomCannotBeTappedAway() async {
        let model = await open(overDay())
        model.startTrim()
        model.trimTap(stackAt: 1)
        #expect(model.decisions[101] == nil && !model.canUndo)
        #expect(model.summary.keptStacks.contains { $0.stackIndex == 1 && $0.lightroomPicked })
    }

    @Test func tapsDoNothingOutsideTrimAndDoneLeavesDropsInPlace() async {
        let model = await open(overDay())
        model.trimTap(stackAt: 0)
        #expect(model.decisions[100]?.flag == .pick)
        model.startTrim()
        model.trimTap(stackAt: 0)
        model.endTrim()
        #expect(!model.isTrimming && model.trim == nil)
        #expect(model.decisions[100]?.flag == .reject)
    }

    @Test func aDayWithinItsGoalHasNoTrim() async {
        let model = await open(cullDay([cullStack(0, .single, [cullFrame(100, decision: draft(.pick))])], budget: 5))
        model.startTrim()
        #expect(!model.isTrimming && model.summary.trimLabel == nil)
    }

    @Test func undoOfTheToastAfterADropLeavesTheTileTappable() async {
        let model = await open(overDay())
        model.startTrim()
        model.trimTap(stackAt: 0)
        model.undo()
        #expect(model.trim?.droppable.map(\.isDropped) == [false, false])
        model.trimTap(stackAt: 0)
        #expect(model.decisions[100]?.flag == .reject)
    }
}

@MainActor
@Suite("Cull: the way on from the review")
struct CullReviewWayOnTests {
    private func open(_ day: CullDay) async -> CullSessionModel {
        let model = CullRig(day: day).session()
        await model.load()
        return model
    }

    /// Two decided stacks (one in Lightroom already, so nothing to send) and two open.
    private func partDay() -> CullDay {
        cullDay([
            cullStack(0, .single, [cullFrame(100, lr: lrByYou(pick: 1))]),
            cullStack(1, .single, [cullFrame(101)]),
            cullStack(2, .single, [cullFrame(102, lr: lrByYou(pick: 1))]),
            cullStack(3, .single, [cullFrame(103)]),
        ])
    }

    @Test func nothingToSendWithStacksLeftGoesToTheFirstOne() async {
        let model = await open(partDay())
        model.openReview()
        let summary = model.summary
        #expect(!summary.canSend && summary.openStacks == 2)
        #expect(summary.goToOpenLabel == "Go to the 2 left" && summary.statusText == nil)
        model.goToFirstOpen()
        #expect(model.screen == .cards && model.cursor == 1 && !model.openedFromReview)
    }

    @Test func somethingToSendKeepsSendAndStillOffersTheStacksLeft() async {
        let day = cullDay([
            cullStack(0, .single, [cullFrame(100, decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(101)]),
        ])
        let model = await open(day)
        model.openReview()
        let summary = model.summary
        #expect(summary.canSend && summary.sendLabel == "Send 1 to Lightroom")
        #expect(summary.goToOpenLabel == "Go to the 1 left")
    }

    @Test func aFinishedDayWithNothingToSendSaysSoAsText() async {
        let day = cullDay([cullStack(0, .single, [cullFrame(100, lr: lrByYou(pick: 1))])])
        let summary = await open(day).summary
        #expect(summary.goToOpenLabel == nil && !summary.canSend)
        #expect(summary.statusText == "This day is in Lightroom.")
    }
}
