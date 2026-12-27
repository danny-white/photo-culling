import Foundation
import Testing
@testable import CullingBayCore

/// DAN-554: the RAW or merge card's comparison. The PC is `ComparePC`.
@MainActor
@Suite("Compare: model")
struct CompareModelTests {
    let pc = ComparePC()
    let settings = MemoryCompareSettings()
    let model: CompareModel

    init() {
        let client = CullingBayClient(baseURL: testBaseURL, transport: pc)
        model = CompareModel(
            client: client, loader: ImageDataLoader(transport: pc), decoder: FlatDecoder(), settings: settings,
            sleep: { _ in })
        model.setTileViewport(Size(width: 300, height: 300))
        model.setLargeViewport(Size(width: 800, height: 900))
    }

    func subject(_ merge: Int = 10, raws: [Int] = [11]) -> CompareSubject {
        CompareSubject(merge: cullFrame(merge, file: "M\(merge)-HDR.dng"), raws: raws.map { cullFrame($0) })
    }

    func ready(_ merge: Int = 10, raws: [Int] = [11]) async {
        model.show(subject(merge, raws: raws))
        #expect(await eventually { model.phase == .ready && model.crop != nil && model.photo.count == 2 })
    }

    // MARK: Starting

    @Test func theCardStartsPreparingAndThenShowsBothPhotosAndCrops() async throws {
        model.show(subject())
        #expect(model.phase == .preparing)
        #expect(await eventually { model.phase == .ready && model.crop != nil })
        let size = try #require(model.photoSize)
        #expect(size == Size(width: 6000, height: 4000))
        #expect(Set(model.photo.keys) == [.raw, .merge])
        let crop = try #require(model.crop)
        #expect(Set(crop.images.keys) == [.raw, .merge])
        // The RAW is the darker photo, in the photo and in the crop.
        #expect(try #require(model.photo[.raw]).rgba[0] < #require(model.photo[.merge]).rgba[0])
        #expect(try #require(crop.images[.raw]).rgba[0] < #require(crop.images[.merge]).rgba[0])
    }

