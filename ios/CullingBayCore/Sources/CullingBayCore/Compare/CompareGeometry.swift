import Foundation

/// The crops' geometry (DAN-554). A crop is `zoom` device pixels to a source pixel (1 = one to one), around a
/// centre given as fractions of the photo. All of it is in the merge's pixels, which both sides share.
public enum CompareGeometry {
    public static let minCrop = 64
    public static let maxCrop = 1600
    public static let zoomRange: ClosedRange<Double> = 0.5...8

    public static func clampZoom(_ zoom: Double) -> Double {
        zoom.isNaN ? 1 : min(max(zoom, zoomRange.lowerBound), zoomRange.upperBound)
    }

    /// What to ask the PC for to fill a view of `view` device pixels: its size in source pixels at `zoom`, held to
    /// what the PC cuts (64 to 1600) and to the photo.
    public static func request(view: Size, zoom: Double, photo: Size) -> (width: Int, height: Int) {
        let z = clampZoom(zoom)
        func side(_ pixels: Double, _ whole: Double) -> Int {
            let wanted = Int((pixels / z).rounded(.up))
            return min(max(wanted, minCrop), maxCrop, max(Int(whole), 1))
        }
        return (side(view.width, photo.width), side(view.height, photo.height))
    }

    /// The box the PC cuts, as `review/compare.py` `crop` does: centred on `center`, moved in if it would leave
    /// the photo. `left` and `top` are rounded half to even, as Python does.
    public static func box(center: Point, width: Int, height: Int, photo: Size) -> Rect {
        let w = min(Double(width), photo.width), h = min(Double(height), photo.height)
        let left = min(max((center.x * photo.width - w / 2).rounded(.toNearestOrEven), 0), photo.width - w)
        let top = min(max((center.y * photo.height - h / 2).rounded(.toNearestOrEven), 0), photo.height - h)
        return Rect(x: left, y: top, width: w, height: h)
    }

    /// Where a picture cut at `box` is in a view of `view` device pixels that shows `center` in its middle at
    /// `zoom`. Whatever box a picture was cut at, this puts its pixels on the right spot of the view.
    public static func placement(box: Rect, center: Point, zoom: Double, view: Size, photo: Size) -> Rect {
        let z = clampZoom(zoom)
        return Rect(
            x: view.width / 2 + (box.x - center.x * photo.width) * z,
            y: view.height / 2 + (box.y - center.y * photo.height) * z,
            width: box.width * z, height: box.height * z)
    }

    /// The frame on the photo that marks what a crop of this size shows, in fractions of the photo.
    public static func frame(center: Point, width: Int, height: Int, photo: Size) -> Rect {
        let b = box(center: center, width: width, height: height, photo: photo)
        return Rect(x: b.x / photo.width, y: b.y / photo.height, width: b.width / photo.width, height: b.height / photo.height)
    }

    /// The centre after a drag of `dx`, `dy` device pixels on a view at `zoom`: the picture follows the finger.
    /// Kept inside the photo.
    public static func panned(center: Point, dx: Double, dy: Double, zoom: Double, photo: Size) -> Point {
        let z = clampZoom(zoom)
        return clamped(Point(x: center.x - dx / z / photo.width, y: center.y - dy / z / photo.height))
    }

    public static func clamped(_ p: Point) -> Point {
        Point(x: p.x.isNaN ? 0.5 : min(max(p.x, 0), 1), y: p.y.isNaN ? 0.5 : min(max(p.y, 0), 1))
    }
}
