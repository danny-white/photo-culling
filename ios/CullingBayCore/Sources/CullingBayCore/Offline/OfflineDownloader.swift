import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif

/// Fetches one day into an `OfflineStore`: the day's JSON, then for every frame of every stack its
/// thumbnail, its 1616 px picture and, if asked, its 1:1 crop at the AF point. A few files go at a
/// time and files already in the store are skipped, so a day stopped half way carries on where it
/// was. Give it the real transport, not the `OfflineTransport` over it.
///
/// Pictures are asked for with `warm=0`, so the PC does not start decoding ahead for them, and
/// crops with `keep=0`, which decodes the crop aside and keeps nothing.
///
/// A file the server refuses (a 4xx, such as a frame that will not decode) is left out and the
/// day still completes; retrying would only be refused again. A connection that fails (a
/// `.transport` error) or a 5xx stops the day, which stays unfinished for the next try.
public final class OfflineDownloader: Sendable {
    /// Files fetched at once.
    public static let concurrency = 4
    /// A crop's width and height in source pixels.
    public static let cropSize = 1200

    /// Called as files are finished, with how many are in (those already there included) and how
    /// many the day has.
    public typealias Progress = @Sendable (_ done: Int, _ total: Int) -> Void

    private let baseURL: URL
    private let transport: any HTTPTransport
    private let store: OfflineStore
    private let concurrency: Int

    public init(
        baseURL: URL, transport: any HTTPTransport, store: OfflineStore,
        concurrency: Int = OfflineDownloader.concurrency
    ) {
        self.baseURL = baseURL
        self.transport = transport
        self.store = store
        self.concurrency = max(1, concurrency)
    }

    /// One picture to fetch.
    private struct File: Sendable {
        let kind: OfflineImageKind
        let id: Int
        /// Where a crop is centred, as fractions of the frame.
        let center: Point?
    }

    /// Fetches `day` (an entry of the days list, which also names the photos on its row).
    /// Throws `CancellationError` if the task is cancelled, `CullingBayError` for the rest.
    /// `topUp`: the day is saved already and this adds what it lacks (its 1:1 crops); it stays
    /// saved meanwhile.
    public func download(
        _ day: Day, includeCrops: Bool, topUp: Bool = false, progress: Progress = { _, _ in }
    ) async throws {
        let dayURL = URLBuilding.url(base: baseURL, path: "/m/api/day/\(day.day)")
        let revision = store.dayRevision(day.day)
        let body = try await get(dayURL)
        let cull: CullDay
        do {
            cull = try JSONDecoder().decode(CullDay.self, from: body)
        } catch {
            throw CullingBayError.decoding("The day could not be read: \(error.localizedDescription)")
        }

        var files: [File] = []
        var rowOnly: [Int] = []
        var framesSeen = Set<Int>()
        for stack in cull.stacks {
            for frame in stack.frames where framesSeen.insert(frame.id).inserted {
                files.append(File(kind: .thumb, id: frame.id, center: nil))
                files.append(File(kind: .view, id: frame.id, center: nil))
                if includeCrops { files.append(File(kind: .af, id: frame.id, center: frame.focusSpot)) }
            }
        }
        // The pictures on the day's row in the Days list, if they are not frames of the day.
        for id in day.thumbs where !framesSeen.contains(id) && !rowOnly.contains(id) {
            rowOnly.append(id)
            files.append(File(kind: .thumb, id: id, center: nil))
        }

        try Task.checkCancellation()
        try store.begin(
            day: day.day, frames: day.frames, photos: Array(framesSeen.sorted()) + rowOnly, keepingComplete: topUp)
        if try !store.writeDay(day.day, body, atRevision: revision) {
            let current = store.dayRevision(day.day)
            let refreshed = try await get(dayURL)
            try Task.checkCancellation()
            guard try store.writeDay(day.day, refreshed, atRevision: current) else {
                throw CullingBayError.unavailable(message: "This day changed while it was being saved. Try again.")
            }
        }

        let missing = files.filter { !store.hasImage($0.kind, id: $0.id) }
        let total = files.count
        var done = total - missing.count
        progress(done, total)

        try await withThrowingTaskGroup(of: Void.self) { group in
            var remaining = missing.makeIterator()
            func startNext(_ group: inout ThrowingTaskGroup<Void, any Error>) {
                guard let file = remaining.next() else { return }
                group.addTask { try await self.fetch(file) }
            }
            for _ in 0..<concurrency { startNext(&group) }
            while try await group.next() != nil {
                done += 1
                progress(done, total)
                startNext(&group)
            }
        }
        try Task.checkCancellation()
        try store.finish(day: day.day)
    }

    // MARK: Files

    private func fetch(_ file: File) async throws {
        let url: URL
        switch file.kind {
        case .thumb, .view:
            url = URLBuilding.url(
                base: baseURL, path: "/m/api/img/\(file.id)",
                query: [("s", file.kind.rawValue), ("warm", "0")])
        case .af:
            let center = file.center ?? Point(x: 0.5, y: 0.5)
            url = URLBuilding.url(
                base: baseURL, path: "/m/api/crop/\(file.id)",
                query: [
                    ("x", URLBuilding.fraction(URLBuilding.clamp(center.x, 0...1))),
                    ("y", URLBuilding.fraction(URLBuilding.clamp(center.y, 0...1))),
                    ("w", String(Self.cropSize)), ("h", String(Self.cropSize)), ("keep", "0"),
                ])
        }
        do {
            let data = try await get(url)
            guard !data.isEmpty else { return }
            // A stopped sync must not write after it was told to stop: it may be followed by a wipe.
            try Task.checkCancellation()
            try store.writeImage(data, kind: file.kind, id: file.id)
        } catch CullingBayError.http(let status, _) where (400..<500).contains(status) {
            return
        }
    }

    private struct ServerError: Decodable { let error: String }

    /// GETs `url`. Throws `.http` for any status outside 2xx, `.transport` if there was no answer.
    private func get(_ url: URL) async throws -> Data {
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let data: Data
        let response: HTTPURLResponse
        do {
            (data, response) = try await transport.send(request)
        } catch let error as CullingBayError {
            throw error
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            if Task.isCancelled { throw CancellationError() }
            throw CullingBayError.transport(error.localizedDescription)
        }
        guard (200..<300).contains(response.statusCode) else {
            if response.statusCode == 503 {
                let message = (try? JSONDecoder().decode(ServerError.self, from: data))?.error
                throw CullingBayError.unavailable(message: message)
            }
            throw CullingBayError.http(status: response.statusCode, message: nil)
        }
        return data
    }
}
