import Foundation
import Observation

// DAN-554: the RAW or merge card's comparison. One model for the card on screen: it asks the PC for the pair, loads
// both photos and their maps, tones them at the sliders' values, and keeps the two tight crops. Anything that comes
// back for another card, another RAW, another spot or a slider value since changed is dropped, not shown.

/// An HDR and the RAWs you picked of it, which is what a card compares.
public struct CompareSubject: Sendable, Hashable {
    /// The merged DNG.
    public let merge: Frame
    /// The picked RAWs, the first being the one compared unless you choose another.
    public let raws: [Frame]

    public init(merge: Frame, raws: [Frame]) {
        self.merge = merge
        self.raws = raws
    }
}

extension CullRawOrMerge {
    /// What to compare, or nil for a panorama, which stays as the card has always been.
    public var compareSubject: CompareSubject? {
        kind == "HDR" && !picked.isEmpty ? CompareSubject(merge: merge, raws: picked) : nil
    }
}

/// Turns what the PC sent into codes, without colour management (the app does it with ImageIO).
public protocol CompareDecoding: Sendable {
    func colour(_ data: Data) async -> CodedImage?
    func map(_ data: Data) async -> BaseMap?
}

/// The two slider values, kept between cards and launches.
@MainActor
public protocol CompareSettings: AnyObject {
    var shadows: Double { get set }
    var highlights: Double { get set }
}

public enum CompareDefaults {
    /// Where the sliders start: the difference is the point.
    public static let slider = 0.6
}

/// `compare.shadows` and `compare.highlights` in `UserDefaults`.
@MainActor
public final class UserDefaultsCompareSettings: CompareSettings {
    private let defaults: UserDefaults

    public init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    public var shadows: Double {
        get { defaults.object(forKey: "compare.shadows") as? Double ?? CompareDefaults.slider }
        set { defaults.set(newValue, forKey: "compare.shadows") }
    }

    public var highlights: Double {
        get { defaults.object(forKey: "compare.highlights") as? Double ?? CompareDefaults.slider }
        set { defaults.set(newValue, forKey: "compare.highlights") }
    }
}

/// Kept in memory only, for tests and previews.
@MainActor
public final class MemoryCompareSettings: CompareSettings {
    public var shadows: Double
    public var highlights: Double

    public init(shadows: Double = CompareDefaults.slider, highlights: Double = CompareDefaults.slider) {
        self.shadows = shadows
        self.highlights = highlights
    }
}

public enum CompareSpot: String, Sendable, CaseIterable {
    case shadows, highlights, face
}

/// The slider values a picture was toned at.
public struct CompareToneStamp: Sendable, Hashable {
    public let shadows: Double
    public let highlights: Double
}

/// The two tight crops, cut at one box, toned at one stamp.
public struct CompareCrop: Sendable, Hashable {
    /// Where it was cut, in the photo's pixels.
    public let box: Rect
    public let stamp: CompareToneStamp
    public let images: [CompareSide: TonedImage]
}

@MainActor
@Observable
public final class CompareModel {
    public enum Phase: Equatable, Sendable {
        /// Nothing to compare: no card, a panorama, no PC, or an older server. The card stays as it was.
        case unavailable
        /// The PC is making the pair, or the pictures are coming.
        case preparing
        case ready
        /// The comparison could not be made; the card says why and stays as it was.
        case failed(String)
    }

    public private(set) var phase: Phase = .unavailable
    public private(set) var subject: CompareSubject?
    public private(set) var rawIndex = 0
    public private(set) var info: CompareInfo?
    /// The whole photo of each side, toned.
    public private(set) var photo: [CompareSide: TonedImage] = [:]
    public private(set) var photoStamp: CompareToneStamp?
    public private(set) var crop: CompareCrop?
    /// A crop is being fetched or toned, so what is up may be for the place before.
    public private(set) var isLoadingCrop = false
    /// Why the last crop could not be had; cleared when the next is asked for.
    public private(set) var cropError: String?