    @Test func theCropsStartAtTheFaceElseHighlightsElseShadowsElseTheMiddle() async {
        await ready()
        #expect(model.center == Point(x: 0.5, y: 0.2))
        await pc.setSpots(#"{"highlights":[0.25,0.5],"shadows":[0.75,0.4],"face":null}"#)
        await ready(20)
        #expect(model.center == Point(x: 0.25, y: 0.5))
        await pc.setSpots(#"{"highlights":null,"shadows":[0.75,0.4],"face":null}"#)
        await ready(30)
        #expect(model.center == Point(x: 0.75, y: 0.4))
        await pc.setSpots(#"{"highlights":null,"shadows":null,"face":null}"#)
        await ready(40)
        #expect(model.center == Point(x: 0.5, y: 0.5))
    }

    @Test func aCropIsOneSourcePixelToADevicePixelAndPlacedWhereItWasCut() async throws {
        await ready()
        let crop = try #require(model.crop)
        #expect(crop.box.width == 300 && crop.box.height == 300)
        #expect(try #require(crop.images[.raw]).width == 300 / FlatDecoder.shrink)
        let at = try #require(model.placement(of: crop))
        #expect(at == Rect(x: 0, y: 0, width: 300, height: 300))       // the box is at the centre, zoom 1
        let frame = try #require(model.frame)
        #expect(frame.width == 300.0 / 6000 && frame.height == 300.0 / 4000)
    }

    /// Under a crop the whole photo is drawn at the same spot, so a view the crop does not cover is never empty.
    @Test func theWholePhotoLiesUnderACropAtTheSameSpot() async throws {
        await ready()
        let crop = try #require(model.crop)
        let crops = try #require(model.placement(of: crop)), whole = try #require(model.photoPlacement())
        #expect(abs(whole.x + crop.box.x * model.shownZoom - crops.x) < 0.001)
        #expect(abs(whole.y + crop.box.y * model.shownZoom - crops.y) < 0.001)
        #expect(whole.width == 6000 * model.shownZoom && whole.height == 4000 * model.shownZoom)
        // Moved on, and the crop not yet there: the photo has moved with the finger, the crop is behind it.
        await pc.hold("/crop.jxl")
        model.move(to: Point(x: 0.9, y: 0.9))
        let moved = try #require(model.photoPlacement())
        #expect(moved.x < whole.x - 1000)
        let stale = try #require(model.placement(of: crop))
        #expect(abs(moved.x + crop.box.x * model.shownZoom - stale.x) < 0.001)
        await pc.release("/crop.jxl")
    }

    @Test func zoomingAsksForLessAndShowsItLarger() async throws {
        await ready()
        model.setZoom(2)
        #expect(await eventually { model.crop?.box.width == 150 })
        let crop = try #require(model.crop)
        #expect(try #require(crop.images[.merge]).width == 150 / FlatDecoder.shrink)
        #expect(try #require(model.placement(of: crop)) == Rect(x: 0, y: 0, width: 300, height: 300))
        model.setZoom(100)
        #expect(model.zoom == CompareGeometry.zoomRange.upperBound)
    }

    // MARK: Sliders

    @Test func theSlidersStartAt06CarryOverAndAreKept() async {
        #expect(model.shadows == 0.6 && model.highlights == 0.6)
        await ready()
        model.setShadows(0.9)
        model.setHighlights(0.1)
        #expect(settings.shadows == 0.9 && settings.highlights == 0.1)
        await ready(20)
        #expect(model.shadows == 0.9 && model.highlights == 0.1)
        let next = CompareModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: pc), loader: ImageDataLoader(transport: pc),
            decoder: FlatDecoder(), settings: settings)
        #expect(next.shadows == 0.9 && next.highlights == 0.1)
    }

    @Test func settingsComeBackFromDefaultsBetweenLaunches() throws {
        let suite = "compare-\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let first = UserDefaultsCompareSettings(defaults: defaults)
        #expect(first.shadows == 0.6 && first.highlights == 0.6)
        first.shadows = 0.25
        first.highlights = 1
        let again = UserDefaultsCompareSettings(defaults: defaults)
        #expect(again.shadows == 0.25 && again.highlights == 1)
    }

    @Test func movingASliderTonesBothPhotosAndTheCropsAlike() async throws {
        await ready()
        let before = try #require(model.photo[.merge]).rgba
        model.setHighlights(1)
        #expect(await eventually { model.photoStamp?.highlights == 1 && model.crop?.stamp.highlights == 1 })
        #expect(try #require(model.photo[.merge]).rgba != before)
        #expect(model.photoStamp == model.crop?.stamp)
    }

    @Test func resetTakesBothToZeroAndASecondTapBringsThemBack() async {
        await ready()
        model.setShadows(0.8)
        model.toggleReset()
        #expect(model.shadows == 0 && model.highlights == 0 && model.isReset && model.canRestore)
        #expect(settings.shadows == 0)
        model.toggleReset()
        #expect(model.shadows == 0.8 && model.highlights == 0.6 && !model.canRestore)
        // Moving a slider after Reset forgets what was before.
        model.toggleReset()
        model.setShadows(0.3)
        #expect(!model.canRestore && !model.isReset)
    }

    @Test func slidersAreHeldBetweenZeroAndOne() {
        model.setShadows(4)
        model.setHighlights(-2)
        #expect(model.shadows == 1 && model.highlights == 0)
    }

    // MARK: The buttons

    @Test func theButtonsJumpToTheSpotsAndTurnTheSliderUpIfItIsLow() async throws {
        await ready()
        model.setShadows(0.2)
        model.setHighlights(0.9)
        model.jump(to: .shadows)
        #expect(model.center == Point(x: 0.75, y: 0.4) && model.shadows == 0.6)
        model.jump(to: .highlights)
        #expect(model.center == Point(x: 0.25, y: 0.5) && model.highlights == 0.9)      // not turned down
        model.jump(to: .face)
        #expect(model.center == Point(x: 0.5, y: 0.2) && model.shadows == 0.6)
        #expect(await eventually { model.crop?.box.x == 2850 && model.crop?.box.y == 650 })
    }

    @Test func aSpotTheServerDoesNotHaveIsNotAButton() async {
        await pc.setSpots(#"{"highlights":null,"shadows":[0.75,0.4],"face":null}"#)
        await ready()
        #expect(model.point(of: .highlights) == nil && model.point(of: .face) == nil && model.point(of: .shadows) != nil)
        let at = model.center
        model.jump(to: .face)
        #expect(model.center == at)
    }

    @Test func aTapOnThePhotoMovesTheCropsThere() async throws {
        await ready()
        model.move(to: Point(x: 0.1, y: 0.9))
        #expect(await eventually { model.crop?.box.x == 450 && model.crop?.box.y == 3450 })
        model.move(to: Point(x: 2, y: -1))
        #expect(model.center == Point(x: 1, y: 0))
    }

    // MARK: Making a crop large

    @Test func aLargeCropAsksForTheLargeView() async throws {
        await ready()
        model.setLarge(true)
        #expect(await eventually { model.crop?.box.width == 800 && model.crop?.box.height == 900 })
        model.setLarge(false)
        #expect(await eventually { model.crop?.box.width == 300 })
    }

    // MARK: Which RAW

    @Test func severalRAWsCanBeChosenBetween() async throws {
        await ready(raws: [11, 12, 13])
        #expect(model.rawChoices.map(\.id) == [11, 12, 13] && model.raw?.id == 11)
        let first = try #require(model.info?.key)
        model.selectRaw(2)
        #expect(model.phase == .preparing && model.crop == nil && model.photo.isEmpty)
        #expect(await eventually { model.phase == .ready && model.crop != nil })
        #expect(model.raw?.id == 13 && model.info?.key != first)
        await ready(20, raws: [21])
        #expect(model.rawChoices.isEmpty)
    }

    // MARK: Without a comparison

    @Test func aPanoramaAndACardWithNoRAWStayAsTheyWere() async {
        model.show(nil)
        #expect(model.phase == .unavailable)
        model.show(CompareSubject(merge: cullFrame(1), raws: []))
        #expect(model.phase == .unavailable)
        #expect(await pc.requests.isEmpty)
        let pano = CullRawOrMerge(
            merge: cullFrame(1), raw: cullFrame(2), picked: [cullFrame(2)], sourceCount: 3, kind: "Pano",
            rawNote: "", mergeNote: "")
        #expect(pano.compareSubject == nil)
        let hdr = CullRawOrMerge(
            merge: cullFrame(1), raw: cullFrame(2), picked: [cullFrame(2), cullFrame(3)], sourceCount: 3, kind: "HDR",
            rawNote: "", mergeNote: "")
        #expect(hdr.compareSubject == CompareSubject(merge: cullFrame(1), raws: [cullFrame(2), cullFrame(3)]))
    }

    @Test func noPCAnOlderServerAndANonPairAreSilent() async {
        await pc.failTransport()
        model.show(subject())
        #expect(await eventually { model.phase == .unavailable })
        let other = ComparePC()
        await other.refuse(merge: 10, status: 404)
        let m = CompareModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: other), loader: ImageDataLoader(transport: other),
            decoder: FlatDecoder(), settings: settings, sleep: { _ in })
        m.show(subject())
        #expect(await eventually { m.phase == .unavailable })
    }

