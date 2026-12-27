import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

// DAN-554: the routes under `GET /m/api/compare` (review/API.md, "Comparing an HDR merge with a RAW").

/// Which photo of the pair a picture is of.
public enum CompareSide: String, Sendable, Hashable, CaseIterable {
    case raw, merge

    public var other: CompareSide { self == .raw ? .merge : .raw }
}

/// Places worth a close look, as fractions of the photo; nil where the photo has none.
public struct CompareSpots: Sendable, Hashable, Decodable {
    public let highlights: Point?
    public let shadows: Point?
    public let face: Point?

    public init(highlights: Point? = nil, shadows: Point? = nil, face: Point? = nil) {
        self.highlights = highlights
        self.shadows = shadows
        self.face = face
    }

    enum CodingKeys: String, CodingKey { case highlights, shadows, face }

    public init(from decoder: any Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        func spot(_ key: CodingKeys) throws -> Point? {
            guard let pair = try c.decodeIfPresent([Double].self, forKey: key), pair.count == 2 else { return nil }
            return Point(x: min(max(pair[0], 0), 1), y: min(max(pair[1], 0), 1))
        }
        highlights = try spot(.highlights)
        shadows = try spot(.shadows)
        face = try spot(.face)
    }
}

/// What the PC says about a pair once it is made. `key` names its pictures, and never changes what they are.
public struct CompareInfo: Sendable, Hashable, Decodable {
    public let key: String
    public let width: Int
    public let height: Int
    public let clippedPct: Double
    public let spots: CompareSpots
    public let scale: CompareScale

    public init(key: String, width: Int, height: Int, clippedPct: Double = 0, spots: CompareSpots, scale: CompareScale) {
        self.key = key
        self.width = width
        self.height = height
        self.clippedPct = clippedPct
        self.spots = spots
        self.scale = scale
    }

    enum CodingKeys: String, CodingKey {
        case key, width, height, spots, scale
        case clippedPct = "clipped_pct"
    }

    public var photo: Size { Size(width: Double(width), height: Double(height)) }
}

extension CullingBayClient {
    /// The PC takes about 10 s to make a pair the first time.
    public static let compareTimeout: TimeInterval = 120

    /// The pair, made now if it is not there yet (the answer waits for it). 404 when the two are not an HDR and one
    /// of its RAWs, or the server is too old to know; 415 or 503 when it cannot be made.
    public func compareInfo(merge: Int, raw: Int) async throws -> CompareInfo {
        let fetched: Fetched<CompareInfo> = try await fetch(path: "/m/api/compare/\(merge)/\(raw)")
        return fetched.value
    }

    /// Asks the PC to make a pair in the background (`warm=1`, answered 202). One try, no retry; a failure throws and
    /// the caller asks again when the pair comes up.
    public func warmCompare(merge: Int, raw: Int) async throws {
        var request = URLRequest(url: URLBuilding.url(
            base: baseURL, path: "/m/api/compare/\(merge)/\(raw)", query: [("warm", "1")]))
        request.httpMethod = "GET"
        request.cachePolicy = .reloadIgnoringLocalCacheData
        request.timeoutInterval = Self.warmTimeout
        let (_, response) = try await send(request)
        guard (200..<300).contains(response.statusCode) else {
            throw CullingBayError.http(status: response.statusCode, message: nil)
        }
    }

    /// `fit` (the whole photo, 1616 px) or `map` (its base map) of one side. Never changes under a key.
    public nonisolated func compareURL(key: String, side: CompareSide, picture: ComparePicture) -> URL {
        URLBuilding.url(base: baseURL, path: "/m/api/compare/\(key)/\(side.rawValue)/\(picture.rawValue).jxl", query: [])
    }

    /// A crop at full resolution, `w` by `h` source pixels around `center` (fractions of the photo), the same spot on
    /// either side. Comes with the box the PC actually cut, which is what places it.
    public nonisolated func compareCropURL(key: String, side: CompareSide, center: Point, width: Int, height: Int) -> URL {
        URLBuilding.url(
            base: baseURL, path: "/m/api/compare/\(key)/\(side.rawValue)/crop.jxl",
            query: [
                ("x", URLBuilding.fraction(URLBuilding.clamp(center.x, 0...1))),
                ("y", URLBuilding.fraction(URLBuilding.clamp(center.y, 0...1))),
                ("w", String(width)), ("h", String(height)),
            ])
    }

    public func compareCrop(
        key: String, side: CompareSide, center: Point, width: Int, height: Int
    ) async throws -> (data: Data, box: CropBox) {
        var request = URLRequest(url: compareCropURL(key: key, side: side, center: center, width: width, height: height))
        request.httpMethod = "GET"
        request.timeoutInterval = 30
        let (data, response) = try await send(request)
        guard (200..<300).contains(response.statusCode) else {
            throw CullingBayError.http(status: response.statusCode, message: nil)
        }
        guard let box = CropBox(header: response.value(forHTTPHeaderField: "X-Crop-Box")) else {
            throw CullingBayError.decoding("The crop did not say where it was cut.")
        }
        return (data, box)
    }

    private func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        do {
            return try await transport.send(request)
        } catch let error as CullingBayError {
            throw error
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            throw CullingBayError.transport(error.localizedDescription)
        }
    }
}

public enum ComparePicture: String, Sendable {
    case fit, map
}