    /// The crops' centre, as fractions of the photo, and device pixels to a source pixel.
    public private(set) var center = Point(x: 0.5, y: 0.5)
    public private(set) var zoom = 1.0
    public private(set) var shadows: Double
    public private(set) var highlights: Double
    /// A crop made large over the photo and the crops.
    public private(set) var isLarge = false
    /// What the sliders were before Reset, so that a second tap brings them back.
    private var beforeReset: CompareToneStamp?

    /// The size, in device pixels, of a small crop and of the large one. Set by the view.
    public private(set) var tileViewport = Size(width: 0, height: 0)
    public private(set) var largeViewport = Size(width: 0, height: 0)

    @ObservationIgnored private let client: CullingBayClient
    @ObservationIgnored private let loader: ImageDataLoader
    @ObservationIgnored private let decoder: any CompareDecoding
    @ObservationIgnored private let settings: any CompareSettings
    @ObservationIgnored private let sleep: CullSleep

    /// Everything async checks this first: a card, a RAW or a pair that is no longer the one on screen counts up.
    @ObservationIgnored private var epoch = 0
    @ObservationIgnored private var loading: Task<Void, Never>?
    @ObservationIgnored private var pair: Loaded?
    @ObservationIgnored private var cropSource: CropSource?
    @ObservationIgnored private var cropWanted: CropAsk?
    @ObservationIgnored private var cropTask: Task<Void, Never>?
    @ObservationIgnored private var toning: Task<Void, Never>?
    @ObservationIgnored private var toneDirty = false
    /// How long a drag or pinch rests before the crops are asked for.
    public static let cropDelay: Duration = .milliseconds(120)

    private struct Loaded: Sendable {
        let info: CompareInfo
        let tone: CompareTone
        let colour: [CompareSide: CodedImage]
        let maps: [CompareSide: BaseMap]
    }

    private struct CropAsk: Hashable, Sendable {
        let key: String
        let x: Int
        let y: Int
        let width: Int
        let height: Int
    }

    private struct CropSource: Sendable {
        let ask: CropAsk
        let box: Rect
        let colour: [CompareSide: CodedImage]
    }

    public init(
        client: CullingBayClient, loader: ImageDataLoader, decoder: any CompareDecoding,
        settings: any CompareSettings, sleep: @escaping CullSleep = CullClock.system
    ) {
        self.client = client
        self.loader = loader
        self.decoder = decoder
        self.settings = settings
        self.sleep = sleep
        shadows = Self.slider(settings.shadows)
        highlights = Self.slider(settings.highlights)
    }

    private static func slider(_ value: Double) -> Double {
        value.isNaN ? CompareDefaults.slider : min(max(value, 0), 1)
    }

    // MARK: The card

    /// The raw being compared with, nil when there is none.
    public var raw: Frame? {
        guard let subject, subject.raws.indices.contains(rawIndex) else { return nil }
        return subject.raws[rawIndex]
    }

    /// RAWs to choose from, when more than one was picked.
    public var rawChoices: [Frame] { (subject?.raws.count ?? 0) > 1 ? subject?.raws ?? [] : [] }

    public var spots: CompareSpots { info?.spots ?? CompareSpots() }
    public var photoSize: Size? { info?.photo }

    /// Shows a card. The same card again changes nothing; any other starts afresh, and what was on its way for
    /// the one before is dropped.
    public func show(_ next: CompareSubject?) {
        if next == subject, next != nil { return }
        reset()
        subject = next
        rawIndex = 0
        guard next?.raws.isEmpty == false else { return }
        startLoading()
    }

    /// Compares with another of the picked RAWs.
    public func selectRaw(_ index: Int) {
        guard let subject, subject.raws.indices.contains(index), index != rawIndex else { return }
        reset()
        rawIndex = index
        startLoading()
    }

    /// Asks again after a failure.
    public func retry() {
        guard case .failed = phase else { return }
        reset()
        startLoading()
    }

