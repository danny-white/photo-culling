import Foundation
import Testing
@testable import CullingBayCore

/// DAN-541 and DAN-542: new merges in the day list, what the card says about a merge's sources, the card that
/// asks Keep RAW, Use merge or Keep both, and the New merges grid.
@MainActor
@Suite("Cull: new merges")
struct CullNewMergesTests {
    // MARK: Day list

    private func meta(_ day: Day) async -> String? {
        let list = daysJSON([day])
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(client: CullingBayClient(baseURL: testBaseURL, transport: transport))
        await model.load()
        return model.inProgress.first?.meta
    }

    private func started(open: Int, merges: Int?, decided: Int = 10, lrDone: Int = 0, stacks: Int = 80) -> Day {
        Day(
            day: "2025/2025-10-06", folder: "2025-10-06", date: "2025-10-06", frames: 300, stacks: stacks, thumbs: [],
            lastTs: 1_700_000_000, places: [], gpsFrames: 0, decided: decided, sent: 0, landed: 0, conflicts: 0,
            lrDone: lrDone, finished: false, openStacks: decided > 0 ? open : nil, openMerges: merges)
    }

    @Test func theDayRowSaysNewMergesWhenThatIsWhatIsLeft() async {
        #expect(await meta(started(open: 22, merges: 22)) == "300 frames · 80 stacks · 22 new merges need a decision")
        #expect(await meta(started(open: 1, merges: 1)) == "300 frames · 80 stacks · 1 new merge needs a decision")
    }

