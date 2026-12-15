import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Synchronization
import Testing
@testable import CullingBayCore

@Suite("Highlights")
struct HighlightsTests {
    // MARK: Config & Formatting

    @Test func defaultURLUsesSameHostWithPort8797() {
        let cb = URL(string: "http://100.82.57.4:8000")!
        #expect(HighlightsConfig.defaultURL(from: cb).absoluteString == "http://100.82.57.4:8797")
    }

    @Test func normalizedURLHandlesSchemeAndTrailingSlash() {
        #expect(HighlightsConfig.normalizedURL("  ") == nil)
        #expect(HighlightsConfig.normalizedURL("100.82.57.4:8797/")?.absoluteString == "http://100.82.57.4:8797")
        #expect(HighlightsConfig.normalizedURL("https://n100.local:8797/")?.absoluteString == "https://n100.local:8797")
        #expect(HighlightsConfig.normalizedURL("ftp://bad.example") == nil)
    }

    @Test func decodesPhotoGalleryAlbumPayload() throws {
        let json = """
        {
          "album": "tv",
          "generated_at": "2026-12-14T05:57:23Z",
          "selection_mode": "balanced",
          "photos": [
            {
              "id": "0d92d29c5449656e327f",
              "url": "/img/tv/0d92d29c5449656e327f",
              "name": "20150223-DSC_0116.jpg",
              "width": 3008,
              "height": 2000,
              "bytes": 7529315,
              "mtime": "2026-12-14T05:57:23+00:00",
              "taken_at": "2015-02-23",
              "place": "Seattle, WA",
              "people": ["Brannon McBride"],
              "favorite": true
            },
            {
              "id": "2e6ab20cfba4d57aa4cc",
              "url": "/img/tv/2e6ab20cfba4d57aa4cc",
              "name": "20150223-DSC_0151.jpg",
              "width": 3008,
              "height": 2000,
              "bytes": 5530292
            }
          ]
        }
        """
        let album = try JSONDecoder().decode(HighlightsAlbum.self, from: Data(json.utf8))
        #expect(album.album == "tv")
        #expect(album.photos.count == 2)
        #expect(album.photos[0].displayDate == "Feb 23, 2015")
        #expect(album.photos[0].caption == "Feb 23, 2015 · Seattle, WA · Brannon McBride")
        #expect(album.photos[0].favorite == true)
        #expect(album.photos[1].people.isEmpty)
        #expect(album.photos[1].favorite == false)
        #expect(album.photos[0].matches("seattle brannon"))
        #expect(!album.photos[0].matches("portland"))
    }

    // MARK: Store

    @Test func storePersistsAndPrunesRemovedPhotos() throws {
        let dir = makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = HighlightsStore(root: dir)

        let p1 = HighlightPhoto(id: "aaa111", url: "/img/tv/aaa111", name: "a.jpg", takenAt: "2025-01-01")
        let p2 = HighlightPhoto(id: "bbb222", url: "/img/tv/bbb222", name: "b.jpg", takenAt: "2025-01-02")
        try store.writeAlbum(HighlightsAlbum(album: "tv", generatedAt: "t1", photos: [p1, p2]), etag: "\"e1\"")
        try store.writeImage(.thumb, id: p1.id, data: Data("t1".utf8))
        try store.writeImage(.view, id: p1.id, data: Data("v1".utf8))
        try store.writeImage(.thumb, id: p2.id, data: Data("t2".utf8))
        try store.writeImage(.view, id: p2.id, data: Data("v2".utf8))

        #expect(store.readAlbum()?.etag == "\"e1\"")
        #expect(store.cachedCount(for: .view, in: [p1, p2]) == 2)
        #expect(store.totalBytes() > 0)

        let removed = store.prune(keeping: [p1.id])
        #expect(removed == 2)
        #expect(store.hasImage(.thumb, id: p1.id))
        #expect(store.hasImage(.view, id: p1.id))
        #expect(!store.hasImage(.thumb, id: p2.id))
        #expect(!store.hasImage(.view, id: p2.id))
    }

