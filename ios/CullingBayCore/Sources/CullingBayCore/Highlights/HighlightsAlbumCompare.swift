import Foundation

/// A photo inside a local Apple Photos album on the iPhone, used for read-only comparison against
/// the Highlights (`Published 3+`) album.
public struct LocalPhotosAlbumItem: Sendable, Hashable, Identifiable {
    public let id: String
    public let filename: String
    public let creationDate: Date?
    public let pixelWidth: Int
    public let pixelHeight: Int

    public init(
        id: String, filename: String, creationDate: Date? = nil,
        pixelWidth: Int = 0, pixelHeight: Int = 0
    ) {
        self.id = id
        self.filename = filename
        self.creationDate = creationDate
        self.pixelWidth = pixelWidth
        self.pixelHeight = pixelHeight
    }
}

/// Summary of an Apple Photos album (including regular, From My Mac synced, and Shared albums).
public struct LocalPhotosAlbumSummary: Sendable, Hashable, Identifiable {
    public let id: String
    public let title: String
    public let count: Int
    public let kindLabel: String

    public init(id: String, title: String, count: Int, kindLabel: String) {
        self.id = id
        self.title = title
        self.count = count
        self.kindLabel = kindLabel
    }
}

/// Result of comparing a local Apple Photos album (e.g. `CameraDan`) against the Highlights album.
public struct HighlightsAlbumComparison: Sendable, Equatable {
    public enum MatchKind: String, Sendable, Equatable {
        case exactStem
        case baseStem
    }

    public struct MatchedItem: Sendable, Equatable, Identifiable {
        public let local: LocalPhotosAlbumItem
        public let highlight: HighlightPhoto
        public let kind: MatchKind

        public var id: String { local.id }
    }

    public let albumTitle: String
    public let matched: [MatchedItem]
    public let onlyInLocalAlbum: [LocalPhotosAlbumItem]

    public var totalInLocalAlbum: Int { matched.count + onlyInLocalAlbum.count }
    public var isSubset: Bool { onlyInLocalAlbum.isEmpty }
}

public enum HighlightsAlbumComparer {
    /// Normalizes a photo filename into `(exactStem, baseStem)`:
    /// - strips path and extension
    /// - strips leading `YYYYMMDD-` date prefix (used by `Published 3+`)
    /// - `baseStem` also strips common Lightroom suffixes (`-Enhanced-NR`, `-Edit`, `-Pano`, etc.)
    public static func normalizedStems(for filename: String) -> (exact: String, base: String) {
        let last = filename.split(separator: "/").last.map(String.init) ?? filename
        let noExt: String
        if let dot = last.lastIndex(of: "."), dot != last.startIndex {
            noExt = String(last[..<dot])
        } else {
            noExt = last
        }
        let noDate = stripLeadingDatePrefix(noExt)
        let exact = noDate.lowercased()
        let base = stripSuffixes(exact)
        return (exact, base)
    }

    public static func compare(
        albumTitle: String,
        localItems: [LocalPhotosAlbumItem],
        highlights: [HighlightPhoto]
    ) -> HighlightsAlbumComparison {
        var byExact: [String: HighlightPhoto] = [:]
        var byBase: [String: HighlightPhoto] = [:]
        for photo in highlights {
            let (exact, base) = normalizedStems(for: photo.name)
            if byExact[exact] == nil { byExact[exact] = photo }
            if byBase[base] == nil { byBase[base] = photo }
        }

        var matched: [HighlightsAlbumComparison.MatchedItem] = []
        var missing: [LocalPhotosAlbumItem] = []

        for item in localItems {
            let (exact, base) = normalizedStems(for: item.filename)
            if let hit = byExact[exact] {
                matched.append(.init(local: item, highlight: hit, kind: .exactStem))
            } else if let hit = byBase[base] {
                matched.append(.init(local: item, highlight: hit, kind: .baseStem))
            } else {
                missing.append(item)
            }
        }

        missing.sort { lhs, rhs in
            let l = lhs.creationDate ?? .distantPast
            let r = rhs.creationDate ?? .distantPast
            if l != r { return l > r }
            return lhs.filename < rhs.filename
        }

        return HighlightsAlbumComparison(
            albumTitle: albumTitle,
            matched: matched,
            onlyInLocalAlbum: missing)
    }

    private static func stripLeadingDatePrefix(_ stem: String) -> String {
        guard stem.count > 9 else { return stem }
        let idx8 = stem.index(stem.startIndex, offsetBy: 8)
        let prefix = stem[..<idx8]
        if prefix.allSatisfy(\.isNumber), stem[idx8] == "-" {
            return String(stem[stem.index(after: idx8)...])
        }
        return stem
    }

    private static func stripSuffixes(_ stem: String) -> String {
        var s = stem
        let suffixes = ["-enhanced-nr", "-enhanced-sr", "-enhanced", "-pano", "-hdr", "-edit"]
        var changed = true
        while changed {
            changed = false
            for suffix in suffixes where s.hasSuffix(suffix) {
                s = String(s.dropLast(suffix.count))
                changed = true
            }
            // Strip trailing -2, -3 etc. (e.g. DSC01234-2 or DSC01234-Edit-2)
            if let dash = s.lastIndex(of: "-"), dash != s.startIndex {
                let tail = s[s.index(after: dash)...]
                if !tail.isEmpty && tail.count <= 2 && tail.allSatisfy(\.isNumber) {
                    let before = String(s[..<dash])
                    if before.count >= 4 {
                        s = before
                        changed = true
                    }
                }
            }
        }
        return s
    }
}
