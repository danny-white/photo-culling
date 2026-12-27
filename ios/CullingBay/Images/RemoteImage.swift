import CullingBayCore
import SwiftUI
import UIKit

/// A picture from the photo server, filling the space it is given (crop to fit; or `fit: true`
/// to show the whole picture inside it). It loads
/// through the shared `ImageDataLoader`, decodes off the main thread, and shows a grey square
/// until it arrives. `onLoad` is called once the picture is on screen, and `onSize` with its size
/// (for a frame that takes the picture's shape).
struct RemoteImage: View {
    @Environment(AppServices.self) private var services
    let url: URL
    let maxPixel: Int
    let fit: Bool
    /// Shown until the picture is there, and beside one that does not fill the frame.
    let backing: Color
    let onLoad: (() -> Void)?
    let onSize: ((CGSize) -> Void)?
    @State private var image: UIImage?

    init(
        url: URL, maxPixel: Int = ImagePixels.thumb, fit: Bool = false,
        backing: Color = Color(.secondarySystemFill), onLoad: (() -> Void)? = nil,
        onSize: ((CGSize) -> Void)? = nil
    ) {
        self.url = url
        self.maxPixel = maxPixel
        self.fit = fit
        self.backing = backing
        self.onLoad = onLoad
        self.onSize = onSize
        _image = State(initialValue: DecodedImageCache.shared.image(for: url, maxPixel: maxPixel))
    }

    var body: some View {
        backing
            .overlay {
                if let image {
                    if fit {
                        Image(uiImage: image).resizable().scaledToFit()
                    } else {
                        Image(uiImage: image).resizable().scaledToFill()
                    }
                }
            }
            .clipped()
            .task(id: url) { await load() }
    }

    private func load() async {
        if image == nil {
            guard let loaded = await ImagePipeline.load(url, maxPixel: maxPixel, loader: services.loader)
            else { return }
            image = loaded.image
        }
        if let image { onSize?(image.size) }
        onLoad?()
    }
}
