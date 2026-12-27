import Foundation
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Cull: nearly done and the next day")
struct CullNearlyDoneTests {
    /// A started day with `left` stacks still undecided.
    private func started(_ date: String, left: Int, finished: Bool = false, lastTs: Double = 1_700_000_000) -> Day {
        Day(
            day: date.prefix(4) + "/" + date, folder: date, date: date, frames: 100, stacks: 80, thumbs: [],
            lastTs: lastTs, places: [], gpsFrames: 0, decided: 10, sent: 0, landed: 0, conflicts: 0,
            lrDone: 0, finished: finished, openStacks: finished ? nil : left)
    }

    private func model(
        _ days: [Day], saved: Set<String>? = nil, offline: Bool = false
    ) async -> CullDaysModel {
        let list = daysJSON(days)
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport),
            now: { Date(timeIntervalSince1970: 1_791_979_200) },            // 14 Oct 2026
            savedDecisions: { day in saved.flatMap { $0.contains(day) ? [] : nil } },
            isOffline: { offline })
        await model.load()
        return model
    }

    private var days: [Day] {
        [
            started("2026-03-01", left: 5), started("2026-02-01", left: 2), started("2026-01-01", left: 2),
            started("2025-12-01", left: 6), started("2025-11-01", left: 1, finished: true),
            listDay("2025-10-01"),
        ]
    }

    @Test func nearlyDoneIsOneToFiveLeftFewestFirstThenNewest() async {
        let m = await model(days)
        #expect(m.nearlyDone.map(\.id) == ["2026/2026-02-01", "2026/2026-01-01", "2026/2026-03-01"])
        #expect(m.inProgress.map(\.id).contains("2026/2026-02-01"))       // they stay in their other groups
    }

    @Test func aDayWithEveryStackDecidedIsNotOfferedAsUnculledAndKeepsItsPlaceOffline() async {
        let old = started("2025-10-16", left: 0)
        let today = Date(timeIntervalSince1970: 1_791_979_200)          // 14 Oct 2026
        let list = daysJSON([old, listDay("2024-10-14")])
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: transport), now: { today })
        await model.load()
        #expect(model.onThisDay.map(\.id) == ["2024/2024-10-14"])
        let plan = OfflinePlanner.plan(days: [listDay("2026-10-01"), old], limitBytes: .max, includeCrops: false)
        #expect(plan.entries.map(\.reason) == [.inProgress, .newest])
    }

    /// The server only counts open stacks once the app has decided something on the day.
    @Test func aDayCulledOnlyInLightroomCountsToo() async throws {
        let m = await model([
            started("2026-03-01", left: 5), listDay("2025-06-11", stacks: 53, lrDone: 51),
            listDay("2025-06-10", stacks: 3), listDay("2025-06-09", stacks: 4, lrDone: 4),
        ])
        #expect(m.nearlyDone.map(\.id) == ["2025/2025-06-11", "2026/2026-03-01"])   // not the untouched day of 3
        let next = try #require(m.nextDay(after: "2026/2026-03-01"))
        #expect(next.stacksLeft == 2 && next.text == "Next: Wed, 11 Jun 2025 · 2 stacks left")
    }

    @Test func noDayNearlyDoneMeansNoGroup() async {
        let m = await model([started("2026-03-01", left: 6), listDay("2025-10-01")])
        #expect(m.nearlyDone.isEmpty)
    }

    @Test func theNextDayIsTheStartedOneWithTheFewestLeftAndNeverTheCurrentOne() async throws {
        let m = await model(days)
        let next = try #require(m.nextDay(after: "2025/2025-09-01"))
        #expect(next.day == "2026/2026-02-01" && next.text == "Next: Sun, 1 Feb · 2 stacks left")
        #expect(m.nextDay(after: "2026/2026-02-01")?.day == "2026/2026-01-01")
        let six = try #require(await model([started("2026-03-01", left: 1), started("2026-02-01", left: 9)])
            .nextDay(after: "2026/2026-03-01"))
        #expect(six.day == "2026/2026-02-01")            // not limited to five
        #expect(await model([listDay("2025-10-01")]).nextDay(after: "x") == nil)
        #expect(await model([started("2026-03-01", left: 3)]).nextDay(after: "2026/2026-03-01") == nil)
    }

    @Test func withoutThePCOnlySavedDaysAreOffered() async {
        let m = await model(days, saved: ["2026/2026-03-01"], offline: true)
        #expect(m.nearlyDone.map(\.id) == ["2026/2026-03-01"])
        #expect(m.nextDay(after: "x")?.day == "2026/2026-03-01")
        let none = await model(days, saved: [], offline: true)
        #expect(none.nearlyDone.isEmpty && none.nextDay(after: "x") == nil)
        let online = await model(days, saved: [], offline: false)
        #expect(online.nearlyDone.count == 3)
    }

    @Test func theSessionCanOpenAtItsFirstUndecidedStack() async {
        let day = cullDay([
            cullStack(0, .single, [cullFrame(100, decision: draft(.pick))]),
            cullStack(1, .single, [cullFrame(101)]),
            cullStack(2, .single, [cullFrame(102, decision: draft(.pick))]),
            cullStack(3, .single, [cullFrame(103)]),
        ], progress: CullingBayCore.Progress(pass: 2, cursor: 2))
        let model = CullRig(day: day).session(startsAtFirstOpen: true)
        await model.load()
        #expect(model.screen == .cards && model.cursor == 1)
    }
}