    private func reset() {
        epoch += 1
        loading?.cancel(); loading = nil
        cropTask?.cancel(); cropTask = nil
        toning?.cancel(); toning = nil
        toneDirty = false
        pair = nil
        cropSource = nil
        cropWanted = nil
        info = nil
        photo = [:]
        photoStamp = nil
        crop = nil
        isLoadingCrop = false
        cropError = nil
        isLarge = false
        zoom = 1
        center = Point(x: 0.5, y: 0.5)
        phase = .unavailable
    }

    // MARK: Loading the pair

    private func startLoading() {
        guard let subject, let raw else { return }
        phase = .preparing
        let mine = epoch
        let merge = subject.merge.id, rawID = raw.id
        loading = Task { [weak self] in
            guard let self else { return }
            let info: CompareInfo
            do {
                info = try await client.compareInfo(merge: merge, raw: rawID)
            } catch {
                self.failed(error, mine)
                return
            }
            guard mine == epoch, !Task.isCancelled else { return }
            let urls = CompareSide.allCases.map { side in
                (client.compareURL(key: info.key, side: side, picture: .fit),
                 client.compareURL(key: info.key, side: side, picture: .map))
            }
            var colour: [CompareSide: CodedImage] = [:], maps: [CompareSide: BaseMap] = [:]
            do {
                for (side, url) in zip(CompareSide.allCases, urls) {
                    let fit = try await loader.data(for: url.0), map = try await loader.data(for: url.1)
                    guard mine == epoch, !Task.isCancelled else { return }
                    guard let c = await decoder.colour(fit), let m = await decoder.map(map),
                          c.width == m.width, c.height == m.height
                    else {
                        self.failed(CullingBayError.decoding("The pictures could not be read."), mine)
                        return
                    }
                    colour[side] = c
                    maps[side] = m
                }
            } catch {
                self.failed(error, mine)
                return
            }
            guard mine == epoch, !Task.isCancelled else { return }
            self.loaded(Loaded(info: info, tone: CompareTone(scale: info.scale), colour: colour, maps: maps))
        }
    }

    private func failed(_ error: any Error, _ mine: Int) {
        guard mine == epoch, !(error is CancellationError) else { return }
        loading = nil
        switch error {
        case CullingBayError.transport:
            phase = .unavailable             // no PC: the card stays as it is, and does not say why
        case CullingBayError.http(let status, _) where status == 404:
            phase = .unavailable             // not a pair of this kind, or a server that does not know
        case CullingBayError.http(_, let message):
            phase = .failed(message ?? "The PC could not make it.")
        case CullingBayError.decoding(let message):
            phase = .failed(message)
        default:
            phase = .failed("The PC could not make it.")
        }
    }

    private func loaded(_ loaded: Loaded) {
        loading = nil
        pair = loaded
        info = loaded.info
        let spots = loaded.info.spots
        center = spots.face ?? spots.highlights ?? spots.shadows ?? Point(x: 0.5, y: 0.5)
        phase = .ready
        scheduleTone()
        scheduleCrop(immediately: true)
    }

    // MARK: Sliders

    public func setShadows(_ value: Double) {
        shadows = Self.slider(value)
        settings.shadows = shadows
        beforeReset = nil
        scheduleTone()
    }

    public func setHighlights(_ value: Double) {
        highlights = Self.slider(value)
        settings.highlights = highlights
        beforeReset = nil
        scheduleTone()
    }

    public var isReset: Bool { shadows == 0 && highlights == 0 }
    /// What the Reset button says: it takes both to 0, and a second tap brings them back.
    public var canRestore: Bool { isReset && beforeReset != nil }

    public func toggleReset() {
        if isReset, let before = beforeReset {
            shadows = before.shadows
            highlights = before.highlights
            beforeReset = nil
        } else if !isReset {
            beforeReset = CompareToneStamp(shadows: shadows, highlights: highlights)
            shadows = 0
            highlights = 0
        }
        settings.shadows = shadows
        settings.highlights = highlights
        scheduleTone()
    }

    // MARK: Where the crops are

    public func setTileViewport(_ size: Size) {
        guard size != tileViewport else { return }
        tileViewport = size
        if !isLarge { scheduleCrop() }
    }

    public func setLargeViewport(_ size: Size) {
        guard size != largeViewport else { return }
        largeViewport = size
        if isLarge { scheduleCrop() }
    }

