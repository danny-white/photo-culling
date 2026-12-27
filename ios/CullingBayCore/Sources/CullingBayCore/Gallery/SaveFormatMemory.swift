import Foundation

/// The format a RAW was last saved in, so the next Save in the viewer can go straight ahead.
/// Nil until the sheet has been used once: the first save is a choice.
@MainActor
public protocol SaveFormatMemory: AnyObject {
    var lastChoice: RawChoice? { get set }
}

/// Kept in memory, for tests and previews.
@MainActor
public final class InMemorySaveFormat: SaveFormatMemory {
    public var lastChoice: RawChoice?

    public init(_ lastChoice: RawChoice? = nil) {
        self.lastChoice = lastChoice
    }
}

/// Kept in `UserDefaults` under `export.rawChoice` (`"jpeg"` or `"raw"`).
@MainActor
public final class UserDefaultsSaveFormat: SaveFormatMemory {
    private let defaults: UserDefaults

    public init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    public var lastChoice: RawChoice? {
        get {
            switch defaults.string(forKey: "export.rawChoice") {
            case "jpeg": .jpeg
            case "raw": .raw
            default: nil
            }
        }
        set {
            switch newValue {
            case .jpeg: defaults.set("jpeg", forKey: "export.rawChoice")
            case .raw: defaults.set("raw", forKey: "export.rawChoice")
            case nil: defaults.removeObject(forKey: "export.rawChoice")
            }
        }
    }
}