    // MARK: Sync & Incremental Updates

    @Test @MainActor func syncDownloadsCachesRevalidatesWith304AndUpdatesWhenFolderChanges() async throws {
        let dir = makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let baseURL = URL(string: "http://100.82.57.4:8797")!
        let p1 = HighlightPhoto(id: "p1", url: "/img/tv/p1", name: "one.jpg", takenAt: "2025-05-01")
        let p2 = HighlightPhoto(id: "p2", url: "/img/tv/p2", name: "two.jpg", takenAt: "2025-05-02")
        let p3 = HighlightPhoto(id: "p3", url: "/img/tv/p3", name: "three.jpg", takenAt: "2025-05-03")

        let server = FakeHighlightsServer(album: HighlightsAlbum(album: "tv", generatedAt: "t1", photos: [p1, p2]), etag: "\"v1\"")
        let store = HighlightsStore(root: dir)
        let client = HighlightsClient(baseURL: baseURL, transport: server)
        let model = HighlightsModel(client: client, store: store)

        // 1. Initial sync downloads album + 2 thumbs + 2 views.
        await model.syncAndWait()
        #expect(model.photos.map(\.id) == ["p1", "p2"])
        #expect(model.isFullyCached)
        #expect(model.cachedViewCount == 2)
        #expect(server.imageRequests == 4)
        #expect(model.displayedPhotos.map(\.id) == ["p2", "p1"]) // newest first

        // 2. Second sync gets 304 Not Modified and downloads zero images.
        await model.syncAndWait()
        #expect(server.albumRequests == 2)
        #expect(server.lastIfNoneMatch == "\"v1\"")
        #expect(server.imageRequests == 4)

        // 3. Folder updates: p2 removed, p3 added. Only p3 is downloaded; p2 is pruned.
        server.setAlbum(HighlightsAlbum(album: "tv", generatedAt: "t2", photos: [p1, p3]), etag: "\"v2\"")
        await model.syncAndWait()
        #expect(model.photos.map(\.id) == ["p1", "p3"])
        #expect(model.cachedViewCount == 2)
        #expect(server.imageRequests == 6) // +1 thumb +1 view for p3 only
        #expect(!store.hasImage(.view, id: "p2"))
        #expect(store.hasImage(.view, id: "p3"))

        // 4. Fresh launch while offline loads cached photos immediately without hitting network.
        server.setOffline(true)
        let offlineModel = HighlightsModel(client: client, store: store)
        #expect(offlineModel.photos.map(\.id) == ["p1", "p3"])
        #expect(offlineModel.isFullyCached)
        await offlineModel.syncAndWait()
        #expect(offlineModel.syncState == .offline)
        let exported = await offlineModel.loadImageForExport(for: p3)
        #expect(exported?.filename == "three.jpg")
        #expect(exported?.data == Data("img:p3:2048".utf8))
    }

    @Test @MainActor func sortingAndLocalSearchWorkOffline() {
        let dir = makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = HighlightsStore(root: dir)
        let p1 = HighlightPhoto(id: "a", url: "/img/tv/a", name: "a.jpg", takenAt: "2020-01-01", place: "Paris")
        let p2 = HighlightPhoto(id: "b", url: "/img/tv/b", name: "b.jpg", takenAt: "2024-06-15", place: "Tokyo")
        try? store.writeAlbum(HighlightsAlbum(album: "tv", generatedAt: "t", photos: [p1, p2]), etag: nil)

        let client = HighlightsClient(baseURL: URL(string: "http://100.82.57.4:8797")!)
        let model = HighlightsModel(client: client, store: store)
        #expect(model.displayedPhotos.map(\.id) == ["b", "a"])

        model.setSortOrder(.oldest)
        #expect(model.displayedPhotos.map(\.id) == ["a", "b"])

        model.searchText = "tokyo"
        #expect(model.displayedPhotos.map(\.id) == ["b"])
    }

    // MARK: Apple Photos Album Sync

