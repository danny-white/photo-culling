import CullingBayCore
import SwiftUI
import UIKit

/// "Find in Lightroom": the name to search for with a copy button, what Lightroom Classic last said about
/// the photo, why it may not be on the phone, and what to do about it. It asks the PC (read only) and
/// falls back to the file name alone when the PC does not answer. Nothing here changes a pick, imports a
/// RAW or touches Lightroom; "Open Lightroom" only launches the app, because Lightroom has no link to a
/// photo or a search — and it is only shown when the phone says one of the candidate schemes opens an
/// app (DAN-427: `lightroom://` is not a documented scheme, so it is never promised).
struct FindInLightroomSheet: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @State private var loader: FindInLightroomLoader
    @State private var copied = false
    @State private var lightroomApp: URL?

    init(subject: FindInLightroomSubject, client: CullingBayClient) {
        _loader = State(initialValue: FindInLightroomLoader(subject: subject) { try await client.findInLightroom($0) })
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if loader.phase == .loading {
                        ProgressView("Asking Lightroom Classic's last report…")
                    }
                    let model = loader.model
                    if let result = model.result, !result.candidates.isEmpty { candidates(result) }
                    if model.canSearch { searchBox(model) }
                    statusBlock(model)
                    if let note = model.virtualCopyNote {
                        Text(note).font(.footnote).foregroundStyle(.secondary)
                    }
                    if !model.steps.isEmpty { stepsBlock(model) }
                    Text(model.freshnessLine).font(.caption).foregroundStyle(.secondary)
                    Text(FindInLightroomModel.searchHelp).font(.caption).foregroundStyle(.secondary)
                }
                .padding(16)
            }
            .navigationTitle("Find in Lightroom")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .confirmationAction) { Button("Done") { dismiss() } } }
            .task { await loader.load() }
            .onAppear { lightroomApp = LightroomAppLink.firstOpenable { UIApplication.shared.canOpenURL($0) } }
        }
    }

    private func searchBox(_ model: FindInLightroomModel) -> some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("Search Lightroom for").font(.footnote).foregroundStyle(.secondary)
            Text(model.queryText)
                .font(.title2.monospaced().weight(.semibold))
                .textSelection(.enabled)
            if let note = model.extensionNote {
                Text(note).font(.caption).foregroundStyle(.secondary)
            }
            if let line = model.captureLine {
                Text(line + (model.fileName.map { " · \($0)" } ?? ""))
                    .font(.subheadline).foregroundStyle(.secondary)
            }
            HStack(spacing: 12) {
                Button {
                    UIPasteboard.general.string = model.copyPayload
                    copied = true
                } label: {
                    Label(copied ? "Copied" : "Copy name", systemImage: copied ? "checkmark" : "doc.on.doc")
                }
                .buttonStyle(.borderedProminent)
                if let app = lightroomApp {      // only when the phone opens one of the schemes
                    Button {
                        openURL(app)
                    } label: {
                        Label("Open Lightroom", systemImage: "arrow.up.forward.app")
                    }
                    .buttonStyle(.bordered)
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(14)
        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 14))
    }

    private func statusBlock(_ model: FindInLightroomModel) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(model.title).font(.headline).accessibilityAddTraits(.isHeader)
            Text(model.explanation).font(.subheadline)
            if !model.facts.isEmpty {
                Text(model.facts.joined(separator: " · ")).font(.footnote).foregroundStyle(.secondary)
            }
        }
    }

    private func stepsBlock(_ model: FindInLightroomModel) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("What to do").font(.subheadline.weight(.semibold))
            ForEach(model.steps) { step in
                Text(step.text).font(.subheadline).frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    private func candidates(_ result: FindInLightroomResult) -> some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Which one is it?").font(.subheadline.weight(.semibold))
            ForEach(result.candidates) { candidate in
                Button {
                    Task { await loader.choose(candidate) }
                } label: {
                    Text(candidate.file + (candidate.captured.map { " · \($0.replacingOccurrences(of: "T", with: " "))" } ?? ""))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(.bordered)
            }
        }
    }
}
