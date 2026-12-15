import CullingBayCore
import Foundation
import Photos
import UIKit

/// PhotoKit implementation of `PhotosAlbumBridge` that creates/finds a named Apple Photos album
/// (e.g. `Dan Pics`), imports full-resolution JPEGs directly into it, and removes stale entries
/// when photos are removed or re-edited in Lightroom.
@MainActor
final class PhotosAlbumService: PhotosAlbumBridge {
    enum AlbumError: Error {
        case albumCreationFailed
        case albumNotFound
        case assetCreationFailed
    }

    func requestReadWritePermission() async -> Bool {
        let status = await PHPhotoLibrary.requestAuthorization(for: .readWrite)
        return status == .authorized || status == .limited
    }

    func hasReadWritePermission() -> Bool {
        let status = PHPhotoLibrary.authorizationStatus(for: .readWrite)
        return status == .authorized || status == .limited
    }

    func ensureAlbum(named name: String, existingIdentifier: String?) async throws -> String {
        try await Self.findOrCreateAlbum(named: name, existingIdentifier: existingIdentifier)
    }

    func existingAssetIdentifiers(inAlbum albumIdentifier: String, candidates: Set<String>) async -> Set<String> {
        guard !candidates.isEmpty else { return [] }
        return await Task.detached(priority: .utility) {
            Self.lookupExistingAssets(inAlbum: albumIdentifier, candidates: candidates)
        }.value
    }

    func existingAlbumItems(inAlbum albumIdentifier: String) async -> [LocalPhotosAlbumItem] {
        await fetchAlbumItems(albumIdentifier: albumIdentifier)
    }

    func addPhoto(data: Data, filename: String, toAlbum albumIdentifier: String) async throws -> String {
        let fm = FileManager.default
        let folder = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        let safeName = URL(fileURLWithPath: filename).lastPathComponent
        let tempFile = folder.appendingPathComponent(safeName.isEmpty ? "photo.jpg" : safeName)
        defer { try? fm.removeItem(at: folder) }
        try data.write(to: tempFile, options: .atomic)
        return try await Self.importPhoto(file: tempFile, filename: safeName.isEmpty ? "photo.jpg" : safeName, albumIdentifier: albumIdentifier)
    }

    func removeAssets(_ assetIdentifiers: [String], fromAlbum albumIdentifier: String) async throws {
        guard !assetIdentifiers.isEmpty else { return }
        try await Self.removeFromAlbum(assetIdentifiers: assetIdentifiers, albumIdentifier: albumIdentifier)
    }

    // MARK: Read-only album inspection (for comparing local albums like CameraDan)

    /// Lists all regular, From My Mac (synced), and Shared albums on the iPhone.
    func listAllAlbums() async -> [LocalPhotosAlbumSummary] {
        await Task.detached(priority: .userInitiated) {
            Self.fetchAllAlbums()
        }.value
    }

    /// Reads every photo's original filename, creation date, and dimensions from the given album.
    func fetchAlbumItems(albumIdentifier: String) async -> [LocalPhotosAlbumItem] {
        await Task.detached(priority: .userInitiated) {
            Self.readAlbumItems(albumIdentifier: albumIdentifier)
        }.value
    }

    /// Loads a square thumbnail for a `PHAsset.localIdentifier` (read-only).
    func loadThumbnail(assetIdentifier: String, pixelSize: CGFloat = 240) async -> UIImage? {
        await withCheckedContinuation { continuation in
            let fetched = PHAsset.fetchAssets(withLocalIdentifiers: [assetIdentifier], options: nil)
            guard let asset = fetched.firstObject else {
                continuation.resume(returning: nil)
                return
            }
            let options = PHImageRequestOptions()
            options.deliveryMode = .highQualityFormat
            options.resizeMode = .fast
            options.isNetworkAccessAllowed = true
            options.isSynchronous = false
            PHImageManager.default().requestImage(
                for: asset,
                targetSize: CGSize(width: pixelSize, height: pixelSize),
                contentMode: .aspectFill,
                options: options
            ) { image, _ in
                continuation.resume(returning: image)
            }
        }
    }

    // MARK: Non-isolated PhotoKit helpers