    public var viewport: Size { isLarge ? largeViewport : tileViewport }

    /// Device pixels to a source pixel as shown: the zoom, but never less than what lets the largest crop the PC cuts
    /// (1600 px) fill the view, so a large crop on a big screen is not a small picture in the middle of it.
    public var shownZoom: Double {
        let v = viewport
        return max(zoom, max(v.width, v.height) / Double(CompareGeometry.maxCrop))
    }

    public func setLarge(_ large: Bool) {
        guard large != isLarge, phase == .ready else { return }
        isLarge = large
        scheduleCrop(immediately: true)
    }

    /// Moves both crops to `point` (fractions of the photo): a tap on the photo, or a jump.
    public func move(to point: Point) {
        center = CompareGeometry.clamped(point)
        scheduleCrop()
    }

    public func setZoom(_ value: Double) {
        zoom = CompareGeometry.clampZoom(value)
        scheduleCrop()
    }

    /// The Shadows, Highlights and Face buttons. The first two turn their slider up if it is low.
    public func jump(to spot: CompareSpot) {
        guard phase == .ready, let point = point(of: spot) else { return }
        switch spot {
        case .shadows where shadows < CompareDefaults.slider: setShadows(CompareDefaults.slider)
        case .highlights where highlights < CompareDefaults.slider: setHighlights(CompareDefaults.slider)
        default: break
        }
        move(to: point)
    }

    public func point(of spot: CompareSpot) -> Point? {
        switch spot {
        case .shadows: spots.shadows
        case .highlights: spots.highlights
        case .face: spots.face
        }
    }

    /// The frame on the photo that marks the crops, as fractions of it.
    public var frame: Rect? {
        guard let info, let ask = currentAsk(info) else { return nil }
        return CompareGeometry.frame(center: center, width: ask.width, height: ask.height, photo: info.photo)
    }

    /// Where `crop`'s picture sits in the view it is shown in (device pixels): at the box it was cut at, however
    /// far the crops have been moved since.
    public func placement(of crop: CompareCrop) -> Rect? {
        guard let info else { return nil }
        return CompareGeometry.placement(box: crop.box, center: center, zoom: shownZoom, view: viewport, photo: info.photo)
    }

    /// Where the whole photo is in the view (device pixels), at the same spot and zoom as the crops. The fit
    /// picture, toned alike, fills what a crop does not cover while the one for here is on its way.
    public func photoPlacement() -> Rect? {
        guard let info else { return nil }
        return CompareGeometry.placement(
            box: Rect(x: 0, y: 0, width: info.photo.width, height: info.photo.height), center: center,
            zoom: shownZoom, view: viewport, photo: info.photo)
    }

    private func currentAsk(_ info: CompareInfo) -> CropAsk? {
        let view = viewport
        guard view.width > 0, view.height > 0 else { return nil }
        let size = CompareGeometry.request(view: view, zoom: shownZoom, photo: info.photo)
        let x = (center.x * info.photo.width).rounded(), y = (center.y * info.photo.height).rounded()
        return CropAsk(key: info.key, x: Int(x), y: Int(y), width: size.width, height: size.height)
    }

    // MARK: Crops

    private func scheduleCrop(immediately: Bool = false) {
        guard phase == .ready, let info, let ask = currentAsk(info) else { return }
        if cropSource?.ask == ask { cropWanted = nil; isLoadingCrop = false; cropError = nil; return }
        if cropWanted == ask { return }
        cropWanted = ask
        isLoadingCrop = true
        cropError = nil
        cropTask?.cancel()
        let mine = epoch
        let sleep = sleep
        cropTask = Task { [weak self] in
            if !immediately {
                do { try await sleep(Self.cropDelay) } catch { return }
            }
            guard let self, mine == epoch, !Task.isCancelled else { return }
            await fetchCrop(ask, info: info, mine)
        }
    }

