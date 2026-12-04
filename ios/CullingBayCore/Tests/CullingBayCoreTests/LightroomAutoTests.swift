import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Lightroom Auto")
struct LightroomAutoTests {
    @Test(arguments: [true, false])
    func postsIDsLargeSizeAndLocationOption(removeLocation: Bool) async throws {
        let transport = fixedTransport(status: 201, body: """
        {"id":"abc","count":2,"not_in_lightroom":[]}
        """)
        let action = LightroomAutoAction(ids: [7, 4], client: client(transport))
        await action.send(removeLocation: removeLocation)
        await action.send(removeLocation: removeLocation)
        let requests = await transport.requests
        #expect(requests.count == 1)
        let request = try #require(requests.first)
        #expect(request.httpMethod == "POST")
        #expect(request.url?.path == "/m/api/lr-auto")
        #expect(request.value(forHTTPHeaderField: "Content-Type") == "application/json")
        #expect(request.value(forHTTPHeaderField: "X-Culling-Bay") == "1")
        let payload = try #require(request.httpBody)
        let body = try #require(JSONSerialization.jsonObject(with: payload) as? [String: Any])
        #expect(Set(body.keys) == ["ids", "size", "remove_location"])
        #expect(body["ids"] as? [Int] == [7, 4])
        #expect(body["size"] as? String == "large")
        #expect(body["remove_location"] as? Bool == removeLocation)
        #expect(action.confirmation ==
                "Queued 2 photos for Lightroom. They'll be ready after Lightroom's next sync with Culling Bay.")
        #expect(action.missingWarning == nil)
    }

    @Test func reportsPhotosAbsentFromLightroom() async {
        let transport = fixedTransport(status: 201, body: """
        {"id":"abc","count":2,"not_in_lightroom":[4]}
        """)
        let action = LightroomAutoAction(ids: [7, 4], client: client(transport))
        await action.send(removeLocation: true)
        #expect(action.missingWarning == "1 of them aren't in Lightroom yet and will come back missing.")
    }

    @Test func acceptsFiftyButDoesNotSendFiftyOneOrZero() async {
        let transport = fixedTransport(status: 201, body: """
        {"id":"abc","count":50,"not_in_lightroom":[]}
        """)
        let client = client(transport)
        let excess = LightroomAutoAction(ids: Array(1...51), client: client)
        #expect(excess.limitMessage == "You can send up to 50 photos to Lightroom at once.")
        #expect(!excess.canSend)
        await excess.send(removeLocation: true)
        await LightroomAutoAction(ids: [], client: client).send(removeLocation: true)
        #expect(await transport.requests.isEmpty)
        let maximum = LightroomAutoAction(ids: Array(1...50), client: client)
        await maximum.send(removeLocation: true)
        #expect(maximum.receipt?.count == 50)
        #expect(await transport.requests.count == 1)
    }

    @Test func readsWaitingAndFinishedRequestsNewestFirst() async throws {
        let transport = fixedTransport(body: Self.list)
        let model = FromLightroomModel(client: client(transport))
        await model.refresh()
        #expect(model.loadError == nil)
        #expect(model.requests.map(\.id) == ["done", "waiting"])
        let done = try #require(model.requests.first)
        let waiting = try #require(model.requests.last)
        #expect(waiting.state == .waiting && waiting.count == 1 && waiting.doneAt == nil)
        #expect(waiting.files.map(\.photoID) == [9] && waiting.files.first?.url == nil)
        #expect(waiting.files.first?.issue == nil)
        #expect(done.state == .done && done.count == 3)
        #expect(done.doneAt == done.createdAt.addingTimeInterval(3600))
        #expect(done.files.map(\.state) == [nil, .missing, .failed])
        #expect(done.files.map(\.issue) == [nil, "Missing from Lightroom.", "Render failed."])
        let jpeg = try #require(model.exportItems(for: done).first)
        #expect(model.exportItems(for: done).count == 1)
        #expect(jpeg.photoID == 7 && jpeg.kind == .picture && jpeg.filename == "007.jpg")
        #expect(jpeg.url.absoluteString == testBaseURL.absoluteString + "/m/api/lr-auto/done/007.jpg")
    }

    @Test func settingsCountPersistsPickupAndIgnoresWaiting() async {
        let transport = fixedTransport(body: Self.list)
        let client = client(transport)
        var stored: Set<String> = []
        let model = FromLightroomModel(client: client, storePickedUp: { stored = $0 })
        await model.refresh()
        #expect(model.readyCount == 1)
        model.markPickedUp("waiting")
        #expect(model.readyCount == 1 && stored.isEmpty)
        model.markPickedUp("done")
        #expect(model.readyCount == 0 && stored == ["done"])
        let reopened = FromLightroomModel(client: client, pickedUp: stored)
        await reopened.refresh()
        #expect(reopened.readyCount == 0 && reopened.requests.count == 2)
    }

    @Test func deletesWithoutABodyAndUpdatesSettingsCount() async throws {
        let transport = FakeTransport { request, _ in
            if request.httpMethod == "DELETE" { return (Data(), makeResponse(for: request, status: 204)) }
            return (Data(Self.list.utf8), makeResponse(for: request))
        }
        let model = FromLightroomModel(client: client(transport))
        await model.refresh()
        await model.remove("done")
        #expect(model.requests.map(\.id) == ["waiting"] && model.readyCount == 0)
        #expect(model.removeError == nil)
        let request = try #require(await transport.requests.last)
        #expect(request.httpMethod == "DELETE" && request.url?.path == "/m/api/lr-auto/done")
        #expect(request.httpBody == nil)
        #expect(request.value(forHTTPHeaderField: "X-Culling-Bay") == "1")
    }

    @Test(arguments: [true, false])
    func serverLinkBlocksReadsWritesAndDownloadsWhileOffline(forced: Bool) async {
        let transport = fixedTransport()
        let setting = MemoryWorkOffline()
        setting.isOn = forced
        let link = ServerLink(baseURL: testBaseURL, network: transport, setting: setting)
        if !forced { link.pathChanged(hasPath: false) }
        defer { link.stop() }
        let client = client(ServerLinkTransport(base: transport, gate: link.gate))
        let action = LightroomAutoAction(ids: [7], client: client)
        let model = FromLightroomModel(client: client)
        let expected = forced ? ServerLink.forcedMessage : ServerLink.unreachableMessage
        await action.send(removeLocation: true)
        await model.refresh()
        await model.remove("done")
        #expect(action.receipt == nil && action.error == expected)
        #expect(model.loadError == expected && model.removeError == expected && model.readyCount == 0)
        await #expect(throws: CullingBayError.transport(expected)) {
            try await link.gate.perform { try await transport.send(URLRequest(url: testBaseURL)) }
        }
        #expect(await transport.requests.isEmpty)
    }

    private func client(_ transport: any HTTPTransport) -> CullingBayClient {
        CullingBayClient(baseURL: testBaseURL, transport: transport)
    }

    private nonisolated static let list = """
    {"requests":[
      {"id":"waiting","created_at":"2026-12-04T16:00:00+00:00","count":1,"state":"waiting",
       "done_at":null,"files":[{"photo_id":9}]},
      {"id":"done","created_at":"2026-12-04T17:00:00.123456+00:00","count":3,"state":"done",
       "done_at":"2026-12-04T18:00:00.123456+00:00","files":[
          {"photo_id":7,"url":"/m/api/lr-auto/done/007.jpg"},
          {"photo_id":4,"state":"missing"},
          {"photo_id":8,"state":"failed","error":"Render failed."}
       ]}
    ]}
    """
}
