import Dispatch
import Foundation
import Synchronization

// DAN-554: comparing an HDR with a RAW. The PC sends both photos developed alike and untoned, as 16-bit codes
// on a log scale (`review/compare.py`); this file is what turns them into pictures, the same for both, as the
// Shadows and Highlights sliders move. It follows `tone` in `compare/tone-prototype.py`.

/// How the PC's 16-bit codes map to light and to the base map (`scale` in the compare answer).
public struct CompareScale: Sendable, Hashable, Decodable {
    public let floor: Double
    public let slope: Double
    public let range: Double
    public let mapLow: Double
    public let mapHigh: Double

    public init(floor: Double, slope: Double, range: Double, mapLow: Double, mapHigh: Double) {
        self.floor = floor
        self.slope = slope
        self.range = range
        self.mapLow = mapLow
        self.mapHigh = mapHigh
    }

    enum CodingKeys: String, CodingKey {
        case floor, slope, range
        case mapLow = "map_low"
        case mapHigh = "map_high"
    }
}

/// A picture as the PC sent it: 16-bit codes, `channels` to a pixel (the first three are red, green and blue),
/// row by row. Never changed after it is made.
public struct CodedImage: Sendable, Hashable {
    public let width: Int
    public let height: Int
    public let channels: Int
    public let codes: [UInt16]

    public init(width: Int, height: Int, channels: Int, codes: [UInt16]) {
        precondition(codes.count == width * height * channels && channels >= 1)
        self.width = width
        self.height = height
        self.channels = channels
        self.codes = codes
    }
}

/// How bright each area is: one 16-bit code a pixel, from `mapLow` to `mapHigh` stops from middle grey.
public struct BaseMap: Sendable, Hashable {
    public let width: Int
    public let height: Int
    public let codes: [UInt16]

    public init(width: Int, height: Int, codes: [UInt16]) {
        precondition(codes.count == width * height)
        self.width = width
        self.height = height
        self.codes = codes
    }
}

/// A toned picture, ready to draw: 8-bit sRGB, four bytes a pixel, alpha opaque. Each one made is its own, so
/// `serial` tells two apart without comparing their pixels, and a view can keep what it drew from one.
public struct TonedImage: Sendable, Hashable {
    public let width: Int
    public let height: Int
    public let rgba: [UInt8]
    public let serial: Int

    init(width: Int, height: Int, rgba: [UInt8]) {
        self.width = width
        self.height = height
        self.rgba = rgba
        serial = Self.serials.withLock { $0 += 1; return $0 }
    }

    private static let serials = Mutex(0)

    public static func == (a: TonedImage, b: TonedImage) -> Bool { a.serial == b.serial }
    public func hash(into hasher: inout Hasher) { hasher.combine(serial) }
}

/// Where a picture's pixels are on its base map. The map is the whole photo at a smaller size; `scale` is map
/// pixels to photo pixels, and `origin` is where the picture's top left is in the photo (a crop's left and top).
public struct MapPlacement: Sendable, Hashable {
    public var originX: Double
    public var originY: Double
    public var scaleX: Double
    public var scaleY: Double

    public init(originX: Double = 0, originY: Double = 0, scaleX: Double = 1, scaleY: Double = 1) {
        self.originX = originX
        self.originY = originY
        self.scaleX = scaleX
        self.scaleY = scaleY
    }

    /// The whole photo, at the map's own size.
    public static let whole = MapPlacement()

    /// A crop of a photo `photo` pixels across, cut at `left`, `top`, on a map of `map` pixels.
    public static func crop(left: Double, top: Double, photo: Size, map: BaseMap) -> MapPlacement {
        MapPlacement(
            originX: left, originY: top,
            scaleX: Double(map.width) / max(photo.width, 1), scaleY: Double(map.height) / max(photo.height, 1))
    }
}

/// The toning, for one pair's scale. Every picture of the pair, whichever side, goes through the same maths: a
/// pixel's light is scaled by `2^d`, where `d` lifts what the base map says is dark (Shadows) and drops what it
/// says is bright (Highlights), so detail keeps its contrast; then a soft shoulder, and sRGB.
public struct CompareTone: Sendable {
    public let scale: CompareScale
    /// Light for each code, white = 1, highlights above it.
    private let light: [Float]

    @_optimize(speed)
    public init(scale: CompareScale) {
        self.scale = scale
        let k = Float(scale.range / 65535)
        let slope = Float(scale.slope), floor = Float(scale.floor)
        light = (0...65535).map { (exp2(Float($0) * k) - 1) / slope - floor }
    }

    /// `d` in stops for an area `stops` from middle grey.
    public static func lift(stops: Float, shadows: Float, highlights: Float) -> Float {
        shadows * 4 * (1 - smooth(stops, -5.5, 1)) - highlights * 3 * smooth(stops, -0.5, 3)
    }

    @inline(__always)
    static func smooth(_ x: Float, _ a: Float, _ b: Float) -> Float {
        let t = min(max((x - a) / (b - a), 0), 1)
        return t * t * (3 - 2 * t)
    }

