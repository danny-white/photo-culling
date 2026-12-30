import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

@Suite("Management Contract & Client Tests")
struct ManagementTests {
    // MARK: - Test Doubles

    private struct RecordedRequest: Sendable {
        let method: String
        let url: URL
        let headers: Headers
        let body: Data?
    }

    /// Header names have no case, and Foundation on Linux rewrites it.
    private struct Headers: Sendable {
        let all: [String: String]
        subscript(name: String) -> String? { all.first { $0.key.lowercased() == name.lowercased() }?.value }
    }

    private actor MockTransport: ManagementTransport {
        typealias Handler = @Sendable (URLRequest) async throws -> (Data, URLResponse)

        private let handler: Handler
        private(set) var requests: [RecordedRequest] = []

        init(handler: @escaping Handler) {
            self.handler = handler
        }

        func data(for request: URLRequest) async throws -> (Data, URLResponse) {
            let recorded = RecordedRequest(
                method: request.httpMethod ?? "",
                url: request.url!,
                headers: Headers(all: request.allHTTPHeaderFields ?? [:]),
                body: request.httpBody
            )
            requests.append(recorded)
            return try await handler(request)
        }

        func requestCount() -> Int {
            requests.count
        }

        func lastRequest() -> RecordedRequest? {
            requests.last
        }
    }

    private static let testBaseURL = URL(string: "http://100.114.241.41:8794")!

    private static func httpResponse(url: URL, statusCode: Int) -> HTTPURLResponse {
        HTTPURLResponse(
            url: url,
            statusCode: statusCode,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"]
        )!
    }

    private static let fullContractJSON = """
    {
      "csrf": "opaque-csrf-token",
      "mac_online": true,
      "auto_enabled": true,
      "auto_paused": false,
      "actions": [
        {"id": "publish", "enabled": true, "reason": null},
        {"id": "cull-import", "enabled": true, "reason": null},
        {"id": "mirror", "enabled": true, "reason": null},
        {"id": "taildrop", "enabled": true, "reason": null},
        {"id": "card", "enabled": false, "reason": "No camera card mounted on Mini PC"},
        {"id": "import-sd", "enabled": true, "reason": null}
      ],
      "tasks": [
        {
          "id": "task-1",
          "title": "Camera card",
          "source": "Automatic",
          "state": "Running",
          "detail": "22 of 42 verified",
          "progress": 0.5,
          "updated": "2026-12-27T17:00:00Z",
          "active": true
        },
        {
          "id": "task-2",
          "title": "Publish Lightroom Photos",
          "source": "Manual",
          "state": "Completed",
          "detail": "18 exported",
          "updated": "2026-12-27T16:45:00.250Z",
          "active": false
        }
      ],
      "alerts": [
        {
          "id": "alert-1",
          "title": "Card import failed",
          "message": "Check the card.",
          "created": "2026-12-27T17:00:00Z"
        }
      ]
    }
    """

    // MARK: - Contract Decoding Tests

