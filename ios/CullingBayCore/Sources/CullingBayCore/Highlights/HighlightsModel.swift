import Foundation
import Observation

/// State and background cache sync for the Highlights (TV album) tab.
///
/// Loads any previously cached album immediately on init so the tab works offline from frame 1.
/// Whenever the app launches, returns to the foreground, reconnects, or the user pulls to refresh,
/// `sync()` checks `GET /api/albums/tv` with `If-None-Match`:
/// - On `200`: updates the list, prunes removed/re-edited photo IDs, and downloads missing files.
/// - On `304`: keeps the list and finishes downloading any files that were interrupted earlier.
/// - Offline or unreachable: keeps showing the cached album without blocking.
@MainActor
@Observable
public final class HighlightsModel {
    public enum SyncState: Sendable, Equatable {
        case idle
        case checking
        case downloading(done: Int, total: Int)
        case offline
        case failed(String)
    }

    public private(set) var photos: [HighlightPhoto]
    public private(set) var syncState: SyncState = .idle
    public private(set) var lastSyncedAt: Date?
    public private(set) var cachedViewCount: Int
    public private(set) var totalBytes: Int
    /// Incremented whenever new images land on disk, so tiles waiting for a download refresh.
    public private(set) var cacheRevision: Int = 0

    public var sortOrder: HighlightsSortOrder = .newest
    public var searchText: String = ""

    @ObservationIgnored private var shuffleOrder: [String: UInt64] = [:]
    @ObservationIgnored public let client: HighlightsClient
    @ObservationIgnored public let store: HighlightsStore
    @ObservationIgnored private let isWorkingOffline: @MainActor () -> Bool
    @ObservationIgnored private let excludeFromBackup: @Sendable () -> Void
    @ObservationIgnored private var syncTask: Task<Void, Never>?
    @ObservationIgnored private var needsResync = false
    @ObservationIgnored private var savedETag: String?

    public init(
        client: HighlightsClient,
        store: HighlightsStore,
        isWorkingOffline: @escaping @MainActor () -> Bool = { false },
        excludeFromBackup: @escaping @Sendable () -> Void = {}
    ) {
        self.client = client
        self.store = store
        self.isWorkingOffline = isWorkingOffline
        self.excludeFromBackup = excludeFromBackup

        if let cached = store.readAlbum() {
            self.photos = cached.album.photos
            self.savedETag = cached.etag
            self.lastSyncedAt = cached.syncedAt
            self.cachedViewCount = store.cachedCount(for: .view, in: cached.album.photos)
            self.totalBytes = store.totalBytes()
        } else {
            self.photos = []
            self.savedETag = nil
            self.lastSyncedAt = nil
            self.cachedViewCount = 0
            self.totalBytes = 0
        }
    }

    /// Filtered and sorted photos for the grid and viewer.
    public var displayedPhotos: [HighlightPhoto] {
        let filtered = searchText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            ? photos
            : photos.filter { $0.matches(searchText) }
        switch sortOrder {
        case .newest:
            return filtered.sorted { lhs, rhs in
                let l = lhs.takenAt ?? ""
                let r = rhs.takenAt ?? ""
                if l != r { return l > r }
                return lhs.name > rhs.name
            }
        case .oldest:
            return filtered.sorted { lhs, rhs in
                let l = lhs.takenAt ?? ""
                let r = rhs.takenAt ?? ""
                if l != r { return l < r }
                return lhs.name < rhs.name
            }
        case .shuffle:
            return filtered.sorted { lhs, rhs in
                let l = shuffleOrder[lhs.id] ?? Self.stableRank(lhs.id)
                let r = shuffleOrder[rhs.id] ?? Self.stableRank(rhs.id)
                return l < r
            }
        }
    }

    public func setSortOrder(_ order: HighlightsSortOrder) {
        if order == .shuffle && (sortOrder != .shuffle || shuffleOrder.isEmpty) {
            reshuffle()
        } else {
            sortOrder = order
        }
    }

    public func reshuffle() {
        var next: [String: UInt64] = [:]
        next.reserveCapacity(photos.count)
        for photo in photos {
            next[photo.id] = UInt64.random(in: UInt64.min...UInt64.max)
        }
        shuffleOrder = next
        sortOrder = .shuffle
    }

    public var isFullyCached: Bool {
        !photos.isEmpty && cachedViewCount >= photos.count
    }

    // MARK: Sync lifecycle

    /// Kicks off a background sync. If one is already running, queues a follow-up check if `force`
    /// is true.
    public func sync(force: Bool = false) {
        if isWorkingOffline() {
            cancel()
            syncState = .offline
            return
        }
        if syncTask != nil {
            if force { needsResync = true }
            return
        }
        syncTask = Task { [weak self] in
            await self?.runSyncLoop()
        }
    }

    /// Runs a sync and awaits its completion (for pull-to-refresh and tests).
    public func syncAndWait() async {
        if isWorkingOffline() {
            cancel()
            syncState = .offline
            return
        }
        if let existing = syncTask {
            needsResync = true
            await existing.value
            return
        }
        let task = Task<Void, Never> { [weak self] in
            await self?.runSyncLoop()
        }
        syncTask = task
        await task.value
    }

    public func cancel() {
        needsResync = false
        syncTask?.cancel()
        syncTask = nil
        if case .checking = syncState { syncState = .idle }
        if case .downloading = syncState { syncState = .idle }
    }

    public func clearCache() {
        cancel()
        store.clear()
        photos = []
        savedETag = nil
        lastSyncedAt = nil
        cachedViewCount = 0
        totalBytes = 0
        cacheRevision += 1
        syncState = .idle
    }

    // MARK: On-demand image loading

