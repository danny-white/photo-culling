import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

/// What `CompareModel` talks to, made up: a PC that makes pairs of a photo 6000 x 4000 whose pictures are flat, the
/// RAW's darker than the merge's, and cuts crops as `review/compare.py` does. A request can be held until released.
actor ComparePC: HTTPTransport {
    static let photo = Size(width: 6000, height: 4000)
    static let rawCode: UInt16 = 20000
    static let mergeCode: UInt16 = 40000

    private(set) var requests: [URL] = []
    private var held: [String] = []
    private var waiting: [(needle: String, resume: CheckedContinuation<Void, Never>)] = []
    var spots = #"{"highlights":[0.25,0.5],"shadows":[0.75,0.4],"face":[0.5,0.2]}"#
    /// Answers for a pair, by its merge id, instead of the usual.
    var refusals: [Int: Int] = [:]
    var transportFails = false

    func hold(_ needle: String) { held.append(needle) }
    func setSpots(_ json: String) { spots = json }
    func refuse(merge: Int, status: Int) { refusals[merge] = status }
    func allow(merge: Int) { refusals[merge] = nil }
    func failTransport() { transportFails = true }

    func release(_ needle: String) {
        held.removeAll { $0 == needle }
        for w in waiting where w.needle == needle { w.resume.resume() }
        waiting.removeAll { $0.needle == needle }
    }

    func requests(containing needle: String) -> [URL] { requests.filter { $0.absoluteString.contains(needle) } }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        requests.append(url)
        if transportFails { throw CullingBayError.transport("offline") }
        if let needle = held.first(where: { url.absoluteString.contains($0) }) {
            await withCheckedContinuation { waiting.append((needle, $0)) }
        }
        let parts = url.path.split(separator: "/").map(String.init)      // m, api, compare, ...
        func reply(_ status: Int = 200, _ body: Data, _ headers: [String: String] = [:]) -> (Data, HTTPURLResponse) {
            (body, HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1", headerFields: headers)!)
        }
        if parts.count == 5, let merge = Int(parts[3]), let raw = Int(parts[4]) {
            if let status = refusals[merge] { return reply(status, Data(#"{"error":"No good."}"#.utf8)) }
            let key = String(format: "%012x%012x", merge, raw)
            let body = """
            {"key":"\(key)","width":6000,"height":4000,"clipped_pct":1.5,"spots":\(spots),
             "scale":{"floor":0.004,"slope":1000,"range":15.96589699080963,"map_low":-10,"map_high":6}}
            """
            return reply(200, Data(body.utf8))
        }
        let side = parts[4]
        if parts[5] == "crop.jxl" {
            let q = Dictionary(uniqueKeysWithValues: (URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? [])
                .map { ($0.name, $0.value ?? "") })
            let w = Int(q["w"]!)!, h = Int(q["h"]!)!
            let box = CompareGeometry.box(center: Point(x: Double(q["x"]!)!, y: Double(q["y"]!)!), width: w, height: h, photo: Self.photo)
            let header = "\(Int(box.x)),\(Int(box.y)),\(w),\(h) of 6000x4000"
            return reply(200, Data("crop:\(side):\(w):\(h)".utf8), ["X-Crop-Box": header])
        }
        return reply(200, Data("\(parts[5]):\(side)".utf8))
    }
}

/// Reads what `ComparePC` sends: flat pictures, the RAW's code and the merge's.
struct FlatDecoder: CompareDecoding {
    /// Crops come back this many times smaller than asked: toning them at full size is slow in a debug build.
    static let shrink = 10

    func colour(_ data: Data) async -> CodedImage? {
        let t = String(decoding: data, as: UTF8.self).split(separator: ":").map(String.init)
        guard t.count >= 2 else { return nil }
        let code = t[1] == "raw" ? ComparePC.rawCode : ComparePC.mergeCode
        let (w, h) = t[0] == "crop" ? (Int(t[2])! / Self.shrink, Int(t[3])! / Self.shrink) : (8, 6)
        return CodedImage(width: w, height: h, channels: 4, codes: [UInt16](repeating: code, count: w * h * 4))
    }

    func map(_ data: Data) async -> BaseMap? {
        BaseMap(width: 8, height: 6, codes: [UInt16](repeating: 50000, count: 48))
    }
}

/// Polls until `condition` holds, up to 5 s: the toning runs on other threads.
@MainActor
func eventually(_ what: String = "", _ condition: @MainActor () -> Bool) async -> Bool {
    for _ in 0..<1000 {
        if condition() { return true }
        try? await Task.sleep(for: .milliseconds(5))
    }
    return condition()
}
