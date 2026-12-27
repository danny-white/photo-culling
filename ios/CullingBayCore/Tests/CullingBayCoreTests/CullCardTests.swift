import Foundation
import Testing
@testable import CullingBayCore

/// The data behind the card and the review: `vCull` and `vSummary`.
@MainActor
@Suite("Cull: card and summary")
struct CullCardTests {
    private func open(_ day: CullDay) async -> CullSessionModel {
        let rig = CullRig(day: day)
        let model = rig.session()
        await model.load()
        return model
    }

    private func burst(_ id: Int, count: Int = 3, kind: StackKind = .burst, lead: Int? = nil) -> Stack {
        cullStack(id, kind, (0..<count).map { cullFrame(id * 100 + $0, file: "B\(id * 100 + $0).ARW") }, lead: lead)
    }

    // MARK: Card

    @Test func aSingleWithAJpegPartnerShowsItsChipAndBadges() async throws {
        let day = cullDay([
            cullStack(0, .single, [cullFrame(100, file: "S100.ARW", badges: ["Blown"], partners: ["S100.JPG", "S100.heic"])]),
            cullStack(1, .single, [cullFrame(101)]),
        ])
        let card = try #require(await open(day).card)
        #expect(card.chip == .partners("RAW + JPG + HEIC"))
        #expect(card.chip?.text == "RAW + JPG + HEIC")
        #expect(card.badges == [CullBadge(text: "Blown", style: .measured)])
        #expect(card.fileLine == "S100.ARW + S100.JPG + S100.heic · 1/2")
        #expect(!card.isBurst && !card.suggestsKeepAll && card.strip.isEmpty)
        #expect(card.statusLine == nil && card.stars == 0)
        #expect(card.pressed == CullPressed(reject: false, keepAll: false, keep: false))
        let plain = try #require(await open(cullDay([cullStack(0, .single, [cullFrame(1)])])).card)
        #expect(plain.chip == nil && plain.badges.isEmpty)
    }

    @Test func aPanoramaAndABracketSuggestKeepAllUntilDecided() async throws {
        let model = await open(cullDay([burst(0, kind: .pano), burst(1, kind: .bracket), burst(2)]))
        var card = try #require(model.card)
        #expect(card.badges == [CullBadge(text: "Looks like a panorama", style: .hint)])
        #expect(card.suggestsKeepAll)
        model.keepAll()
        card = try #require(model.card)
        #expect(card.badges == [CullBadge(text: "Looks like a bracket", style: .hint)])
        #expect(card.suggestsKeepAll)
        model.go(-1)
        card = try #require(model.card)
        #expect(!card.suggestsKeepAll)                                      // decided now
        #expect(card.statusLine?.text == "Kept all 3 · panorama")
        #expect(try #require(model.card).keepAllLabel == "Keep all 3")
    }

    @Test func aBurstShowsItsChipSharpestBadgeAndStrip() async throws {
        let model = await open(cullDay([
            cullStack(0, .burst, (0..<8).map { cullFrame(10 + $0, badges: $0 == 2 ? ["Softer"] : []) }, lead: 12),
        ]))
        let card = try #require(model.card)
        #expect(card.isBurst && card.chip == .burst(count: 8) && card.chip?.text == "8")
        #expect(card.frame.id == 12)
        #expect(card.badges == [CullBadge(text: "Sharpest", style: .hint), CullBadge(text: "Softer", style: .measured)])
        #expect(card.strip.map(\.frame.id) == Array(10...17))           // all of them, not six
        #expect(card.strip.filter(\.isViewed).map(\.frame.id) == [12])
        #expect(card.strip.allSatisfy { $0.mark == .clear })
        #expect(card.stars == 0)                                            // a burst has no star row
    }

    @Test func theStripMarksWhatWasDecidedAndTheCardShowsTheKeptFrame() async throws {
        let model = await open(cullDay([
            cullStack(0, .burst, [
                cullFrame(1), cullFrame(2, decision: draft(.pick, stars: 4)), cullFrame(3, decision: draft(.reject)),
            ], lead: 1),
            cullStack(1, .single, [cullFrame(9)]),
        ]))
        model.go(-1)
        let card = try #require(model.card)
        #expect(card.frame.id == 2)
        #expect(card.badges.isEmpty)                                         // not the sharpest any more
        #expect(card.strip.map(\.mark) == [.clear, .pick, .reject])
    }

