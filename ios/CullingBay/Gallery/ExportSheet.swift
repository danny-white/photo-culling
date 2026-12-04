import CullingBayCore
import SwiftUI
import UIKit

/// One export sheet, with the Lightroom action where the Gallery offers it.
struct ExportLaunch: Identifiable {
    let id = UUID()
    let model: ExportModel
    let lightroom: LightroomAutoAction?

    init(model: ExportModel, lightroom: LightroomAutoAction? = nil) {
        self.model = model
        self.lightroom = lightroom
    }
}

/// Save photos to the library or prepare files for the system share sheet.
@MainActor
struct ExportSheet: View {
    let model: ExportModel
    let lightroom: LightroomAutoAction?
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @AppStorage("exportAutoLook") private var autoLook = ExportModel.defaultAutoLook
    @State private var choice: RawChoice?
    @State private var shareRequested = false
    @State private var lightroomRequested = false
    @State private var showsShareSheet = false

    init(launch: ExportLaunch) {
        model = launch.model
        lightroom = launch.lightroom
    }

    private var isFinished: Bool {
        (model.hasStarted && !model.isRunning) || lightroom?.receipt != nil
    }
    private var succeeded: Bool {
        isFinished && model.action == .save && !model.permissionDenied
            && model.progress.isFinished && model.progress.failed.isEmpty && model.message == model.progress.summary
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    if let lightroom, lightroomRequested || lightroom.receipt != nil {
                        lightroomStatus(lightroom)
                    } else if !model.hasStarted && !model.usesLightroomJPEGs && model.action == .share {
                        shareOptions
                        lightroomOption
                    } else if model.needsChoice || (lightroom != nil && !model.hasStarted) {
                        if model.needsChoice {
                            rawChoice
                        } else {
                            Button("Save to phone") { choice = .jpeg }
                                .buttonStyle(.borderedProminent)
                        }
                        if lightroom != nil {
                            VStack(alignment: .leading, spacing: 8) {
                                locationOption("Remove location for Lightroom")
                                lightroomOption
                            }
                        }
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
        // Dismissing the sheet cancels this, and the download stops with it.
        .task(id: choice) {
            guard model.action != .share || model.usesLightroomJPEGs, !model.hasStarted else { return }
            if model.needsChoice || lightroom != nil {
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
        .task(id: lightroomRequested) {
            guard lightroomRequested, let lightroom else { return }
            await lightroom.send(removeLocation: model.removeLocation)
            lightroomRequested = false
        }
        .onChange(of: model.shareFiles.isEmpty) { _, isEmpty in
            showsShareSheet = !isEmpty
        }
        .sheet(isPresented: $showsShareSheet, onDismiss: {
            model.finishSharing()
            dismiss()
        }) {
            ActivityView(items: model.shareFiles, onComplete: { [model] completed in
                model.shareCompleted(completed)
            })
        }
        .onDisappear { model.finishSharing() }
        .sensoryFeedback(.success, trigger: succeeded)
    }

    private var shareOptions: some View {
        VStack(alignment: .leading, spacing: 16) {
            locationOption("Remove location")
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

    private func locationOption(_ title: LocalizedStringKey) -> some View {
        @Bindable var model = model
        return Toggle(title, isOn: $model.removeLocation)
    }

    @ViewBuilder
    private var lightroomOption: some View {
        if let lightroom {
            Button("Make with Lightroom's Auto…") { lightroomRequested = true }
                .buttonStyle(.bordered)
                .disabled(!lightroom.canSend)
            if let message = lightroom.limitMessage ?? lightroom.error {
                Text(message).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder
    private func lightroomStatus(_ action: LightroomAutoAction) -> some View {
        if let message = action.confirmation {
            Text(message)
            if let warning = action.missingWarning {
                Text(warning).font(.footnote).foregroundStyle(.secondary)
            }
        } else {
            ProgressView("Sending to Lightroom…")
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
            Text(detail).font(.footnote).foregroundStyle(.secondary).multilineTextAlignment(.leading)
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
        } else if model.action == .save && model.usesLightroomJPEGs {
            if model.isRunning || !model.hasStarted {
                ProgressView(value: model.progress.fraction)
                Text(model.progress.isFinished ? "Saving to Photos…" : preparingText)
            } else {
                Text(model.message)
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
            Text(preparingText)
        } else {
            Text(model.message)
        }
    }

    private var preparingText: String {
        "Preparing \(min(model.progress.done + 1, model.progress.total)) of \(model.progress.total)…"
    }
}
