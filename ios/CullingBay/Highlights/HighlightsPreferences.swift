import CullingBayCore
import Foundation

/// Optional custom `photo-gallery` URL override for Highlights. When empty, Highlights uses port
/// 8797 on the same host as the Culling Bay server.
enum HighlightsPreferences {
    static let serverURLKey = "highlightsServerURL"
    static let autoSyncToPhotosKey = "highlightsAutoSyncToPhotos"

    static var autoSyncToPhotos: Bool {
        get { UserDefaults.standard.bool(forKey: autoSyncToPhotosKey) }
        set { UserDefaults.standard.set(newValue, forKey: autoSyncToPhotosKey) }
    }

    static var customURLString: String {
        get { UserDefaults.standard.string(forKey: serverURLKey) ?? "" }
        set {
            let trimmed = newValue.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty {
                UserDefaults.standard.removeObject(forKey: serverURLKey)
            } else {
                UserDefaults.standard.set(trimmed, forKey: serverURLKey)
            }
        }
    }

    static func effectiveURL(cullingBayURL: URL) -> URL {
        if let custom = HighlightsConfig.normalizedURL(customURLString) {
            return custom
        }
        return HighlightsConfig.defaultURL(from: cullingBayURL)
    }
}