@MainActor
@Suite("Cull: day tags")
struct CullDayTagTests {
    private func day(
        left: Int?, landed: Int = 0, sentAt: String? = nil, unsent: Int? = nil, finished: Bool = false,
        frames: Int = 100, stacks: Int = 80
    ) -> Day {
        Day(
            day: "2026/2026-03-01", folder: "2026-03-01", date: "2026-03-01", frames: frames, stacks: stacks,
            thumbs: [], lastTs: 1_700_000_000, places: [], gpsFrames: 0, decided: 10, sent: 0, landed: landed,
            conflicts: 0, lrDone: 0, finished: finished, sentAt: sentAt, unsent: unsent, openStacks: left)
    }

    private func row(_ day: Day) async -> (CullDayRow?, CullDaysModel) {
        let list = daysJSON([day])
        let transport = FakeTransport { request, _ in jsonResponse(list, for: request) }
        let model = CullDaysModel(client: CullingBayClient(baseURL: testBaseURL, transport: transport))
        model.showCompleted = true
        await model.load()
        return (model.years.first?.months.first?.rows.first, model)
    }

    @Test func syncedAndSentNeedNothingLeftToDecideOrSend() async {
        let open = await row(day(left: 10, landed: 3, unsent: 0)).0
        #expect(open?.tag == .init(text: "\(open?.percent ?? 0)%", style: .normal))
        let openSent = await row(day(left: 2, sentAt: "2026-03-02")).0
        #expect(openSent?.tag?.style == .normal)
        #expect(await row(day(left: nil, landed: 3, unsent: 0, finished: true)).0?.tag?.text == "Synced")
        #expect(await row(day(left: nil, unsent: 0, finished: true)).0?.tag?.text == "Done")
        #expect(await row(day(left: nil, sentAt: "2026-03-02", unsent: 0, finished: true)).0?.tag?.text == "Sent")
        // Decisions still to send: not Synced.
        #expect(await row(day(left: nil, landed: 3, unsent: 2, finished: true)).0?.tag?.text == "Done")
    }

    @Test func aDayWithEveryStackDecidedLeavesInProgress() async {
        let (found, model) = await row(day(left: 0, unsent: 2))
        #expect(model.inProgress.isEmpty)
        #expect(found?.tag?.text == "100%")                       // drafts waiting
        #expect(model.unsentDays.count == 1)                      // still listed in Send to Lightroom
        #expect(await row(day(left: 0, landed: 1, unsent: 0)).0?.tag?.text == "Synced")
        let (_, withOpen) = await row(day(left: 3))
        #expect(withOpen.inProgress.count == 1)
    }

    @Test func countsReadOneFrameAndOneStack() async {
        let one = await row(day(left: nil, finished: true, frames: 1, stacks: 1)).0
        #expect(one?.meta == "1 frame · 1 stack")
        #expect(CullFormat.count(2, "frame") == "2 frames")
    }
}
