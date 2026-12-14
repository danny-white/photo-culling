import CullingBayCore
import SwiftUI
import UIKit

/// Read-only comparison tool: picks any local Apple Photos album on the iPhone (including
/// "From My Mac" synced albums like `CameraDan` and Shared albums) and checks which photos match
/// the Highlights (`Published 3+`) album and which ones do NOT.
@MainActor
struct HighlightsCompareAlbumView: View {
    @Environment(AppServices.self) private var services

    @State private var albums: [LocalPhotosAlbumSummary] = []
    @State private var selectedAlbum: LocalPhotosAlbumSummary?
    @State private var comparison: HighlightsAlbumComparison?
    @State private var loadingAlbums = true
    @State private var comparing = false
    @State private var permissionDenied = false
    @State private var copiedToast = false

    private static let dateFormatter: DateFormatter = {
        let f = DateFormatter()
        f.dateStyle = .medium
        f.timeStyle = .none
        return f
    }()

    var body: some View {
        List {
            if permissionDenied {
                Section {
                    Text("Allow Full Photos Access in Settings so Culling Bay can read your iPhone albums.")
                        .foregroundStyle(.secondary)
                    if let url = SystemSettings.appURL {
                        Link("Open iOS Settings", destination: url)
                    }
                }
            } else if loadingAlbums {
                Section {
                    HStack(spacing: 10) {
                        ProgressView()
                        Text("Loading iPhone Photos albums…")
                            .foregroundStyle(.secondary)
                    }
                }
            } else if albums.isEmpty {
                Section {
                    Text("No albums with photos found on this iPhone.")
                        .foregroundStyle(.secondary)
                }
            } else {
                Section {
                    Picker("iPhone album", selection: $selectedAlbum) {
                        ForEach(albums) { album in
                            Text("\(album.title) (\(album.count) · \(album.kindLabel))")
                                .tag(Optional(album))
                        }
                    }
                    .onChange(of: selectedAlbum) { _, next in
                        if let next {
                            Task { await runComparison(for: next) }
                        }
                    }
                } header: {
                    Text("Compare against Highlights (\(services.highlights.photos.count) photos)")
                }

                if comparing {
                    Section {
                        HStack(spacing: 10) {
                            ProgressView()
                            Text("Comparing filenames…")
                                .foregroundStyle(.secondary)
                        }
                    }
                } else if let comparison {
                    summarySection(comparison)
                    if !comparison.onlyInLocalAlbum.isEmpty {
                        missingSection(comparison)
                    }
                }
            }
        }
        .navigationTitle("Compare Album")
        .navigationBarTitleDisplayMode(.inline)
        .task { await loadAlbums() }
    }

    @ViewBuilder
    private func summarySection(_ result: HighlightsAlbumComparison) -> some View {
        Section {
            if result.isSubset {
                Label(
                    "All \(HighlightsFormat.photoCount(result.totalInLocalAlbum)) in \"\(result.albumTitle)\" are in Highlights — safe to delete.",
                    systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
            } else {
                Label(
                    "\(HighlightsFormat.photoCount(result.onlyInLocalAlbum.count)) of \(result.totalInLocalAlbum) in \"\(result.albumTitle)\" are NOT in Highlights.",
                    systemImage: "exclamationmark.triangle.fill")
                    .foregroundStyle(.orange)
            }
            LabeledContent("In \"\(result.albumTitle)\"", value: "\(result.totalInLocalAlbum)")
            LabeledContent("Matched in Highlights (3+)", value: "\(result.matched.count)")
            LabeledContent("Only in \"\(result.albumTitle)\"", value: "\(result.onlyInLocalAlbum.count)")
        } header: {
            Text("Result")
        }
    }

    @ViewBuilder
    private func missingSection(_ result: HighlightsAlbumComparison) -> some View {
        Section {
            Button {
                let text = result.onlyInLocalAlbum.map { item -> String in
                    if let d = item.creationDate {
                        return "\(Self.dateFormatter.string(from: d))  \(item.filename)"
                    }
                    return item.filename
                }.joined(separator: "\n")
                UIPasteboard.general.string = text
                copiedToast = true
                Task {
                    try? await Task.sleep(for: .seconds(2))
                    copiedToast = false
                }
            } label: {
                Label(
                    copiedToast ? "Copied \(result.onlyInLocalAlbum.count) filenames" : "Copy missing filenames",
                    systemImage: copiedToast ? "checkmark" : "doc.on.doc")
            }

            ForEach(result.onlyInLocalAlbum) { item in
                HStack(spacing: 12) {
                    LocalAssetThumb(assetID: item.id)
                        .frame(width: 56, height: 56)
                        .clipShape(RoundedRectangle(cornerRadius: 6))
                    VStack(alignment: .leading, spacing: 3) {
                        Text(item.filename)
                            .font(.subheadline.weight(.medium))
                            .lineLimit(1)
                            .truncationMode(.middle)
                        HStack(spacing: 6) {
                            if let date = item.creationDate {
                                Text(Self.dateFormatter.string(from: date))
                            }
                            if item.pixelWidth > 0 && item.pixelHeight > 0 {
                                Text("\(item.pixelWidth)×\(item.pixelHeight)")
                            }
                        }
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    }
                }
            }
        } header: {
            Text("Not in Highlights (\(result.onlyInLocalAlbum.count))")
        } footer: {
            Text("Matched by filename stem (ignoring YYYYMMDD- prefixes, file extensions, and -Enhanced-NR / -Edit suffixes). Nothing is modified or deleted.")
        }
    }

    private func loadAlbums() async {
        loadingAlbums = true
        let allowed = await services.photosAlbumService.requestReadWritePermission()
        guard allowed else {
            permissionDenied = true
            loadingAlbums = false
            return
        }
        let listed = await services.photosAlbumService.listAllAlbums()
        albums = listed
        loadingAlbums = false
        // Auto-select "CameraDan" if present, otherwise the first album.
        let initial = listed.first(where: { $0.title.localizedCaseInsensitiveCompare("CameraDan") == .orderedSame }) ?? listed.first
        selectedAlbum = initial
        if let initial {
            await runComparison(for: initial)
        }
    }

    private func runComparison(for album: LocalPhotosAlbumSummary) async {
        comparing = true
        let items = await services.photosAlbumService.fetchAlbumItems(albumIdentifier: album.id)
        let highlights = services.highlights.photos
        comparison = HighlightsAlbumComparer.compare(
            albumTitle: album.title,
            localItems: items,
            highlights: highlights)
        comparing = false
    }
}

private struct LocalAssetThumb: View {
    @Environment(AppServices.self) private var services
    let assetID: String
    @State private var image: UIImage?

    var body: some View {
        Color(.secondarySystemFill)
            .overlay {
                if let image {
                    Image(uiImage: image)
                        .resizable()
                        .scaledToFill()
                }
            }
            .clipped()
            .task(id: assetID) {
                if image == nil {
                    image = await services.photosAlbumService.loadThumbnail(assetIdentifier: assetID)
                }
            }
    }
}
