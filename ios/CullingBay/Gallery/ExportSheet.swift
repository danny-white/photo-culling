import CullingBayCore
import SwiftUI
import UIKit

/// One Save or Share, ready to show in an `ExportSheet`.
struct ExportLaunch: Identifiable {
    let id = UUID()
    let model: ExportModel
}

/// Save photos to the library or prepare files for the system share sheet.
@MainActor
struct ExportSheet: View {
    let model: ExportModel
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @AppStorage("exportAutoLook") private var autoLook = ExportModel.defaultAutoLook
    @State private var choice: RawChoice?
    @State private var shareRequested = false
    @State private var showsShareSheet = false

    init(launch: ExportLaunch) {
        model = launch.model
    }

    private var isFinished: Bool { model.hasStarted && !model.isRunning }
    private var succeeded: Bool {
        isFinished && model.action == .save && !model.permissionDenied
            && model.progress.isFinished && model.progress.failed.isEmpty
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    if model.action == .share && !model.hasStarted {
                        shareOptions
                    } else if model.needsChoice {
                        rawChoice
                    } else {
                        progress
                        if model.isRunning, autoLook, model.action == .share || choice == .jpeg,
                           model.photos.contains(where: \.raw) {
                            Text("Auto look can take a few seconds per RAW photo.")
                                .font(.footnote)
                                .foregroundStyle(.secondary)
                        }
                    }
                }
                .padding()
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .navigationTitle(model.action == .save ? "Save to phone" : "Share")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button(isFinished ? "Done" : "Cancel") { dismiss() }
                }
            }
        }
        .presentationDetents([.medium, .large])
        .onChange(of: autoLook, initial: true) { _, enabled in
            if enabled {
                Task { await model.prepare(autoLook: enabled) }
            }
        }
        // Dismissing the sheet cancels this, and the download stops with it.
        .task(id: choice) {
            guard model.action != .share, !model.hasStarted else { return }
            if model.needsChoice {
                guard let choice else { return }
                await model.run(choice: choice, autoLook: autoLook)
            } else {
                await model.run(autoLook: autoLook)
            }
        }
        .task(id: shareRequested) {
            guard shareRequested else { return }
            await model.run(autoLook: autoLook)
        }
        .onChange(of: model.shareFiles.isEmpty) { _, isEmpty in
            showsShareSheet = !isEmpty
        }
        .sheet(isPresented: $showsShareSheet, onDismiss: {
            model.finishSharing()
            dismiss()
        }) {
            ActivityView(items: model.shareFiles)
        }
        .onDisappear { model.finishSharing() }
        .sensoryFeedback(.success, trigger: succeeded)
    }

    private var shareOptions: some View {
        @Bindable var model = model
        return VStack(alignment: .leading, spacing: 16) {
            Toggle("Remove location", isOn: $model.removeLocation)
            autoLookOption
            if let message = model.shareLimitMessage {
                Text(message)
                    .foregroundStyle(.secondary)
            }
            Button {
                shareRequested = true
            } label: {
                Text(model.photos.count == 1 ? "Share photo" : "Share \(model.photos.count) photos")
            }
            .buttonStyle(.borderedProminent)
            .disabled(model.shareLimitMessage != nil || model.photos.isEmpty)
        }
    }

    private var autoLookOption: some View {
        VStack(alignment: .leading, spacing: 4) {
            Toggle("Auto look (like Lightroom)", isOn: $autoLook)
            Text("For RAW photos. Phone photos are saved as they are.")
                .font(.footnote)
                .foregroundStyle(.secondary)
        }
    }

    // MARK: RAW or JPEG

    private var rawChoice: some View {
        VStack(alignment: .leading, spacing: 12) {
            autoLookOption
            Text("Save RAWs as:")
                .font(.headline)
            Button { choice = .jpeg } label: {
                choiceLabel("JPEG", "The full-size picture, dated when it was taken.")
            }
            Button { choice = .raw } label: {
                choiceLabel("RAW", rawDetail)
            }
        }
    }

    private var rawDetail: String {
        let bytes = model.photos.filter(\.raw).compactMap(\.bytes).reduce(0, +)
        let size = GalleryFormat.megabytes(bytes)
        return (size.isEmpty ? "" : "The original file, \(size). ") + "Saves only the RAW, not a JPEG."
    }

    private func choiceLabel(_ title: String, _ detail: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(title).font(.headline)
            // A Button tints its label, which turned the description dark blue; the colour is set outright.
            Text(detail).font(.footnote).foregroundStyle(Color.secondary).multilineTextAlignment(.leading)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(12)
        .background(Color(.secondarySystemFill), in: RoundedRectangle(cornerRadius: 12))
    }

    // MARK: Progress

    @ViewBuilder
    private var progress: some View {
        if model.permissionDenied {
            Text(model.message)
            if let url = SystemSettings.appURL {
                Button("Open Settings") { openURL(url) }
                    .buttonStyle(.borderedProminent)
            }
        } else if model.action == .save {
            ProgressView(value: model.progress.fraction)
            Text(model.progress.summary)
            if isFinished, !model.progress.failed.isEmpty {
                Text("Some photos could not be saved. Try again in a moment.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        } else if model.isRunning || !model.hasStarted {
            ProgressView(value: model.progress.fraction)
            Text("Preparing \(min(model.progress.done + 1, model.progress.total)) of \(model.progress.total)…")
        } else {
            Text(model.message)
        }
    }
}
