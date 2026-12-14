import CullingBayCore
import SwiftUI
import UIKit

/// The Highlights tab: shows the curated TV album cached on the iPhone, staying up to date as the
/// TV export folder changes.
struct HighlightsHomeView: View {
    @Environment(AppServices.self) private var services
    @State private var viewerSelection: ViewerSelection?
    @State private var showsPhotosSync = false

    private var model: HighlightsModel { services.highlights }
    private var photosSync: HighlightsPhotosSyncModel { services.highlightsPhotosSync }
    private let columns = Array(repeating: GridItem(.flexible(), spacing: 2), count: 3)

    private struct ViewerSelection: Identifiable {
        let id = UUID()
        let photos: [HighlightPhoto]
        let index: Int
    }

    var body: some View {
        @Bindable var model = model
        ScrollView {
            LazyVStack(alignment: .leading, spacing: 0) {
                WorkingOfflineBar()
                photosSyncBanner
                statusBar
                content
            }
        }
        .refreshable { await model.syncAndWait() }
        .navigationTitle("Highlights")
        .searchable(
            text: $model.searchText,
            placement: .navigationBarDrawer(displayMode: .automatic),
            prompt: "Filter by date, place, or person")
        .toolbar {
            ToolbarItem(placement: .topBarLeading) {
                Button { services.showsSettings = true } label: {
                    Label("Settings", systemImage: "gearshape")
                }
            }
            ToolbarItemGroup(placement: .topBarTrailing) {
                Button {
                    showsPhotosSync = true
                } label: {
                    let pending = photosSync.pendingCount(for: model.photos)
                    Label(
                        pending > 0 ? "Sync \(pending) to Photos" : "Sync to Photos",
                        systemImage: pending > 0 ? "photo.badge.arrow.down" : "checkmark.circle")
                }
                sortMenu
            }
        }
        .task { services.syncHighlightsAndPhotos() }
        .sheet(isPresented: $showsPhotosSync) {
            HighlightsPhotosSyncSheet()
        }
        .fullScreenCover(item: $viewerSelection) { selection in
            HighlightsViewerView(photos: selection.photos, initialIndex: selection.index)
        }
    }

    // MARK: Toolbar

    private var sortMenu: some View {
        Menu {
            ForEach(HighlightsSortOrder.allCases, id: \.self) { order in
                Button {
                    if order == .shuffle && model.sortOrder == .shuffle {
                        model.reshuffle()
                    } else {
                        model.setSortOrder(order)
                    }
                } label: {
                    if model.sortOrder == order {
                        Label(
                            order == .shuffle ? "Shuffle again" : order.label,
                            systemImage: "checkmark")
                    } else {
                        Text(order.label)
                    }
                }
            }
        } label: {
            Label("Sort", systemImage: "arrow.up.arrow.down")
        }
    }

    // MARK: Status bar

    @ViewBuilder
    private var photosSyncBanner: some View {
        if case .syncing(let done, let total, _) = photosSync.state {
            Button { showsPhotosSync = true } label: {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Syncing to Apple Photos (\(photosSync.albumName))… \(done) of \(total)")
                        .font(.caption.weight(.medium))
                        .monospacedDigit()
                    ProgressView(value: Double(done), total: Double(max(total, 1)))
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(.thinMaterial)
            }
            .buttonStyle(.plain)
        }
    }

    @ViewBuilder
    private var statusBar: some View {
        switch model.syncState {
        case .checking:
            if !model.photos.isEmpty {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("Checking TV album for updates…")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
            }
        case .downloading(let done, let total):
            VStack(alignment: .leading, spacing: 4) {
                Text("Caching on iPhone… \(done) of \(total)")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .monospacedDigit()
                ProgressView(value: Double(done), total: Double(max(total, 1)))
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
        case .offline:
            if !model.photos.isEmpty {
                HStack(spacing: 6) {
                    Image(systemName: "icloud.slash")
                        .font(.caption)
                    Text("Offline · \(HighlightsFormat.photoCount(model.cachedViewCount)) cached")
                        .font(.caption)
                }
                .foregroundStyle(.secondary)
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
            }
        case .failed:
            EmptyView()
        case .idle:
            if !model.photos.isEmpty {
                let summary: String = model.isFullyCached
                    ? "\(HighlightsFormat.photoCount(model.photos.count)) · Cached on iPhone"
                    : "\(HighlightsFormat.photoCount(model.photos.count)) · \(model.cachedViewCount) cached"
                Text(summary)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 6)
            }
        }
    }