    @Test func draftDisagreementsShowTheProtectedLightroomFlag() async throws {
        let model = await open(cullDay([
            cullStack(0, .single, [cullFrame(1, lr: lrByYou(pick: -1), decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(2)]),
        ]))
        model.go(-1)
        #expect(try #require(model.card).badges == [CullBadge(text: "Rejected in LR", style: .lightroom)])
        // a stack decided in Lightroom only already says so on the photo: no badge
        let only = await open(cullDay([cullStack(0, .single, [cullFrame(3, lr: lrByYou(pick: 1))]), cullStack(1, .single, [cullFrame(4)])]))
        only.go(-1)
        let card = try #require(only.card)
        #expect(card.badges.isEmpty && card.statusLine?.text == "Kept · LR")
    }

    @Test func thePressedButtonShowsWhereTheDecisionWasMade() async throws {
        let model = await open(cullDay([
            cullStack(0, .single, [cullFrame(1)]), cullStack(1, .single, [cullFrame(2)]),
            cullStack(2, .single, [cullFrame(3)]), burst(3), burst(4), burst(5),
            cullStack(6, .single, [cullFrame(7)]),
        ]))
        model.keep()                                                          // 0 kept
        model.keep(stars: 5)                                                  // 1 hero
        model.reject()                                                        // 2 rejected
        model.keepAll()                                                       // 3 kept all
        model.keep()                                                          // 4 one kept
        model.reject()                                                        // 5 rejected all
        func pressed(_ index: Int) throws -> CullPressed {
            model.go(index - model.cursor)
            return try #require(model.card).pressed
        }
        #expect(try pressed(0) == CullPressed(reject: false, keepAll: false, keep: true))
        #expect(try pressed(1) == CullPressed(reject: false, keepAll: false, keep: true))    // Keep, for a hero too
        #expect(try pressed(2) == CullPressed(reject: true, keepAll: false, keep: false))
        #expect(try pressed(3) == CullPressed(reject: false, keepAll: true, keep: false))
        #expect(try pressed(4) == CullPressed(reject: false, keepAll: false, keep: true))    // Choose
        #expect(try pressed(5) == CullPressed(reject: true, keepAll: false, keep: false))
        #expect(try pressed(6) == CullPressed(reject: false, keepAll: false, keep: false))   // still open
    }

    @Test func aBurstKeptInLightroomPressesChooseNotKeepAll() async throws {
        let model = await open(cullDay([
            cullStack(0, .burst, [cullFrame(1, lr: lrByYou(pick: 1)), cullFrame(2)]), cullStack(1, .single, [cullFrame(3)]),
        ]))
        model.go(-1)
        #expect(try #require(model.card).pressed == CullPressed(reject: false, keepAll: false, keep: true))
    }

    @Test func theStarRowShowsTheKeptRating() async throws {
        let model = await open(cullDay([
            cullStack(0, .single, [cullFrame(1)]), cullStack(1, .single, [cullFrame(2)]), cullStack(2, .single, [cullFrame(3)]),
        ]))
        model.keep(stars: 3)
        model.reject()
        model.go(-2)
        #expect(try #require(model.card).stars == 3)
        model.go(1)
        #expect(try #require(model.card).stars == 0)                        // rejected
    }

    @Test func stacksToGoCountsAndPluralises() async {
        let model = await open(cullDay((0..<3).map { cullStack($0, .single, [cullFrame(10 + $0)]) }))
        #expect(model.toGoText == "3 stacks to go")
        model.keep()
        #expect(model.toGoText == "2 stacks to go" && model.stacksLeft == 2)
        model.keep()
        #expect(model.toGoText == "1 stack to go")
        model.keep()
        #expect(model.toGoText == "0 stacks to go")
    }

    @Test func theProgressFractionIsTheShareOfStacksDecided() async {
        let model = await open(cullDay((0..<4).map { cullStack($0, .single, [cullFrame(10 + $0)]) }))
        #expect(model.progressFraction == 0)
        model.keep()
        #expect(model.progressFraction == 0.25)
        #expect(await open(cullDay([])).progressFraction == 0)
    }

    @Test func theBudgetBarCountsKeptStacksAndTurnsAmber() async throws {
        let model = await open(cullDay((0..<4).map { cullStack($0, .single, [cullFrame(10 + $0)]) }, budget: 2))
        var bar = try #require(model.budgetBar)
        #expect(bar.text == "Kept 0 of 2" && bar.fraction == 0 && !bar.isOver)
        #expect(bar.detail == "10 stacks an hour of shooting (0.5 h)")
        model.keep(); model.keep()
        bar = try #require(model.budgetBar)
        #expect(bar.text == "Kept 2 of 2" && bar.fraction == 1 && !bar.isOver)
        model.keep()
        bar = try #require(model.budgetBar)
        #expect(bar.text == "Kept 3 · 1 over 2" && bar.fraction == 1 && bar.isOver)
        #expect(await open(cullDay([cullStack(0, .single, [cullFrame(1)])], budget: 0)).budgetBar == nil)
    }

    @Test func theTitleIsTheBritishDate() async {
        #expect(await open(cullDay([cullStack(0, .single, [cullFrame(1)])])).title == "Thu, 1 Oct 2026")
        #expect(await open(cullDay([cullStack(0, .single, [cullFrame(1)])], date: nil)).title == "2026-10-01")
    }

    // MARK: Summary

    /// Eight stacks that put one frame in each of the review's groups.
    private func reviewDay(budget: Int = 2) -> CullDay {
        cullDay([
            cullStack(0, .single, [cullFrame(100, decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(101, decision: draft(.pick, stars: 5, state: .queued))]),
            cullStack(2, .burst, [
                cullFrame(110, decision: draft(.reject, note: "Burst reject · kept B111", state: .landed)),
                cullFrame(111, decision: draft(.pick, state: .landed)),
            ]),
            cullStack(3, .single, [cullFrame(120, decision: draft(.reject))]),
            cullStack(4, .single, [cullFrame(130, lr: lrByYou(pick: 1))]),
            cullStack(5, .single, [cullFrame(140)]),
            cullStack(6, .single, [cullFrame(150, lr: lrByYou(pick: -1), decision: draft(.pick, state: .conflict))]),
            cullStack(7, .single, [cullFrame(160, decision: draft(.reject, state: .missing))]),
        ], budget: budget, summary: "Dune walk\nand sunset")
    }

    @Test func theSummaryCountsFramesByWhatBecameOfThem() async {
        let summary = await open(reviewDay()).summary
        #expect(summary.kept == 3)            // 100, 111 and 130 from Lightroom
        #expect(summary.hero == 1)
        #expect(summary.rejected == 4)        // 110, 120, 150 (Lightroom won), 160
        #expect(summary.unflagged == 1)       // 140; 130 was culled in Lightroom, so it is not "unflagged"
        #expect(summary.subtitle == "Rejects so far")           // 140 is still open
        #expect(summary.daySummary == "Dune walk\nand sunset")
    }

    @Test func mixedReviewCountsEachFrameOnceAndShowsTheActualLightroomPick() async throws {
        let model = await open(cullDay([
            cullStack(0, .burst, [
                cullFrame(1, lr: lrByYou(pick: -1)), cullFrame(2, lr: lrByYou(pick: 1)), cullFrame(3),
            ], lead: 1),
            cullStack(1, .single, [cullFrame(4, lr: lrByYou(rating: 5))]),
            cullStack(2, .single, [cullFrame(5, lr: lrByYou(pick: 1), decision: draft(.pick))]),
            cullStack(3, .single, [cullFrame(6, lr: lrByYou(pick: -1))]),
        ]))
        let summary = model.summary
        #expect(summary.isFinished && summary.kept == 2 && summary.hero == 1)
        #expect(summary.rejected == 2 && summary.unflagged == 1)
        #expect(summary.keptStacks.map(\.frame.id) == [2, 4, 5])
        #expect(summary.rejectsFromBursts.map(\.id) == [1])
        #expect(summary.rejectsOutright.map(\.id) == [6])
        #expect(summary.unsent == 1 && model.decisions.count == 1)
        #expect(model.gridItems(filter: .picks).first?.frame.id == 2)
        #expect(model.stackVerdict(at: 1) == .hero)
        model.rescue(frameID: 6)
        #expect(model.decisions[6] == nil)
        model.open(stackAt: 0)
        let card = try #require(model.card)
        #expect(card.frame.id == 2 && card.statusLine?.text == "Kept 1 of 3 · LR")
        #expect(card.strip.map(\.mark) == [.reject, .pick, .clear])
    }

    @Test func theSummaryShowsWhereTheDecisionsHaveGotTo() async {
        let summary = await open(reviewDay()).summary
        #expect(summary.unsent == 3 && summary.missing == 1)    // 100, 120 draft; 160 missing
        #expect(summary.queued == 1 && summary.landed == 2 && summary.conflicts == 1)
        #expect(summary.lightroomLines == [
            "2 in Lightroom", "1 waiting for the next Sync AI Cull Data",
            "1 not found in the last sync, will go again",
        ])
        #expect(summary.sendLabel == "Send 3 to Lightroom" && summary.canSend)
    }

