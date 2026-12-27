import CoreGraphics
import CullingBayCore
import Foundation
import ImageIO
import Synchronization
import UIKit

// DAN-554: the two edges of the comparison that touch the system: reading the PC's 16-bit JPEG XL pictures as the
// codes they hold, and drawing a toned picture.

/// Reads the PC's pictures with ImageIO and no colour management: the image is drawn into a 16-bit context in its
/// own colour space, at its own size, so every code comes out as it went in.
struct AppCompareDecoder: CompareDecoding {
    func colour(_ data: Data) async -> CodedImage? {
        await Task.detached(priority: .userInitiated) { Self.codes(data).flatMap { $0.channels >= 3 ? $0 : nil } }.value
    }

    func map(_ data: Data) async -> BaseMap? {
        await Task.detached(priority: .userInitiated) {
            guard let image = Self.codes(data) else { return nil }
            if image.channels == 1 { return BaseMap(width: image.width, height: image.height, codes: image.codes) }
            let first = stride(from: 0, to: image.codes.count, by: image.channels).map { image.codes[$0] }
            return BaseMap(width: image.width, height: image.height, codes: first)
        }.value
    }

    static func codes(_ data: Data) -> CodedImage? {
        let options: [CFString: Any] = [kCGImageSourceShouldCache: false, kCGImageSourceShouldAllowFloat: false]
        guard let source = CGImageSourceCreateWithData(data as CFData, options as CFDictionary),
              let image = CGImageSourceCreateImageAtIndex(source, 0, options as CFDictionary),
              image.bitsPerComponent == 16
        else { return nil }
        let grey = image.colorSpace?.model == .monochrome
        let space = image.colorSpace ?? CGColorSpaceCreateDeviceRGB()
        let channels = grey ? 1 : 4
        let info = (grey ? CGImageAlphaInfo.none : CGImageAlphaInfo.noneSkipLast).rawValue
            | CGBitmapInfo.byteOrder16Little.rawValue
        let w = image.width, h = image.height
        var codes = [UInt16](repeating: 0, count: w * h * channels)
        let drawn = codes.withUnsafeMutableBytes { buffer -> Bool in
            guard let context = CGContext(
                data: buffer.baseAddress, width: w, height: h, bitsPerComponent: 16, bytesPerRow: w * channels * 2,
                space: space, bitmapInfo: info)
            else { return false }
            context.interpolationQuality = .none
            context.setBlendMode(.copy)
            context.draw(image, in: CGRect(x: 0, y: 0, width: w, height: h))
            return true
        }
        return drawn ? CodedImage(width: w, height: h, channels: channels, codes: codes) : nil
    }
}

/// The pictures drawn from toned images, by serial, so a redraw does not copy them again.
final class ToneImages: Sendable {
    static let shared = ToneImages()
    private let cache = Mutex<[Int: UIImage]>([:])
    private let order = Mutex<[Int]>([])

    func image(_ toned: TonedImage) -> UIImage? {
        if let hit = cache.withLock({ $0[toned.serial] }) { return hit }
        let data = Data(toned.rgba) as CFData
        guard let provider = CGDataProvider(data: data),
              let cg = CGImage(
                  width: toned.width, height: toned.height, bitsPerComponent: 8, bitsPerPixel: 32,
                  bytesPerRow: toned.width * 4, space: CGColorSpace(name: CGColorSpace.sRGB) ?? CGColorSpaceCreateDeviceRGB(),
                  bitmapInfo: CGBitmapInfo(rawValue: CGImageAlphaInfo.noneSkipLast.rawValue), provider: provider,
                  decode: nil, shouldInterpolate: true, intent: .defaultIntent)
        else { return nil }
        let image = UIImage(cgImage: cg)
        cache.withLock { $0[toned.serial] = image }
        order.withLock { order in
            order.append(toned.serial)
            if order.count > 12 {
                let old = order.removeFirst()
                cache.withLock { _ = $0.removeValue(forKey: old) }
            }
        }
        return image
    }
}

extension UIImage {
    /// The part of a picture drawn at `at` (device pixels) that falls inside a view of `view` device pixels, and
    /// where that part goes. A whole photo drawn at the crops' zoom is far larger than the screen, so only what
    /// shows is handed to the drawing.
    func visiblePart(placedAt at: CGRect, in view: CGSize) -> (image: UIImage, frame: CGRect)? {
        let shown = at.intersection(CGRect(origin: .zero, size: view))
        guard !shown.isNull, shown.width >= 1, shown.height >= 1, at.width > 0, at.height > 0, let cg = cgImage else { return nil }
        let kx = CGFloat(cg.width) / at.width, ky = CGFloat(cg.height) / at.height
        let source = CGRect(x: (shown.minX - at.minX) * kx, y: (shown.minY - at.minY) * ky, width: shown.width * kx, height: shown.height * ky)
            .integral.intersection(CGRect(x: 0, y: 0, width: cg.width, height: cg.height))
        guard !source.isNull, source.width >= 1, source.height >= 1, let part = cg.cropping(to: source) else { return nil }
        return (UIImage(cgImage: part), shown)
    }
}
