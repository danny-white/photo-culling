import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Import status")
struct ImportStatusModelTests {
    private static let last = """
    "last":{"folder":"2026-11-26","finished_at":"2026-11-30T03:19:00+00:00","photo_count":400}
    """
    private static let idle = """
    {"state":"idle",\(last)}
    """
    private static let running = """
    {"state":"running","folder":"2026-11-30","step":"faces","step_number":4,"step_total":10,
     "done":120,"total":400,"started_at":"2026-11-30T22:00:00Z","updated_at":"2026-11-30T22:05:00+00:00",
     \(last)}
    """

    @MainActor
    private struct Rig {
        let pc = FakePC(.up)
        let transport: FakeTransport
        let link: ServerLink
        let model: ImportStatusModel
        let sleeper = ManualSleeper()

        init(_ replies: [String], setting: MemoryWorkOffline = MemoryWorkOffline()) {
            transport = FakeTransport { request, index in
                guard replies.indices.contains(index) else { throw TestFailure() }
                return (Data(replies[index].utf8), makeResponse(for: request))
            }
            link = ServerLink(baseURL: testBaseURL, network: pc, setting: setting)
            let client = CullingBayClient(
                baseURL: testBaseURL, transport: ServerLinkTransport(base: transport, gate: link.gate))
            model = ImportStatusModel(client: client, link: link, timeZone: TimeZone(secondsFromGMT: -8 * 3600)!,
                                      sleep: sleeper.sleep)
        }
    }

    @Test func fetchesOnEntryAndPollsEveryTenSecondsUntilIdle() async {
        let rig = Rig([Self.running, Self.running, Self.idle, Self.idle])
        await rig.link.start()
        let task = Task { await rig.model.monitor() }
        defer { task.cancel() }
        #expect(await rig.sleeper.waitFor(.seconds(10)))
        #expect(rig.model.banner == "Importing 30 Nov · faces · 120/400")
        #expect(rig.model.status?.stepNumber == 4)
        #expect(rig.model.status?.stepTotal == 10)
        #expect(rig.model.status?.last?.photoCount == 400)
        #expect(await rig.transport.requests.count == 1)
        await rig.sleeper.release(.seconds(10))
        #expect(await rig.sleeper.waitFor(.seconds(10)))
        #expect(await rig.transport.requests.count == 2)
        await rig.sleeper.release(.seconds(10))
        await task.value
        #expect(rig.model.status?.state == .idle)
        #expect(rig.model.banner == nil)
        #expect(rig.model.lastImportText == "Last import: 26 Nov shoot, finished 29 Nov 19:19")
        #expect(await rig.sleeper.requested == [.seconds(10), .seconds(10)])

        await rig.model.monitor()
        let requests = await rig.transport.requests
        #expect(requests.map { $0.url?.path } == Array(repeating: "/m/api/ingest-status", count: 4))
        #expect(requests.allSatisfy { $0.httpMethod == "GET" })
        #expect(await rig.sleeper.waiting.isEmpty)
    }

    @Test func waitingAndStalledDoNotPoll() async {
        let rig = Rig([
            #"{"state":"waiting_copy","folder":"2026-11-30"}"#,
            #"{"state":"stalled","folder":"2026-11-30","step":"faces"}"#,
        ])
        await rig.link.start()
        await rig.model.monitor()
        #expect(rig.model.banner == "Waiting for the card copy to finish: 30 Nov")
        #expect(rig.model.lastImportText == "Last import: unavailable")
        await rig.model.monitor()
        #expect(rig.model.status?.state == .stalled)
        #expect(rig.model.banner == nil)
        #expect(await rig.sleeper.requested.isEmpty)
    }

    @Test func omitsMissingCountsAndPreservesAnUndatedFolderName() async {
        let rig = Rig([#"{"state":"running","folder":"Beach trip","step":"previews","total":400}"#])
        await rig.link.start()
        let task = Task { await rig.model.monitor() }
        defer { task.cancel() }
        #expect(await rig.sleeper.waitFor(.seconds(10)))
        #expect(rig.model.banner == "Importing Beach trip · previews")
        task.cancel()
        await task.value
        #expect(await rig.transport.requests.count == 1)
        #expect(await rig.sleeper.waiting.isEmpty)
    }

    @Test func workOfflineSkipsTheFirstFetchAndStopsPollingUntilReconnected() async {
        let setting = MemoryWorkOffline()
        setting.isOn = true
        let rig = Rig([Self.running, Self.idle], setting: setting)
        await rig.link.start()
        await rig.model.monitor()
        #expect(await rig.transport.requests.isEmpty)
        #expect(rig.pc.log.isEmpty)

        rig.link.setWorkingOffline(false)
        await rig.link.checkNow()
        let task = Task { await rig.model.monitor() }
        defer { task.cancel() }
        #expect(await rig.sleeper.waitFor(.seconds(10)))
        rig.link.setWorkingOffline(true)
        #expect(rig.model.banner == nil)
        #expect(rig.model.lastImportText == "Last import: 26 Nov shoot, finished 29 Nov 19:19")
        await rig.sleeper.release(.seconds(10))
        await task.value
        #expect(await rig.transport.requests.count == 1)

        rig.link.setWorkingOffline(false)
        await rig.link.checkNow()
        await rig.model.monitor()
        #expect(rig.model.status?.state == .idle)
        #expect(await rig.transport.requests.count == 2)
    }

    @Test func losingTheNetworkStopsAnActivePollAndSkipsForegroundFetches() async {
        let rig = Rig([Self.running])
        await rig.link.start()
        let task = Task { await rig.model.monitor() }
        defer { task.cancel() }
        #expect(await rig.sleeper.waitFor(.seconds(10)))
        rig.link.pathChanged(hasPath: false)
        #expect(rig.model.banner == nil)
        await rig.sleeper.release(.seconds(10))
        await task.value
        await rig.model.monitor()
        #expect(await rig.transport.requests.count == 1)
        #expect(await rig.sleeper.requested == [.seconds(10)])
    }
}