    @Test func lightroomDecisionsHaveNoPhoneReceipts() async {
        let day = cullDay([
            cullStack(0, .single, [cullFrame(1, lr: lrByYou(pick: 1))]), cullStack(1, .single, [cullFrame(2, lr: lrByYou(pick: -1))]),
        ])
        let summary = await open(day).summary
        #expect(summary.lightroomLines.isEmpty)
        #expect(summary.subtitle == "Day finished")
        #expect(!summary.canSend && summary.sendLabel == "In Lightroom")
    }

    @Test func yourLightroomFlagWonListsTheFramesWithTheirLabels() async {
        let summary = await open(reviewDay()).summary
        #expect(summary.won.map(\.frame.id) == [150])
        #expect(summary.won.map(\.label) == ["Rejected in LR"])
        #expect(summary.wonNote == "The phone said otherwise, but you had flagged this in Lightroom yourself, so Lightroom kept your flag. Change it there if the phone was right.")
        let two = cullDay([
            cullStack(0, .single, [cullFrame(1, lr: lrByYou(pick: 1), decision: draft(.reject, state: .conflict))]),
            cullStack(1, .single, [cullFrame(2, lr: lrByYou(pick: -1), decision: draft(.pick, state: .conflict))]),
        ])
        let both = await open(two).summary
        #expect(both.won.map(\.label) == ["Picked in LR", "Rejected in LR"])
        #expect(both.wonNote?.contains("flagged these in Lightroom yourself") == true)
        #expect(both.rejectsOutright.isEmpty)                       // a conflict is not in the reject lists
        #expect(await open(cullDay([cullStack(0, .single, [cullFrame(1)])])).summary.wonNote == nil)
    }

