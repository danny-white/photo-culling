import CullingBayCore
import SwiftUI
import UIKit

/// Sheet for bulk-exporting and keeping an Apple Photos album (default: "Dan Pics") in sync with
/// the Highlights / TV album at full resolution without iCloud Photos.
@MainActor
struct HighlightsPhotosSyncSheet: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @AppStorage(HighlightsPreferences.autoSyncToPhotosKey) private var autoSync = false
    @State private var albumNameDraft: String = ""

    private var highlights: HighlightsModel { services.highlights }
    private var syncer: HighlightsPhotosSyncModel { services.highlightsPhotosSync }

    private var pendingCount: Int {
        syncer.pendingCount(for: highlights.photos)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    HStack {
                        Text("Album")
                        Spacer()
                        TextField(HighlightsPhotosSyncDefaults.albumName, text: $albumNameDraft)
                            .multilineTextAlignment(.trailing)
                            .disabled(syncer.isSyncing)
                            .onSubmit { applyAlbumName() }
                    }
                    if albumNameDraft.trimmingCharacters(in: .whitespacesAndNewlines) != syncer.albumName,
                       !albumNameDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        Button("Use album \"\(albumNameDraft.trimmingCharacters(in: .whitespacesAndNewlines))\"") {
                            applyAlbumName()
                        }
                    }
                } header: {
                    Text("Apple Photos Album")
                } footer: {
                    Text("Full-resolution JPEGs from your TV album are imported directly into this album in the Photos app.")
                }

                Section {
                    statusContent
                    if syncer.isSyncing {
                        Button("Cancel", role: .destructive) {
                            syncer.cancel()
                        }
                    } else {
                        Button {
                            applyAlbumName()
                            syncNow()
                        } label: {
                            HStack {
                                Image(systemName: "square.and.arrow.down.on.square")
                                Text(primaryButtonTitle)
                                    .fontWeight(.semibold)
                            }
                        }
                        .disabled(services.link.isWorkingOffline || highlights.photos.isEmpty)
                    }
                } header: {
                    Text("Sync Status")
                }

                Section {
                    Toggle("Auto-sync when app opens", isOn: $autoSync)
                } footer: {
                    Text("Whenever you open Culling Bay (and opportunistically in the background on Wi-Fi), any new or updated photos in your TV album are downloaded at full resolution and added to \"\(syncer.albumName)\". Removed or re-edited photos are updated automatically.")
                }

                Section {
                    NavigationLink {
                        HighlightsCompareAlbumView()
                    } label: {
                        Label("Compare an iPhone album (e.g. CameraDan)", systemImage: "checklist")
                    }
                } footer: {
                    Text("Read-only check to see which photos in an existing iPhone album are already in Highlights (3+) before deleting it.")
                }

                if !syncer.syncedPhotoIDs.isEmpty && !syncer.isSyncing {
                    Section {
                        Button("Reset sync history", role: .destructive) {
                            syncer.resetLedger()
                        }
                    } footer: {
                        Text("Clears Culling Bay's sync record so the next sync re-scans \"\(syncer.albumName)\" and exports any missing photos.")
                    }
                }
            }
            .navigationTitle("Sync to Photos")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        applyAlbumName()
                        dismiss()
                    }
                }
            }
            .onAppear {
                albumNameDraft = syncer.albumName
            }
            .onChange(of: syncer.isSyncing) { _, active in
                UIApplication.shared.isIdleTimerDisabled = active
            }
            .onDisappear {
                if !syncer.isSyncing {
                    UIApplication.shared.isIdleTimerDisabled = false
                }
            }
            .onChange(of: autoSync) { _, enabled in
                if enabled && !syncer.isSyncing && pendingCount > 0 {
                    syncNow()
                }
            }
        }
    }

    private var primaryButtonTitle: String {
        if pendingCount > 0 {
            return "Export \(HighlightsFormat.photoCount(pendingCount)) to \"\(syncer.albumName)\""
        }
        return "Check & Sync \"\(syncer.albumName)\""
    }

    @ViewBuilder
    private var statusContent: some View {
        switch syncer.state {
        case .syncing(let done, let total, let currentName):
            VStack(alignment: .leading, spacing: 6) {
                Text("Exporting \(done) of \(total) at full resolution…")
                    .font(.subheadline.weight(.medium))
                    .monospacedDigit()
                ProgressView(value: Double(done), total: Double(max(total, 1)))
                Text(currentName)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            .padding(.vertical, 4)

        case .completed(let added, let removed):
            VStack(alignment: .leading, spacing: 4) {
                Label(completionSummary(added: added, removed: removed), systemImage: "checkmark.circle.fill")
                    .foregroundStyle(.green)
                    .font(.subheadline.weight(.medium))
                Text("\(syncer.syncedPhotoIDs.count) of \(highlights.photos.count) photos tracked in \"\(syncer.albumName)\".")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }

        case .permissionDenied:
            VStack(alignment: .leading, spacing: 8) {
                Text("Full Photos access is needed to create and update the \"\(syncer.albumName)\" album.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                if let url = SystemSettings.appURL {
                    Link("Open iOS Settings", destination: url)
                }
            }

        case .failed(let message):
            Text(message)
                .font(.subheadline)
                .foregroundStyle(.red)

        case .idle:
            if highlights.photos.isEmpty {
                Text("Load your Highlights album first to export it to Apple Photos.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else if pendingCount == 0 {
                Label("All \(HighlightsFormat.photoCount(highlights.photos.count)) synced to \"\(syncer.albumName)\".", systemImage: "checkmark.circle")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                Text("\(HighlightsFormat.photoCount(pendingCount)) new to export · \(syncer.syncedPhotoIDs.count) already in \"\(syncer.albumName)\".")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private func completionSummary(added: Int, removed: Int) -> String {
        switch (added, removed) {
        case (0, 0):
            return "\"\(syncer.albumName)\" is already up to date."
        case (let a, 0):
            return "Added \(HighlightsFormat.photoCount(a)) to \"\(syncer.albumName)\"."
        case (0, let r):
            return "Removed \(HighlightsFormat.photoCount(r)) from \"\(syncer.albumName)\"."
        case (let a, let r):
            return "Added \(a), removed \(r) in \"\(syncer.albumName)\"."
        }
    }

    private func applyAlbumName() {
        let trimmed = albumNameDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty && trimmed != syncer.albumName {
            syncer.setAlbumName(trimmed)
        }
        albumNameDraft = syncer.albumName
    }

    private func syncNow() {
        Task {
            await highlights.syncAndWait()
            await syncer.syncAndWait(photos: highlights.photos, interactive: true)
        }
    }
}
