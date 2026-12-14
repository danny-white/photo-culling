import Foundation
import Synchronization

/// On-disk cache for the Highlights (TV) album:
///
///     album.json             the last `CachedHighlightsAlbum` (photos, ETag, sync date)
///     thumb/<id>.jpg         480 px grid thumbnails
///     view/<id>.jpg          2048 px full-screen views
///
/// Thread-safe and atomic: a crash or background kill leaves the previous complete file, never a
/// half-written JPEG or JSON file.
public final class HighlightsStore: Sendable {
    public let root: URL
    private let lock = Mutex(())

    public init(root: URL) {
        self.root = root
    }

    private var albumURL: URL { root.appendingPathComponent("album.json") }

    private func directory(for kind: HighlightsImageKind) -> URL {
        root.appendingPathComponent(kind.rawValue, isDirectory: true)
    }

    /// Sanitizes a photo id for safe use as a filename stem.
    public static func safeFileName(for id: String) -> String {
        var result = ""
        for byte in id.utf8 {
            switch byte {
            case UInt8(ascii: "A")...UInt8(ascii: "Z"),
                 UInt8(ascii: "a")...UInt8(ascii: "z"),
                 UInt8(ascii: "0")...UInt8(ascii: "9"),
                 UInt8(ascii: "-"), UInt8(ascii: "_"):
                result.append(Character(UnicodeScalar(byte)))
            default:
                result += String(format: "%%%02X", Int(byte))
            }
        }
        return result.isEmpty ? "empty" : result
    }

    public func imageURL(_ kind: HighlightsImageKind, id: String) -> URL {
        directory(for: kind).appendingPathComponent("\(Self.safeFileName(for: id)).jpg")
    }

    // MARK: Album metadata

    public func readAlbum() -> CachedHighlightsAlbum? {
        lock.withLock { _ in
            guard let data = try? Data(contentsOf: albumURL) else { return nil }
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            return try? decoder.decode(CachedHighlightsAlbum.self, from: data)
        }
    }

    public func writeAlbum(_ album: HighlightsAlbum, etag: String?, syncedAt: Date = Date()) throws {
        let payload = CachedHighlightsAlbum(album: album, etag: etag, syncedAt: syncedAt)
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(payload)
        try lock.withLock { _ in
            try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
            try data.write(to: albumURL, options: .atomic)
        }
    }

    // MARK: Images

    public func hasImage(_ kind: HighlightsImageKind, id: String) -> Bool {
        let path = imageURL(kind, id: id).path
        return lock.withLock { _ in FileManager.default.fileExists(atPath: path) }
    }

    public func readImage(_ kind: HighlightsImageKind, id: String) -> Data? {
        let url = imageURL(kind, id: id)
        return lock.withLock { _ in try? Data(contentsOf: url) }
    }

    public func writeImage(_ kind: HighlightsImageKind, id: String, data: Data) throws {
        let dir = directory(for: kind)
        let url = imageURL(kind, id: id)
        try lock.withLock { _ in
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            try data.write(to: url, options: .atomic)
        }
    }

    // MARK: Maintenance

    /// Removes cached thumbnails and views for any photo id no longer in `ids`.
    @discardableResult
    public func prune(keeping ids: Set<String>) -> Int {
        let validFilenames = Set(ids.map { "\(Self.safeFileName(for: $0)).jpg" })
        return lock.withLock { _ in
            var removed = 0
            let fm = FileManager.default
            for kind in HighlightsImageKind.allCases {
                let dir = directory(for: kind)
                guard let entries = try? fm.contentsOfDirectory(
                    at: dir, includingPropertiesForKeys: nil, options: .skipsHiddenFiles)
                else { continue }
                for file in entries where !validFilenames.contains(file.lastPathComponent) {
                    if (try? fm.removeItem(at: file)) != nil {
                        removed += 1
                    }
                }
            }
            return removed
        }
    }

    public func cachedCount(for kind: HighlightsImageKind, in photos: [HighlightPhoto]) -> Int {
        lock.withLock { _ in
            let fm = FileManager.default
            let dir = directory(for: kind)
            guard let names = try? fm.contentsOfDirectory(atPath: dir.path) else { return 0 }
            let present = Set(names)
            return photos.reduce(0) { count, photo in
                count + (present.contains("\(Self.safeFileName(for: photo.id)).jpg") ? 1 : 0)
            }
        }
    }

    public func totalBytes() -> Int {
        lock.withLock { _ in
            let fm = FileManager.default
            var total = 0
            if let attrs = try? fm.attributesOfItem(atPath: albumURL.path),
               let size = attrs[.size] as? Int {
                total += size
            }
            for kind in HighlightsImageKind.allCases {
                let dir = directory(for: kind)
                guard let files = try? fm.contentsOfDirectory(
                    at: dir, includingPropertiesForKeys: [.fileSizeKey], options: .skipsHiddenFiles)
                else { continue }
                for file in files {
                    if let size = try? file.resourceValues(forKeys: [.fileSizeKey]).fileSize {
                        total += size
                    }
                }
            }
            return total
        }
    }

    public func clear() {
        lock.withLock { _ in
            let fm = FileManager.default
            try? fm.removeItem(at: albumURL)
            for kind in HighlightsImageKind.allCases {
                try? fm.removeItem(at: directory(for: kind))
            }
        }
    }
}