    @Test func aMixGivesBothCounts() async {
        #expect(await meta(started(open: 25, merges: 22))
            == "300 frames · 80 stacks · 3 stacks and 22 new merges need a decision")
        #expect(await meta(started(open: 2, merges: 1)) == "300 frames · 80 stacks · 1 stack and 1 new merge need a decision")
    }

    @Test func anOlderServerOrADayWithoutMergesShowsTodaysText() async {
        #expect(await meta(started(open: 22, merges: nil)) == "300 frames · 80 stacks · 22 stacks need a decision")
        #expect(await meta(started(open: 1, merges: nil)) == "300 frames · 80 stacks · 1 stack needs a decision")
        #expect(await meta(started(open: 4, merges: 0)) == "300 frames · 80 stacks · 4 stacks need a decision")
    }

    @Test func aDayCulledOnlyInLightroomCountsItsMergesToo() async {
        let day = started(open: 0, merges: 22, decided: 0, lrDone: 58, stacks: 80)
        #expect(await meta(day) == "300 frames · 80 stacks · 22 new merges need a decision")
    }

    /// Merges that came after the day was finished; a finished day with none stays out of the way.
    @Test func aFinishedDayWithNewMergesIsBackInProgress() async throws {
        func finished(_ merges: Int?) -> Day {
            Day(
                day: "2025/2025-10-09", folder: "2025-10-09", date: "2025-10-09", frames: 300, stacks: 80, thumbs: [],
                lastTs: 1_700_000_000, places: [], gpsFrames: 0, decided: 200, sent: 200, landed: 200, conflicts: 0,
                lrDone: 0, finished: true, sentAt: "2026-10-10T00:00:00", openMerges: merges)
        }
        #expect(await meta(finished(2)) == "300 frames · 80 stacks · 2 new merges need a decision")
        #expect(await meta(finished(0)) == nil)
        #expect(await meta(finished(nil)) == nil)
        #expect(finished(0).isCullComplete && !finished(2).isCullComplete)
        #expect(finished(2).cullFraction == 1 - 2.0 / 80)
        let list = daysJSON([finished(2)])
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(client: CullingBayClient(baseURL: testBaseURL, transport: transport))
        await model.load()
        #expect(model.nearlyDone.map(\.id) == ["2025/2025-10-09"])
        #expect(model.inProgress.first?.tag?.text != "Synced")
    }

    @Test func theNextDayNamesNewMerges() async throws {
        let days = [started(open: 5, merges: 5)]
        let list = daysJSON(days)
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport),
            now: { Date(timeIntervalSince1970: 1_791_979_200) })
        await model.load()
        let next = try #require(model.nextDay(after: "x"))
        #expect(next.text == "Next: Mon, 6 Oct 2025 · 5 new merges left")
    }

    @Test func theNewFieldIsOptionalOnTheWire() throws {
        let day = started(open: 3, merges: 2)
        let data = try JSONEncoder().encode(day)
        #expect(try JSONDecoder().decode(Day.self, from: data).openMerges == 2)
        var json = try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        json.removeValue(forKey: "open_merges")
        let old = try JSONDecoder().decode(Day.self, from: JSONSerialization.data(withJSONObject: json))
        #expect(old.openMerges == nil && old.openStacks == 3)
    }

    // MARK: Cards

    /// Stack `id` is an HDR (id*100 is the DNG) of three sources (id*100+1...3).
    private func merge(_ id: Int, sources: [Frame]? = nil, dng: Frame? = nil) -> Stack {
        let base = id * 100
        let info = CullMerged(
            id: base, file: "M\(id)-HDR.dng", kind: "hdr", staged: false, status: "ok", sourceCount: 3)
        let frames = [dng ?? Frame(id: base, file: info.file, isMerged: true)]
            + (sources ?? (1...3).map { cullFrame(base + $0) })
        return Stack(id: id, kind: .bracket, lead: base, frames: frames, merged: info)
    }

    private func rejectedInLightroom(_ id: Int, count: Int = 3) -> Stack {
        merge(id, sources: (1...3).map { cullFrame(id * 100 + $0, lr: $0 <= count ? lrByYou(pick: -1) : nil) })
    }

    private func open(_ stacks: [Stack]) async -> (CullSessionModel, CullRig) {
        let rig = CullRig(day: cullDay(stacks))
        let session = rig.session()
        await session.load()
        return (session, rig)
    }

    @Test func theCardSaysWhatYouDidToTheSources() async throws {
        let (session, _) = await open([
            rejectedInLightroom(0), rejectedInLightroom(1, count: 2), merge(2),
            merge(3, sources: (1...3).map { cullFrame(300 + $0, decision: draft(.reject)) }),
            merge(4, sources: [cullFrame(401, lr: lrByYou(pick: -1)), cullFrame(402, decision: draft(.reject)), cullFrame(403)]),
        ])
        func line(_ i: Int) -> CullStatusLine? { session.jump(toStackAt: i); return session.card?.statusLine }
        #expect(line(0)?.text == "You rejected all 3 sources in Lightroom")
        #expect(line(0)?.verdict == .reject)
        #expect(line(1)?.text == "You rejected 2 of 3 sources in Lightroom")
        #expect(line(2) == nil)
        #expect(line(3)?.text == "You rejected all 3 sources in Culling Bay")
        #expect(line(4)?.text == "You rejected 2 of 3 sources")
    }

    @Test func aDecidedMergeSaysItsOwnDecisionNotTheSources() async throws {
        let (session, _) = await open([rejectedInLightroom(0)])
        session.keep()
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Kept HDR · 3 source RAWs saved")
    }

    // MARK: The RAW or the merge

    private func pickedRAW(_ id: Int = 0) -> Stack {
        merge(id, sources: [cullFrame(id * 100 + 1, lr: lrByYou(pick: 1)), cullFrame(id * 100 + 2), cullFrame(id * 100 + 3)])
    }

    @Test func aMergeBesideAPickedRAWIsOpenAndAsksTheQuestion() async throws {
        let (session, _) = await open([pickedRAW(), cullStack(1, .single, [cullFrame(900)])])
        #expect(session.stacksLeft == 2)
        let question = try #require(session.card?.rawOrMerge)
        #expect(question.raw.id == 1 && question.merge.id == 0)
        #expect(question.title == "You picked this RAW. An HDR of it has arrived since.")
        #expect(question.rawNote == "Picked in Lightroom" && question.mergeNote == "From 3 RAWs · not decided")
        #expect(session.card?.statusLine == nil)
        #expect(session.gridChoices(forStackAt: 0) == [.keepRaw, .useMerge, .keepBoth])
        #expect(session.gridChoices(forStackAt: 1) == [.keep, .reject])
    }

    @Test func aRatingInLightroomIsAPickToo() async throws {
        let stack = merge(0, sources: [cullFrame(1, lr: lrByYou(rating: 3)), cullFrame(2), cullFrame(3)])
        let (session, _) = await open([stack])
        #expect(session.card?.rawOrMerge?.rawNote == "Kept in Lightroom")
    }

    @Test func morePickedRAWsAreSaidSo() async throws {
        let stack = merge(0, sources: [cullFrame(1, lr: lrByYou(pick: 1)), cullFrame(2, lr: lrByYou(pick: 1)), cullFrame(3)])
        let (session, _) = await open([stack])
        #expect(session.card?.rawOrMerge?.title == "You picked 2 of its RAWs. An HDR of them has arrived since.")
    }

    private func changes(_ rig: CullRig) async throws -> [CullChange] {
        struct Body: Decodable { let changes: [CullChange] }
        await rig.settle()
        let call = try #require(rig.server.calls("/m/api/decide").first)
        return try JSONDecoder().decode(Body.self, from: call.body).changes
    }

    @Test func keepRAWRejectsTheMergeAndLeavesTheRAW() async throws {
        let (session, rig) = await open([pickedRAW(), cullStack(1, .single, [cullFrame(900)])])
        session.keepRaw()
        #expect(try await changes(rig) == [
            CullChange(id: 0, flag: .reject, note: "Merged rejected · kept source RAW(s)", via: .card)])
        #expect(session.toast?.text == "Kept the RAW · HDR rejected" && session.toast?.offersUndo == true)
        #expect(session.stacksLeft == 1 && session.cursor == 1)
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Kept the RAW you picked · HDR rejected · LR")
        #expect(session.card?.rawOrMerge == nil)
        session.undo()
        #expect(session.decisions.isEmpty && session.stacksLeft == 2)
        #expect(session.card?.rawOrMerge != nil)
    }

    @Test func useMergeKeepsItAndSavesTheOtherSourcesButNotTheOneLightroomKeeps() async throws {
        let (session, rig) = await open([pickedRAW()])
        session.useMerge()
        #expect(try await changes(rig) == [
            CullChange(id: 0, flag: .pick, note: "", via: .card),
            CullChange(id: 2, flag: .clear, note: "Merged into M0-HDR.dng", via: .card),
            CullChange(id: 3, flag: .clear, note: "Merged into M0-HDR.dng", via: .card)])
        #expect(session.toast?.text == "Kept HDR · 2 source RAWs saved · your Lightroom pick stays")
        #expect(session.stacksLeft == 0)
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Kept HDR · 2 source RAWs saved · your Lightroom pick stays")
        #expect(session.decisions[1] == nil)
    }

    @Test func keepBothKeepsTheMergeAndLeavesEverySource() async throws {
        let (session, rig) = await open([pickedRAW()])
        session.keepBoth()
        #expect(try await changes(rig) == [CullChange(id: 0, flag: .pick, note: "", via: .card)])
        #expect(session.stacksLeft == 0)
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Kept HDR and the RAW you picked in Lightroom")
        session.undo()
        #expect(session.decisions.isEmpty && session.stacksLeft == 1)
    }

    @Test func aDecidedMergeIsNotAskedAgain() async throws {
        let (answered, _) = await open([pickedRAW()])
        answered.keepRaw()
        #expect(answered.card?.rawOrMerge == nil)
        let sourcePicked = merge(0, sources: [cullFrame(1, lr: lrByYou(pick: 1)), cullFrame(2, decision: draft(.pick)), cullFrame(3)])
        let (session, _) = await open([sourcePicked])
        #expect(session.card?.rawOrMerge == nil && session.stacksLeft == 0)
        let merged = Frame(id: 0, file: "M0-HDR.dng", lr: lrByYou(pick: -1), isMerged: true)
        let (rejected, _) = await open([merge(0, sources: [cullFrame(1, lr: lrByYou(pick: 1)), cullFrame(2), cullFrame(3)], dng: merged)])
        #expect(rejected.card?.rawOrMerge == nil && rejected.stacksLeft == 0)
    }

    @Test func theGridOffersTheSameThreeAnswers() async throws {
        let (session, rig) = await open([pickedRAW(), pickedRAW(1)])
        session.decideInGrid(.useMerge, stackAt: 1)
        let sent = try await changes(rig)
        #expect(sent.first == CullChange(id: 100, flag: .pick, note: "", via: .card))
        #expect(session.stacksLeft == 1 && session.cursor == 0)
        #expect(session.toast?.text == "Kept HDR · 2 source RAWs saved · your Lightroom pick stays")
    }

    @Test func theLikelyRejectsPassLeavesTheQuestionAlone() async throws {
        let stack = Stack(
            id: 0, kind: .bracket, lead: 0, frames: pickedRAW().frames, merged: pickedRAW().merged, likelyReject: true)
        var day = cullDay([stack])
        day = CullDay(
            day: day.day, folder: day.folder, date: day.date, budget: day.budget, stacks: day.stacks,
            precull: Precull(scored: true))
        let session = CullRig(day: day).session()
        await session.load()
        #expect(session.likelyRejectCount == 0)
    }

    // MARK: New merges grid

    @Test func theGridTakesTheOpenMergesWhoseSourcesAreAllRejected() async throws {
        let (session, _) = await open([
            rejectedInLightroom(0), rejectedInLightroom(1, count: 2), pickedRAW(2), rejectedInLightroom(3),
            cullStack(4, .single, [cullFrame(900)]),
        ])
        #expect(session.newMergesLink == "2 new merges · sources rejected")
        session.openNewMerges()
        #expect(session.screen == .mergeGrid)
        let grid = session.newMergesGrid
        #expect(grid.tiles.map(\.stack.id) == [0, 3])
        #expect(grid.heading == "All sources rejected in Lightroom · 2")
        #expect(grid.buttonLabel == "Reject 2" && grid.kept == 0)
        session.toggleKeepMerge(stackID: 3)
        #expect(session.newMergesGrid.buttonLabel == "Keep 1 · reject 1")
        session.toggleKeepMerge(stackID: 0)
        #expect(session.newMergesGrid.buttonLabel == "Keep all 2")
        session.toggleKeepMerge(stackID: 0)
        session.toggleKeepMerge(stackID: 1)           // not on the grid: nothing happens
        #expect(session.newMergesGrid.kept == 1)
    }

    @Test func nothingIsDecidedUntilTheButtonIsTapped() async throws {
        let (session, rig) = await open([rejectedInLightroom(0), rejectedInLightroom(1)])
        session.openNewMerges()
        session.toggleKeepMerge(stackID: 1)
        session.leaveNewMerges()
        await rig.settle()
        #expect(session.screen == .cards && rig.server.calls("/m/api/decide").isEmpty)
        #expect(session.decisions.isEmpty && session.stacksLeft == 2)
        session.openNewMerges()
        #expect(session.newMergesGrid.kept == 0)            // the marks went with the grid
    }

    @Test func theButtonKeepsTheMarkedOnesRejectsTheRestAndOneUndoTakesItBack() async throws {
        let (session, rig) = await open([
            rejectedInLightroom(0), rejectedInLightroom(1), rejectedInLightroom(2),
            cullStack(3, .single, [cullFrame(900)]),
        ])
        session.openNewMerges()
        session.toggleKeepMerge(stackID: 1)
        session.applyNewMerges()
        let sent = try await changes(rig)
        #expect(sent == [
            CullChange(id: 0, flag: .reject, note: "", via: .card), CullChange(id: 1, flag: .reject, note: "", via: .card),
            CullChange(id: 2, flag: .reject, note: "", via: .card), CullChange(id: 3, flag: .reject, note: "", via: .card),
            CullChange(id: 100, flag: .pick, note: "", via: .card),
            CullChange(id: 101, flag: .clear, note: "Merged into M1-HDR.dng", via: .card),
            CullChange(id: 102, flag: .clear, note: "Merged into M1-HDR.dng", via: .card),
            CullChange(id: 103, flag: .clear, note: "Merged into M1-HDR.dng", via: .card),
            CullChange(id: 200, flag: .reject, note: "", via: .card), CullChange(id: 201, flag: .reject, note: "", via: .card),
            CullChange(id: 202, flag: .reject, note: "", via: .card), CullChange(id: 203, flag: .reject, note: "", via: .card),
        ])
        #expect(rig.server.calls("/m/api/decide").count == 1)
        #expect(session.toast?.text == "Kept 1 · rejected 2 new merges" && session.toast?.offersUndo == true)
        #expect(session.screen == .cards && session.cursor == 3 && session.stacksLeft == 1)
        #expect(session.decisions[100]?.flag == .pick && session.decisions[201]?.flag == .reject)
        // the kept merge's sources are saved unflagged and tagged, never rejected
        #expect(session.decisions[101]?.isMergeSource == true)
        session.undo()
        #expect(session.decisions.isEmpty && session.stacksLeft == 4)
        #expect(!session.canUndo)
    }

    @Test func theGridIsLeftWhenNothingIsOpenAndTheDayGoesToTheReview() async throws {
        let (session, _) = await open([rejectedInLightroom(0)])
        session.openNewMerges()
        session.applyNewMerges()
        #expect(session.screen == .summary)
        #expect(session.toast?.text == "Rejected 1 new merge")
    }

    @Test func aMixOfPhoneAndLightroomRejectsSaysNoPlace() async throws {
        let stack = merge(0, sources: [cullFrame(1, lr: lrByYou(pick: -1)), cullFrame(2, decision: draft(.reject)), cullFrame(3, decision: draft(.reject))])
        let (session, _) = await open([stack])
        session.openNewMerges()
        #expect(session.newMergesGrid.heading == "All sources rejected · 1")
    }

    @Test func tooManyFramesInOneTapIsRefused() async throws {
        let stacks = (0..<130).map { rejectedInLightroom($0) }
        let (session, rig) = await open(stacks)
        session.openNewMerges()
        session.applyNewMerges()
        await rig.settle()
        #expect(session.screen == .mergeGrid && rig.server.calls("/m/api/decide").isEmpty)
    }
}
