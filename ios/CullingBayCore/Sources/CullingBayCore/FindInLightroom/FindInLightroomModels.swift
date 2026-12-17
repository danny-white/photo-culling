import Foundation

/// `GET /m/api/find-in-lightroom` (DAN-427): which Lightroom Classic photo a Culling Bay or Highlights
/// photo is, and what Lightroom last said about it. Everything is read-only and passive; the server
/// never asks the Mac, so `freshness` says how old the answer is.
public struct FindInLightroomResult: Codable, Sendable, Hashable {
    /// `exact`, `base-stem` (a published JPEG matched by its stem), `ambiguous` or `unmatched`.
    public let match: String
    public let photo: FoundPhoto?
    /// More than one photo fits a published file; the app never picks one for you.
    public let candidates: [Candidate]
    public let freshness: Freshness
    public let lightroom: LightroomState?
    /// The server's status code; see `FindInLightroomStatus`.
    public let status: String
    /// Action codes in the order to show them; see `FindInLightroomStep.Action`.
    public let nextSteps: [String]
    public let query: Query?
    /// A file in the same folder with the same capture second, offered as a hint and never as a match.
    public let hint: Hint?
    /// Always `unconfirmed`: Classic cannot say whether the photo reached Lightroom on the phone.
    public let cloud: String

    public struct FoundPhoto: Codable, Sendable, Hashable {
        public let id: Int
        public let folder: String
        public let file: String
        public let date: String?
        public let captured: String?
    }

    public struct Candidate: Codable, Sendable, Hashable, Identifiable {
        public let id: Int
        public let folder: String
        public let file: String
        public let date: String?
        public let captured: String?

        public init(id: Int, folder: String, file: String, date: String?, captured: String?) {
            self.id = id; self.folder = folder; self.file = file; self.date = date; self.captured = captured
        }
    }

    public struct Freshness: Codable, Sendable, Hashable {
        /// `fresh`, `stale` or `unknown`.
        public let state: String
        public let generatedAt: String?
        public let ageS: Int?

        enum CodingKeys: String, CodingKey { case state, generatedAt = "generated_at", ageS = "age_s" }
    }

    public struct LightroomState: Codable, Sendable, Hashable {
        /// `in`, `absent` or `unknown`.
        public let catalog: String
        public let pick: Int?
        public let rating: Int?
        public let capture: String?
        public let inSmart: Bool?
        public let inPicked: Bool?
        public let virtualCopies: [VirtualCopy]

        public struct VirtualCopy: Codable, Sendable, Hashable {
            public let copyName: String
            public let pick: Int
            public let rating: Int
            public let inPicked: Bool

            enum CodingKeys: String, CodingKey { case copyName = "copy_name", pick, rating, inPicked = "in_picked" }
        }

        enum CodingKeys: String, CodingKey {
            case catalog, pick, rating, capture, inSmart = "in_smart", inPicked = "in_picked"
            case virtualCopies = "virtual_copies"
        }

        public init(from decoder: any Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            catalog = try c.decode(String.self, forKey: .catalog)
            pick = try c.decodeIfPresent(Int.self, forKey: .pick)
            rating = try c.decodeIfPresent(Int.self, forKey: .rating)
            capture = try c.decodeIfPresent(String.self, forKey: .capture)
            inSmart = try c.decodeIfPresent(Bool.self, forKey: .inSmart)
            inPicked = try c.decodeIfPresent(Bool.self, forKey: .inPicked)
            virtualCopies = try c.decodeIfPresent([VirtualCopy].self, forKey: .virtualCopies) ?? []
        }
    }

    public struct Query: Codable, Sendable, Hashable {
        /// What to type in Lightroom's search: the whole file name, extension included, because
        /// Lightroom mobile's search is far more specific with it (`DSC06034` found 32 photos).
        public let text: String
        public let file: String
        /// `YYYY-MM-DD` and `HH:MM:SS`, Lightroom's own capture time when it reported one.
        public let date: String?
        public let time: String?
        /// False until Danny has tried it in Lightroom on the phone.
        public let syntaxVerified: Bool

        enum CodingKeys: String, CodingKey { case text, file, date, time, syntaxVerified = "syntax_verified" }
    }

    public struct Hint: Codable, Sendable, Hashable {
        public let file: String
        public let captured: String?
    }

    enum CodingKeys: String, CodingKey {
        case match, photo, candidates, freshness, lightroom, status
        case nextSteps = "next_steps"
        case query, hint, cloud
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        match = try c.decode(String.self, forKey: .match)
        photo = try c.decodeIfPresent(FoundPhoto.self, forKey: .photo)
        candidates = try c.decodeIfPresent([Candidate].self, forKey: .candidates) ?? []
        freshness = try c.decode(Freshness.self, forKey: .freshness)
        lightroom = try? c.decodeIfPresent(LightroomState.self, forKey: .lightroom)
        status = try c.decode(String.self, forKey: .status)
        nextSteps = try c.decodeIfPresent([String].self, forKey: .nextSteps) ?? []
        query = try c.decodeIfPresent(Query.self, forKey: .query)
        hint = try c.decodeIfPresent(Hint.self, forKey: .hint)
        cloud = try c.decodeIfPresent(String.self, forKey: .cloud) ?? "unconfirmed"
    }
}

extension CullingBayClient {
    /// Which Lightroom photo a library photo is (Practice, Cull, the gallery).
    public func findInLightroom(id: Int) async throws -> FindInLightroomResult {
        let fetched: Fetched<FindInLightroomResult> = try await fetch(
            path: "/m/api/find-in-lightroom", query: [("id", String(id))])
        return fetched.value
    }

    /// Which Lightroom photo a published Highlights file is: `name` as published
    /// (`20250118-DSC03308.jpg`) and the day it was taken (`YYYY-MM-DD`).
    public func findInLightroom(name: String, date: String) async throws -> FindInLightroomResult {
        let fetched: Fetched<FindInLightroomResult> = try await fetch(
            path: "/m/api/find-in-lightroom", query: [("name", name), ("date", date)])
        return fetched.value
    }
}