    @Test func keptStacksListTheFrameKeptWithALabel() async {
        let summary = await open(reviewDay()).summary
        // 0 single keep, 1 hero, 2 a burst with 111 of 2 kept, 4 picked in Lightroom; 6 lost to
        // your Lightroom reject, so it is not kept.
        #expect(summary.keptStacks.map(\.stackIndex) == [0, 1, 2, 4])
        #expect(summary.keptStacks.map(\.frame.id) == [100, 101, 111, 130])
        #expect(summary.keptStacks.map(\.label) == [nil, "Hero", "1 of 2", nil])
    }

    @Test func aReviewThumbnailOpensItsStacksCard() async {
        let session = await open(reviewDay())
        #expect(session.stackIndex(of: 111) == 2)
        #expect(session.stackIndex(of: 999) == nil)
        session.open(stackAt: 4)
        #expect(session.screen == .cards && session.cursor == 4)
        session.open(stackAt: 99)                                   // out of range: stays put
        #expect(session.cursor == 4)
    }

    @Test func tappingASubFrameOnReviewOpensPickerFocusedOnThatFrameAndReturnsToReview() async throws {
        let session = await open(reviewDay())
        // Stack 2 is burst [110 (rejected), 111 (kept)]; shown frame is 111.
        session.open(stackAt: 2, frameID: 110)
        #expect(session.screen == .picker && session.cursor == 2 && session.pickerReturnsToReview)
        #expect(try #require(session.picker).viewed.id == 110)
        session.closePicker()
        #expect(session.screen == .summary && !session.pickerReturnsToReview && session.reviewFrameID == 110)

        // Tapping the shown frame itself still opens the card.
        session.open(stackAt: 2, frameID: 111)
        #expect(session.screen == .cards && session.picker == nil && !session.pickerReturnsToReview)
    }

    @Test func gridFiltersCountsAndJumpWorkAcrossTheDay() async throws {
        let session = await open(reviewDay())
        let counts = session.gridCounts()
        #expect(counts.all == 8)
        #expect(counts.picks == 4)
        #expect(counts.rejects == 3)
        #expect(counts.unflagged == 1)
        #expect(session.gridItems(filter: .unflagged).map(\.stackIndex) == [5])
        #expect(session.gridItems(filter: .rejects).map(\.stackIndex) == [3, 6, 7])

        session.jump(toStackAt: 2)
        #expect(session.screen == .cards && session.cursor == 2)
        #expect(session.shownFrame(at: 2)?.id == 111)
        #expect(session.stackVerdict(at: 3) == .reject)

        session.openReview()
        #expect(session.screen == .summary)
    }

    @Test func unflaggedFramesAreTheOnesTheTileCounts() async {
        let summary = await open(reviewDay()).summary
        #expect(summary.unflaggedFrames.map(\.id) == [140] && !summary.isFinished)
        #expect(summary.unflaggedFrames.map(\.label) == [nil])
        // Untagged on the phone (`clear`) counts as undecided too.
        let untagged = await open(cullDay([
            cullStack(0, .burst, [cullFrame(1, decision: draft(.pick)), cullFrame(2, decision: draft(.clear))]),
        ])).summary
        #expect(untagged.unflaggedFrames.map(\.id) == [2] && untagged.unflagged == 1)
        let decided = await open(cullDay([cullStack(0, .single, [cullFrame(1, decision: draft(.pick))])])).summary
        #expect(decided.unflaggedFrames.isEmpty && decided.unflagged == 0)
    }

