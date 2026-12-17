import Foundation

/// Which URL scheme, if any, opens Lightroom on this phone (DAN-427). `lightroom://` is not a documented
/// scheme — Adobe publishes none — so the app never assumes it works: it asks the phone whether each
/// candidate opens an app, offers the first that does, and offers no "Open Lightroom" button at all when
/// none does. A button that does nothing is worse than no button.
///
/// iOS only answers `UIApplication.canOpenURL` for a scheme listed under `LSApplicationQueriesSchemes` in
/// the app's own Info.plist (`ios/project.yml`), so every candidate below has to stay listed there: an
/// unlisted scheme always reads as "not installed". The list and the choice live here, in CullingBayCore,
/// so they are unit-tested off the phone; the app supplies the one thing this cannot know — the phone's
/// own answer.
public enum LightroomAppLink {
    /// Scheme names to try, in order. Adobe has shipped the phone app under more than one.
    public static let candidateSchemes = ["lightroom", "adobelightroom", "lrmobile"]

    public static func url(forScheme scheme: String) -> URL? {
        URL(string: "\(scheme)://")
    }

    /// The first candidate the phone can open, or nil when Lightroom is not installed (or none of the
    /// candidates is declared in the Info.plist).
    public static func firstOpenable(canOpen: (URL) -> Bool) -> URL? {
        for scheme in candidateSchemes {
            guard let url = url(forScheme: scheme), canOpen(url) else { continue }
            return url
        }
        return nil
    }
}
