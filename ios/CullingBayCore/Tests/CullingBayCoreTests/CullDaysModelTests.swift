import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Cull: days model")
struct CullDaysModelTests {
    let pacific = TimeZone(identifier: "America/Los_Angeles")!
    let english = Locale(identifier: "en_US")

    /// 17 Oct 2026, noon in Pacific.
    private var today: Date {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = pacific
        return calendar.date(from: DateComponents(year: 2026, month: 10, day: 17, hour: 12))!
    }

    private func makeModel(
        _ days: [Day], sleeper: ManualSleeper = ManualSleeper(), openYears: Set<String>? = nil,
        search: String? = nil
    ) -> (CullDaysModel, FakeTransport) {
        let list = daysJSON(days)
        let transport = FakeTransport { request, _ in
            if request.url?.path == "/m/api/search" { return jsonResponse(search ?? "{}", for: request) }
            return jsonResponse(list, for: request)
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport), openYears: openYears,
            now: { today }, timeZone: pacific, sleep: sleeper.sleep)
        return (model, transport)
    }

    private func tag(_ day: Day) async -> CullDayRow.Tag? {
        let (model, _) = makeModel([day])
        model.showCompleted = true
        await model.load()
        return (model.inProgress + model.years.flatMap(\.months).flatMap(\.rows)).first?.tag
    }

    @Test func completedDaysAreHiddenEverywhereWithoutHidingDraftsOrLosingHearts() async {
        let done = listDay("2026-10-12", decided: 10, finished: true, place: "Rome")
        let lr = listDay("2025-10-17", lrDone: 80)
        let busy = listDay("2025-04-05", decided: 99)
        let fresh = listDay("2024-07-08", place: "London")
        let (model, _) = makeModel([done, lr, busy, fresh])
        await model.load()
        for day in [done, lr, busy, fresh] { model.toggleFavorite(day.id) }
        #expect(!model.showCompleted)
        #expect(model.favorites.map(\.id) == [busy.id, fresh.id])
        #expect(model.returnTarget(for: busy.id, openedFrom: .favorites) == .stay)
        #expect(model.returnTarget(for: done.id, openedFrom: .favorites) == .top)
        #expect(model.inProgress.map(\.id) == [busy.id])
        #expect(model.onThisDay.isEmpty)
        #expect(model.years.map(\.id) == ["2025", "2024"])
        #expect(model.places.map(\.id) == ["London", "No location"])
        #expect(model.unsentDays.contains(done))
        model.showCompleted = true
        #expect(model.favorites.map(\.id) == [done.id, lr.id, busy.id, fresh.id])
        #expect(model.places.count == 3)
        model.showCompleted = false
        model.clearFinished(done.id, stillFinished: false, openStacks: 1)
        #expect(model.favorites.first?.id == done.id)
        await model.refresh()
        #expect(model.favorites.map(\.id) == [busy.id, fresh.id])
        #expect(model.favoriteIDs.count == 4)
    }

    @Test func initialFavoritesAreImportedOnceAndAnEmptySelectionStaysEmpty() async throws {
        let suite = "CullDaysTests-" + UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let first = listDay("2026-10-01")
        let second = listDay("2025-06-02")
        let (_, transport) = makeModel([first, second])
        let client = CullingBayClient(baseURL: testBaseURL, transport: transport)
        func launch() -> CullDaysModel {
            CullDaysModel(client: client, defaults: defaults, initialFavorites: [first.id])
        }
        let model = launch()
        await model.load()
        #expect(model.favorites.map(\.id) == [first.id])
        model.toggleFavorite(first.id)
        model.toggleFavorite(second.id)
        model.showCompleted = true
        let next = launch()
        await next.load()
        #expect(next.showCompleted)
        #expect(next.favorites.map(\.id) == [second.id])
        next.toggleFavorite(second.id)
        #expect(launch().favoriteIDs.isEmpty)
    }

    @Test func togglingCompletedRefiltersExistingSearchAndCounts() async throws {
        let sleeper = ManualSleeper()
        let done = listDay("2026-10-01", finished: true)
        let other = listDay("2025-06-02")
        let (model, _) = makeModel([done, other], sleeper: sleeper, search: found)
        await model.load()
        model.searchText = "chick"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        await sleeper.release(.milliseconds(280))
        #expect(await eventually { await !model.isSearching })
        let result = try #require(model.searchResult)
        #expect(result.rows.map(\.id) == [other.id])
        #expect(result.summary.hasSuffix("1 completed day hidden."))
        #expect(!result.summary.contains("1,234 photos"))
        model.showCompleted = true
        #expect(model.searchResult?.rows.map(\.id) == [done.id, other.id])
    }

    // MARK: Grouping

    @Test func inProgressComesFirstThenYearsAndMonths() async {
        let days = [
            listDay("2026-10-12", decided: 10),                     // started, not finished: in progress
            listDay("2026-10-10"), listDay("2026-09-30", decided: 5, finished: true), listDay("2026-09-03"),
            listDay("2025-06-01", folder: "2025-06-01"), listDay(nil),
        ]
        let (model, _) = makeModel(days)
        model.showCompleted = true
        await model.load()
        #expect(model.phase == .loaded)
        #expect(model.inProgress.map(\.day.day) == ["2026/2026-10-12"])
        #expect(model.years.map(\.year) == ["2026", "2025", "misc"])
        let y2026 = model.years[0]
        #expect(y2026.months.map(\.name) == ["October", "September"])
        #expect(y2026.months.map(\.title) == ["October · 2", "September · 2"])
        #expect(y2026.months[0].rows.map(\.day.day) == ["2026/2026-10-12", "2026/2026-10-10"])
        #expect(y2026.months[1].rows.map(\.day.day) == ["2026/2026-09-30", "2026/2026-09-03"])
        #expect(model.years[2].months.map(\.name) == ["Other folders"])
    }

    @Test func aYearsSubtitleCountsDaysFramesAndDoneDays() async {
        let days = [
            listDay("2026-10-10", frames: 1000), listDay("2026-10-09", frames: 234, finished: true),
            listDay("2026-10-08", frames: 100, stacks: 50, lrDone: 50),
        ]
        let (model, _) = makeModel(days)
        model.showCompleted = true
        await model.load()
        #expect(model.years[0].subtitle == "3 days · 1,334 frames · 2 done")
        let one = makeModel([listDay("2025-01-01", frames: 1)]).0
        await one.load()
        #expect(one.years[0].subtitle == "1 day · 1 frames")
    }

    @Test func clearingFinishedMovesTheDayBackToInProgress() async {
        let day = listDay("2026-10-09", decided: 4, finished: true)
        let (model, _) = makeModel([day])
        model.showCompleted = true
        await model.load()
        #expect(model.inProgress.isEmpty)
        #expect(model.years.first?.months.first?.rows.first?.tag?.text == "Done")
        model.clearFinished(day.day)
        #expect(model.inProgress.map(\.day.day) == [day.day])
        #expect(model.inProgress.first?.day.finished == false)
    }

    @Test func anUndoThatLeavesEveryStackDecidedKeepsTheDayFinished() async {
        let day = listDay("2026-10-09", decided: 4, finished: true)
        let (model, _) = makeModel([day])
        model.showCompleted = true
        await model.load()
        model.clearFinished(day.day, stillFinished: true)
        #expect(model.inProgress.isEmpty)
        #expect(model.years.first?.months.first?.rows.first?.tag?.text == "Done")
    }

    @Test func anUndoThatReopensTheDayLeavesTheReasonOnItsRow() async {
        let day = listDay("2026-10-09", decided: 4, finished: true)
        let (model, _) = makeModel([day])
        await model.load()
        model.clearFinished(day.day, stillFinished: false, openStacks: 2)
        let row = model.inProgress.first
        #expect(row?.day.finished == false)
        #expect(row?.meta == "100 frames · 80 stacks · 2 stacks need a decision")
        model.clearFinished(day.day, stillFinished: false, openStacks: 1)       // already open: nothing to do
        #expect(model.inProgress.first?.meta.hasSuffix("2 stacks need a decision") == true)
    }

    @Test func aStartedDayShowsHowManyStacksStillNeedADecision() async {
        let open = Day(
            day: "2026/2026-10-12", folder: "2026-10-12", date: "2026-10-12", frames: 100, stacks: 80, thumbs: [],
            lastTs: 1_700_000_000, places: [], gpsFrames: 0, decided: 10, sent: 0, landed: 0, conflicts: 0,
            lrDone: 0, finished: false, openStacks: 1)
        let done = Day(
            day: "2026/2026-10-11", folder: "2026-10-11", date: "2026-10-11", frames: 100, stacks: 80, thumbs: [],
            lastTs: 1_700_000_000, places: [], gpsFrames: 0, decided: 10, sent: 0, landed: 0, conflicts: 0,
            lrDone: 0, finished: true, openStacks: 5)
        let (model, _) = makeModel([open, done])
        model.showCompleted = true
        await model.load()
        #expect(model.inProgress.first?.meta == "100 frames · 80 stacks · 1 stack needs a decision")
        #expect(model.years.first?.months.first?.rows.last?.meta == "100 frames · 80 stacks")   // finished: no reason
    }

    @Test func theNewestYearStartsOpenAndTheRestAreToggled() async {
        let (model, _) = makeModel([listDay("2026-10-10"), listDay("2025-10-10")])
        await model.load()
        #expect(model.openYears == ["2026"])
        #expect(model.isYearOpen("2026") && !model.isYearOpen("2025"))
        model.toggleYear("2025")
        model.toggleYear("2026")
        #expect(model.openYears == ["2025"])
        await model.refresh()                                   // a refresh keeps what you opened
        #expect(model.openYears == ["2025"])
    }

    @Test func restoredOpenYearsAreKept() async {
        let (model, _) = makeModel([listDay("2026-10-10"), listDay("2025-10-10")], openYears: [])
        await model.load()
        #expect(model.openYears.isEmpty)
    }

    @Test func openYearAndToggleNotifyPersistenceAndPlaceGroupingSortsCleanly() async {
        var persisted: [Set<String>] = []
        let days = [
            listDay("2026-10-10", place: "seattle, washington, us", lastTs: 300),
            listDay("2026-10-08", place: "seattle, washington, us", lastTs: 200),
            listDay("2025-06-01", place: "victoria, british columbia, ca", lastTs: 100),
            listDay("2024-01-01", place: nil, lastTs: 50),
        ]
        let list = daysJSON(days)
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport),
            now: { today }, timeZone: pacific,
            onOpenYearsChanged: { persisted.append($0) })
        await model.load()
        #expect(model.places.map(\.name) == ["seattle, washington", "victoria, british columbia", "No location"])
        #expect(model.places[0].rows.count == 2)
        #expect(model.returnTarget(for: "2026/2026-10-10", openedFrom: .place("seattle, washington")) == .stay)

        model.openYear("2025")
        #expect(model.isYearOpen("2025"))
        #expect(persisted.last == ["2026", "2025"])
        model.openYear("2025") // already open: no duplicate write
        #expect(persisted.count == 1)
        model.toggleYear("2025")
        #expect(persisted.last == ["2026"])
    }

    @Test func onThisDayListsUnculledEarlierYearsWithinThreeDays() async {
        let days = [
            listDay("2026-10-15"),                                   // this year
            listDay("2025-10-18"), listDay("2024-10-14"), listDay("2023-10-21", decided: 4),     // 1 day, 3 days, decided
            listDay("2022-10-20"), listDay("2021-10-10"), listDay("2020-10-15", finished: true),  // 3 days, 7 days, finished
            listDay("2019-10-17", stacks: 10, lrDone: 10),                                // done in Lightroom
            listDay("2018-10-16"), listDay("2017-10-17"),
        ]
        let (model, _) = makeModel(days)
        await model.load()
        #expect(model.onThisDay.map(\.day.day) == [
            "2025/2025-10-18", "2024/2024-10-14", "2022/2022-10-20", "2018/2018-10-16",
        ])                                                       // at most four, 2017 left off
    }

    // MARK: Rows

    @Test func aRowCarriesWhatDayRowShows() async {
        let d = listDay(
            "2026-10-01", frames: 120, stacks: 84, decided: 30, lrDone: 20, place: "greenwood, washington, us",
            summary: "Dune walk\nand sunset", thumbs: [9, 8, 7])
        let (model, _) = makeModel([d])
        await model.load()
        let row = model.inProgress[0]
        #expect(row.title == "Thu, 1 Oct 2026")
        #expect(row.meta == "120 frames · 84 stacks")
        #expect(row.place == "greenwood, washington")
        #expect(row.thumbs == [9, 8, 7])
        #expect(row.percent == 25 && row.showsBar)
        #expect(row.tag == .init(text: "25%", style: .normal))
        #expect(row.summary == "Dune walk\nand sunset" && row.why == nil && row.match == nil)
    }

    @Test func completeDaysHaveFullBarsAndPartialDaysUseCombinedStackProgress() async throws {
        let done = listDay("2025-10-09", frames: 498, stacks: 229, decided: 136, finished: true, lrDone: 191)
        let lr = listDay("2025-10-08", stacks: 20, lrDone: 20)
        let started = listDay("2025-10-07", stacks: 20, lrDone: 8)
        var mixed = listDay("2025-10-06", frames: 1000, stacks: 20, decided: 600, lrDone: 12)
        mixed.openStacks = 5
        let (model, _) = makeModel([done, lr, started, mixed])
        model.showCompleted = true
        await model.load()
        let rows = try #require(model.years.first?.months.first?.rows)
        #expect(rows.prefix(2).allSatisfy { $0.showsBar && $0.percent == 100 && $0.pcFraction == 1 })
        #expect(model.inProgress.map(\.percent) == [40, 75])
        #expect(model.inProgress.first?.meta.hasSuffix("12 stacks need a decision") == true)
        #expect(model.inProgress.last?.meta.hasSuffix("5 stacks need a decision") == true)
        #expect(model.row(rows[0], pending: [100]).phoneFraction == 0)
        model.toggleFavorite(mixed.id)
        #expect(model.favorites.first?.percent == 75)
    }

    // MARK: The bar: the PC's decisions, then the phone's

    /// A model over one day, with the frames its saved copy shows decided (nil: not saved).
    private func barModel(_ day: Day, saved: Set<Int>? = nil) async -> (CullDaysModel, CullDayRow) {
        let list = daysJSON([day])
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport), now: { today },
            timeZone: pacific, savedDecisions: { _ in saved })
        await model.load()
        return (model, (model.inProgress + model.years.flatMap(\.months).flatMap(\.rows))[0])
    }

    @Test func thePhonesDecisionsFollowThePCsInTheBarAndTheTag() async {
        let (model, row) = await barModel(listDay("2026-10-01", frames: 100, decided: 4))
        #expect(row.pcFraction == 0.04 && row.phoneFraction == 0)
        let laid = model.row(row, pending: Set(1000..<1050))
        #expect(laid.pcFraction == 0.04)
        #expect(laid.phoneFraction == 0.5)
        #expect(laid.percent == 54)
        #expect(laid.tag == .init(text: "54%", style: .normal))
        #expect(laid.showsBar)
        #expect(laid.barDescription == "4% decided, 50% pending on this phone, 54% in all")
        #expect(row.barDescription == "4% decided")
        // The queue drained: the phone's part is gone.
        #expect(model.row(laid, pending: []).phoneFraction == 0)
        #expect(model.row(laid, pending: []).tag == .init(text: "4%", style: .normal))
    }

    @Test func reDecidingFramesTheSavedCopyShowsDecidedAddsNothing() async {
        let (model, row) = await barModel(listDay("2026-10-01", frames: 100, decided: 4), saved: [1, 2, 3, 4, 90_001])
        let again = model.row(row, pending: [1, 2, 3, 4, 90_001])
        #expect(again.phoneFraction == 0)
        #expect(again.tag == .init(text: "4%", style: .normal))
        let more = model.row(row, pending: Set([1, 2, 3, 4] + Array(10..<20)))
        #expect(more.phoneFraction == 0.1)
        #expect(more.percent == 14)
    }

    @Test func withNoSavedCopyThePhonesPartStopsAtTheWholeDay() async {
        let (model, row) = await barModel(listDay("2026-10-01", frames: 100, decided: 90))
        let laid = model.row(row, pending: Set(1..<51))
        #expect(laid.pcFraction == 0.9)
        #expect(abs(laid.phoneFraction - 0.1) < 1e-9)
        #expect(laid.percent == 100)
        #expect(laid.tag == .init(text: "100%", style: .normal))
    }

    @Test func aDayDecidedOnlyOnThePhoneShowsItsBarAndPercent() async {
        let (model, row) = await barModel(listDay("2026-10-01", frames: 100, decided: 0))
        #expect(!row.showsBar && row.tag == nil)
        let laid = model.row(row, pending: Set(1..<11))
        #expect(laid.showsBar && laid.pcFraction == 0 && laid.phoneFraction == 0.1)
        #expect(laid.tag == .init(text: "10%", style: .normal))
        #expect(laid.barDescription == "0% decided, 10% pending on this phone, 10% in all")
    }

    @Test func anUndoOnlyDayCountsAsPendingByDaySays() async {
        let day = listDay("2026-10-01", frames: 100, decided: 0)
        let (model, row) = await barModel(day)
        let decide = CullWrite.decide(
            actionID: "A", day: day.day, label: "", changes: [CullChange(id: 7, flag: .pick, via: .card)])
        let client = CullingBayClient(baseURL: testBaseURL, transport: fixedTransport())
        // Only the undo is waiting: its decide was saved, so the day has nothing on the phone.
        let undoOnly = CullWriteQueue(client: client, store: InMemoryCullWriteStore(writes: [.undo(actionID: "A")]))
        #expect(undoOnly.pendingByDay[day.day] == nil)
        let none = model.row(row, pending: undoOnly.pendingFramesByDay[day.day] ?? [])
        #expect(!none.showsBar && none.phoneFraction == 0 && none.tag == nil)
        // The decide and its undo both waiting: the frame counts, as the day's tag says.
        let both = CullWriteQueue(
            client: client, store: InMemoryCullWriteStore(writes: [decide, .undo(actionID: "A")]))
        #expect(both.pendingByDay[day.day] == 1)
        #expect(both.pendingFramesByDay[day.day] == [7])
        #expect(model.row(row, pending: both.pendingFramesByDay[day.day] ?? []).phoneFraction == 0.01)
    }

    @Test func noBarWithNothingDecidedAnywhere() async {
        let (model, row) = await barModel(listDay("2026-10-01", frames: 100, decided: 0))
        let laid = model.row(row, pending: [])
        #expect(!laid.showsBar && laid.pcFraction == 0 && laid.phoneFraction == 0 && laid.percent == 0)
        let (_, empty) = await barModel(listDay("2026-10-01", frames: 0, decided: 0))
        #expect(!model.row(empty, pending: [1, 2]).showsBar)
    }

    @Test func theSavedCopyIsReadForWhatItShowsDecided() throws {
        let root = TempRoot()
        let store = root.store()
        let day = cullDay([
            cullStack(0, .single, [cullFrame(1, decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(2, decision: draft(.reject), partners: ["DSC00002.JPG"])]),
            cullStack(2, .single, [cullFrame(3)]),
            cullStack(3, .burst, [cullFrame(4), cullFrame(5, lr: lrByYou(pick: 1))]),
        ])
        #expect(store.decidedFrames(in: day.day) == nil)                       // not saved
        try store.begin(day: day.day, frames: 5, photos: [1, 2, 3, 4, 5])
        try store.writeDay(day.day, Data(cullJSON(day).utf8))
        try store.finish(day: day.day)
        #expect(store.decidedFrames(in: day.day) == [1, 2, 90_002, 4, 5])
    }

    @Test func anUndatedRowShowsItsFolderAndId() async {
        let (model, _) = makeModel([listDay(nil, frames: 3, stacks: 3)])
        await model.load()
        let row = model.years[0].months[0].rows[0]
        #expect(row.title == "unsorted")
        #expect(row.meta == "3 frames · 3 stacks · misc/unsorted")
        #expect(!row.showsBar && row.percent == 0)
    }

    @Test func theTagFollowsTheSamePrecedenceAsTheWebApp() async {
        #expect(await tag(listDay("2026-10-01", decided: 5, landed: 3, conflicts: 2)) == .init(text: "2 conflicts", style: .warn))
        #expect(await tag(listDay("2026-10-01", decided: 5, landed: 3)) == .init(text: "Synced", style: .quiet))
        #expect(await tag(listDay("2026-10-01", decided: 5, sentAt: "2026-10-02T08:30:00")) == .init(text: "Sent", style: .quiet))
        #expect(await tag(listDay("2026-10-01", decided: 5, finished: true)) == .init(text: "Done", style: .quiet))
        #expect(await tag(listDay("2026-10-01", stacks: 10, lrDone: 10)) == .init(text: "Done", style: .quiet))
        #expect(await tag(listDay("2026-10-01", decided: 5)) == .init(text: "5%", style: .normal))
        #expect(await tag(listDay("2026-10-01")) == nil)
        #expect(await tag(listDay("2026-10-01", decided: 1, conflicts: 1))?.text == "1 conflict")
    }

    @Test func aShootUnderFortyEightHoursOldIsResting() async {
        let recent = today.timeIntervalSince1970 - 47 * 3600
        let older = today.timeIntervalSince1970 - 49 * 3600
        #expect(await tag(listDay("2026-10-16", lastTs: recent)) == .init(text: "Resting", style: .quiet))
        #expect(await tag(listDay("2026-10-15", lastTs: older)) == nil)
        #expect(await tag(listDay("2026-10-16", finished: true, lastTs: recent))?.text == "Done")
    }

    // MARK: Search

    private let found = """
    {"query":"chick","days":[
     {"day":"2026/2026-10-01","n":2,"ids":[43203,43214],"match_ids":[43203,43214,43999],"why":"2 photos · “a chick in a burrow”"},
     {"day":"2025/2025-06-02","n":0,"ids":[],"match_ids":[],"why":"Near Greenwood"},
     {"day":"2020/2020-01-01","n":1,"ids":[5],"match_ids":[5],"why":"not in the list"}],
     "photos":1234,"signals":["words","captions","pictures","dates"],"notes":["No picture search."]}
    """

    private func searchModel() async -> (CullDaysModel, ManualSleeper, FakeTransport) {
        let sleeper = ManualSleeper()
        let days = [
            listDay("2026-10-01", summary: "A day", thumbs: [1, 2, 3]), listDay("2025-06-02", summary: "Another", thumbs: [4, 5, 6]),
        ]
        let (model, transport) = makeModel(days, sleeper: sleeper, search: found)
        await model.load()
        return (model, sleeper, transport)
    }

    private func searchRequests(_ transport: FakeTransport) async -> [URLRequest] {
        await transport.requests.filter { $0.url?.path == "/m/api/search" }
    }

    @Test func aSearchRunsAfterTheLastKeystrokeAndGroupsTheHits() async throws {
        let (model, sleeper, transport) = await searchModel()
        #expect(!model.isShowingSearch)
        model.searchText = "chick"
        #expect(model.isShowingSearch && model.isSearching)
        #expect(await sleeper.waitFor(.milliseconds(280)))
        #expect(await searchRequests(transport).isEmpty)           // not before the delay
        await sleeper.release(.milliseconds(280))
        #expect(await eventually { await !model.isSearching })
        let result = try #require(model.searchResult)
        #expect(result.query == "chick")
        #expect(result.summary == "2 days · 1,234 photos, by words, captions and what’s in the pictures.")
        #expect(result.notes == ["No picture search."])
        #expect(result.rows.map(\.day.day) == ["2026/2026-10-01", "2025/2025-06-02"])   // the day we don't have is left out
        #expect(await searchRequests(transport).first?.url?.query == "q=chick")
    }

    @Test func aHitShowsItsPhotosFirstItsReasonAndPassesItsMatchesOn() async throws {
        let (model, sleeper, _) = await searchModel()
        model.searchText = "  chick "
        #expect(await sleeper.waitFor(.milliseconds(280)))
        await sleeper.release(.milliseconds(280))
        #expect(await eventually { await !model.isSearching })
        let rows = try #require(model.searchResult).rows
        #expect(rows[0].thumbs == [43203, 43214, 1])               // hits, topped up from the day's own
        #expect(rows[0].why == "2 photos · “a chick in a burrow”" && rows[0].summary == nil)
        #expect(rows[0].match == CullMatch(ids: [43203, 43214, 43999], label: "“chick”"))
        #expect(rows[1].thumbs == [4, 5, 6])
        #expect(rows[1].why == "Near Greenwood")
        #expect(rows[1].match == nil)                              // nothing matched inside the day
    }

    @Test func typingAgainRestartsTheDelayAndOnlyTheLastQueryIsAsked() async {
        let (model, sleeper, transport) = await searchModel()
        model.searchText = "chi"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        model.searchText = "chick"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        await sleeper.release(.milliseconds(280))
        #expect(await eventually { await !model.isSearching })
        let requests = await searchRequests(transport)
        #expect(requests.count == 1 && requests[0].url?.query == "q=chick")
    }

    @Test func anOlderAnswerIsDroppedWhenTheTextHasMovedOn() async {
        let sleeper = ManualSleeper()
        let found = self.found
        let gated = GatedTransport { request, _ in
            if request.url?.path == "/m/api/search" { return jsonResponse(found, for: request) }
            return jsonResponse(daysJSON([listDay("2026-10-01")]), for: request)
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: gated), now: { today },
            timeZone: pacific, sleep: sleeper.sleep)
        let loading = Task { await model.load() }
        await gated.waitForRequests(1)
        await gated.release(0)
        await loading.value
        model.searchText = "chick"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        await sleeper.release(.milliseconds(280))
        await gated.waitForRequests(2)                             // the search is in flight
        model.searchText = "owl"                                   // the box moves on
        await gated.release(1)
        for _ in 0..<50 { await Task.yield() }
        #expect(model.searchResult == nil)                         // chick's answer is not shown for owl
        #expect(model.isSearching)
    }

    @Test func aFailedSearchSaysSoAndFindsNothing() async throws {
        let sleeper = ManualSleeper()
        let transport = FakeTransport { request, _ in
            if request.url?.path == "/m/api/search" {
                return jsonResponse(#"{"error":"search is down"}"#, for: request, status: 500)
            }
            return jsonResponse(daysJSON([listDay("2026-10-01")]), for: request)
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport), now: { today },
            timeZone: pacific, sleep: sleeper.sleep)
        await model.load()
        model.searchText = "x"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        await sleeper.release(.milliseconds(280))
        #expect(await eventually { await !model.isSearching })
        let result = try #require(model.searchResult)
        #expect(result.summary == "No days match.")
        #expect(result.notes == ["Search failed: search is down"])
        #expect(result.rows.isEmpty)
    }

    @Test func oneHitAndOnePhotoUseTheSingular() async throws {
        let sleeper = ManualSleeper()
        let body = """
        {"query":"x","days":[{"day":"2026/2026-10-01","n":1,"ids":[1],"match_ids":[1],"why":"1 photo"}],
         "photos":1,"signals":["words"],"notes":[]}
        """
        let (model, _) = makeModel([listDay("2026-10-01")], sleeper: sleeper, search: body)
        await model.load()
        model.searchText = "x"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        await sleeper.release(.milliseconds(280))
        #expect(await eventually { await !model.isSearching })
        #expect(try #require(model.searchResult).summary == "1 day · 1 photo, by words.")
    }

    @Test func clearingTheBoxShowsTheListAgain() async {
        let (model, sleeper, _) = await searchModel()
        model.searchText = "chick"
        #expect(await sleeper.waitFor(.milliseconds(280)))
        model.searchText = ""
        #expect(!model.isShowingSearch && !model.isSearching)
        #expect(await eventually { await sleeper.waiting.isEmpty })        // the pending search was cancelled
    }

    // MARK: Loading

    @Test func aFailedLoadSaysWhyAndARefreshKeepsWhatIsOnScreen() async {
        let fail = FakeTransport { _, _ in throw CullingBayError.transport("offline") }
        let broken = CullDaysModel(client: CullingBayClient(baseURL: testBaseURL, transport: fail))
        await broken.load()
        #expect(broken.phase == .failed("Can’t reach the photo server. Is the PC on and in Ubuntu?"))

        let toggle = FakeTransport { request, index in
            if index == 0 { return jsonResponse(daysJSON([listDay("2026-10-01")]), for: request) }
            throw CullingBayError.transport("offline")
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: toggle), now: { today }, timeZone: pacific)
        await model.load()
        await model.refresh()
        #expect(model.phase == .loaded)
        #expect(model.years.count == 1)
        #expect(model.refreshError != nil)
    }

    @Test func aRefreshPicksUpNewDays() async {
        let step = FakeTransport { request, index in
            let days = index == 0 ? [listDay("2026-10-01")] : [listDay("2026-10-01"), listDay("2026-10-02", decided: 3)]
            return jsonResponse(daysJSON(days), for: request)
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: step), now: { today }, timeZone: pacific)
        await model.load()
        #expect(model.inProgress.isEmpty)
        await model.refresh()
        #expect(model.inProgress.map(\.day.day) == ["2026/2026-10-02"])
        #expect(model.refreshError == nil)
    }

    // MARK: Coming back from a day

    /// A model whose first answer is `before` and every later one `after`, loaded and then refreshed.
    private func comingBack(before: [Day], after: [Day]) async -> CullDaysModel {
        let step = FakeTransport { request, index in
            jsonResponse(daysJSON(index == 0 ? before : after), for: request)
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: step), now: { today }, timeZone: pacific)
        await model.load()
        await model.refresh()
        return model
    }

    @Test func aDayStartedFromItsYearStaysThereAndAppearsInProgress() async {
        let model = await comingBack(
            before: [listDay("2026-10-10"), listDay("2026-09-03")],
            after: [listDay("2026-10-10", decided: 5), listDay("2026-09-03")])
        #expect(model.returnTarget(for: "2026/2026-10-10", openedFrom: .year("2026")) == .stay)
    }

    @Test func aDayThatDidNotMoveLeavesTheListWhereItIs() async {
        let model = await comingBack(
            before: [listDay("2026-10-10"), listDay("2026-09-03")],
            after: [listDay("2026-10-10"), listDay("2026-09-03")])
        #expect(model.returnTarget(for: "2026/2026-09-03", openedFrom: .year("2026")) == .stay)
        // One that was in progress and still is: it keeps its row too.
        let busy = await comingBack(
            before: [listDay("2026-10-10", decided: 5)], after: [listDay("2026-10-10", decided: 9)])
        #expect(busy.returnTarget(for: "2026/2026-10-10", openedFrom: .inProgress) == .stay)
    }

    @Test func aDayOnThisDayHasARowInItsYearToo() async {
        // 16 Oct 2025 is within three days of the 17th: it is under On this day and under 2025.
        let day = listDay("2025-10-16")
        let model = await comingBack(before: [listDay("2026-10-10"), day], after: [listDay("2026-10-10"), day])
        #expect(model.onThisDay.map(\.day.day) == ["2025/2025-10-16"])
        #expect(model.returnTarget(for: "2025/2025-10-16", openedFrom: .onThisDay) == .stay)
        #expect(model.returnTarget(for: "2025/2025-10-16", openedFrom: .year("2025")) == .stay)
        // Culled from On this day, it moves into In progress.
        let culled = await comingBack(
            before: [listDay("2026-10-10"), day], after: [listDay("2026-10-10"), listDay("2025-10-16", decided: 4)])
        #expect(culled.returnTarget(for: "2025/2025-10-16", openedFrom: .onThisDay) == .row(.inProgress))
    }

    @Test func aFinishedDayGoesBackToItsYearWhenThatIsOpen() async {
        let model = await comingBack(
            before: [listDay("2026-10-10", decided: 5), listDay("2026-09-03")],
            after: [listDay("2026-10-10", decided: 80, finished: true), listDay("2026-09-03")])
        #expect(model.isYearOpen("2026"))
        #expect(model.returnTarget(for: "2026/2026-10-10", openedFrom: .inProgress) == .top)
        model.showCompleted = true
        #expect(model.returnTarget(for: "2026/2026-10-10", openedFrom: .inProgress) == .row(.year("2026")))
    }

    @Test func aRowInAClosedYearOrNoRowAtAllGoesToTheTop() async {
        // 2026 is the newest year, so it starts open and 2025 closed.
        let model = await comingBack(
            before: [listDay("2026-10-10"), listDay("2025-03-03", decided: 5)],
            after: [listDay("2026-10-10"), listDay("2025-03-03", decided: 80, finished: true)])
        #expect(!model.isYearOpen("2025"))
        #expect(model.returnTarget(for: "2025/2025-03-03", openedFrom: .inProgress) == .top)
        #expect(model.returnTarget(for: "2024/2024-01-01", openedFrom: .year("2024")) == .top)
    }

    @Test func filterChipsExposeOnlyPopulatedQueuesAndCompletedDays() async {
        let fresh = listDay("2026-10-17")
        let near = Day(
            day: "2026/2026-10-12", folder: "2026-10-12", date: "2026-10-12",
            frames: 40, stacks: 20, thumbs: [1], lastTs: 1_700_000_000, place: nil, places: [],
            gpsFrames: 0, summary: nil, decided: 36, sent: 0, landed: 0,
            conflicts: 0, lrDone: 0, finished: false, sentAt: nil, openStacks: 2)
        let done = listDay("2026-10-01", decided: 80, finished: true)
        let old = listDay("2025-10-16")
        let (model, _) = makeModel([fresh, near, done, old])
        await model.load()
        model.toggleFavorite(fresh.id)

        #expect(model.availableFilters == [.all, .inProgress, .nearlyDone, .favorites, .onThisDay, .completed])
        #expect(model.count(for: .all) == nil)
        #expect(model.rows(for: .inProgress).map(\.id) == [near.id])
        #expect(model.rows(for: .nearlyDone).map(\.id) == [near.id])
        #expect(model.rows(for: .favorites).map(\.id) == [fresh.id])
        #expect(model.rows(for: .onThisDay).map(\.id) == [old.id])
        #expect(model.rows(for: .completed).map(\.id) == [done.id])
        #expect(model.returnTarget(for: done.id, openedFrom: .completed) == .stay)

        // When no days match a queue, that chip is omitted.
        let (minimal, _) = makeModel([fresh])
        await minimal.load()
        #expect(minimal.availableFilters == [.all])
    }

    @Test func daysNotInLightroomHaveTheirOwnFilter() async throws {
        func day(_ date: String, finished: Bool = false, notInLightroom: Int?) -> Day {
            Day(day: "2026/\(date)", folder: date, date: date, frames: 4, stacks: 2, thumbs: [1],
                lastTs: 1_700_000_000, places: [], gpsFrames: 0, decided: finished ? 4 : 0, sent: 0, landed: 0,
                conflicts: 0, lrDone: 0, finished: finished, notInLightroom: notInLightroom)
        }
        let new = day("2026-10-17", notInLightroom: 4)
        let imported = day("2026-10-12", notInLightroom: 0)
        let culled = day("2026-10-02", finished: true, notInLightroom: 1)
        let unknown = day("2026-10-01", notInLightroom: nil)
        let (model, _) = makeModel([new, imported, culled, unknown])
        await model.load()
        #expect(model.availableFilters.contains(.notInLightroom))
        // A culled day belongs here too: its photos still have to get to Lightroom.
        #expect(model.rows(for: .notInLightroom).map(\.id) == [new.id, culled.id])
        #expect(model.count(for: .notInLightroom) == 2)
        #expect(model.returnTarget(for: new.id, openedFrom: .notInLightroom) == .stay)
        // An older server doesn't say, so there is no chip.
        let (old, _) = makeModel([unknown])
        await old.load()
        #expect(!old.availableFilters.contains(.notInLightroom))
        // The name on the wire.
        let object = try JSONSerialization.jsonObject(with: JSONEncoder().encode(new)) as? [String: Any]
        #expect(object?["not_in_lightroom"] as? Int == 4)
    }

    @Test func theLightroomChipSaysWhatIsMissingAndWhatIsWaiting() {
        func gap(_ missing: Int?, adding: Int? = nil, error: String? = nil) -> CullLightroomGap? {
            CullLightroomGap(Day(
                day: "2026/2026-10-01", folder: "2026-10-01", frames: 4, stacks: 2, thumbs: [], lastTs: 0,
                places: [], gpsFrames: 0, decided: 0, sent: 0, landed: 0, conflicts: 0, lrDone: 0,
                finished: false, notInLightroom: missing, addingToLightroom: adding, lightroomError: error))
        }
        #expect(gap(nil) == nil)
        #expect(gap(0) == nil)
        #expect(gap(10)?.text == "10 not in Lightroom")
        #expect(gap(10)?.question == "Add 10 photos to Lightroom?")
        #expect(gap(1)?.question == "Add 1 photo to Lightroom?")
        #expect(gap(10, adding: 10)?.text == "10 waiting for Lightroom")
        #expect(gap(10, adding: 10)?.button == "Ask again")
        #expect(gap(10, adding: 9, error: "Bad file")?.text == "10 not in Lightroom")
        #expect(gap(10, adding: 9, error: "Bad file")?.explanation.contains("Bad file") == true)
        #expect(gap(10)?.explanation.contains("minutes.") == false)
        #expect(gap(291)?.explanation.contains("about 27 minutes") == true)
    }

    @Test func addingToLightroomAsksThePCThenLoadsTheListAgain() async {
        func list(adding: Int) -> String {
            daysJSON([Day(
                day: "2026/2026-10-01", folder: "2026-10-01", frames: 4, stacks: 2, thumbs: [], lastTs: 0,
                places: [], gpsFrames: 0, decided: 0, sent: 0, landed: 0, conflicts: 0, lrDone: 0,
                finished: false, notInLightroom: 3, addingToLightroom: adding)])
        }
        let before = list(adding: 0), after = list(adding: 3)
        let transport = FakeTransport { request, count in
            if request.httpMethod == "POST" {
                return request.url?.path == "/m/api/day/2026/2026-10-01/lightroom"
                    ? jsonResponse(#"{"ok":true,"photos":3}"#, for: request)
                    : jsonResponse(#"{"error":"no such day"}"#, for: request, status: 404)
            }
            return jsonResponse(count == 0 ? before : after, for: request)
        }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport), now: { today }, timeZone: pacific)
        await model.load()
        #expect(model.notInLightroom.first.flatMap { CullLightroomGap($0.day) }?.isWaiting == false)
        #expect(await model.addToLightroom("2026/2026-10-01") == nil)
        #expect(model.notInLightroom.first.flatMap { CullLightroomGap($0.day) }?.isWaiting == true)
        #expect(await model.addToLightroom("2026/2026-11-11") != nil)
    }
}

func listDay(
    _ date: String?, frames: Int = 100, stacks: Int = 80, decided: Int = 0, finished: Bool = false,
    landed: Int = 0, conflicts: Int = 0, lrDone: Int = 0, sentAt: String? = nil, place: String? = nil,
    summary: String? = nil, thumbs: [Int] = [1, 2, 3], lastTs: Double = 1_700_000_000, folder: String? = nil
) -> Day {
    let name = folder ?? date ?? "unsorted"
    return Day(
        day: (date.map { String($0.prefix(4)) } ?? "misc") + "/" + name, folder: name, date: date,
        frames: frames, stacks: stacks, thumbs: thumbs, lastTs: lastTs, place: place, places: [],
        gpsFrames: 0, summary: summary, decided: decided, sent: 0, landed: landed,
        conflicts: conflicts, lrDone: lrDone, finished: finished, sentAt: sentAt)
}
