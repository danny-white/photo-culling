import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

// MARK: - Action Identifiers & Metadata

public struct ManagementActionID: RawRepresentable, Codable, Sendable, Hashable, ExpressibleByStringLiteral {
    public let rawValue: String

    public init(rawValue: String) {
        self.rawValue = rawValue
    }

    public init(stringLiteral value: String) {
        self.rawValue = value
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        self.rawValue = try container.decode(String.self)
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(rawValue)
    }

    public static let publish: Self = "publish"
    public static let cullImport: Self = "cull-import"
    public static let mirror: Self = "mirror"
    public static let taildrop: Self = "taildrop"
    public static let card: Self = "card"
    public static let importSD: Self = "import-sd"

    public var isPrimaryPublish: Bool {
        self == .publish
    }

    public var isNormallyAutomatic: Bool {
        self != .publish
    }

    public var displayTitle: String {
        switch self {
        case .publish:
            return "Publish Lightroom Photos"
        case .cullImport:
            return "Import Culls to Lightroom"
        case .mirror:
            return "Mirror Picked"
        case .taildrop:
            return "Import from Taildrop"
        case .card:
            return "Import SD Card"
        case .importSD:
            return "Import SD Card"
        default:
            return rawValue
                .split(separator: "-")
                .map { $0.capitalized }
                .joined(separator: " ")
        }
    }

    public var hostBadge: String? {
        switch self {
        case .card:
            return "Mini PC"
        case .importSD:
            return "Mac"
        default:
            return nil
        }
    }

    public var subtitle: String {
        switch self {
        case .publish:
            return "Manual export of edited Lightroom photos"
        case .cullImport:
            return "Apply sent picks and merges"
        case .mirror:
            return "Update Picked from Smart Picked"
        case .taildrop:
            return "Check the mini PC inbox now"
        case .card:
            return "Retry the card in the reader"
        case .importSD:
            return "Use the Mac’s card reader"
        default:
            return "Manual workflow action"
        }
    }

    public var systemImage: String {
        switch self {
        case .publish:
            return "paperplane.fill"
        case .cullImport:
            return "square.and.arrow.down.on.square"
        case .mirror:
            return "arrow.triangle.2.circlepath"
        case .taildrop:
            return "tray.and.arrow.down"
        case .card:
            return "memorychip"
        case .importSD:
            return "sdcard"
        default:
            return "play.circle"
        }
    }
}

// MARK: - API Models

public struct ManagementAction: Codable, Sendable, Equatable, Identifiable {
    public let id: ManagementActionID
    public let enabled: Bool
    public let reason: String?

    public init(id: ManagementActionID, enabled: Bool, reason: String? = nil) {
        self.id = id
        self.enabled = enabled
        self.reason = reason
    }
}

public struct ManagementTask: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let title: String
    public let source: String
    public let state: String
    public let detail: String
    public let progress: Double?
    public let updated: Date
    public let active: Bool

    public init(
        id: String,
        title: String,
        source: String,
        state: String,
        detail: String,
        progress: Double? = nil,
        updated: Date,
        active: Bool
    ) {
        self.id = id
        self.title = title
        self.source = source
        self.state = state
        self.detail = detail
        self.progress = progress
        self.updated = updated
        self.active = active
    }

    public var clampedProgress: Double? {
        progress.map { min(max($0, 0), 1) }
    }
}

public struct ManagementAlert: Codable, Sendable, Equatable, Identifiable {
    public let id: String
    public let title: String
    public let message: String
    public let created: Date

    public init(id: String, title: String, message: String, created: Date) {
        self.id = id
        self.title = title
        self.message = message
        self.created = created
    }
}

public struct ManagementSnapshot: Codable, Sendable, Equatable {
    public let csrf: String
    public let macOnline: Bool
    public let autoEnabled: Bool
    public let autoPaused: Bool
    public let actions: [ManagementAction]
    public let tasks: [ManagementTask]
    public let alerts: [ManagementAlert]

    public init(
        csrf: String,
        macOnline: Bool,
        autoEnabled: Bool,
        autoPaused: Bool,
        actions: [ManagementAction],
        tasks: [ManagementTask],
        alerts: [ManagementAlert]
    ) {
        self.csrf = csrf
        self.macOnline = macOnline
        self.autoEnabled = autoEnabled
        self.autoPaused = autoPaused
        self.actions = actions
        self.tasks = tasks
        self.alerts = alerts
    }

    enum CodingKeys: String, CodingKey {
        case csrf
        case macOnline = "mac_online"
        case autoEnabled = "auto_enabled"
        case autoPaused = "auto_paused"
        case actions
        case tasks
        case alerts
    }

    public var publishAction: ManagementAction? {
        actions.first { $0.id == .publish }
    }

    public var manualOverrideActions: [ManagementAction] {
        actions.filter { $0.id != .publish }
    }

    public var activeTasks: [ManagementTask] {
        tasks.filter(\.active)
    }

