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
