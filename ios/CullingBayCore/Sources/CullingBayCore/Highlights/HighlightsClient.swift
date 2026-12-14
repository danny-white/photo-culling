import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// Talks to `photo-gallery` (`GET /api/albums/<album>` and `GET /img/<album>/<id>`).
public struct HighlightsClient: Sendable {
    public let baseURL: URL
    public let album: String
    private let transport: any HTTPTransport

    public enum AlbumFetchResult: Sendable, Equatable {
        case notModified
        case updated(HighlightsAlbum, etag: String?)
    }

    public init(
        baseURL: URL,
        album: String = HighlightsConfig.defaultAlbum,
        transport: any HTTPTransport = URLSessionTransport()
    ) {
        self.baseURL = baseURL
        self.album = album
        self.transport = transport
    }

    public func albumURL() -> URL {
        baseURL.appendingPathComponent("api").appendingPathComponent("albums").appendingPathComponent(album)
    }

    public func imageURL(for photo: HighlightPhoto, kind: HighlightsImageKind) -> URL {
        let base = fullImageURL(for: photo)
        var components = URLComponents(url: base, resolvingAgainstBaseURL: false)
        let edge = String(kind.maxEdge)
        components?.queryItems = [
            URLQueryItem(name: "w", value: edge),
            URLQueryItem(name: "h", value: edge),
        ]
        return components?.url ?? base
    }

    public func fullImageURL(for photo: HighlightPhoto) -> URL {
        if photo.url.hasPrefix("/") {
            var components = URLComponents(url: baseURL, resolvingAgainstBaseURL: false)
            components?.path = photo.url
            components?.query = nil
            if let url = components?.url { return url }
        }
        return baseURL
            .appendingPathComponent("img")
            .appendingPathComponent(album)
            .appendingPathComponent(photo.id)
    }

    public func fetchAlbum(etag: String?) async throws -> AlbumFetchResult {
        var request = URLRequest(url: albumURL())
        request.timeoutInterval = 10
        request.cachePolicy = .reloadIgnoringLocalCacheData
        if let etag, !etag.isEmpty {
            request.setValue(etag, forHTTPHeaderField: "If-None-Match")
        }
        let (data, response) = try await transport.send(request)
        if response.statusCode == 304 {
            return .notModified
        }
        guard (200..<300).contains(response.statusCode) else {
            throw CullingBayError.http(status: response.statusCode, message: String(data: data, encoding: .utf8) ?? "")
        }
        let decoded = try JSONDecoder().decode(HighlightsAlbum.self, from: data)
        let newETag = response.value(forHTTPHeaderField: "ETag")
        return .updated(decoded, etag: newETag)
    }

    public func fetchImage(for photo: HighlightPhoto, kind: HighlightsImageKind) async throws -> Data {
        try await fetchBytes(url: imageURL(for: photo, kind: kind), timeout: 30)
    }

    public func fetchFullImage(for photo: HighlightPhoto) async throws -> Data {
        try await fetchBytes(url: fullImageURL(for: photo), timeout: 60)
    }

    public func checkHealth() async -> Bool {
        var request = URLRequest(url: baseURL.appendingPathComponent("healthz"))
        request.timeoutInterval = 5
        request.cachePolicy = .reloadIgnoringLocalCacheData
        guard let (_, response) = try? await transport.send(request) else { return false }
        return (200..<300).contains(response.statusCode)
    }

    private func fetchBytes(url: URL, timeout: TimeInterval) async throws -> Data {
        var request = URLRequest(url: url)
        request.timeoutInterval = timeout
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let (data, response) = try await transport.send(request)
        guard (200..<300).contains(response.statusCode) else {
            throw CullingBayError.http(status: response.statusCode, message: "")
        }
        return data
    }
}