    @Test @MainActor func photosAlbumSyncExportsFullResIncrementallyAndTracksRemovals() async {
        let dir = makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let baseURL = URL(string: "http://100.82.57.4:8797")!
        let p1 = HighlightPhoto(id: "p1", url: "/img/tv/p1", name: "one.jpg", takenAt: "2025-01-01")
        let p2 = HighlightPhoto(id: "p2", url: "/img/tv/p2", name: "two.jpg", takenAt: "2025-01-02")
        let p3 = HighlightPhoto(id: "p3", url: "/img/tv/p3", name: "three.jpg", takenAt: "2025-01-03")

        let server = FakeHighlightsServer(album: HighlightsAlbum(album: "tv", generatedAt: "t1", photos: [p1, p2]), etag: "\"v1\"")
        let client = HighlightsClient(baseURL: baseURL, transport: server)
        let ledgerStore = HighlightsPhotosLedgerStore(url: dir.appendingPathComponent("photos-sync.json"))
        let bridge = FakePhotosAlbumBridge(authorized: true)
        let syncer = HighlightsPhotosSyncModel(client: client, ledgerStore: ledgerStore, bridge: bridge)

        // 1. Initial sync downloads p1 and p2 at full resolution ("full") into "Dan Pics".
        #expect(syncer.albumName == "Dan Pics")
        #expect(syncer.pendingCount(for: [p1, p2]) == 2)
        await syncer.syncAndWait(photos: [p1, p2], interactive: true)
        #expect(syncer.state == .completed(added: 2, removed: 0))
        #expect(syncer.pendingCount(for: [p1, p2]) == 0)
        #expect(bridge.albums["Dan Pics"]?.count == 2)
        #expect(bridge.addedPayloads["one.jpg"] == Data("img:p1:full".utf8))
        #expect(bridge.addedPayloads["two.jpg"] == Data("img:p2:full".utf8))
        #expect(server.imageRequests == 2)

        // 2. Re-running sync with same photos does zero downloads and zero duplicates.
        await syncer.syncAndWait(photos: [p1, p2], interactive: true)
        #expect(syncer.state == .completed(added: 0, removed: 0))
        #expect(server.imageRequests == 2)
        #expect(bridge.albums["Dan Pics"]?.count == 2)

        // 3. p2 is removed/re-edited and p3 is added: removes p2 from album, imports only p3.
        await syncer.syncAndWait(photos: [p1, p3], interactive: true)
        #expect(syncer.state == .completed(added: 1, removed: 1))
        #expect(server.imageRequests == 3)
        #expect(bridge.albums["Dan Pics"]?.count == 2)
        #expect(bridge.addedPayloads["three.jpg"] == Data("img:p3:full".utf8))

        // 4. If user deletes a photo from the Photos album manually, next sync restores it.
        bridge.clearAlbum("Dan Pics")
        await syncer.syncAndWait(photos: [p1, p3], interactive: false)
        #expect(syncer.state == .completed(added: 2, removed: 0))
        #expect(bridge.albums["Dan Pics"]?.count == 2)
    }

