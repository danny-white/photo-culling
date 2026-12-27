import Foundation
import Testing
@testable import CullingBayCore

/// Numbers from `compare/tone-prototype.py` (`tone`, `sm`, `linear_dng.to_srgb8`, `review.compare.decode`) on a 6 x 4
/// picture of seeded random codes and a map of random codes, at the server's real scale.
@Suite("Compare: tone")
struct CompareToneTests {
    static let scale = CompareScale(
        floor: 0.004, slope: 1000, range: 15.96589699080963, mapLow: -10, mapHigh: 6)

    static let codes: [UInt16] = [
        0, 0, 0, 65535, 65535, 65535, 40000, 30000, 20000, 30798, 34795, 37569, 28148, 21129, 26080, 39927, 24415, 29734, 40409, 20215, 33041, 40831, 24792, 31881,
        39917, 22627, 31323, 36381, 34567, 30082, 24224, 30595, 27957, 30297, 27813, 38330, 36787, 26656, 32419, 25811, 29750, 27525, 34308, 27912, 29889, 35688, 28862, 39857,
        23681, 36174, 29071, 29162, 33795, 31311, 28904, 19692, 21716, 35467, 31343, 35172, 40950, 34877, 20844, 26542, 32864, 24899, 41161, 40717, 38564, 30184, 38410, 22581,
    ]
    static let mapCodes: [UInt16] = [
        20232, 30342, 48616, 31838, 8970, 22513, 21261, 19687, 10846, 27190, 29367, 50783, 52191, 34234, 30187, 51000, 58148, 44230, 52459, 61544, 2664, 57387, 18124, 31179,
    ]
    static let fit = CodedImage(width: 6, height: 4, channels: 3, codes: codes)
    static let map = BaseMap(width: 6, height: 4, codes: mapCodes)

    /// Shadows 0.6, Highlights 0.6 and Shadows 1, Highlights 0.
    static let at66: [UInt8] = [0, 0, 0, 255, 255, 255, 156, 69, 25, 170, 226, 247, 201, 112, 171, 255, 142, 216, 255, 100, 247, 255, 153, 242, 255, 128, 239, 251, 244, 194, 110, 185, 151, 64, 51, 125, 106, 44, 74, 102, 141, 118, 230, 145, 170, 100, 56, 139, 32, 100, 54, 85, 124, 101, 54, 19, 25, 94, 67, 92, 255, 253, 109, 43, 76, 36, 255, 255, 255, 167, 251, 88]
    static let at10: [UInt8] = [0, 0, 0, 255, 255, 255, 230, 109, 43, 216, 249, 254, 253, 185, 245, 255, 222, 254, 255, 164, 255, 255, 236, 255, 255, 210, 255, 255, 255, 246, 153, 237, 206, 112, 91, 209, 186, 82, 133, 123, 170, 142, 252, 194, 223, 171, 99, 228, 63, 178, 101, 102, 148, 122, 100, 42, 52, 168, 122, 165, 255, 255, 181, 82, 137, 70, 255, 255, 255, 215, 255, 116]
    static let flat: [UInt8] = [0, 0, 0, 255, 255, 255, 230, 109, 43, 117, 160, 198, 94, 49, 78, 229, 67, 107, 233, 44, 139, 237, 70, 127, 229, 57, 122, 181, 157, 110, 66, 115, 92, 112, 91, 209, 186, 82, 133, 76, 107, 89, 154, 92, 108, 171, 99, 228, 63, 178, 101, 102, 148, 121, 100, 42, 52, 168, 122, 165, 238, 161, 47, 82, 137, 70, 239, 236, 213, 111, 210, 57]

    /// The first crop of that picture: 4 x 3 pixels cut at 2, 1 from a 12 x 8 photo, so the 6 x 4 map is read at half.
    static let cropMapStops: [Float] = [-3.8929, -3.3171, -2.7413, -2.7678, -5.1935, -6.2728, -7.352, -5.3569, -3.4177, -4.2044, -4.991, -2.7231]
    static let crop66: [UInt8] = [0, 0, 0, 255, 255, 255, 254, 174, 73, 186, 237, 251, 255, 102, 248, 255, 154, 242, 255, 128, 239, 255, 253, 227, 252, 149, 227, 154, 211, 177, 252, 195, 223, 243, 159, 254]
    static let crop10: [UInt8] = [0, 0, 0, 255, 255, 255, 255, 229, 102, 237, 253, 255, 255, 169, 255, 255, 236, 255, 255, 210, 255, 255, 255, 255, 255, 216, 253, 231, 253, 245, 255, 251, 254, 254, 214, 255]

