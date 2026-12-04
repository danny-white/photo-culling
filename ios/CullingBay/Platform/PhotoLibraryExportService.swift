import CullingBayCore
import Foundation
import Photos

/// Downloads to temp files and adds them to the photo library (add-only access). All PhotoKit
/// calls are here.
@MainActor
final class PhotoLibraryExportService: PhotoExportService {
    private let gate: ServerLinkGate?

    init(gate: ServerLinkGate? = nil) {
        self.gate = gate
    }

    func requestAddPermission() async -> Bool {
        let status = await PHPhotoLibrary.requestAuthorization(for: .addOnly)
        return status == .authorized || status == .limited
    }

    func download(_ item: SaveItem) async throws -> (file: URL, response: HTTPURLResponse) {
        var request = URLRequest(url: item.url)
        request.cachePolicy = .reloadIgnoringLocalCacheData
        let (downloaded, response): (URL, URLResponse)
        if let gate {
            let downloadRequest = request
            (downloaded, response) = try await gate.perform {
                try await URLSession.shared.download(for: downloadRequest)
            }
        } else {
            (downloaded, response) = try await URLSession.shared.download(for: request)
        }
        let fileManager = FileManager.default
        defer { try? fileManager.removeItem(at: downloaded) }
        try Task.checkCancellation()
        guard let http = response as? HTTPURLResponse else { throw URLError(.badServerResponse) }
        // A folder of its own, so the file keeps its real name and is easy to clean up.
        let folder = fileManager.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try fileManager.createDirectory(at: folder, withIntermediateDirectories: true)
        let name = URL(fileURLWithPath: item.filename).lastPathComponent
        let file = folder.appendingPathComponent(name.isEmpty ? "photo" : name)
        do {
            try fileManager.moveItem(at: downloaded, to: file)
        } catch {
            remove(file: file)
            throw error
        }
        return (file, http)
    }

    func addPhoto(file: URL, filename: String) async throws {
        try await Self.add([(file, filename)])
    }

    func addPhotos(_ files: [(file: URL, filename: String)]) async throws {
        try await Self.add(files)
    }

    func remove(file: URL) {
        let fileManager = FileManager.default
        try? fileManager.removeItem(at: file)
        let folder = file.deletingLastPathComponent()
        if UUID(uuidString: folder.lastPathComponent) != nil {
            try? fileManager.removeItem(at: folder)
        }
    }

    /// Not main-actor isolated: PhotoKit runs the change block on its own queue.
    private nonisolated static func add(_ files: [(file: URL, filename: String)]) async throws {
        try await PHPhotoLibrary.shared().performChanges {
            for (file, filename) in files {
                let options = PHAssetResourceCreationOptions()
                options.originalFilename = filename
                let request = PHAssetCreationRequest.forAsset()
                request.addResource(with: .photo, fileURL: file, options: options)
            }
        }
    }
}