    @Test @MainActor func photosAlbumSyncAdoptsExistingAlbumItemsWithoutDuplicating() async {
        let dir = makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let p1 = HighlightPhoto(id: "p1", url: "/img/tv/p1", name: "20250101-DSC0001.jpg", width: 4000, height: 3000, takenAt: "2025-01-01")
        let p2 = HighlightPhoto(id: "p2", url: "/img/tv/p2", name: "20250102-DSC0002.jpg", width: 3000, height: 4000, takenAt: "2025-01-02")
        let p3 = HighlightPhoto(id: "p3", url: "/img/tv/p3", name: "20250103-DSC0003.jpg", width: 4000, height: 3000, takenAt: "2025-01-03")
        let p4 = HighlightPhoto(id: "p4", url: "/img/tv/p4", name: "20250104-DSC0004.jpg", width: 4000, height: 3000, takenAt: "2025-01-04")

        let server = FakeHighlightsServer(album: HighlightsAlbum(album: "tv", generatedAt: "t1", photos: [p1, p2, p3, p4]), etag: "\"v1\"")
        let client = HighlightsClient(baseURL: URL(string: "http://100.114.241.41:8797")!, transport: server)
        let ledgerStore = HighlightsPhotosLedgerStore(url: dir.appendingPathComponent("photos-sync.json"))
        let bridge = FakePhotosAlbumBridge(authorized: true)

        // Pre-populate "Dan Pics" as if an earlier server/install already exported p1 (exact match),
        // p2 (rotated EXIF dimensions), and a differently-cropped p3 (mismatched dimensions).
        bridge.seedAlbum("Dan Pics", items: [
            LocalPhotosAlbumItem(id: "existing-1", filename: "20250101-DSC0001.JPG", pixelWidth: 4000, pixelHeight: 3000),
            LocalPhotosAlbumItem(id: "existing-2", filename: "20250102-DSC0002.jpg", pixelWidth: 4000, pixelHeight: 3000),
            LocalPhotosAlbumItem(id: "existing-3", filename: "20250103-DSC0003.jpg", pixelWidth: 1200, pixelHeight: 800),
        ])

        let syncer = HighlightsPhotosSyncModel(client: client, ledgerStore: ledgerStore, bridge: bridge)
        await syncer.syncAndWait(photos: [p1, p2, p3, p4], interactive: true)

        // p1 and p2 are adopted without downloading; p3 (wrong dimensions) and p4 (missing) are downloaded.
        #expect(syncer.state == .completed(added: 2, removed: 0))
        #expect(server.imageRequests == 2)
        #expect(bridge.addedPayloads["20250101-DSC0001.jpg"] == nil)
        #expect(bridge.addedPayloads["20250102-DSC0002.jpg"] == nil)
        #expect(bridge.addedPayloads["20250103-DSC0003.jpg"] == Data("img:p3:full".utf8))
        #expect(bridge.addedPayloads["20250104-DSC0004.jpg"] == Data("img:p4:full".utf8))

        let persisted = ledgerStore.read()
        #expect(persisted.syncedAssets["p1"] == "existing-1")
        #expect(persisted.syncedAssets["p2"] == "existing-2")
        #expect(persisted.syncedAssets.count == 4)

        // Subsequent sync is a complete no-op.
        await syncer.syncAndWait(photos: [p1, p2, p3, p4], interactive: true)
        #expect(syncer.state == .completed(added: 0, removed: 0))
        #expect(server.imageRequests == 2)
    }

    @Test func ledgerStoreMigratesLegacyPerServerLedger() throws {
        let root = makeTempDir()
        defer { try? FileManager.default.removeItem(at: root) }

        let oldServerDir = root.appendingPathComponent("old-pc-hash", isDirectory: true)
        let newServerDir = root.appendingPathComponent("new-minipc-hash", isDirectory: true)
        try FileManager.default.createDirectory(at: oldServerDir, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: newServerDir, withIntermediateDirectories: true)

        let legacyLedger = HighlightsPhotosLedger(
            albumName: "Dan Pics",
            albumLocalIdentifier: "album-123",
            syncedAssets: ["p1": "asset-1", "p2": "asset-2"],
            lastSyncedAt: Date(timeIntervalSince1970: 1_700_000_000))
        let legacyStore = HighlightsPhotosLedgerStore(url: oldServerDir.appendingPathComponent("photos-sync.json"))
        try legacyStore.write(legacyLedger)

        let globalStore = HighlightsPhotosLedgerStore(url: root.appendingPathComponent("photos-sync.json"))
        let migrated = globalStore.migrateLegacyLedgerIfNeeded(
            preferredLegacyURL: newServerDir.appendingPathComponent("photos-sync.json"),
            searchRoot: root)
        #expect(migrated)
        #expect(globalStore.read() == legacyLedger)

        // Calling again when the global ledger already exists is a no-op.
        let migratedAgain = globalStore.migrateLegacyLedgerIfNeeded(
            preferredLegacyURL: newServerDir.appendingPathComponent("photos-sync.json"),
            searchRoot: root)
        #expect(!migratedAgain)
    }

