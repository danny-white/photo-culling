import Foundation
import Observation
import Synchronization

/// Persisted ledger tracking which `HighlightPhoto.id`s have already been exported into a specific
/// Apple Photos album (`Dan Pics` by default), so repeated syncs only download new or re-edited
/// photos and never create duplicates.
public struct HighlightsPhotosLedger: Codable, Sendable, Equatable {
    public var albumName: String
    public var albumLocalIdentifier: String?
    /// Maps `HighlightPhoto.id` -> `PHAsset.localIdentifier`.
    public var syncedAssets: [String: String]
    public var lastSyncedAt: Date?

    public init(
        albumName: String = HighlightsPhotosSyncDefaults.albumName,
        albumLocalIdentifier: String? = nil,
        syncedAssets: [String: String] = [:],
        lastSyncedAt: Date? = nil
    ) {
        self.albumName = albumName
        self.albumLocalIdentifier = albumLocalIdentifier
        self.syncedAssets = syncedAssets
        self.lastSyncedAt = lastSyncedAt
    }
}

public enum HighlightsPhotosSyncDefaults {
    public static let albumName = "Dan Pics"
}

/// Thread-safe, atomic on-disk store for `HighlightsPhotosLedger`.
public final class HighlightsPhotosLedgerStore: Sendable {
    public let url: URL
    private let lock = Mutex(())

    public init(url: URL) {
        self.url = url
    }

    public func read() -> HighlightsPhotosLedger {
        lock.withLock { _ in
            guard let data = try? Data(contentsOf: url) else {
                return HighlightsPhotosLedger()
            }
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            return (try? decoder.decode(HighlightsPhotosLedger.self, from: data))
                ?? HighlightsPhotosLedger()
        }
    }