    /// 1 October 2026: the RAWs were kept in October, the merges were made in December.
    @Test func aMergeMadeAfterItsRAWsWereKeptIsUnflaggedOnAFinishedDay() async {
        func stack(_ id: Int, merge: Int, raw: Int, kind: String, lr: LightroomState? = nil) -> Stack {
            Stack(
                id: id, kind: .bracket, lead: merge,
                frames: [
                    Frame(id: merge, file: "M\(merge).dng", lr: lr, isMerged: true),
                    cullFrame(raw, decision: draft(.pick, state: .landed)),
                ],
                merged: CullMerged(id: merge, file: "M\(merge).dng", kind: kind, staged: false, status: "ok", sourceCount: 1))
        }
        let summary = await open(cullDay([
            stack(0, merge: 90, raw: 1, kind: "hdr", lr: lrByYou(pick: 1)),
            stack(1, merge: 91, raw: 2, kind: "hdr"), stack(2, merge: 92, raw: 3, kind: "pano"),
        ])).summary
        #expect(summary.isFinished && summary.subtitle == "Day finished")
        #expect(summary.unflagged == 2 && summary.unflaggedFrames.map(\.id) == [91, 92])
        #expect(summary.unflaggedFrames.map(\.label) == ["HDR", "Pano"])
    }