    /// The picture at these slider values, 0 to 1 each. `map` is read at `placement`, bilinearly.
    @_optimize(speed)
    public func tone(
        _ image: CodedImage, map: BaseMap, placement: MapPlacement = .whole, shadows: Double, highlights: Double
    ) -> TonedImage {
        let w = image.width, h = image.height
        var out = [UInt8](repeating: 255, count: w * h * 4)
        guard w > 0, h > 0, image.channels >= 3, map.width > 0, map.height > 0 else {
            return TonedImage(width: w, height: h, rgba: out)
        }
        let s = Float(shadows), hi = Float(highlights)
        let mapLow = Float(scale.mapLow), mapStep = Float(scale.mapHigh - scale.mapLow) / 65535
        let direct = placement == .whole && map.width == w && map.height == h
        let curve = Self.curve
        let channels = image.channels
        // Rows are cut into strips, one a thread's turn.
        let strips = max(1, min(h, 32))
        let rowsPerStrip = (h + strips - 1) / strips
        image.codes.withUnsafeBufferPointer { codes in
            map.codes.withUnsafeBufferPointer { mapCodes in
                light.withUnsafeBufferPointer { light in
                    out.withUnsafeMutableBufferPointer { out in
                        let job = StripJob(
                            codes: codes.baseAddress!, map: mapCodes.baseAddress!, light: light.baseAddress!,
                            out: out.baseAddress!)
                        DispatchQueue.concurrentPerform(iterations: strips) { strip in
                            let first = strip * rowsPerStrip, last = min(h, first + rowsPerStrip)
                            guard first < last else { return }
                            for y in first..<last {
                                for x in 0..<w {
                                    let stops: Float
                                    if direct {
                                        stops = mapLow + Float(job.map[y * w + x]) * mapStep
                                    } else {
                                        stops = mapLow + Self.sample(
                                            job.map, map.width, map.height,
                                            (placement.originX + Double(x)) * placement.scaleX,
                                            (placement.originY + Double(y)) * placement.scaleY) * mapStep
                                    }
                                    let gain = exp2(Self.lift(stops: stops, shadows: s, highlights: hi))
                                    let i = (y * w + x) * channels, o = (y * w + x) * 4
                                    job.out[o] = curve.byte(job.light[Int(job.codes[i])] * gain)
                                    job.out[o + 1] = curve.byte(job.light[Int(job.codes[i + 1])] * gain)
                                    job.out[o + 2] = curve.byte(job.light[Int(job.codes[i + 2])] * gain)
                                }
                            }
                        }
                    }
                }
            }
        }
        return TonedImage(width: w, height: h, rgba: out)
    }

    /// The map's code at a place, bilinear, the edge repeated beyond it.
    @inline(__always)
    @_optimize(speed)
    private static func sample(_ map: UnsafePointer<UInt16>, _ w: Int, _ h: Int, _ fx: Double, _ fy: Double) -> Float {
        let x = min(max(fx, 0), Double(w - 1)), y = min(max(fy, 0), Double(h - 1))
        let x0 = Int(x), y0 = Int(y), x1 = min(x0 + 1, w - 1), y1 = min(y0 + 1, h - 1)
        let tx = Float(x - Double(x0)), ty = Float(y - Double(y0))
        let top = Float(map[y0 * w + x0]) * (1 - tx) + Float(map[y0 * w + x1]) * tx
        let bottom = Float(map[y1 * w + x0]) * (1 - tx) + Float(map[y1 * w + x1]) * tx
        return top * (1 - ty) + bottom * ty
    }

    private struct StripJob: @unchecked Sendable {
        let codes: UnsafePointer<UInt16>
        let map: UnsafePointer<UInt16>
        let light: UnsafePointer<Float>
        let out: UnsafeMutablePointer<UInt8>
    }

    /// Soft shoulder and sRGB as a table: `byte(v)` for light `v` after the lift.
    struct Curve: Sendable {
        private let low: [Float]      // 0...1, steps of 1/16384
        private let high: [Float]     // 1...8, steps of 1/1000

        @_optimize(speed)
        init() {
            func encode(_ v: Float) -> Float {
                var x = v < 0.6 ? v : 1 - 0.4 * exp(-(v - 0.6) / 0.4)
                x = max(x, 0)
                x = x <= 0.0031308 ? 12.92 * x : 1.055 * pow(max(x, 1e-6), 1 / 2.4) - 0.055
                return min(max(x, 0), 1) * 255
            }
            low = (0...16384).map { encode(Float($0) / 16384) }
            high = (0...7000).map { encode(1 + Float($0) / 1000) }
        }

        @inline(__always)
        @_optimize(speed)
        func byte(_ v: Float) -> UInt8 {
            if !(v > 0) { return 0 }
            if v >= 8 { return 255 }
            let p: Float, table: [Float]
            if v < 1 { p = v * 16384; table = low } else { p = (v - 1) * 1000; table = high }
            let i = Int(p), f = p - Float(i)
            let y = table[i] + (table[min(i + 1, table.count - 1)] - table[i]) * f
            return UInt8(min(y + 0.5, 255))
        }
    }

    static let curve = Curve()
}