    /// Returns cached image bytes immediately from disk if present; otherwise downloads and caches
    /// them (when not working offline).
    public func loadImageData(for photo: HighlightPhoto, kind: HighlightsImageKind) async -> Data? {
        let store = store
        if let local = await Task.detached(priority: .userInitiated, operation: {
            store.readImage(kind, id: photo.id)
        }).value {
            return local
        }
        guard !isWorkingOffline() else { return nil }
        do {
            let data = try await client.fetchImage(for: photo, kind: kind)
            try await Task.detached(priority: .utility) {
                try store.writeImage(kind, id: photo.id, data: data)
            }.value
            excludeFromBackup()
            if kind == .view {
                refreshStats()
            }
            return data
        } catch {
            return nil
        }
    }

    /// Returns the best available JPEG data for Save/Share: full-resolution from `photo-gallery`
    /// when reachable, falling back to the cached 2048 px view when offline.
    public func loadImageForExport(for photo: HighlightPhoto) async -> (data: Data, filename: String)? {
        if !isWorkingOffline(), let full = try? await client.fetchFullImage(for: photo) {
            return (full, photo.name)
        }
        let store = store
        if let cached = await Task.detached(priority: .userInitiated, operation: {
            store.readImage(.view, id: photo.id)
        }).value {
            return (cached, photo.name)
        }
        return nil
    }

    // MARK: Private sync implementation

    private func runSyncLoop() async {
        defer {
            syncTask = nil
        }
        repeat {
            needsResync = false
            await performSingleSync()
        } while needsResync && !Task.isCancelled && !isWorkingOffline()
    }

    private func performSingleSync() async {
        guard !isWorkingOffline() else {
            syncState = .offline
            return
        }
        syncState = .checking
        let etagToSend = photos.isEmpty ? nil : savedETag
        do {
            let result = try await client.fetchAlbum(etag: etagToSend)
            if Task.isCancelled { return }
            switch result {
            case .notModified:
                lastSyncedAt = Date()
            case .updated(let album, let newETag):
                let now = Date()
                let store = store
                let keepIDs = Set(album.photos.map(\.id))
                try await Task.detached(priority: .utility) {
                    try store.writeAlbum(album, etag: newETag, syncedAt: now)
                    store.prune(keeping: keepIDs)
                }.value
                excludeFromBackup()
                photos = album.photos
                savedETag = newETag
                lastSyncedAt = now
                refreshStats()
            }
        } catch is CancellationError {
            syncState = .idle
            return
        } catch {
            if Task.isCancelled {
                syncState = .idle
                return
            }
            if photos.isEmpty {
                syncState = .failed("Can't reach the Highlights server at \(client.baseURL.absoluteString).")
            } else {
                syncState = .offline
            }
            return
        }

        // Download any missing thumbnails first (so the grid fills quickly), then missing views.
        let currentPhotos = photos
        let store = store
        let missing: [(HighlightPhoto, HighlightsImageKind)] = await Task.detached(priority: .utility) {
            var list: [(HighlightPhoto, HighlightsImageKind)] = []
            for photo in currentPhotos where !store.hasImage(.thumb, id: photo.id) {
                list.append((photo, .thumb))
            }
            for photo in currentPhotos where !store.hasImage(.view, id: photo.id) {
                list.append((photo, .view))
            }
            return list
        }.value

        if Task.isCancelled { return }
        guard !missing.isEmpty else {
            refreshStats()
            syncState = .idle
            return
        }

        let totalPhotos = currentPhotos.count
        let totalFiles = missing.count
        var doneFiles = 0
        var hadError = false
        let initialCached = store.cachedCount(for: .view, in: currentPhotos)
        syncState = .downloading(done: initialCached, total: totalPhotos)

        let client = client
        let maxConcurrent = 4
        var index = 0

        await withTaskGroup(of: (HighlightsImageKind, Bool).self) { group in
            func enqueueNext() {
                guard index < missing.count, !Task.isCancelled else { return }
                let (photo, kind) = missing[index]
                index += 1
                group.addTask {
                    do {
                        let data = try await client.fetchImage(for: photo, kind: kind)
                        try store.writeImage(kind, id: photo.id, data: data)
                        return (kind, true)
                    } catch {
                        return (kind, false)
                    }
                }
            }

            for _ in 0..<min(maxConcurrent, missing.count) {
                enqueueNext()
            }

            var cachedViews = initialCached
            while let (kind, succeeded) = await group.next() {
                if Task.isCancelled || isWorkingOffline() {
                    group.cancelAll()
                    break
                }
                doneFiles += 1
                if succeeded {
                    if kind == .view { cachedViews += 1 }
                    if kind == .thumb || doneFiles % 8 == 0 || doneFiles == totalFiles {
                        cacheRevision += 1
                    }
                } else {
                    hadError = true
                }
                // Count completed photos (each photo needs thumb + view; report cachedViews out of totalPhotos).
                syncState = .downloading(done: min(cachedViews, totalPhotos), total: totalPhotos)
                enqueueNext()
            }
        }

        excludeFromBackup()
        refreshStats()
        if Task.isCancelled {
            syncState = .idle
        } else if isWorkingOffline() {
            syncState = .offline
        } else if hadError && cachedViewCount < photos.count {
            syncState = .offline
        } else {
            syncState = .idle
        }
    }

    private func refreshStats() {
        cachedViewCount = store.cachedCount(for: .view, in: photos)
        totalBytes = store.totalBytes()
    }

    private static func stableRank(_ id: String) -> UInt64 {
        var hash: UInt64 = 14695981039346656037
        for byte in id.utf8 {
            hash ^= UInt64(byte)
            hash &*= 1099511628211
        }
        return hash
    }
}