    private func close(_ got: TonedImage, _ expected: [UInt8], tolerance: Int = 1) -> Bool {
        var bytes: [UInt8] = []
        for p in 0..<(got.width * got.height) { bytes += got.rgba[p * 4..<p * 4 + 3] }
        return bytes.count == expected.count && zip(bytes, expected).allSatisfy { abs(Int($0) - Int($1)) <= tolerance }
    }

    @Test func theToningMatchesThePrototype() {
        let tone = CompareTone(scale: Self.scale)
        #expect(close(tone.tone(Self.fit, map: Self.map, shadows: 0.6, highlights: 0.6), Self.at66))
        #expect(close(tone.tone(Self.fit, map: Self.map, shadows: 1, highlights: 0), Self.at10))
        #expect(close(tone.tone(Self.fit, map: Self.map, shadows: 0, highlights: 0), Self.flat))
    }

    @Test func aCropReadsTheMapAtItsPlaceInThePhoto() {
        let tone = CompareTone(scale: Self.scale)
        var codes: [UInt16] = []
        for y in 0..<3 { codes += Self.codes[(y * 6) * 3..<(y * 6 + 4) * 3] }
        let crop = CodedImage(width: 4, height: 3, channels: 3, codes: codes)
        let placement = MapPlacement.crop(left: 2, top: 1, photo: Size(width: 12, height: 8), map: Self.map)
        #expect(placement == MapPlacement(originX: 2, originY: 1, scaleX: 0.5, scaleY: 0.5))
        #expect(close(tone.tone(crop, map: Self.map, placement: placement, shadows: 0.6, highlights: 0.6), Self.crop66))
        #expect(close(tone.tone(crop, map: Self.map, placement: placement, shadows: 1, highlights: 0), Self.crop10))
    }

    @Test func theLiftIsTheMapsToDarkAreasAndHighlightsToBrightOnes() {
        // Dark areas rise with Shadows only, bright ones fall with Highlights only, middle grey a little of neither.
        #expect(CompareTone.lift(stops: -8, shadows: 1, highlights: 0) == 4)
        #expect(CompareTone.lift(stops: -8, shadows: 0, highlights: 1) == 0)
        #expect(CompareTone.lift(stops: 4, shadows: 0, highlights: 1) == -3)
        #expect(CompareTone.lift(stops: 4, shadows: 1, highlights: 0) == 0)
        #expect(CompareTone.lift(stops: 0, shadows: 0, highlights: 0) == 0)
    }

    /// The same code is lifted by what its area is, not by its own value: detail in a dark area keeps its contrast.
    @Test func equalCodesInADarkAndABrightAreaGoDifferentWays() {
        let tone = CompareTone(scale: Self.scale)
        let one = CodedImage(width: 2, height: 1, channels: 3, codes: [30000, 30000, 30000, 30000, 30000, 30000])
        let map = BaseMap(width: 2, height: 1, codes: [0, 65535])      // -10 stops and +6 stops
        let flat = tone.tone(one, map: map, shadows: 0, highlights: 0)
        let both = tone.tone(one, map: map, shadows: 1, highlights: 1)
        #expect(flat.rgba[0] == flat.rgba[4])
        #expect(both.rgba[0] > flat.rgba[0])
        #expect(both.rgba[4] < flat.rgba[4])
    }

    @Test func pixelsWithMoreThanThreeChannelsAreReadByTheirFirstThree() {
        let tone = CompareTone(scale: Self.scale)
        var four: [UInt16] = []
        for p in 0..<24 { four += Self.codes[p * 3..<p * 3 + 3] + [65535] }
        let image = CodedImage(width: 6, height: 4, channels: 4, codes: four)
        #expect(close(tone.tone(image, map: Self.map, shadows: 0.6, highlights: 0.6), Self.at66))
        #expect(tone.tone(image, map: Self.map, shadows: 0.6, highlights: 0.6).rgba[3] == 255)
    }
}