    @Test func aPairThatCannotBeMadeSaysWhyAndCanBeAskedAgain() async {
        await pc.refuse(merge: 10, status: 503)
        model.show(subject())
        #expect(await eventually { model.phase == .failed("No good.") })
        await pc.allow(merge: 10)
        model.retry()
        #expect(await eventually { model.phase == .ready })
    }

    // MARK: A wrong or late picture is worse than none

    @Test func anAnswerForTheCardBeforeIsDropped() async {
        await pc.hold("/compare/10/11")
        model.show(subject(10, raws: [11]))
        model.show(subject(20, raws: [21]))
        #expect(await eventually { model.phase == .ready && model.crop != nil })
        let key = model.info?.key
        await pc.release("/compare/10/11")
        try? await Task.sleep(for: .milliseconds(100))
        #expect(model.info?.key == key && model.raw?.id == 21 && model.subject?.merge.id == 20)
        #expect(model.photo.count == 2 && model.crop != nil)
    }

    @Test func pictureForTheCardBeforeAreDroppedToo() async throws {
        await pc.hold("/fit.jxl")
        model.show(subject(10))
        #expect(await eventually { await pc.requests(containing: "fit.jxl").count == 1 })
        await pc.release("/fit.jxl")
        await pc.hold("/fit.jxl")
        model.show(subject(20, raws: [21]))
        try? await Task.sleep(for: .milliseconds(100))
        #expect(model.phase == .preparing && model.photo.isEmpty && model.crop == nil)
        await pc.release("/fit.jxl")
        #expect(await eventually { model.phase == .ready && model.crop != nil })
        #expect(model.info?.key.hasPrefix("000000000014") == true)         // merge 20
    }