    private func fetchCrop(_ ask: CropAsk, info: CompareInfo, _ mine: Int) async {
        // The centre sent is the one the ask was rounded from, in pixels, so the same ask is the same crop.
        let centre = Point(x: Double(ask.x) / info.photo.width, y: Double(ask.y) / info.photo.height)
        var colour: [CompareSide: CodedImage] = [:]
        var box: Rect?
        do {
            for side in CompareSide.allCases {
                let (data, cut) = try await client.compareCrop(
                    key: ask.key, side: side, center: centre, width: ask.width, height: ask.height)
                guard mine == epoch, !Task.isCancelled else { return }
                guard let image = await decoder.colour(data) else { throw CullingBayError.decoding("crop") }
                guard mine == epoch, !Task.isCancelled else { return }
                if let box, box != cut.box { throw CullingBayError.decoding("crops differ") }
                box = cut.box
                colour[side] = image
            }
        } catch {
            guard mine == epoch, !(error is CancellationError), cropWanted == ask else { return }
            cropWanted = nil                   // the old crop stays where it was cut; moving again tries again
            isLoadingCrop = false
            cropError = error.localizedDescription
            return
        }
        guard mine == epoch, !Task.isCancelled, cropWanted == ask, let box else { return }
        cropSource = CropSource(ask: ask, box: box, colour: colour)
        cropWanted = nil
        isLoadingCrop = false
        scheduleTone()
    }

    // MARK: Toning

    private struct ToneJob: Sendable {
        let tone: CompareTone
        let stamp: CompareToneStamp
        let colour: [CompareSide: CodedImage]
        let maps: [CompareSide: BaseMap]
        let crop: CropSource?
        let photoSize: Size
        let key: String
        /// The whole photo only needs toning again when the sliders moved since it was.
        let tonesPhoto: Bool
        /// Likewise the crop: a new one, or new sliders.
        let tonesCrop: Bool
    }

    private func scheduleTone() {
        guard pair != nil else { return }
        toneDirty = true
        guard toning == nil else { return }
        let mine = epoch
        toning = Task { [weak self] in
            while let self, mine == epoch, toneDirty, !Task.isCancelled {
                toneDirty = false
                guard let pair else { break }
                let stamp = CompareToneStamp(shadows: shadows, highlights: highlights)
                let source = cropSource
                let job = ToneJob(
                    tone: pair.tone, stamp: stamp, colour: pair.colour, maps: pair.maps, crop: source,
                    photoSize: pair.info.photo, key: pair.info.key, tonesPhoto: photoStamp != stamp || photo.isEmpty,
                    tonesCrop: source != nil && (crop?.stamp != stamp || crop?.box != source?.box))
                let (photos, crop) = await Task.detached(priority: .userInitiated) { Self.run(job) }.value
                guard mine == epoch, !Task.isCancelled, self.pair?.info.key == job.key else { break }
                if job.tonesPhoto {
                    photo = photos
                    photoStamp = job.stamp
                }
                // A crop cut since is not the one toned here; it is toned in the next round.
                if let crop, cropSource?.ask == job.crop?.ask { self.crop = crop }
            }
            if let self, mine == epoch { toning = nil }
        }
    }

    private nonisolated static func run(_ job: ToneJob) -> ([CompareSide: TonedImage], CompareCrop?) {
        var photos: [CompareSide: TonedImage] = [:]
        for side in CompareSide.allCases where job.tonesPhoto {
            guard let colour = job.colour[side], let map = job.maps[side] else { continue }
            photos[side] = job.tone.tone(colour, map: map, shadows: job.stamp.shadows, highlights: job.stamp.highlights)
        }
        guard job.tonesCrop, let source = job.crop else { return (photos, nil) }
        var images: [CompareSide: TonedImage] = [:]
        for side in CompareSide.allCases {
            guard let colour = source.colour[side], let map = job.maps[side] else { continue }
            let placement = MapPlacement.crop(left: source.box.x, top: source.box.y, photo: job.photoSize, map: map)
            images[side] = job.tone.tone(
                colour, map: map, placement: placement, shadows: job.stamp.shadows, highlights: job.stamp.highlights)
        }
        return (photos, CompareCrop(box: source.box, stamp: job.stamp, images: images))
    }
}