    public var recentTasks: [ManagementTask] {
        tasks.filter { !$0.active }
    }
}

public struct ManagementCommandResponse: Codable, Sendable, Equatable {
    public let ok: Bool
    public let message: String?
    public let error: String?
    public let approve: Int?

    public init(
        ok: Bool,
        message: String? = nil,
        error: String? = nil,
        approve: Int? = nil
    ) {
        self.ok = ok
        self.message = message
        self.error = error
        self.approve = approve
    }
}

public enum ManagementActionOutcome: Sendable, Equatable {
    case succeeded(message: String?)
    case requiresApproval(count: Int, reason: String)
}

// MARK: - Errors

public enum ManagementError: Error, LocalizedError, Sendable, Equatable {
    case missingCSRFToken
    case invalidResponse
    case offline(String)
    case serverError(message: String, statusCode: Int)
    case httpError(statusCode: Int, message: String?)
    case decodingError(String)

    public var isOffline: Bool {
        switch self {
        case .offline:
            return true
        case .httpError(let statusCode, _), .serverError(_, let statusCode):
            return statusCode == 502 || statusCode == 503 || statusCode == 504
        default:
            return false
        }
    }

    public var errorDescription: String? {
        switch self {
        case .missingCSRFToken:
            return "Missing CSRF token. Refresh management status before running an action."
        case .invalidResponse:
            return "Received an invalid response from Photo Workflow."
        case .offline(let reason):
            return "Photo Workflow is unreachable: \(reason)"
        case .serverError(let message, _):
            return message
        case .httpError(let statusCode, let message):
            if let message, !message.isEmpty {
                return "HTTP \(statusCode): \(message)"
            }
            return "HTTP \(statusCode): \(HTTPURLResponse.localizedString(forStatusCode: statusCode))"
        case .decodingError(let reason):
            return "Unable to decode Photo Workflow response: \(reason)"
        }
    }
}

// MARK: - Transport & Client

public protocol ManagementTransport: Sendable {
    func data(for request: URLRequest) async throws -> (Data, URLResponse)
}

public struct URLSessionManagementTransport: ManagementTransport {
    private let session: URLSession

    public init(session: URLSession? = nil) {
        if let session {
            self.session = session
        } else {
            let configuration = URLSessionConfiguration.ephemeral
            configuration.timeoutIntervalForRequest = 10
            configuration.timeoutIntervalForResource = 65
            self.session = URLSession(configuration: configuration)
        }
    }

    public func data(for request: URLRequest) async throws -> (Data, URLResponse) {
        try await session.data(for: request)
    }
}

public protocol ManagementClientProtocol: Sendable {
    func fetchSnapshot() async throws -> ManagementSnapshot
    func performAction(_ id: ManagementActionID, approve: Int?) async throws -> ManagementActionOutcome
    func setAutoSyncPaused(_ paused: Bool) async throws -> ManagementActionOutcome
}

public extension ManagementClientProtocol {
    func performAction(_ id: ManagementActionID) async throws -> ManagementActionOutcome {
        try await performAction(id, approve: nil)
    }
}

