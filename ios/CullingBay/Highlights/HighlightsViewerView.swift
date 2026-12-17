import CullingBayCore
import SwiftUI
import UIKit

/// Full-screen dark viewer for Highlights photos with horizontal paging, pinch/double-tap zoom,
/// offline-ready display, Save to Photos, and Share.
@MainActor
struct HighlightsViewerView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss

    let photos: [HighlightPhoto]
    @State private var currentIndex: Int
    @State private var showsChrome = true
    @State private var saving = false
    @State private var toast: String?
    @State private var shareFile: ShareFile?
    @State private var findPhoto: HighlightPhoto?

    private struct ShareFile: Identifiable {
        let id = UUID()
        let url: URL
    }

    init(photos: [HighlightPhoto], initialIndex: Int) {
        self.photos = photos
        let clamped = photos.isEmpty ? 0 : max(0, min(initialIndex, photos.count - 1))
        _currentIndex = State(initialValue: clamped)
    }

    private var currentPhoto: HighlightPhoto? {
        photos.indices.contains(currentIndex) ? photos[currentIndex] : nil
    }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            TabView(selection: $currentIndex) {
                ForEach(Array(photos.enumerated()), id: \.element.id) { index, photo in
                    HighlightZoomPage(photo: photo) {
                        withAnimation(.easeInOut(duration: 0.18)) {
                            showsChrome.toggle()
                        }
                    }
                    .tag(index)
                }
            }
            .tabViewStyle(.page(indexDisplayMode: .never))
            .ignoresSafeArea()

            if showsChrome {
                VStack(spacing: 0) {
                    topBar
                    Spacer()
                    bottomBar
                }
                .transition(.opacity)
            }

            if let toast {
                VStack {
                    Spacer()
                    Text(toast)
                        .font(.subheadline.weight(.medium))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 10)
                        .background(.black.opacity(0.75), in: Capsule())
                        .padding(.bottom, 96)
                }
                .transition(.opacity)
                .allowsHitTesting(false)
            }
        }
        .preferredColorScheme(.dark)
        .statusBarHidden(!showsChrome)
        .sheet(item: $shareFile, onDismiss: {
            if let file = shareFile?.url {
                services.exporter.remove(file: file)
            }
        }) { item in
            ActivityView(items: [item.url])
        }
        .sheet(item: $findPhoto) { photo in
            FindInLightroomSheet(
                subject: .published(name: photo.name, date: photo.takenAt), client: services.client)
        }
    }

    // MARK: Chrome

    private var topBar: some View {
        HStack {
            Button { dismiss() } label: {
                Image(systemName: "xmark")
                    .font(.body.weight(.semibold))
                    .frame(width: 44, height: 44)
            }
            .accessibilityLabel("Close")
            Spacer()
            Text("\(currentIndex + 1) / \(photos.count)")
                .font(.subheadline.monospacedDigit())
            Spacer()
            Color.clear.frame(width: 44, height: 44)
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 8)
        .background(
            LinearGradient(colors: [.black.opacity(0.6), .clear], startPoint: .top, endPoint: .bottom)
                .ignoresSafeArea()
                .allowsHitTesting(false))
    }

    private var bottomBar: some View {
        VStack(spacing: 10) {
            if let caption = currentPhoto?.caption {
                Text(caption)
                    .font(.footnote)
                    .foregroundStyle(.white.opacity(0.9))
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 16)
            }
            HStack(spacing: 28) {
                Button {
                    if let photo = currentPhoto {
                        Task { await saveToPhotos(photo) }
                    }
                } label: {
                    VStack(spacing: 4) {
                        if saving {
                            ProgressView().tint(.white).frame(height: 22)
                        } else {
                            Image(systemName: "square.and.arrow.down")
                                .font(.title3)
                                .frame(height: 22)
                        }
                        Text("Save").font(.caption2)
                    }
                }
                .disabled(saving)

                Button {
                    if let photo = currentPhoto {
                        Task { await share(photo) }
                    }
                } label: {
                    VStack(spacing: 4) {
                        Image(systemName: "square.and.arrow.up")
                            .font(.title3)
                            .frame(height: 22)
                        Text("Share").font(.caption2)
                    }
                }
                .disabled(saving)

                Button {
                    findPhoto = currentPhoto
                } label: {
                    VStack(spacing: 4) {
                        Image(systemName: "magnifyingglass")
                            .font(.title3)
                            .frame(height: 22)
                        Text("Find in Lightroom").font(.caption2)
                    }
                }
                .accessibilityLabel("Find in Lightroom")
            }
            .foregroundStyle(.white)
        }
        .frame(maxWidth: .infinity)
        .padding(.top, 16)
        .padding(.bottom, 12)
        .background(
            LinearGradient(colors: [.clear, .black.opacity(0.65)], startPoint: .top, endPoint: .bottom)
                .ignoresSafeArea()
                .allowsHitTesting(false))
    }

    // MARK: Save & Share

    private func saveToPhotos(_ photo: HighlightPhoto) async {
        saving = true
        defer { saving = false }
        let allowed = await services.exporter.requestAddPermission()
        guard allowed else {
            showToast("Allow Photos access in Settings to save.")
            return
        }
        guard let exported = await services.highlights.loadImageForExport(for: photo) else {
            showToast("Photo is not cached yet.")
            return
        }
        guard let tempFile = writeTempFile(data: exported.data, filename: exported.filename) else {
            showToast("Could not prepare photo.")
            return
        }
        defer { services.exporter.remove(file: tempFile) }
        do {
            try await services.exporter.addPhoto(file: tempFile, filename: exported.filename)
            showToast("Saved to Photos")
        } catch {
            showToast("Could not save to Photos.")
        }
    }

    private func share(_ photo: HighlightPhoto) async {
        saving = true
        defer { saving = false }
        guard let exported = await services.highlights.loadImageForExport(for: photo) else {
            showToast("Photo is not cached yet.")
            return
        }
        guard let tempFile = writeTempFile(data: exported.data, filename: exported.filename) else {
            showToast("Could not prepare photo.")
            return
        }
        shareFile = ShareFile(url: tempFile)
    }

    private func writeTempFile(data: Data, filename: String) -> URL? {
        let fm = FileManager.default
        let folder = fm.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        do {
            try fm.createDirectory(at: folder, withIntermediateDirectories: true)
            let safeName = URL(fileURLWithPath: filename).lastPathComponent
            let file = folder.appendingPathComponent(safeName.isEmpty ? "highlight.jpg" : safeName)
            try data.write(to: file, options: .atomic)
            return file
        } catch {
            try? fm.removeItem(at: folder)
            return nil
        }
    }

    private func showToast(_ message: String) {
        withAnimation { toast = message }
        Task {
            try? await Task.sleep(for: .seconds(2))
            if toast == message {
                withAnimation { toast = nil }
            }
        }
    }
}