    @Test func aCropForASpotYouHaveLeftIsNeverShown() async throws {
        await ready()
        await pc.hold("/crop.jxl")
        model.move(to: Point(x: 0.1, y: 0.9))
        #expect(await eventually { await pc.requests(containing: "crop.jxl").count == 2 + 1 })      // 2 at the start, then one held
        model.move(to: Point(x: 0.8, y: 0.3))
        await pc.release("/crop.jxl")
        #expect(await eventually { model.crop?.box.x == 4650 && model.crop?.box.y == 1050 })
        try? await Task.sleep(for: .milliseconds(100))
        #expect(model.crop?.box.x == 4650)
        // Whatever crop is up, it sits where it was cut: the old one, moved on, is off the middle of the view.
        let old = Rect(x: 450, y: 3450, width: 300, height: 300)
        let at = CompareGeometry.placement(
            box: old, center: model.center, zoom: 1, view: Size(width: 300, height: 300), photo: ComparePC.photo)
        #expect(at.x < -3000)
    }

    @Test func aCropOfTheRAWBeforeIsNotShownBesideTheNewOne() async throws {
        await ready(raws: [11, 12])
        await pc.hold("/crop.jxl")
        model.move(to: Point(x: 0.3, y: 0.3))
        #expect(await eventually { await pc.requests(containing: "crop.jxl").count == 3 })
        model.selectRaw(1)
        #expect(model.crop == nil)
        await pc.release("/crop.jxl")
        #expect(await eventually { model.phase == .ready && model.crop != nil })
        try? await Task.sleep(for: .milliseconds(100))
        // The new pair starts at its own face, not at the spot moved to for the other RAW.
        #expect(model.center == Point(x: 0.5, y: 0.2) && model.crop?.box.x == 2850)
    }

    @Test func slidersAtRestAlwaysShowTheirOwnValue() async {
        await ready()
        for v in stride(from: 0.0, through: 1.0, by: 0.1) { model.setShadows(v); model.setHighlights(1 - v) }
        #expect(await eventually {
            model.photoStamp == CompareToneStamp(shadows: 1, highlights: 0) && model.crop?.stamp == model.photoStamp
        })
    }

    @Test func movingTheCropsDoesNotToneThePhotoAgain() async throws {
        await ready()
        let photo = try #require(model.photo[.merge]).serial
        let crop = try #require(model.crop?.images[.merge]).serial
        model.jump(to: .shadows)
        #expect(await eventually { model.crop?.box.x == 4350 })
        #expect(try #require(model.photo[.merge]).serial == photo)
        #expect(try #require(model.crop?.images[.merge]).serial != crop)
        let moved = try #require(model.crop?.images[.merge]).serial
        model.setHighlights(0.1)
        #expect(await eventually { model.photoStamp?.highlights == 0.1 && model.crop?.stamp.highlights == 0.1 })
        #expect(try #require(model.photo[.merge]).serial != photo)
        #expect(try #require(model.crop?.images[.merge]).serial != moved)
    }

    @Test func aCardShownAgainChangesNothing() async {
        await ready()
        let key = model.info?.key
        model.show(subject())
        #expect(model.phase == .ready && model.info?.key == key)
        #expect(await pc.requests(containing: "/m/api/compare/10/11").count == 1)
    }
}

@Suite("Compare: geometry")
struct CompareGeometryTests {
    static let photo = Size(width: 6000, height: 4000)

    @Test func theRequestIsTheViewAtTheZoomHeldToWhatThePCCuts() {
        let one = CompareGeometry.request(view: Size(width: 510, height: 450), zoom: 1, photo: Self.photo)
        #expect(one.width == 510 && one.height == 450)
        let two = CompareGeometry.request(view: Size(width: 510, height: 450), zoom: 2, photo: Self.photo)
        #expect(two.width == 255 && two.height == 225)
        let far = CompareGeometry.request(view: Size(width: 510, height: 450), zoom: 8, photo: Self.photo)
        #expect(far.width == 64 && far.height == 64)
        let wide = CompareGeometry.request(view: Size(width: 3000, height: 2000), zoom: 0.5, photo: Self.photo)
        #expect(wide.width == 1600 && wide.height == 1600)
        let small = CompareGeometry.request(view: Size(width: 500, height: 500), zoom: 1, photo: Size(width: 300, height: 200))
        #expect(small.width == 300 && small.height == 200)
    }

