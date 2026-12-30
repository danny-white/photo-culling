import Foundation
import Observation

/// State of the photo viewer over a feed's photos, as `show()` and `step()` in `gallery.js`
/// keep it. The photos are fixed when the viewer opens.
@MainActor
@Observable
public final class ViewerModel {
    public let photos: [Photo]
    /// The grid's photo on screen. Always in range when there are photos.
    public private(set) var index: Int
    /// The photos of the stack that photo stands for, once `loadFrames` has them; else empty.
    public private(set) var frames: [Photo] = []
    /// Which of `frames` is on screen.
    public private(set) var frameIndex = 0
    /// Why the frames could not be loaded; nil otherwise.
    public private(set) var framesError: String?

    @ObservationIgnored private let source: FeedModel.Source
    @ObservationIgnored private let timeZone: TimeZone
    @ObservationIgnored private let locale: Locale
    @ObservationIgnored private var direction = 1
    @ObservationIgnored private var loadedFrames: [Int: [Photo]] = [:]
    @ObservationIgnored private var sourceSizes: [Int: Size] = [:]

    /// `index` is clamped into range. `timeZone` and `locale` decide how `whenText` shows the time.
    public init(
        photos: [Photo], index: Int, source: FeedModel.Source,
        timeZone: TimeZone = .current, locale: Locale = .current
    ) {
        self.photos = photos
        self.index = min(max(index, 0), max(photos.count - 1, 0))
        self.source = source
        self.timeZone = timeZone
        self.locale = locale
    }

    /// The grid's photo at `index`, whichever frame of its stack is on screen.
    public var tile: Photo? { photos.indices.contains(index) ? photos[index] : nil }

    /// The photo on screen: the tile's own, or the frame of its stack picked in the strip.
    public var current: Photo? { frames.indices.contains(frameIndex) ? frames[frameIndex] : tile }

    /// `"3 / 120"`.
    public var counter: String { photos.isEmpty ? "" : "\(index + 1) / \(photos.count)" }

    /// `"Sat, Oct 17 2026 · 3:41 PM"`.
    public var whenText: String {
        guard let photo = current else { return "" }
        return [
            GalleryFormat.longDate(photo.date),
            GalleryFormat.time(photo.ts, timeZone: timeZone, locale: locale),
        ].filter { !$0.isEmpty }.joined(separator: " · ")
    }

    /// `"Seattle · SONY ILCE-7RM3"`.
    public var whereText: String {
        guard let photo = current else { return "" }
        return [town(photo.place), photo.camera]
            .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
    }

    public var caption: String { current?.caption ?? "" }

    /// The "Day" button leads to the photo's day, so it is hidden when the feed already is one.
    public var showsDayButton: Bool {
        if case .day = source { false } else { true }
    }

    /// Moves `delta` photos. Returns false, and stays put, when that would leave the list. A move
    /// sets the direction `prefetchIDs` looks ahead in.
    @discardableResult
    public func step(_ delta: Int) -> Bool {
        let target = index + delta
        guard delta != 0, photos.indices.contains(target) else { return false }
        direction = delta > 0 ? 1 : -1
        index = target
        framesError = nil
        openFrames()
        return true
    }

    /// Photos worth loading now: the frames either side in the stack, then two photos ahead in the
    /// direction of travel and one behind, in range.
    public var prefetchIDs: [Int] {
        [frameIndex + 1, frameIndex - 1].filter { frames.indices.contains($0) }.map { frames[$0].id }
            + [index + direction, index + 2 * direction, index - direction]
            .filter { photos.indices.contains($0) }
            .map { photos[$0].id }
    }

    // MARK: Stack

    /// The stack the grid's photo stands for; nil for a photo on its own.
    public var stack: PhotoStack? { tile?.stack }

    /// Gets the frames of the tile's stack, if it has one and they are not here yet. The strip opens
    /// on the tile's own photo. An answer for a photo you have since left is kept for coming back.
    public func loadFrames(_ fetch: (Photo) async throws -> [Photo]) async {
        guard let tile, tile.stack != nil, loadedFrames[tile.id] == nil else { return }
        framesError = nil
        do {
            loadedFrames[tile.id] = try await fetch(tile)
            if self.tile?.id == tile.id { openFrames() }
        } catch {
            if !Task.isCancelled, self.tile?.id == tile.id {
                framesError = "Couldn’t load the other frames: " + CullFormat.errorText(error)
            }
        }
    }

    private func openFrames() {
        frames = tile.flatMap { loadedFrames[$0.id] } ?? []
        frameIndex = frames.firstIndex { $0.id == tile?.id } ?? 0
    }

    /// Shows frame `index` of the stack; the grid position stays.
    public func showFrame(_ index: Int) {
        if frames.indices.contains(index) { frameIndex = index }
    }

    /// `"Frame 2 of 3"`; for a merge `"HDR of 3 photos"` and `"Source 2 of 3"`. Until the frames are
    /// here, what the stack is: `"3 frames"`.
    public var frameText: String {
        guard let stack else { return "" }
        return frames.isEmpty ? stack.summary : frameLabel(frameIndex)
    }

    /// What frame `index` of the stack is called.
    public func frameLabel(_ index: Int) -> String {
        guard stack?.merged != nil else { return "Frame \(index + 1) of \(frames.count)" }
        return index == 0 ? stack?.summary ?? "" : "Source \(index) of \(frames.count - 1)"
    }

    // MARK: Full-resolution sizes

    /// The full-resolution size of a photo, once a crop of it has said (`CropBox.sourceSize`).
    public func sourceSize(for id: Int) -> Size? { sourceSizes[id] }

    public func setSourceSize(_ size: Size, for id: Int) { sourceSizes[id] = size }
}