    @Test("Decodes full management snapshot and preserves ordering")
    func decodesFullContractSnapshot() async throws {
        let transport = MockTransport { request in
            let data = Data(Self.fullContractJSON.utf8)
            return (data, Self.httpResponse(url: request.url!, statusCode: 200))
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        let snapshot = try await client.fetchSnapshot()

        let recorded = try #require(await transport.lastRequest())
        #expect(recorded.method == "GET")
        #expect(recorded.url.absoluteString == "http://100.114.241.41:8794/api/management")
        #expect(recorded.headers["Accept"] == "application/json")

        #expect(snapshot.csrf == "opaque-csrf-token")
        #expect(snapshot.macOnline == true)
        #expect(snapshot.autoEnabled == true)
        #expect(snapshot.autoPaused == false)
        #expect(snapshot.actions.count == 6)
        #expect(snapshot.publishAction?.id == .publish)
        #expect(snapshot.manualOverrideActions.map(\.id) == [.cullImport, .mirror, .taildrop, .card, .importSD])
        #expect(snapshot.actions[4].enabled == false)
        #expect(snapshot.actions[4].reason == "No camera card mounted on Mini PC")

        #expect(snapshot.tasks.map(\.id) == ["task-1", "task-2"])
        #expect(snapshot.activeTasks.count == 1)
        #expect(snapshot.recentTasks.count == 1)
        #expect(snapshot.tasks[0].progress == 0.5)
        #expect(snapshot.tasks[1].progress == nil)

        #expect(snapshot.alerts.count == 1)
        #expect(snapshot.alerts[0].id == "alert-1")
        #expect(snapshot.alerts[0].title == "Card import failed")
        #expect(snapshot.alerts[0].message == "Check the card.")
    }

    @Test("Decodes unknown future action IDs without failing")
    func decodesUnknownActionID() async throws {
        let json = """
        {
          "csrf": "t1",
          "mac_online": false,
          "auto_enabled": false,
          "auto_paused": false,
          "actions": [
            {"id": "future-sync", "enabled": true, "reason": "Beta"}
          ],
          "tasks": [],
          "alerts": []
        }
        """
        let transport = MockTransport { request in
            (Data(json.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        let snapshot = try await client.fetchSnapshot()
        #expect(snapshot.actions.count == 1)
        #expect(snapshot.actions[0].id == ManagementActionID(rawValue: "future-sync"))
        #expect(snapshot.actions[0].id.displayTitle == "Future Sync")
        #expect(snapshot.actions[0].reason == "Beta")
    }

    @Test("Throws decodingError when required field is missing")
    func missingRequiredFieldThrowsDecodingError() async throws {
        let invalidJSON = """
        {
          "mac_online": true,
          "auto_enabled": true,
          "auto_paused": false,
          "actions": [],
          "tasks": [],
          "alerts": []
        }
        """
        let transport = MockTransport { request in
            (Data(invalidJSON.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        await #expect(throws: ManagementError.self) {
            _ = try await client.fetchSnapshot()
        }
    }

    // MARK: - Action & Header Request Behavior

    @Test("POST action sends X-CSRF-Token, X-Culling-Bay: 1, and empty JSON object", arguments: [
        ManagementActionID.publish,
        .cullImport,
        .mirror,
        .taildrop,
        .card,
        .importSD
    ])
    func actionPostIncludesRequiredHeadersAndEmptyJSON(actionID: ManagementActionID) async throws {
        let transport = MockTransport { request in
            if request.httpMethod == "GET" {
                return (Data(Self.fullContractJSON.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
            }
            let ok = #"{"ok":true,"message":"Started"}"#
            return (Data(ok.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)
        _ = try await client.fetchSnapshot()

        let outcome = try await client.performAction(actionID)
        #expect(outcome == .succeeded(message: "Started"))

        let post = try #require(await transport.lastRequest())
        #expect(post.method == "POST")
        #expect(post.url.absoluteString == "http://100.114.241.41:8794/api/\(actionID.rawValue)")
        #expect(post.headers["X-CSRF-Token"] == "opaque-csrf-token")
        #expect(post.headers["X-Culling-Bay"] == "1")
        #expect(post.headers["Content-Type"] == "application/json")
        let bodyData = try #require(post.body)
        #expect(String(data: bodyData, encoding: .utf8) == "{}")
    }

    @Test("Auto-sync pause and resume POST /api/auto-sync with paused payload and headers")
    func autoSyncPauseAndResumeRequestShape() async throws {
        let transport = MockTransport { request in
            if request.httpMethod == "GET" {
                return (Data(Self.fullContractJSON.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
            }
            return (Data(#"{"ok":true}"#.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)
        _ = try await client.fetchSnapshot()

        let pauseOutcome = try await client.setAutoSyncPaused(true)
        #expect(pauseOutcome == .succeeded(message: nil))
        let pauseRequest = try #require(await transport.lastRequest())
        #expect(pauseRequest.method == "POST")
        #expect(pauseRequest.url.absoluteString == "http://100.114.241.41:8794/api/auto-sync")
        #expect(pauseRequest.headers["X-CSRF-Token"] == "opaque-csrf-token")
        #expect(pauseRequest.headers["X-Culling-Bay"] == "1")
        let pauseBody = try JSONDecoder().decode([String: Bool].self, from: try #require(pauseRequest.body))
        #expect(pauseBody == ["paused": true])

        let resumeOutcome = try await client.setAutoSyncPaused(false)
        #expect(resumeOutcome == .succeeded(message: nil))
        let resumeRequest = try #require(await transport.lastRequest())
        let resumeBody = try JSONDecoder().decode([String: Bool].self, from: try #require(resumeRequest.body))
        #expect(resumeBody == ["paused": false])
    }

    // MARK: - Approval Flow & No Automatic Replay

    @Test("Approve response requires explicit confirmation and never automatically replays")
    func approveResponseDoesNotAutoReplay() async throws {
        let transport = MockTransport { request in
            if request.httpMethod == "GET" {
                return (Data(Self.fullContractJSON.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
            }
            let body = try JSONDecoder().decode([String: Int].self, from: request.httpBody ?? Data())
            if body["approve"] == 42 {
                return (
                    Data(#"{"ok":true,"message":"Mirrored 42 removals"}"#.utf8),
                    Self.httpResponse(url: request.url!, statusCode: 200)
                )
            }
            return (
                Data(#"{"ok":false,"error":"42 picked files would be removed. Confirm to continue.","approve":42}"#.utf8),
                Self.httpResponse(url: request.url!, statusCode: 409)
            )
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)
        _ = try await client.fetchSnapshot()

        let firstOutcome = try await client.performAction(.mirror)
        #expect(
            firstOutcome == .requiresApproval(
                count: 42,
                reason: "42 picked files would be removed. Confirm to continue."
            )
        )
        // 1 GET + 1 POST: strictly no automatic replay.
        #expect(await transport.requestCount() == 2)

        let confirmedOutcome = try await client.performAction(.mirror, approve: 42)
        #expect(confirmedOutcome == .succeeded(message: "Mirrored 42 removals"))
        #expect(await transport.requestCount() == 3)

        let confirmRequest = try #require(await transport.lastRequest())
        #expect(confirmRequest.headers["X-Culling-Bay"] == "1")
        #expect(confirmRequest.headers["X-CSRF-Token"] == "opaque-csrf-token")
        let confirmBody = try JSONDecoder().decode([String: Int].self, from: try #require(confirmRequest.body))
        #expect(confirmBody == ["approve": 42])
    }

    // MARK: - Failure Handling

    @Test("Action before fetching CSRF token throws missingCSRFToken without network call")
    func actionWithoutCSRFTokenFailsLocally() async throws {
        let transport = MockTransport { _ in
            Issue.record("Transport should not be invoked when CSRF token is missing")
            throw URLError(.unknown)
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        await #expect(throws: ManagementError.missingCSRFToken) {
            _ = try await client.performAction(.publish)
        }
        await #expect(throws: ManagementError.missingCSRFToken) {
            _ = try await client.setAutoSyncPaused(true)
        }
        #expect(await transport.requestCount() == 0)
    }

    @Test("Preserves server error message when ok is false")
    func preservesServerErrorReason() async throws {
        let transport = MockTransport { request in
            if request.httpMethod == "GET" {
                return (Data(Self.fullContractJSON.utf8), Self.httpResponse(url: request.url!, statusCode: 200))
            }
            return (
                Data(#"{"ok":false,"error":"Lightroom catalog is locked on Mac."}"#.utf8),
                Self.httpResponse(url: request.url!, statusCode: 409)
            )
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)
        _ = try await client.fetchSnapshot()

        await #expect(
            throws: ManagementError.serverError(
                message: "Lightroom catalog is locked on Mac.",
                statusCode: 409
            )
        ) {
            _ = try await client.performAction(.cullImport)
        }
    }

    @Test("Maps URLError network failure to offline error")
    func mapsNetworkFailureToOffline() async throws {
        let transport = MockTransport { _ in
            throw URLError(.cannotConnectToHost)
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        do {
            _ = try await client.fetchSnapshot()
            Issue.record("Expected offline ManagementError")
        } catch let error as ManagementError {
            #expect(error.isOffline)
        }
    }

    @Test("HTTP 503 plain text response reports offline httpError")
    func maps503ToOfflineHTTPError() async throws {
        let transport = MockTransport { request in
            (Data("Service Unavailable".utf8), Self.httpResponse(url: request.url!, statusCode: 503))
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        do {
            _ = try await client.fetchSnapshot()
            Issue.record("Expected httpError")
        } catch let error as ManagementError {
            #expect(error == .httpError(statusCode: 503, message: "Service Unavailable"))
            #expect(error.isOffline)
        }
    }

    @Test("Propagates CancellationError without wrapping as offline")
    func propagatesCancellationError() async throws {
        let transport = MockTransport { _ in
            throw URLError(.cancelled)
        }
        let client = ManagementClient(baseURL: Self.testBaseURL, transport: transport)

        await #expect(throws: CancellationError.self) {
            _ = try await client.fetchSnapshot()
        }
    }
}
