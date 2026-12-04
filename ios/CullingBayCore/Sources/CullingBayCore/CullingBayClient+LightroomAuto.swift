import Foundation

public struct LightroomAutoReceipt: Decodable, Sendable {
    public let id: String
    public let count: Int
    public let notInLightroom: [Int]

    private enum CodingKeys: String, CodingKey {
        case id, count
        case notInLightroom = "not_in_lightroom"
    }
}

public struct LightroomAutoRequest: Decodable, Identifiable, Sendable {
    public enum State: String, Decodable, Sendable {
        case waiting, done
    }

    public struct File: Decodable, Identifiable, Sendable {
        public enum State: String, Decodable, Sendable {
            case missing, failed
        }

        public let photoID: Int
        public let url: String?
        public let state: State?
        public let error: String?
        public var id: Int { photoID }

        public var issue: String? {
            switch state {
            case .missing: "Missing from Lightroom."
            case .failed: error.flatMap { $0.isEmpty ? nil : $0 } ?? "Lightroom couldn't make a JPEG."
            case nil: nil
            }
        }

        private enum CodingKeys: String, CodingKey {
            case photoID = "photo_id"
            case url, state, error
        }
    }

    public let id: String
    public let createdAt: Date
    public let count: Int
    public let state: State
    public let doneAt: Date?
    public let files: [File]

    private enum CodingKeys: String, CodingKey {
        case id, count, state, files
        case createdAt = "created_at"
        case doneAt = "done_at"
    }

    public init(from decoder: any Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        id = try values.decode(String.self, forKey: .id)
        count = try values.decode(Int.self, forKey: .count)
        state = try values.decode(State.self, forKey: .state)
        files = try values.decode([File].self, forKey: .files)
        createdAt = try Self.date(values.decode(String.self, forKey: .createdAt))
        doneAt = try values.decodeIfPresent(String.self, forKey: .doneAt).map(Self.date)
    }

    private static func date(_ value: String) throws -> Date {
        let withFraction = Date.ISO8601FormatStyle(includingFractionalSeconds: true).timeZoneSeparator(.colon)
        if let fractional = try? Date(value, strategy: withFraction) {
            return fractional
        }
        return try Date(value, strategy: .iso8601.timeZoneSeparator(.colon))
    }
}

extension CullingBayClient {
    public func requestLightroomAuto(ids: [Int], removeLocation: Bool) async throws -> LightroomAutoReceipt {
        try await writeJSON(
            method: "POST", path: "/m/api/lr-auto",
            body: LightroomAutoBody(ids: ids, removeLocation: removeLocation), staling: .nothing)
    }

    public func lightroomAutoRequests() async throws -> [LightroomAutoRequest] {
        let result: Fetched<LightroomAutoList> = try await fetch(path: "/m/api/lr-auto")
        return result.value.requests
    }

    public func deleteLightroomAuto(id: String) async throws {
        _ = try await sendWrite(writeRequest(method: "DELETE", path: "/m/api/lr-auto/\(id)"))
    }
}

private struct LightroomAutoBody: Encodable, Sendable {
    let ids: [Int]
    let size = ImageSize.large.rawValue
    let removeLocation: Bool

    enum CodingKeys: String, CodingKey {
        case ids, size
        case removeLocation = "remove_location"
    }
}

private struct LightroomAutoList: Decodable, Sendable {
    let requests: [LightroomAutoRequest]
}