public actor ManagementClient: ManagementClientProtocol {
    public static let defaultBaseURL = URL(string: "http://100.114.241.41:8794")!

    private let baseURL: URL
    private let transport: any ManagementTransport
    private var cachedCSRFToken: String?

    public init(
        baseURL: URL = ManagementClient.defaultBaseURL,
        transport: any ManagementTransport = URLSessionManagementTransport()
    ) {
        self.baseURL = baseURL
        self.transport = transport
    }

    public var currentCSRFToken: String? {
        cachedCSRFToken
    }

    public func fetchSnapshot() async throws -> ManagementSnapshot {
        let url = baseURL
            .appendingPathComponent("api")
            .appendingPathComponent("management")

        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.setValue("application/json", forHTTPHeaderField: "Accept")

        let (data, response) = try await execute(request)

        guard (200...299).contains(response.statusCode) else {
            throw decodeFailure(from: data, statusCode: response.statusCode)
        }

        do {
            let snapshot = try ManagementCoding.makeDecoder().decode(ManagementSnapshot.self, from: data)
            cachedCSRFToken = snapshot.csrf
            return snapshot
        } catch {
            throw ManagementError.decodingError(error.localizedDescription)
        }
    }

    public func performAction(
        _ id: ManagementActionID,
        approve: Int? = nil
    ) async throws -> ManagementActionOutcome {
        try await performAction(id, approve: approve, csrfToken: nil)
    }

    public func performAction(
        _ id: ManagementActionID,
        approve: Int? = nil,
        csrfToken: String? = nil
    ) async throws -> ManagementActionOutcome {
        guard [ManagementActionID.publish, .cullImport, .mirror, .taildrop, .card, .importSD].contains(id)
        else { throw ManagementError.invalidResponse }
        let token = try resolveCSRFToken(explicit: csrfToken)
        let url = baseURL
            .appendingPathComponent("api")
            .appendingPathComponent(id.rawValue)

        let bodyData = try ManagementCoding.makeEncoder().encode(ActionRequestBody(approve: approve))
        let request = makePostRequest(url: url, csrfToken: token, body: bodyData)
        return try await sendCommand(request)
    }

    public func setAutoSyncPaused(_ paused: Bool) async throws -> ManagementActionOutcome {
        try await setAutoSyncPaused(paused, csrfToken: nil)
    }

    public func setAutoSyncPaused(
        _ paused: Bool,
        csrfToken: String? = nil
    ) async throws -> ManagementActionOutcome {
        let token = try resolveCSRFToken(explicit: csrfToken)
        let url = baseURL
            .appendingPathComponent("api")
            .appendingPathComponent("auto-sync")

        let bodyData = try ManagementCoding.makeEncoder().encode(AutoSyncRequestBody(paused: paused))
        let request = makePostRequest(url: url, csrfToken: token, body: bodyData)
        return try await sendCommand(request)
    }

    // MARK: - Private Helpers

    private func resolveCSRFToken(explicit: String?) throws -> String {
        let candidate = explicit ?? cachedCSRFToken
        guard let token = candidate, !token.isEmpty else {
            throw ManagementError.missingCSRFToken
        }
        return token
    }

    private func makePostRequest(url: URL, csrfToken: String, body: Data) -> URLRequest {
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 60
        request.httpBody = body
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.setValue(csrfToken, forHTTPHeaderField: "X-CSRF-Token")
        request.setValue("1", forHTTPHeaderField: "X-Culling-Bay")
        return request
    }

    private func sendCommand(_ request: URLRequest) async throws -> ManagementActionOutcome {
        let (data, response) = try await execute(request)

        let decoded: ManagementCommandResponse
        do {
            decoded = try ManagementCoding.makeDecoder().decode(ManagementCommandResponse.self, from: data)
        } catch {
            if (200...299).contains(response.statusCode) {
                throw ManagementError.decodingError(error.localizedDescription)
            }
            throw decodeFailure(from: data, statusCode: response.statusCode)
        }

        if let approveCount = decoded.approve, !decoded.ok {
            let reason = decoded.error ?? decoded.message ?? "Confirmation required for \(approveCount) items."
            return .requiresApproval(count: approveCount, reason: reason)
        }

        guard (200...299).contains(response.statusCode), decoded.ok else {
            let message = decoded.error ?? decoded.message ?? HTTPURLResponse.localizedString(forStatusCode: response.statusCode)
            throw ManagementError.serverError(message: message, statusCode: response.statusCode)
        }

        return .succeeded(message: decoded.message)
    }

    private func execute(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let data: Data
        let urlResponse: URLResponse
        do {
            (data, urlResponse) = try await transport.data(for: request)
        } catch is CancellationError {
            throw CancellationError()
        } catch let urlError as URLError {
            if urlError.code == .cancelled {
                throw CancellationError()
            }
            throw ManagementError.offline(urlError.localizedDescription)
        } catch {
            throw ManagementError.offline(error.localizedDescription)
        }

        guard let httpResponse = urlResponse as? HTTPURLResponse else {
            throw ManagementError.invalidResponse
        }

        return (data, httpResponse)
    }

    private func decodeFailure(from data: Data, statusCode: Int) -> ManagementError {
        if let commandResponse = try? ManagementCoding.makeDecoder().decode(ManagementCommandResponse.self, from: data),
           let serverMessage = commandResponse.error ?? commandResponse.message,
           !serverMessage.isEmpty {
            return .serverError(message: serverMessage, statusCode: statusCode)
        }

        let bodyText = String(data: data, encoding: .utf8)?
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return .httpError(statusCode: statusCode, message: bodyText?.isEmpty == false ? bodyText : nil)
    }
}

// MARK: - Coding Helpers

private struct ActionRequestBody: Encodable {
    let approve: Int?

    enum CodingKeys: String, CodingKey {
        case approve
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        if let approve {
            try container.encode(approve, forKey: .approve)
        }
    }
}

private struct AutoSyncRequestBody: Encodable {
    let paused: Bool
}

private enum ManagementCoding {
    static func makeDecoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .custom { decoder in
            let container = try decoder.singleValueContainer()
            let string = try container.decode(String.self)

            let fractional = ISO8601DateFormatter()
            fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            if let date = fractional.date(from: string) {
                return date
            }

            let standard = ISO8601DateFormatter()
            standard.formatOptions = [.withInternetDateTime]
            if let date = standard.date(from: string) {
                return date
            }

            throw DecodingError.dataCorruptedError(
                in: container,
                debugDescription: "Invalid ISO8601 date string: \(string)"
            )
        }
        return decoder
    }

    static func makeEncoder() -> JSONEncoder {
        JSONEncoder()
    }
}
