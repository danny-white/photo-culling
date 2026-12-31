import Foundation

/// The photos of a day that Lightroom doesn't have, as the day list says it and asks about it. Nil when
/// there are none, or when the server doesn't know.
public struct CullLightroomGap: Sendable, Hashable {
    /// The photos Lightroom doesn't have.
    public let missing: Int
    /// All of them were asked for and wait for the next Lightroom sync.
    public let isWaiting: Bool
    /// Why Lightroom couldn't add one that was asked for before.
    public let problem: String?

    /// The plug-in adds a photo and builds its previews in about this long (`AddPhotos.estimate`).
    static let secondsPerPhoto = 5.6

    public init?(_ day: Day) {
        guard let missing = day.notInLightroom, missing > 0 else { return nil }
        self.missing = missing
        isWaiting = (day.addingToLightroom ?? 0) >= missing
        problem = day.lightroomError
    }

    /// The chip: `10 not in Lightroom`, or `10 waiting for Lightroom`.
    public var text: String { "\(missing) \(isWaiting ? "waiting for" : "not in") Lightroom" }

    public var question: String {
        let photos = missing == 1 ? "1 photo" : "\(missing) photos"
        return isWaiting ? "\(photos) waiting for Lightroom" : "Add \(photos) to Lightroom?"
    }

    public var button: String { isWaiting ? "Ask again" : "Add to Lightroom" }

    public var explanation: String {
        var parts: [String] = []
        if let problem { parts.append("Last time Lightroom couldn’t add one: \(problem)") }
        parts.append("Lightroom adds them at its next sync, within a few minutes while it’s open on the Mac.")
        let minutes = Int((Double(missing) * Self.secondsPerPhoto / 60).rounded())
        if minutes >= 2 { parts.append("Adding this many takes about \(minutes) minutes.") }
        return parts.joined(separator: " ")
    }
}