    public func write(_ ledger: HighlightsPhotosLedger) throws {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(ledger)
        try lock.withLock { _ in
            try FileManager.default.createDirectory(
                at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            try data.write(to: url, options: .atomic)
        }
    }

    /// Migrates a legacy per-server `photos-sync.json` into this global ledger path when the
    /// global file does not exist yet (e.g. upgrading from a build that hashed the ledger by
    /// `photo-gallery` URL). Safe to call on every launch.
    @discardableResult
    public func migrateLegacyLedgerIfNeeded(
        preferredLegacyURL: URL? = nil,
        searchRoot: URL? = nil
    ) -> Bool {
        lock.withLock { _ in
            let fm = FileManager.default
            guard !fm.fileExists(atPath: url.path) else { return false }

            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601

            func decodeLedger(at candidate: URL) -> HighlightsPhotosLedger? {
                guard candidate.standardizedFileURL != url.standardizedFileURL,
                      let data = try? Data(contentsOf: candidate),
                      let parsed = try? decoder.decode(HighlightsPhotosLedger.self, from: data)
                else { return nil }
                return parsed
            }

            var chosen: HighlightsPhotosLedger?
            if let preferredLegacyURL,
               let parsed = decodeLedger(at: preferredLegacyURL),
               !parsed.syncedAssets.isEmpty || parsed.albumLocalIdentifier != nil {
                chosen = parsed
            }

            if chosen == nil, let searchRoot,
               let entries = try? fm.contentsOfDirectory(
                   at: searchRoot,
                   includingPropertiesForKeys: [.isDirectoryKey, .contentModificationDateKey],
                   options: [.skipsHiddenFiles]) {
                var best: (ledger: HighlightsPhotosLedger, count: Int, date: Date)?
                for entry in entries {
                    let candidate = entry.appendingPathComponent("photos-sync.json")
                    guard let parsed = decodeLedger(at: candidate),
                          !parsed.syncedAssets.isEmpty || parsed.albumLocalIdentifier != nil
                    else { continue }
                    let modDate = (try? candidate.resourceValues(forKeys: [.contentModificationDateKey]))?
                        .contentModificationDate ?? .distantPast
                    let date = parsed.lastSyncedAt ?? modDate
                    let count = parsed.syncedAssets.count
                    if let current = best {
                        if count > current.count || (count == current.count && date > current.date) {
                            best = (parsed, count, date)
                        }
                    } else {
                        best = (parsed, count, date)
                    }
                }
                chosen = best?.ledger
            }

            guard let chosen else { return false }
            let encoder = JSONEncoder()
            encoder.dateEncodingStrategy = .iso8601
            guard let data = try? encoder.encode(chosen) else { return false }
            do {
                try fm.createDirectory(
                    at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
                try data.write(to: url, options: .atomic)
                return true
            } catch {
                return false
            }
        }
    }
}

/// Platform abstraction over PhotoKit album operations so `HighlightsPhotosSyncModel` is fully
/// testable on Linux and macOS without a real Photos library.
@MainActor
public protocol PhotosAlbumBridge: AnyObject {
    /// Requests Read & Write Photos authorization (needed to create/find albums and add/remove
    /// assets in them). Returns true if authorized or limited.
    func requestReadWritePermission() async -> Bool

    /// Returns true if Read & Write permission is already granted (without prompting the user).
    func hasReadWritePermission() -> Bool

    /// Finds the album by `localIdentifier` or `name`, creating it if it doesn't exist.
    /// Returns the album's `localIdentifier`.
    func ensureAlbum(named name: String, existingIdentifier: String?) async throws -> String

    /// Returns the subset of `assetIdentifiers` that still exist in the given album.
    func existingAssetIdentifiers(inAlbum albumIdentifier: String, candidates: Set<String>) async -> Set<String>

    /// Returns metadata for all assets currently in the given album so sync can adopt
    /// already-present photos instead of re-importing duplicates.
    func existingAlbumItems(inAlbum albumIdentifier: String) async -> [LocalPhotosAlbumItem]

    /// Creates a new `PHAsset` from JPEG `data` with `filename`, adds it to the album, and returns
    /// the new `PHAsset.localIdentifier`.
    func addPhoto(data: Data, filename: String, toAlbum albumIdentifier: String) async throws -> String

    /// Removes `assetIdentifiers` from the album (does not delete from the library, so iOS never
    /// pops a confirmation dialog).
    func removeAssets(_ assetIdentifiers: [String], fromAlbum albumIdentifier: String) async throws
}

/// Orchestrates incremental, full-resolution sync from `HighlightsClient` (the TV album on
/// `photo-gallery`) into a named Apple Photos album (`Dan Pics` by default).
@MainActor
@Observable
public final class HighlightsPhotosSyncModel {
    public enum State: Sendable, Equatable {
        case idle
        case syncing(done: Int, total: Int, currentName: String)
        case completed(added: Int, removed: Int)
        case permissionDenied
        case failed(String)
    }

    public private(set) var state: State = .idle
    public private(set) var albumName: String
    public private(set) var syncedPhotoIDs: Set<String>
    public private(set) var lastSyncedAt: Date?

    @ObservationIgnored private let client: HighlightsClient
    @ObservationIgnored private let ledgerStore: HighlightsPhotosLedgerStore
    @ObservationIgnored private let bridge: any PhotosAlbumBridge
    @ObservationIgnored private let isWorkingOffline: @MainActor () -> Bool
    @ObservationIgnored private var ledger: HighlightsPhotosLedger
    @ObservationIgnored private var syncTask: Task<Void, Never>?

    public init(
        client: HighlightsClient,
        ledgerStore: HighlightsPhotosLedgerStore,
        bridge: any PhotosAlbumBridge,
        isWorkingOffline: @escaping @MainActor () -> Bool = { false }
    ) {
        self.client = client
        self.ledgerStore = ledgerStore
        self.bridge = bridge
        self.isWorkingOffline = isWorkingOffline
        let loaded = ledgerStore.read()
        self.ledger = loaded
        self.albumName = loaded.albumName
        self.syncedPhotoIDs = Set(loaded.syncedAssets.keys)
        self.lastSyncedAt = loaded.lastSyncedAt
    }

    public var isSyncing: Bool {
        if case .syncing = state { return true }
        return false
    }

    /// How many photos in `photos` are not yet in the synced ledger.
    public func pendingCount(for photos: [HighlightPhoto]) -> Int {
        photos.reduce(0) { count, photo in
            count + (syncedPhotoIDs.contains(photo.id) ? 0 : 1)
        }
    }

    /// Changes the target Apple Photos album name. If the name changes, resets the ledger so the
    /// next sync populates the new album cleanly.
    public func setAlbumName(_ raw: String) {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let next = trimmed.isEmpty ? HighlightsPhotosSyncDefaults.albumName : trimmed
        guard next != ledger.albumName else { return }
        cancel()
        ledger = HighlightsPhotosLedger(albumName: next)
        try? ledgerStore.write(ledger)
        albumName = next
        syncedPhotoIDs = []
        lastSyncedAt = nil
        state = .idle
    }

    /// Resets the local ledger so the next sync re-exports all photos into the album.
    public func resetLedger() {
        cancel()
        ledger.syncedAssets = [:]
        ledger.lastSyncedAt = nil
        try? ledgerStore.write(ledger)
        syncedPhotoIDs = []
        lastSyncedAt = nil
        state = .idle
    }

    public func cancel() {
        syncTask?.cancel()
        syncTask = nil
        if case .syncing = state { state = .idle }
    }

    /// Runs a full-resolution incremental sync of `photos` into the configured Apple Photos album.
    /// When `interactive` is false (auto-sync on launch or background refresh), it will not prompt
    /// for Photos permission if not yet granted.
    public func sync(photos: [HighlightPhoto], interactive: Bool) {
        guard !isWorkingOffline() else {
            if interactive {
                state = .failed("Turn off Work offline to download full-resolution photos.")
            }
            return
        }
        guard syncTask == nil else { return }
        syncTask = Task<Void, Never> { [weak self] in
            await self?.runSync(photos: photos, interactive: interactive)
        }
    }

    /// Runs and awaits an incremental sync (useful for background tasks and unit tests).
    public func syncAndWait(photos: [HighlightPhoto], interactive: Bool) async {
        if let existing = syncTask {
            await existing.value
            return
        }
        guard !isWorkingOffline() else {
            if interactive {
                state = .failed("Turn off Work offline to download full-resolution photos.")
            }
            return
        }
        let task = Task<Void, Never> { [weak self] in
            await self?.runSync(photos: photos, interactive: interactive)
        }
        syncTask = task
        await task.value
    }

    private func runSync(photos: [HighlightPhoto], interactive: Bool) async {
        defer { syncTask = nil }

        // 1. Check / request Photos Read & Write permission.
        let allowed: Bool
        if interactive {
            allowed = await bridge.requestReadWritePermission()
        } else {
            allowed = bridge.hasReadWritePermission()
        }
        guard allowed else {
            if interactive { state = .permissionDenied }
            return
        }
        if Task.isCancelled { return }

        // 2. Ensure target album exists.
        let albumID: String
        do {
            albumID = try await bridge.ensureAlbum(
                named: ledger.albumName,
                existingIdentifier: ledger.albumLocalIdentifier)
        } catch {
            if interactive {
                state = .failed("Could not open Photos album \"\(ledger.albumName)\".")
            }
            return
        }
        if ledger.albumLocalIdentifier != albumID {
            ledger.albumLocalIdentifier = albumID
            try? ledgerStore.write(ledger)
        }
        if Task.isCancelled { return }

        // 3. Verify which previously synced assets are still in the album (handles manual deletes).
        let candidateAssetIDs = Set(ledger.syncedAssets.values)
        let stillInAlbum = await bridge.existingAssetIdentifiers(
            inAlbum: albumID, candidates: candidateAssetIDs)
        var prunedLedger = false
        for (photoID, assetID) in ledger.syncedAssets where !stillInAlbum.contains(assetID) {
            ledger.syncedAssets.removeValue(forKey: photoID)
            prunedLedger = true
        }
        if prunedLedger {
            syncedPhotoIDs = Set(ledger.syncedAssets.keys)
            try? ledgerStore.write(ledger)
        }
        if Task.isCancelled { return }

        // 4. Remove assets from the album whose source photo was removed or re-edited in Lightroom.
        let currentIDs = Set(photos.map(\.id))
        let removedEntries = ledger.syncedAssets.filter { !currentIDs.contains($0.key) }
        var removedCount = 0
        if !removedEntries.isEmpty {
            let assetIDsToRemove = Array(removedEntries.values)
            do {
                try await bridge.removeAssets(assetIDsToRemove, fromAlbum: albumID)
                for photoID in removedEntries.keys {
                    ledger.syncedAssets.removeValue(forKey: photoID)
                }
                removedCount = removedEntries.count
                syncedPhotoIDs = Set(ledger.syncedAssets.keys)
                try? ledgerStore.write(ledger)
            } catch {
                // Non-fatal: continue adding new photos.
            }
        }
        if Task.isCancelled { return }

        // 5. Adopt untracked assets that are already present in the target album (e.g. after a
        //    server URL change, reinstall, or ledger reset) so we never import duplicate copies.
        var missing = photos.filter { ledger.syncedAssets[$0.id] == nil }
        if !missing.isEmpty {
            let albumItems = await bridge.existingAlbumItems(inAlbum: albumID)
            if Task.isCancelled { return }
            if !albumItems.isEmpty {
                var claimedAssetIDs = Set(ledger.syncedAssets.values)
                var untrackedByName: [String: [LocalPhotosAlbumItem]] = [:]
                for item in albumItems where !claimedAssetIDs.contains(item.id) {
                    let key = Self.normalizedFilename(item.filename)
                    guard !key.isEmpty else { continue }
                    untrackedByName[key, default: []].append(item)
                }

                var adoptedAny = false
                for photo in missing {
                    let key = Self.normalizedFilename(photo.name)
                    guard let candidates = untrackedByName[key], !candidates.isEmpty else { continue }
                    if let match = candidates.first(where: {
                        !claimedAssetIDs.contains($0.id) && Self.dimensionsCompatible(photo: photo, item: $0)
                    }) {
                        claimedAssetIDs.insert(match.id)
                        ledger.syncedAssets[photo.id] = match.id
                        syncedPhotoIDs.insert(photo.id)
                        adoptedAny = true
                    }
                }
                if adoptedAny {
                    try? ledgerStore.write(ledger)
                    missing = photos.filter { ledger.syncedAssets[$0.id] == nil }
                }
            }
        }
        if Task.isCancelled { return }

        // 6. Download and import any remaining missing photos at full resolution (oldest-to-newest
        //    so Photos recents/album order feels natural).
        missing.sort { ($0.takenAt ?? "") < ($1.takenAt ?? "") }
        if missing.isEmpty {
            ledger.lastSyncedAt = Date()
            lastSyncedAt = ledger.lastSyncedAt
            try? ledgerStore.write(ledger)
            if interactive || removedCount > 0 {
                state = .completed(added: 0, removed: removedCount)
            } else {
                state = .idle
            }
            return
        }

        let total = missing.count
        var done = 0
        var addedCount = 0
        var failures = 0
        state = .syncing(done: 0, total: total, currentName: missing[0].name)

        for photo in missing {
            if Task.isCancelled || isWorkingOffline() { break }
            state = .syncing(done: done, total: total, currentName: photo.name)
            do {
                let data = try await client.fetchFullImage(for: photo)
                if Task.isCancelled { break }
                let assetID = try await bridge.addPhoto(
                    data: data, filename: photo.name, toAlbum: albumID)
                ledger.syncedAssets[photo.id] = assetID
                syncedPhotoIDs.insert(photo.id)
                try? ledgerStore.write(ledger)
                addedCount += 1
            } catch is CancellationError {
                break
            } catch {
                failures += 1
            }
            done += 1
            state = .syncing(done: done, total: total, currentName: photo.name)
        }

        if Task.isCancelled {
            state = .idle
            return
        }

        ledger.lastSyncedAt = Date()
        lastSyncedAt = ledger.lastSyncedAt
        try? ledgerStore.write(ledger)

        if failures > 0 && addedCount == 0 {
            state = .failed("Could not download photos from \(client.baseURL.absoluteString).")
        } else {
            state = .completed(added: addedCount, removed: removedCount)
        }
    }

    private static func normalizedFilename(_ raw: String) -> String {
        let last = raw.split(separator: "/").last.map(String.init) ?? raw
        return last.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }

    private static func dimensionsCompatible(photo: HighlightPhoto, item: LocalPhotosAlbumItem) -> Bool {
        guard let w = photo.width, let h = photo.height, w > 0, h > 0,
              item.pixelWidth > 0, item.pixelHeight > 0
        else { return true }
        return (w == item.pixelWidth && h == item.pixelHeight)
            || (w == item.pixelHeight && h == item.pixelWidth)
    }
}