    // MARK: Grid content

    @ViewBuilder
    private var content: some View {
        let items = model.displayedPhotos
        if model.photos.isEmpty {
            switch model.syncState {
            case .checking, .downloading:
                ProgressView("Loading Highlights…")
                    .frame(maxWidth: .infinity)
                    .padding(.top, 80)
            case .failed(let message):
                VStack(spacing: 12) {
                    Image(systemName: "photo.on.rectangle.angled")
                        .font(.largeTitle)
                        .foregroundStyle(.secondary)
                    Text(message)
                        .font(.subheadline)
                        .multilineTextAlignment(.center)
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 24)
                    Button("Try again") { model.sync(force: true) }
                        .buttonStyle(.bordered)
                }
                .frame(maxWidth: .infinity)
                .padding(.top, 80)
            case .offline:
                VStack(spacing: 12) {
                    Image(systemName: "wifi.slash")
                        .font(.largeTitle)
                        .foregroundStyle(.secondary)
                    Text("Connect to your home network or Tailscale once to cache your Highlights on this phone.")
                        .font(.subheadline)
                        .multilineTextAlignment(.center)
                        .foregroundStyle(.secondary)
                        .padding(.horizontal, 24)
                    Button("Try again") { model.sync(force: true) }
                        .buttonStyle(.bordered)
                }
                .frame(maxWidth: .infinity)
                .padding(.top, 80)
            case .idle:
                Text("No photos in the TV album yet.")
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity)
                    .padding(.top, 80)
            }
        } else if items.isEmpty {
            Text("No matching highlights.")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity)
                .padding(.top, 60)
        } else {
            LazyVGrid(columns: columns, spacing: 2) {
                ForEach(Array(items.enumerated()), id: \.element.id) { index, photo in
                    Button {
                        viewerSelection = ViewerSelection(photos: items, index: index)
                    } label: {
                        HighlightTile(photo: photo)
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel(photo.caption ?? photo.name)
                }
            }
        }
    }
}

/// Square thumbnail cell that reads from the on-device Highlights cache first, falling back to
/// fetching and caching on demand.
private struct HighlightTile: View {
    @Environment(AppServices.self) private var services
    let photo: HighlightPhoto
    @State private var image: UIImage?

    private var cacheURL: URL {
        services.highlights.store.imageURL(.thumb, id: photo.id)
    }

    var body: some View {
        Color(.secondarySystemFill)
            .aspectRatio(1, contentMode: .fill)
            .overlay {
                if let image {
                    Image(uiImage: image)
                        .resizable()
                        .scaledToFill()
                }
            }
            .clipped()
            .task(id: "\(photo.id)-\(services.highlights.cacheRevision)") {
                await load()
            }
    }

    private func load() async {
        if image != nil { return }
        let keyURL = cacheURL
        if let cached = DecodedImageCache.shared.image(for: keyURL, maxPixel: HighlightsImageKind.thumb.maxEdge) {
            image = cached
            return
        }
        guard let data = await services.highlights.loadImageData(for: photo, kind: .thumb),
              !Task.isCancelled
        else { return }
        let decoded = await Task.detached(priority: .userInitiated) {
            ImagePipeline.decode(data, maxPixel: HighlightsImageKind.thumb.maxEdge)
        }.value
        guard let decoded, !Task.isCancelled else { return }
        DecodedImageCache.shared.store(decoded.image, for: keyURL, maxPixel: HighlightsImageKind.thumb.maxEdge)
        image = decoded.image
    }
}