    @Test @MainActor func nonInteractiveAutoSyncDoesNotPromptWithoutPermission() async {
        let dir = makeTempDir()
        defer { try? FileManager.default.removeItem(at: dir) }

        let p1 = HighlightPhoto(id: "p1", url: "/img/tv/p1", name: "one.jpg", takenAt: "2025-01-01")
        let server = FakeHighlightsServer(album: HighlightsAlbum(album: "tv", generatedAt: "t1", photos: [p1]), etag: "\"v1\"")
        let client = HighlightsClient(baseURL: URL(string: "http://100.82.57.4:8797")!, transport: server)
        let ledgerStore = HighlightsPhotosLedgerStore(url: dir.appendingPathComponent("photos-sync.json"))
        let bridge = FakePhotosAlbumBridge(authorized: false)
        let syncer = HighlightsPhotosSyncModel(client: client, ledgerStore: ledgerStore, bridge: bridge)

        await syncer.syncAndWait(photos: [p1], interactive: false)
        #expect(bridge.promptCount == 0)
        #expect(syncer.state == .idle)

        await syncer.syncAndWait(photos: [p1], interactive: true)
        #expect(bridge.promptCount == 1)
        #expect(syncer.state == .permissionDenied)
    }

    // MARK: Album Comparison

    @Test func albumComparerMatchesDatePrefixedAndEnhancedFilenames() {
        let highlights = [
            HighlightPhoto(id: "h1", url: "/img/tv/h1", name: "20240525-DSC01002.jpg"),
            HighlightPhoto(id: "h2", url: "/img/tv/h2", name: "20240614-DSC00601.jpg"),
            HighlightPhoto(id: "h3", url: "/img/tv/h3", name: "20150223-DSC_0116-Edit.jpg"),
        ]
        let local = [
            LocalPhotosAlbumItem(id: "l1", filename: "DSC01002.HEIC"),
            LocalPhotosAlbumItem(id: "l2", filename: "DSC00601-Enhanced-NR.HEIC"),
            LocalPhotosAlbumItem(id: "l3", filename: "DSC_0116.jpg"),
            LocalPhotosAlbumItem(id: "l4", filename: "DSC09999.jpg"),
        ]

        let result = HighlightsAlbumComparer.compare(
            albumTitle: "CameraDan", localItems: local, highlights: highlights)
        #expect(result.totalInLocalAlbum == 4)
        #expect(result.matched.count == 3)
        #expect(result.matched.first(where: { $0.local.id == "l1" })?.kind == .exactStem)
        #expect(result.matched.first(where: { $0.local.id == "l2" })?.kind == .baseStem)
        #expect(result.matched.first(where: { $0.local.id == "l3" })?.kind == .baseStem)
        #expect(result.onlyInLocalAlbum.map(\.filename) == ["DSC09999.jpg"])
        #expect(!result.isSubset)
    }

    // MARK: Helpers