    @Test func backFromACardOpenedOnTheReviewReturnsToTheReview() async {
        let session = await open(cullDay([
            cullStack(0, .single, [cullFrame(1, decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(2, decision: draft(.reject))]),
            cullStack(2, .single, [cullFrame(3, decision: draft(.pick))]),
        ]))
        #expect(session.screen == .summary && !session.openedFromReview)
        session.open(stackAt: 1, frameID: 2)
        #expect(session.screen == .cards && session.openedFromReview)
        session.go(-1)                                              // looking at others keeps the way back
        #expect(session.cursor == 0 && session.openedFromReview)
        session.backToReview()
        #expect(session.screen == .summary && session.reviewFrameID == 2)

        // Changing the decision goes to the review itself, and Undo from there back to the card.
        session.open(stackAt: 1, frameID: 2)
        session.keep()
        #expect(session.screen == .summary)
        session.undo()
        #expect(session.screen == .cards && session.openedFromReview)
        session.backToReview()

        // The review's own Cards button is ordinary culling: Back from there is Days.
        session.backToCards()
        #expect(session.screen == .cards && !session.openedFromReview && session.reviewFrameID == nil)
        session.backToReview()
        #expect(session.screen == .cards)
    }

    @Test func aDayOpenedOnItsCardsGoesBackToTheDays() async {
        let session = await open(cullDay([cullStack(0, .single, [cullFrame(1)])]))
        #expect(session.screen == .cards && !session.openedFromReview)
    }

    @Test func rejectsAreSplitByWhetherABurstKeepLeftANote() async {
        let summary = await open(reviewDay()).summary
        #expect(summary.rejectsFromBursts.map(\.id) == [110])
        #expect(summary.rejectsOutright.map(\.id) == [120, 160])
    }

    @Test func theBudgetNoteSaysHowFarOverOrHowMuchIsLeft() async {
        let over = await open(reviewDay(budget: 2)).summary       // four kept stacks, since the Lightroom reject won on 150
        #expect(over.overBudget == 2)
        #expect(over.budgetHeading == "Kept stacks · 4 of 2")
        #expect(over.budgetNote == "2 over this shoot’s goal of 2 (10 stacks an hour of shooting).")
        #expect(over.budgetDropHint == "Tap a stack to drop it.")
        let within = await open(reviewDay(budget: 9)).summary
        #expect(within.overBudget == 0 && within.budgetHeading == nil && within.budgetDropHint == nil)
        #expect(within.budgetNote == "Kept 4 of this shoot’s goal of 9.")
        #expect(await open(reviewDay(budget: 0)).summary.budgetNote == nil)
    }

    /// `day` with the goal the server gives and what set it.
    private func goal(_ day: CullDay, _ stacks: Int, basis: String?) -> CullDay {
        CullDay(
            day: day.day, folder: day.folder, date: day.date, summary: day.summary,
            budget: Budget(stacks: stacks, perHour: 10, hours: 1.2, basis: basis), stacks: day.stacks,
            progress: day.progress)
    }

    @Test func theGoalSaysWhatItIsBasedOn() async throws {
        let over = await open(goal(reviewDay(), 2, basis: "a third of 6 stacks")).summary
        #expect(over.budgetNote == "2 over this shoot’s goal of 2 (a third of 6 stacks).")
        let within = await open(goal(reviewDay(), 11, basis: "a third of 33 stacks")).summary
        #expect(within.budgetNote == "Kept 4 of this shoot’s goal of 11 (a third of 33 stacks).")

        let cards = await open(goal(cullDay((0..<4).map { cullStack($0, .single, [cullFrame(10 + $0)]) }), 11,
                                    basis: "a third of 33 stacks"))
        let bar = try #require(cards.budgetBar)
        #expect(bar.text == "Kept 0 of 11")
        #expect(bar.detail == "Goal 11: a third of 33 stacks")
        #expect(bar.explanation == "Goal 11: a third of 33 stacks. A pano or bracket counts as one.")
        let hourly = await open(goal(cullDay([cullStack(0, .single, [cullFrame(1)])]), 23,
                                     basis: "10 an hour for 2.2 h of shooting"))
        #expect(hourly.budgetBar?.detail == "Goal 23: 10 an hour for 2.2 h of shooting")
    }

    @Test func withoutABasisTheGoalKeepsTodaysWords() async throws {
        for basis in [nil, ""] as [String?] {
            let cards = await open(goal(cullDay((0..<4).map { cullStack($0, .single, [cullFrame(10 + $0)]) }), 5,
                                        basis: basis))
            let bar = try #require(cards.budgetBar)
            #expect(bar.detail == "10 stacks an hour of shooting (1.2 h)")
            #expect(bar.explanation == "Goal 5: 10 stacks an hour of shooting (1.2 h). A pano or bracket counts as one.")
            #expect(await open(goal(reviewDay(), 9, basis: basis)).summary.budgetNote == "Kept 4 of this shoot’s goal of 9.")
        }
    }

    @Test func aTapOnTheGoalShowsItsBasisAndChangesNothing() async throws {
        let rig = CullRig(day: goal(cullDay((0..<4).map { cullStack($0, .single, [cullFrame(10 + $0)]) }), 11,
                                    basis: "a third of 33 stacks"))
        let model = rig.session()
        await model.load()
        let before = (model.cursor, model.decisions, model.screen, model.card)
        model.explainGoal()
        #expect(model.toast?.text == "Goal 11: a third of 33 stacks. A pano or bracket counts as one.")
        #expect(model.toast?.offersUndo == false)
        #expect(model.cursor == before.0 && model.decisions == before.1 && model.screen == before.2 && model.card == before.3)
        #expect(rig.queue.pending == 0)
        #expect(rig.server.allCalls.filter { $0.method != "GET" }.isEmpty)
    }

    @Test func theSendLabelFollowsTheDecisionsStates() async {
        func label(_ states: [DecisionState]) async -> (String, Bool) {
            let stacks = states.enumerated().map { i, state in
                cullStack(i, .single, [cullFrame(10 + i, decision: draft(.pick, state: state))])
            }
            let summary = await open(cullDay(stacks)).summary
            return (summary.sendLabel, summary.canSend)
        }
        #expect(await label([.draft, .queued, .landed]) == ("Send 1 to Lightroom", true))
        #expect(await label([.missing, .missing]) == ("Send 2 to Lightroom", true))
        #expect(await label([.queued, .landed]) == ("Waiting for Lightroom", false))
        #expect(await label([.landed, .conflict]) == ("In Lightroom", false))
        #expect(await label([.conflict]) == ("Send to Lightroom", false))
        #expect(await label([]) == ("Send to Lightroom", false))
    }
}

/// The strip of the same scene under a single or merged card, the burst strip, and Keep this.
@MainActor
@Suite("Cull: scene strip and Keep this")
struct CullSceneStripTests {
    private func scened(_ id: Int, scene: Int?, _ frames: [Frame]? = nil, kind: StackKind = .single) -> Stack {
        let frames = frames ?? [cullFrame(id + 100, file: "S\(id).ARW")]
        return Stack(id: id, kind: kind, lead: frames[0].id, frames: frames, scene: scene)
    }

    private func open(_ stacks: [Stack]) async -> (CullSessionModel, CullRig) {
        let rig = CullRig(day: cullDay(stacks))
        let model = rig.session()
        await model.load()
        return (model, rig)
    }

    @Test func aSingleCardShowsItsScenesStacksInShotOrderWithVerdicts() async throws {
        let (model, _) = await open([
            scened(0, scene: 1), scened(1, scene: 2), scened(2, scene: 2), scened(3, scene: 2), scened(4, scene: 3),
        ])
        model.look(at: 2)
        model.keep()                                                        // 2 kept, the card moves to 3
        model.look(at: 1)
        model.reject()                                                      // 1 rejected
        model.look(at: 3)
        let scene = try #require(model.card).scene
        #expect(scene.map(\.stackIndex) == [1, 2, 3])
        #expect(scene.map(\.verdict) == [.reject, .keep, nil])
        #expect(scene.map(\.isCurrent) == [false, false, true])
        #expect(scene.map(\.verdictText) == ["Rejected", "Kept", "Not decided"])
        #expect(scene[1].label == "S2.ARW · Kept")
    }

