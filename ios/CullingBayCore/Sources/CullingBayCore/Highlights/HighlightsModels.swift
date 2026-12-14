import Foundation

/// A single photo in the TV / Highlights album served by `photo-gallery` (`GET /api/albums/tv`).
public struct HighlightPhoto: Codable, Sendable, Hashable, Identifiable {
    /// Content- and mtime-derived identifier from `photo-gallery` (changes whenever the file is
    /// re-exported or replaced, so cached copies never go stale).
    public let id: String
    /// Relative image path on `photo-gallery`, e.g. `/img/tv/<id>`.
    public let url: String
    /// Original filename, e.g. `20150223-DSC_0116.jpg`.
    public let name: String
    public let width: Int?
    public let height: Int?
    public let bytes: Int
    public let mtime: String?
    public let takenAt: String?
    public let place: String?
    public let people: [String]
    public let favorite: Bool

    enum CodingKeys: String, CodingKey {
        case id, url, name, width, height, bytes, mtime
        case takenAt = "taken_at"
        case place, people, favorite
    }

    public init(
        id: String, url: String, name: String, width: Int? = nil, height: Int? = nil,
        bytes: Int = 0, mtime: String? = nil, takenAt: String? = nil, place: String? = nil,
        people: [String] = [], favorite: Bool = false
    ) {
        self.id = id
        self.url = url
        self.name = name
        self.width = width
        self.height = height
        self.bytes = bytes
        self.mtime = mtime
        self.takenAt = takenAt
        self.place = place
        self.people = people
        self.favorite = favorite
    }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(String.self, forKey: .id)
        url = try c.decode(String.self, forKey: .url)
        name = try c.decode(String.self, forKey: .name)
        width = try c.decodeIfPresent(Int.self, forKey: .width)
        height = try c.decodeIfPresent(Int.self, forKey: .height)
        bytes = try c.decodeIfPresent(Int.self, forKey: .bytes) ?? 0
        mtime = try c.decodeIfPresent(String.self, forKey: .mtime)
        takenAt = try c.decodeIfPresent(String.self, forKey: .takenAt)
        place = try c.decodeIfPresent(String.self, forKey: .place)
        people = try c.decodeIfPresent([String].self, forKey: .people) ?? []
        favorite = try c.decodeIfPresent(Bool.self, forKey: .favorite) ?? false
    }

    public var aspectRatio: Double? {
        guard let width, let height, width > 0, height > 0 else { return nil }
        return Double(width) / Double(height)
    }

    /// Human-readable capture date from `takenAt` (`YYYY-MM-DD` -> `Feb 23, 2015`).
    public var displayDate: String? {
        guard let takenAt, !takenAt.isEmpty else { return nil }
        return HighlightsFormat.date(takenAt)
    }

    /// Compact caption for the full-screen viewer: date, place, and people joined with ` · `.
    public var caption: String? {
        var parts: [String] = []
        if let displayDate { parts.append(displayDate) }
        if let place, !place.isEmpty { parts.append(place) }
        if !people.isEmpty { parts.append(people.joined(separator: ", ")) }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    /// Case-insensitive local search across date, place, people and filename.
    public func matches(_ query: String) -> Bool {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return true }
        let terms = trimmed.split(whereSeparator: \.isWhitespace).map { $0.lowercased() }
        let haystack = [
            takenAt ?? "",
            displayDate ?? "",
            place ?? "",
            people.joined(separator: " "),
            name,
        ].joined(separator: " ").lowercased()
        return terms.allSatisfy { haystack.contains($0) }
    }
}

/// Response payload of `GET /api/albums/<album>` on `photo-gallery`.
public struct HighlightsAlbum: Codable, Sendable, Equatable {
    public let album: String
    public let generatedAt: String
    public let photos: [HighlightPhoto]

    enum CodingKeys: String, CodingKey {
        case album
        case generatedAt = "generated_at"
        case photos
    }

    public init(album: String, generatedAt: String, photos: [HighlightPhoto]) {
        self.album = album
        self.generatedAt = generatedAt
        self.photos = photos
    }
}

/// What `HighlightsStore` persists in `album.json`.
public struct CachedHighlightsAlbum: Codable, Sendable, Equatable {
    public let album: HighlightsAlbum
    public let etag: String?
    public let syncedAt: Date

    public init(album: HighlightsAlbum, etag: String?, syncedAt: Date) {
        self.album = album
        self.etag = etag
        self.syncedAt = syncedAt
    }
}

/// Two cached image sizes per Highlight photo: grid thumbnails and screen-sized full views.
public enum HighlightsImageKind: String, Sendable, CaseIterable {
    case thumb
    case view

    /// Bounding box requested from `photo-gallery` (`?w=<edge>&h=<edge>`).
    public var maxEdge: Int {
        switch self {
        case .thumb: return 480
        case .view: return 2048
        }
    }
}

public enum HighlightsSortOrder: String, Codable, Sendable, CaseIterable {
    case newest
    case oldest
    case shuffle

    public var label: String {
        switch self {
        case .newest: return "Newest first"
        case .oldest: return "Oldest first"
        case .shuffle: return "Shuffle"
        }
    }
}

public enum HighlightsConfig {
    public static let defaultPort = 8797
    public static let defaultAlbum = "tv"

    /// Derives the default `photo-gallery` URL from the Culling Bay server URL by switching to
    /// port 8797 on the same host (e.g. `http://100.82.57.4:8000` -> `http://100.82.57.4:8797`).
    public static func defaultURL(from cullingBayURL: URL) -> URL {
        var components = URLComponents()
        components.scheme = cullingBayURL.scheme ?? "http"
        components.host = cullingBayURL.host ?? "100.82.57.4"
        components.port = defaultPort
        return components.url ?? URL(string: "http://100.82.57.4:\(defaultPort)")!
    }

    /// Normalizes a user-entered Highlights server address. Empty input returns nil (meaning
    /// "use the default derived from the Culling Bay server").
    public static func normalizedURL(_ raw: String) -> URL? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return nil }
        let withScheme = trimmed.contains("://") ? trimmed : "http://\(trimmed)"
        let cleaned = withScheme.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        guard let url = URL(string: cleaned),
              let scheme = url.scheme?.lowercased(), (scheme == "http" || scheme == "https"),
              let host = url.host, !host.isEmpty
        else { return nil }
        return url
    }
}

public enum HighlightsFormat {
    /// Formats an ISO date (`YYYY-MM-DD`) as `Feb 23, 2015`, falling back to the raw string.
    public static func date(_ iso: String) -> String {
        let parts = iso.prefix(10).split(separator: "-")
        guard parts.count == 3,
              let year = Int(parts[0]), let month = Int(parts[1]), let day = Int(parts[2]),
              month >= 1, month <= 12, day >= 1, day <= 31
        else { return iso }
        let months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        return "\(months[month - 1]) \(day), \(year)"
    }

    public static func bytes(_ count: Int) -> String {
        if count < 1024 * 1024 {
            let kb = max(1, count / 1024)
            return "\(kb) KB"
        }
        let mb = Double(count) / (1024 * 1024)
        if mb < 1000 {
            return String(format: "%.0f MB", mb)
        }
        return String(format: "%.1f GB", mb / 1024)
    }

    public static func photoCount(_ count: Int) -> String {
        count == 1 ? "1 photo" : "\(count) photos"
    }
}