    private func makeTempDir() -> URL {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("highlights-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }
}

private final class FakeHighlightsServer: HTTPTransport, Sendable {
    private struct State {
        var album: HighlightsAlbum
        var etag: String
        var offline = false
        var albumRequests = 0
        var imageRequests = 0
        var lastIfNoneMatch: String?
    }

    private let state: Mutex<State>

    init(album: HighlightsAlbum, etag: String) {
        state = Mutex(State(album: album, etag: etag))
    }

    var albumRequests: Int { state.withLock { $0.albumRequests } }
    var imageRequests: Int { state.withLock { $0.imageRequests } }
    var lastIfNoneMatch: String? { state.withLock { $0.lastIfNoneMatch } }

    func setAlbum(_ album: HighlightsAlbum, etag: String) {
        state.withLock {
            $0.album = album
            $0.etag = etag
        }
    }

    func setOffline(_ offline: Bool) {
        state.withLock { $0.offline = offline }
    }

    func send(_ request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw URLError(.badURL) }
        let snapshot = state.withLock { s -> (Bool, HighlightsAlbum, String) in
            if s.offline { return (true, s.album, s.etag) }
            if url.path.hasPrefix("/api/albums/") {
                s.albumRequests += 1
                s.lastIfNoneMatch = request.value(forHTTPHeaderField: "If-None-Match")
            } else if url.path.hasPrefix("/img/") {
                s.imageRequests += 1
            }
            return (false, s.album, s.etag)
        }
        if snapshot.0 {
            throw URLError(.notConnectedToInternet)
        }
        if url.path.hasPrefix("/api/albums/") {
            if request.value(forHTTPHeaderField: "If-None-Match") == snapshot.2 {
                let resp = HTTPURLResponse(
                    url: url, statusCode: 304, httpVersion: "HTTP/1.1",
                    headerFields: ["ETag": snapshot.2])!
                return (Data(), resp)
            }
            let body = try JSONEncoder().encode(snapshot.1)
            let resp = HTTPURLResponse(
                url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "application/json", "ETag": snapshot.2])!
            return (body, resp)
        }
        if url.path.hasPrefix("/img/") {
            let id = url.lastPathComponent
            let w = URLComponents(url: url, resolvingAgainstBaseURL: false)?
                .queryItems?.first(where: { $0.name == "w" })?.value ?? "full"
            let body = Data("img:\(id):\(w)".utf8)
            let resp = HTTPURLResponse(
                url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "image/jpeg"])!
            return (body, resp)
        }
        let resp = HTTPURLResponse(url: url, statusCode: 404, httpVersion: "HTTP/1.1", headerFields: nil)!
        return (Data(), resp)
    }
}

@MainActor
private final class FakePhotosAlbumBridge: PhotosAlbumBridge {
    var authorized: Bool
    var promptCount = 0
    var albums: [String: Set<String>] = [:]
    var albumItems: [String: [LocalPhotosAlbumItem]] = [:]
    var addedPayloads: [String: Data] = [:]
    private var nextAssetNum = 1

    init(authorized: Bool) {
        self.authorized = authorized
    }

    func seedAlbum(_ name: String, items: [LocalPhotosAlbumItem]) {
        albums[name] = Set(items.map(\.id))
        albumItems[name] = items
    }

    func clearAlbum(_ name: String) {
        albums[name]?.removeAll()
        albumItems[name]?.removeAll()
    }

    func requestReadWritePermission() async -> Bool {
        promptCount += 1
        return authorized
    }

    func hasReadWritePermission() -> Bool {
        authorized
    }

    func ensureAlbum(named name: String, existingIdentifier: String?) async throws -> String {
        if albums[name] == nil { albums[name] = [] }
        if albumItems[name] == nil { albumItems[name] = [] }
        return name
    }

    func existingAssetIdentifiers(inAlbum albumIdentifier: String, candidates: Set<String>) async -> Set<String> {
        let present = albums[albumIdentifier] ?? []
        return candidates.intersection(present)
    }

    func existingAlbumItems(inAlbum albumIdentifier: String) async -> [LocalPhotosAlbumItem] {
        albumItems[albumIdentifier] ?? []
    }

    func addPhoto(data: Data, filename: String, toAlbum albumIdentifier: String) async throws -> String {
        let id = "asset-\(nextAssetNum)"
        nextAssetNum += 1
        albums[albumIdentifier, default: []].insert(id)
        albumItems[albumIdentifier, default: []].append(LocalPhotosAlbumItem(id: id, filename: filename))
        addedPayloads[filename] = data
        return id
    }

    func removeAssets(_ assetIdentifiers: [String], fromAlbum albumIdentifier: String) async throws {
        let removed = Set(assetIdentifiers)
        for id in assetIdentifiers {
            albums[albumIdentifier]?.remove(id)
        }
        albumItems[albumIdentifier]?.removeAll { removed.contains($0.id) }
    }
}