/// Single zoomable page inside `HighlightsViewerView`. Loads the cached 2048 px view image from
/// disk (falling back to the cached thumbnail while downloading).
private struct HighlightZoomPage: View {
    @Environment(AppServices.self) private var services
    let photo: HighlightPhoto
    let onTap: () -> Void

    @State private var image: UIImage?
    @State private var scale: CGFloat = 1
    @State private var baseScale: CGFloat = 1
    @State private var offset: CGSize = .zero
    @State private var baseOffset: CGSize = .zero

    var body: some View {
        GeometryReader { geo in
            ZStack {
                Color.black
                if let image {
                    Image(uiImage: image)
                        .resizable()
                        .scaledToFit()
                        .scaleEffect(scale)
                        .offset(offset)
                        .frame(width: geo.size.width, height: geo.size.height)
                } else {
                    ProgressView().tint(.white)
                }
            }
            .contentShape(Rectangle())
            .onTapGesture(count: 2) {
                withAnimation(.spring(duration: 0.25)) {
                    if scale > 1.05 {
                        scale = 1
                        baseScale = 1
                        offset = .zero
                        baseOffset = .zero
                    } else {
                        scale = 2.5
                        baseScale = 2.5
                    }
                }
            }
            .onTapGesture(count: 1) { onTap() }
            .gesture(
                MagnifyGesture()
                    .onChanged { value in
                        let next = max(1, min(4, baseScale * value.magnification))
                        scale = next
                        if next <= 1.01 {
                            offset = .zero
                            baseOffset = .zero
                        }
                    }
                    .onEnded { _ in
                        baseScale = scale
                        if scale <= 1.05 {
                            withAnimation(.spring(duration: 0.2)) {
                                scale = 1
                                baseScale = 1
                                offset = .zero
                                baseOffset = .zero
                            }
                        }
                    }
            )
            .simultaneousGesture(
                DragGesture(minimumDistance: 8)
                    .onChanged { value in
                        guard scale > 1.05 else { return }
                        let maxX = geo.size.width * (scale - 1) / 2
                        let maxY = geo.size.height * (scale - 1) / 2
                        let nextX = max(-maxX, min(maxX, baseOffset.width + value.translation.width))
                        let nextY = max(-maxY, min(maxY, baseOffset.height + value.translation.height))
                        offset = CGSize(width: nextX, height: nextY)
                    }
                    .onEnded { _ in
                        guard scale > 1.05 else { return }
                        baseOffset = offset
                    }
            )
        }
        .task(id: photo.id) { await load() }
    }

    private func load() async {
        let store = services.highlights.store
        let viewKey = store.imageURL(.view, id: photo.id)
        if let cachedView = DecodedImageCache.shared.image(for: viewKey, maxPixel: HighlightsImageKind.view.maxEdge) {
            image = cachedView
            return
        }
        // Show cached thumbnail right away while the 2048 px view decodes or downloads.
        let thumbKey = store.imageURL(.thumb, id: photo.id)
        if let cachedThumb = DecodedImageCache.shared.image(for: thumbKey, maxPixel: HighlightsImageKind.thumb.maxEdge) {
            image = cachedThumb
        } else if let thumbData = await services.highlights.loadImageData(for: photo, kind: .thumb),
                  let decodedThumb = await Task.detached(priority: .userInitiated, operation: {
                      ImagePipeline.decode(thumbData, maxPixel: HighlightsImageKind.thumb.maxEdge)
                  }).value {
            DecodedImageCache.shared.store(decodedThumb.image, for: thumbKey, maxPixel: HighlightsImageKind.thumb.maxEdge)
            if image == nil { image = decodedThumb.image }
        }

        guard let viewData = await services.highlights.loadImageData(for: photo, kind: .view),
              !Task.isCancelled
        else { return }
        let decodedView = await Task.detached(priority: .userInitiated) {
            ImagePipeline.decode(viewData, maxPixel: HighlightsImageKind.view.maxEdge)
        }.value
        guard let decodedView, !Task.isCancelled else { return }
        DecodedImageCache.shared.store(decodedView.image, for: viewKey, maxPixel: HighlightsImageKind.view.maxEdge)
        image = decodedView.image
    }
}