    @Test func lightroomsVerdictsShowWithTheirOrigin() async throws {
        let (model, _) = await open([
            scened(0, scene: 1, [cullFrame(1, file: "L1.ARW", lr: lrByYou(pick: 1))]),
            scened(1, scene: 1, [cullFrame(2, file: "L2.ARW", lr: lrByYou(pick: -1))]),
            scened(2, scene: 1),
        ])
        model.look(at: 2)
        let scene = try #require(model.card).scene
        #expect(scene.map(\.verdictText) == ["Kept · LR", "Rejected · LR", "Not decided"])
    }

    @Test func aPhotoAloneInItsSceneShowsTheStacksEitherSide() async throws {
        let stacks = (0..<9).map { scened($0, scene: $0) }
        let (model, _) = await open(stacks)
        #expect(try #require(model.card).scene.map(\.stackIndex) == [0, 1, 2, 3])     // the day's start
        model.look(at: 4)
        #expect(try #require(model.card).scene.map(\.stackIndex) == [1, 2, 3, 4, 5, 6, 7])
        let nilScene = await open((0..<5).map { scened($0, scene: nil) })
        nilScene.0.look(at: 2)
        #expect(try #require(nilScene.0.card).scene.map(\.stackIndex) == [0, 1, 2, 3, 4])
    }

    @Test func aMergedCardShowsTheSceneAndABurstKeepsItsFrames() async throws {
        let merged = CullMerged(
            id: 9, file: "H-HDR.dng", kind: "hdr", staged: true, status: "ok", sourceCount: 2)
        let hdr = Stack(
            id: 1, kind: .single, lead: 9,
            frames: [Frame(id: 9, file: "H-HDR.dng", isMerged: true), cullFrame(10), cullFrame(11)], merged: merged, scene: 5)
        let burst = scened(2, scene: 5, (0..<3).map { cullFrame(30 + $0) }, kind: .burst)
        let (model, _) = await open([scened(0, scene: 5), hdr, burst])
        model.look(at: 1)
        var card = try #require(model.card)
        #expect(card.scene.map(\.stackIndex) == [0, 1, 2] && card.strip.isEmpty)
        #expect(card.scene[1].frame.id == 9)
        model.look(at: 2)
        card = try #require(model.card)
        #expect(card.scene.isEmpty && card.strip.count == 3)
    }