    private nonisolated static func fetchAllAlbums() -> [LocalPhotosAlbumSummary] {
        let subtypes: [(PHAssetCollectionSubtype, String)] = [
            (.albumRegular, "Album"),
            (.albumSyncedAlbum, "From My Mac"),
            (.albumCloudShared, "Shared"),
        ]
        var seen: Set<String> = []
        var result: [LocalPhotosAlbumSummary] = []
        for (subtype, kindLabel) in subtypes {
            let collections = PHAssetCollection.fetchAssetCollections(with: .album, subtype: subtype, options: nil)
            collections.enumerateObjects { collection, _, _ in
                guard seen.insert(collection.localIdentifier).inserted else { return }
                let title = collection.localizedTitle?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                guard !title.isEmpty else { return }
                let assets = PHAsset.fetchAssets(in: collection, options: nil)
                guard assets.count > 0 else { return }
                result.append(LocalPhotosAlbumSummary(
                    id: collection.localIdentifier,
                    title: title,
                    count: assets.count,
                    kindLabel: kindLabel))
            }
        }
        return result.sorted { lhs, rhs in
            if lhs.title.localizedCaseInsensitiveCompare("CameraDan") == .orderedSame { return true }
            if rhs.title.localizedCaseInsensitiveCompare("CameraDan") == .orderedSame { return false }
            return lhs.title.localizedCaseInsensitiveCompare(rhs.title) == .orderedAscending
        }
    }

    private nonisolated static func readAlbumItems(albumIdentifier: String) -> [LocalPhotosAlbumItem] {
        let collections = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [albumIdentifier], options: nil)
        guard let album = collections.firstObject else { return [] }
        let assets = PHAsset.fetchAssets(in: album, options: nil)
        var items: [LocalPhotosAlbumItem] = []
        items.reserveCapacity(assets.count)
        assets.enumerateObjects { asset, _, _ in
            let resources = PHAssetResource.assetResources(for: asset)
            let photoResource = resources.first(where: { $0.type == .photo || $0.type == .fullSizePhoto }) ?? resources.first
            let filename = photoResource?.originalFilename ?? asset.localIdentifier
            items.append(LocalPhotosAlbumItem(
                id: asset.localIdentifier,
                filename: filename,
                creationDate: asset.creationDate,
                pixelWidth: asset.pixelWidth,
                pixelHeight: asset.pixelHeight))
        }
        return items
    }

    private nonisolated static func findOrCreateAlbum(named name: String, existingIdentifier: String?) async throws -> String {
        if let existingIdentifier {
            let fetched = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [existingIdentifier], options: nil)
            if let found = fetched.firstObject {
                return found.localIdentifier
            }
        }
        let options = PHFetchOptions()
        options.predicate = NSPredicate(format: "title == %@", name)
        let byTitle = PHAssetCollection.fetchAssetCollections(with: .album, subtype: .albumRegular, options: options)
        if let found = byTitle.firstObject {
            return found.localIdentifier
        }

        nonisolated(unsafe) var createdID: String?
        try await PHPhotoLibrary.shared().performChanges {
            let request = PHAssetCollectionChangeRequest.creationRequestForAssetCollection(withTitle: name)
            createdID = request.placeholderForCreatedAssetCollection.localIdentifier
        }
        guard let createdID else { throw AlbumError.albumCreationFailed }
        return createdID
    }

    private nonisolated static func lookupExistingAssets(inAlbum albumIdentifier: String, candidates: Set<String>) -> Set<String> {
        let collections = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [albumIdentifier], options: nil)
        guard let album = collections.firstObject else { return [] }
        let assets = PHAsset.fetchAssets(in: album, options: nil)
        var found: Set<String> = []
        assets.enumerateObjects { asset, _, _ in
            if candidates.contains(asset.localIdentifier) {
                found.insert(asset.localIdentifier)
            }
        }
        return found
    }

    private nonisolated static func importPhoto(file: URL, filename: String, albumIdentifier: String) async throws -> String {
        let collections = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [albumIdentifier], options: nil)
        guard let album = collections.firstObject else { throw AlbumError.albumNotFound }

        nonisolated(unsafe) var createdAssetID: String?
        try await PHPhotoLibrary.shared().performChanges {
            let options = PHAssetResourceCreationOptions()
            options.originalFilename = filename
            let assetRequest = PHAssetCreationRequest.forAsset()
            assetRequest.addResource(with: .photo, fileURL: file, options: options)
            guard let placeholder = assetRequest.placeholderForCreatedAsset else { return }
            createdAssetID = placeholder.localIdentifier
            if let albumRequest = PHAssetCollectionChangeRequest(for: album) {
                albumRequest.addAssets([placeholder] as NSArray)
            }
        }
        guard let createdAssetID else { throw AlbumError.assetCreationFailed }
        return createdAssetID
    }

    private nonisolated static func removeFromAlbum(assetIdentifiers: [String], albumIdentifier: String) async throws {
        let collections = PHAssetCollection.fetchAssetCollections(withLocalIdentifiers: [albumIdentifier], options: nil)
        guard let album = collections.firstObject else { return }
        let assets = PHAsset.fetchAssets(withLocalIdentifiers: assetIdentifiers, options: nil)
        guard assets.count > 0 else { return }
        try await PHPhotoLibrary.shared().performChanges {
            if let albumRequest = PHAssetCollectionChangeRequest(for: album) {
                albumRequest.removeAssets(assets)
            }
        }
    }
}