    @Test func theBoxIsWhereThePCCutsIt() {
        // review/compare.py: left = min(max(round(x * W - w / 2), 0), W - w); round halves to even.
        #expect(CompareGeometry.box(center: Point(x: 0.5, y: 0.5), width: 300, height: 200, photo: Self.photo)
            == Rect(x: 2850, y: 1900, width: 300, height: 200))
        #expect(CompareGeometry.box(center: Point(x: 0, y: 1), width: 300, height: 200, photo: Self.photo)
            == Rect(x: 0, y: 3800, width: 300, height: 200))
        #expect(CompareGeometry.box(center: Point(x: 1, y: 0), width: 300, height: 200, photo: Self.photo)
            == Rect(x: 5700, y: 0, width: 300, height: 200))
        #expect(CompareGeometry.box(center: Point(x: 0.5, y: 0.5), width: 301, height: 201, photo: Self.photo)
            == Rect(x: 2850, y: 1900, width: 301, height: 201))                     // 2849.5 -> 2850, 1899.5 -> 1900
        #expect(CompareGeometry.box(center: Point(x: 0.5, y: 0.5), width: 5000, height: 5000, photo: Size(width: 300, height: 200))
            == Rect(x: 0, y: 0, width: 300, height: 200))
    }

    @Test func aPictureSitsWhereItWasCutWhateverTheCentreIsNow() {
        let view = Size(width: 300, height: 300)
        let box = Rect(x: 2850, y: 1850, width: 300, height: 300)
        #expect(CompareGeometry.placement(box: box, center: Point(x: 0.5, y: 0.5), zoom: 1, view: view, photo: Self.photo)
            == Rect(x: 0, y: 0, width: 300, height: 300))
        // Dragged 100 px to the right: the picture moves 100 px with it.
        let moved = CompareGeometry.panned(center: Point(x: 0.5, y: 0.5), dx: 100, dy: 0, zoom: 1, photo: Self.photo)
        #expect(CompareGeometry.placement(box: box, center: moved, zoom: 1, view: view, photo: Self.photo).x == 100)
        // Pinched to twice the size, about the centre.
        let big = CompareGeometry.placement(box: box, center: Point(x: 0.5, y: 0.5), zoom: 2, view: view, photo: Self.photo)
        #expect(big == Rect(x: -150, y: -150, width: 600, height: 600))
    }

    @Test func aDragStaysInsideThePhoto() {
        let c = CompareGeometry.panned(center: Point(x: 0.01, y: 0.99), dx: 5000, dy: -5000, zoom: 1, photo: Self.photo)
        #expect(c == Point(x: 0, y: 1))
        #expect(CompareGeometry.clamped(Point(x: .nan, y: 2)) == Point(x: 0.5, y: 1))
    }
}

@MainActor
@Suite("Compare: real clock")
struct CompareRealClockTests {
    @Test func aMoveAfterTheFirstCropArrivesWithTheRealDelay() async throws {
        let pc = ComparePC()
        let model = CompareModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: pc), loader: ImageDataLoader(transport: pc),
            decoder: FlatDecoder(), settings: MemoryCompareSettings())
        model.setTileViewport(Size(width: 300, height: 300))
        model.setLargeViewport(Size(width: 800, height: 900))
        model.show(CompareSubject(merge: cullFrame(10), raws: [cullFrame(11)]))
        #expect(await eventually { model.crop != nil })
        model.jump(to: .shadows)
        #expect(await eventually { model.crop?.box.x == 4350 && model.crop?.box.y == 1450 })
        model.jump(to: .highlights)
        #expect(await eventually { model.crop?.box.x == 1350 && model.crop?.box.y == 1850 })
        #expect(!model.isLoadingCrop && model.cropError == nil)
    }
}

@MainActor
@Suite("Compare: a large screen")
struct CompareLargeScreenTests {
    @Test func aLargeCropFillsTheViewByShowingEachSourcePixelLarger() async throws {
        let pc = ComparePC()
        let model = CompareModel(
            client: CullingBayClient(baseURL: testBaseURL, transport: pc), loader: ImageDataLoader(transport: pc),
            decoder: FlatDecoder(), settings: MemoryCompareSettings(), sleep: { _ in })
        model.setTileViewport(Size(width: 567, height: 570))
        model.setLargeViewport(Size(width: 3600, height: 3200))
        model.show(CompareSubject(merge: cullFrame(10), raws: [cullFrame(11)]))
        #expect(await eventually { model.crop?.box.width == 567 })
        #expect(model.shownZoom == 1)
        model.setLarge(true)
        #expect(model.shownZoom == 2.25)
        #expect(await eventually { model.crop?.box.width == 1600 && model.crop?.box.height == 1423 })
        let crop = try #require(model.crop)
        let at = try #require(model.placement(of: crop))
        #expect(at.width == 3600 && abs(at.x) < 1)                      // 1600 px at 2.25 fills the width
    }
}