    @Test func lookingAtTheStripDecidesAndMovesNothing() async throws {
        let (model, rig) = await open((0..<4).map { scened($0, scene: 1) })
        model.look(at: 1)
        let before = (model.decisions, model.cursor, model.canUndo, model.screen)
        _ = model.card?.scene
        _ = model.card?.scene.map(\.label)
        await rig.settle()
        #expect(model.decisions == before.0 && model.cursor == before.1 && model.canUndo == before.2 && model.screen == before.3)
        #expect(rig.server.calls("/m/api/decide").isEmpty)
        model.jump(toStackAt: try #require(model.card?.scene.first?.stackIndex))    // a tap goes there
        #expect(model.cursor == 0 && model.screen == .cards)
    }

    // MARK: Burst: Keep this

    private func burstDay(count: Int = 8) -> [Stack] {
        [scened(0, scene: 1, (0..<count).map { cullFrame(10 + $0, file: "B\(10 + $0).ARW") }, kind: .burst), scened(1, scene: 2)]
    }

    @Test func aTapOnAFrameShowsItAndDecidesNothing() async throws {
        let (model, rig) = await open(burstDay())
        var card = try #require(model.card)
        #expect(card.frame.id == 10 && card.keepLabel == "Keep this")
        model.showFrame(id: 17)                                             // past the sixth
        card = try #require(model.card)
        #expect(card.frame.id == 17 && card.strip.filter(\.isViewed).map(\.frame.id) == [17])
        #expect(card.fileLine.hasPrefix("B17.ARW"))
        await rig.settle()
        #expect(model.decisions.isEmpty && !model.canUndo && rig.server.calls("/m/api/decide").isEmpty)
        model.showFrame(id: 999)                                            // not in the stack
        #expect(try #require(model.card).frame.id == 17)
        model.go(1)
        model.go(-1)
        #expect(try #require(model.card).frame.id == 10)                    // the card opens as it did
    }

    @Test func keepThisOnTheFirstFrameIsWhatChooseTickKeepOneIs() async throws {
        let (a, rigA) = await open(burstDay())
        a.keep()
        let (b, rigB) = await open(burstDay())
        b.openPicker()
        let picker = try #require(b.picker)
        picker.tick()
        b.keepPicked()
        await rigA.settle(); await rigB.settle()
        #expect(a.decisions == b.decisions)
        #expect(a.decisions.filter { $0.value.flag == .pick }.keys.sorted() == [10])
        #expect(a.decisions.filter { $0.value.flag == .reject }.count == 7)
        #expect(a.cursor == 1)
        a.undo()                                                            // one Undo reverses it
        #expect(a.decisions.isEmpty && a.cursor == 0)
    }

    @Test func keepThisOnAnotherFrameKeepsThatOneAndRejectsTheRest() async throws {
        let (model, _) = await open(burstDay())
        model.showFrame(id: 16)
        #expect(try #require(model.card).pressed.keep == false)
        model.tapKeep()
        #expect(model.decisions.filter { $0.value.flag == .pick }.keys.sorted() == [16])
        #expect(model.decisions[10]?.flag == .reject && model.decisions[10]?.note == "Burst reject · kept B16")
        model.go(-1)
        let card = try #require(model.card)
        #expect(card.frame.id == 16 && card.pressed.keep && !card.pressed.choose)
        #expect(card.statusLine?.text == "Kept B16 · 7 others rejected")
        model.undo()
        #expect(model.decisions.isEmpty)
    }

    @Test func keepThisWithStarsAndPressedKeepThisUntags() async throws {
        let (model, _) = await open(burstDay())
        model.showFrame(id: 12)
        model.keep(stars: 4)
        #expect(model.decisions[12]?.stars == 4)
        model.go(-1)
        #expect(try #require(model.card).pressed.keep)
        model.tapKeep()                                                     // pressed: takes it back
        #expect(model.decisions.values.allSatisfy { $0.flag == .clear })
    }

    @Test func aCustomSelectionPressesChooseNotKeepThis() async throws {
        let (model, _) = await open(burstDay(count: 4))
        model.openPicker()
        let picker = try #require(model.picker)
        picker.tick(); picker.show(2); picker.tick()
        model.keepPicked()
        model.go(-1)
        let card = try #require(model.card)
        #expect(card.pressed.choose && !card.pressed.keep && !card.pressed.keepAll)
    }

    @Test func aBracketKeepsKeepAllAndChooseInTheStrip() async throws {
        let stacks = [scened(0, scene: 1, (0..<3).map { cullFrame(50 + $0) }, kind: .bracket), scened(1, scene: 2)]
        let (model, _) = await open(stacks)
        let card = try #require(model.card)
        #expect(card.choosesInStrip && card.keepAllLabel == "Keep all 3" && card.keepLabel == "Keep this")
        let (other, _) = await open(burstDay())
        #expect(try #require(other.card).choosesInStrip == false)
    }

    @Test func theFocusCheckKeepsTheFrameOnTheCardLikeTheCardDoes() async throws {
        let (model, _) = await open(burstDay())
        model.showFrame(id: 13)
        model.openFocus()
        #expect(model.focus?.frame.id == 13)
        model.keepFromFocus()
        #expect(model.decisions.filter { $0.value.flag == .pick }.keys.sorted() == [13])
        #expect(model.screen == .cards && model.cursor == 1)
    }

    @Test func theFocusCheckFromThePickerTicksTheFrameOnScreen() async throws {
        let (model, rig) = await open(burstDay(count: 4))
        model.openPicker()
        let picker = try #require(model.picker)
        picker.show(1)
        model.openFocus()
        #expect(model.focusIsTicked == false)
        model.tickFromFocus()
        #expect(model.focusIsTicked && picker.isTicked(11))
        model.focus?.step(2, from: nil)                                      // on to another frame
        #expect(model.focusIsTicked == false)
        model.tickFromFocus()
        model.tickFromFocus()
        model.tickFromFocus()
        #expect(model.focusIsTicked && picker.selected == [11, 13])
        model.closeFocus()
        #expect(model.screen == .picker && model.picker?.selected == [11, 13] && picker.viewIndex == 3)
        await rig.settle()
        #expect(model.decisions.isEmpty && rig.server.calls("/m/api/decide").isEmpty)    // nothing was decided
        model.tickFromFocus()                                                // not in focus: does nothing
        #expect(picker.selected == [11, 13])
    }

    @Test func keepAllFromThePickerKeepsEveryFrameInOneUndo() async throws {
        let (model, _) = await open(burstDay(count: 5))
        model.openPicker()
        model.keepAllFromPicker()
        #expect(model.decisions.filter { $0.value.flag == .pick }.count == 5 && model.cursor == 1)
        model.undo()
        #expect(model.decisions.isEmpty && model.cursor == 0)
    }
}
