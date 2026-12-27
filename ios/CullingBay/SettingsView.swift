import CullingBayCore
import SwiftUI

/// The settings sheet. Its switches apply at once, so the sheet has only Done. The server address
/// is its own screen (`ServerAddressView`) with its own Save, because saving it starts the app
/// over on another server.
@MainActor
struct SettingsView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @AppStorage(CullPreferences.showAFPoint) private var showAF = false
    @AppStorage(OfflinePreferences.enabled) private var offlineEnabled = false
    @AppStorage(OfflinePreferences.limitGB) private var offlineLimit = OfflinePreferences.defaultLimitGB
    @AppStorage(OfflinePreferences.crops) private var offlineCrops = true
    @AppStorage(HighlightsPreferences.autoSyncToPhotosKey) private var highlightsAutoSyncToPhotos = false

    var body: some View {
        @Bindable var notifications = WorkflowNotifications.shared
        NavigationStack {
            Form {
                Section {
                    Button { notifications.openManagement = true } label: {
                        Label("Management", systemImage: "slider.horizontal.3")
                    }
                }
                Section {
                    NavigationLink {
                        ServerAddressView(url: services.serverURL)
                    } label: {
                        LabeledContent("Server address", value: services.serverURL.absoluteString)
                    }
                    Text(services.importStatus.lastImportText)
                } footer: {
                    Text("The photo server on your PC, reached over Tailscale. The PC must be on and in Ubuntu.")
                }
                Section {
                    Toggle("Show the AF point", isOn: $showAF)
                } header: {
                    Text("Cull")
                } footer: {
                    Text("A yellow box where the camera focused, on the card, in the burst picker and in the 1:1 check. Changes at once.")
                }
                highlightsSection
                offlineSection
                if let version = AppVersion.label(info: Bundle.main.infoDictionary) {
                    Section {
                        LabeledContent("Version", value: version)
                    } footer: {
                        Text("The same number as on the builds page, /m/ios/ on the PC.")
                    }
                }
            }
            .navigationDestination(isPresented: $notifications.openManagement) { ManagementView() }
            // Offline settings apply at once, like the AF switch: each one syncs again, after a pause.
            .onChange(of: offlineEnabled) { services.offline.settingsChanged() }
            .onChange(of: offlineLimit) { services.offline.settingsChanged() }
            .onChange(of: offlineCrops) { services.offline.settingsChanged() }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
    }

    // MARK: Highlights

    @ViewBuilder
    private var highlightsSection: some View {
        let highlights = services.highlights
        let photosSync = services.highlightsPhotosSync
        Section {
            NavigationLink {
                HighlightsServerView()
            } label: {
                LabeledContent("TV gallery server", value: services.highlightsURL.absoluteString)
            }
            Text(highlightsStatus)
                .font(.footnote)
                .foregroundStyle(.secondary)
            Toggle("Auto-sync to Apple Photos (\(photosSync.albumName))", isOn: $highlightsAutoSyncToPhotos)
            if !photosSync.syncedPhotoIDs.isEmpty {
                Text("\(HighlightsFormat.photoCount(photosSync.syncedPhotoIDs.count)) synced to \"\(photosSync.albumName)\" at full resolution.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
            Button("Sync Highlights now") {
                services.syncHighlightsAndPhotos()
            }
            .disabled(services.link.isWorkingOffline)
            if highlights.totalBytes > 0 {
                Button("Clear Highlights cache", role: .destructive) {
                    highlights.clearCache()
                }
            }
        } header: {
            Text("Highlights")
        } footer: {
            Text("Caches your TV album on this phone automatically and can keep an Apple Photos album in sync at full resolution without iCloud.")
        }
    }

    private var highlightsStatus: String {
        let highlights = services.highlights
        switch highlights.syncState {
        case .checking:
            return "Checking TV album for updates…"
        case .downloading(let done, let total):
            return "Caching on iPhone… \(done) of \(total)"
        case .offline:
            return "Offline · \(HighlightsFormat.photoCount(highlights.cachedViewCount)) cached · \(HighlightsFormat.bytes(highlights.totalBytes))"
        case .failed(let message):
            return message
        case .idle:
            if highlights.photos.isEmpty {
                return "Not cached yet"
            }
            return "\(HighlightsFormat.photoCount(highlights.cachedViewCount)) of \(highlights.photos.count) cached · \(HighlightsFormat.bytes(highlights.totalBytes))"
        }
    }

    // MARK: Offline

    /// Keep days on the phone: the switch, how much, whether to keep the 1:1 crops, what is saved
    /// now, and the list to choose days from. Then Work offline, which the link keeps.
    @ViewBuilder
    private var offlineSection: some View {
        Section {
            Toggle("Keep days on this phone", isOn: $offlineEnabled)
            if offlineEnabled {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Up to \(OfflineFormat.limit(gigabytes: offlineLimit))")
                    Slider(value: $offlineLimit, in: OfflinePreferences.limitRange, step: 0.5)
                        .accessibilityLabel("Space for saved days")
                        .accessibilityValue(OfflineFormat.limit(gigabytes: offlineLimit))
                }
                Toggle("Include 1:1 focus crops", isOn: $offlineCrops)
                Text(offlineStatus)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                if let warning = services.offline.recoveryWarning {
                    Text(warning).font(.footnote).foregroundStyle(.secondary)
                }
                NavigationLink("Choose days") { OfflineDaysView() }
            }
            Toggle("Work offline", isOn: workOffline)
            Text("The app won't contact the PC at all. Saved days open from the phone, and your taps wait on the phone until you turn this off.")
                .font(.footnote)
                .foregroundStyle(.secondary)
        } header: {
            Text("Offline")
        } footer: {
            Text("Favorites get first choice after pinned days. Completed days are removed on sync. Offline decisions stay on your phone until they reach the PC.")
        }
    }

    /// On: nothing more goes to the PC and the downloads stop. Off: the PC is asked at once.
    private var workOffline: Binding<Bool> {
        let link = services.link
        return Binding(get: { link.isWorkingOffline }, set: { link.setWorkingOffline($0) })
    }

    private var offlineStatus: String {
        let offline = services.offline
        switch offline.state {
        case .off, .idle:
            return OfflineFormat.saved(days: offline.savedDays.count, bytes: offline.totalBytes)
        case .syncing(let title, let done, let total):
            return OfflineFormat.saving(title: title, done: done, total: total)
        case .offline:
            return services.link.isWorkingOffline
                ? "Working offline · showing saved days" : "Can't reach the PC · showing saved days"
        case .failed(let message):
            return message
        }
    }
}

/// The server address: edit it, check that it is a plausible URL and that the server answers, and
/// Save. Saving starts the app over on that server (`AppServices.setServer`) and goes back to the
/// settings. Going back without Save drops the edit.
@MainActor
private struct ServerAddressView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @State private var model: ServerSettingsModel
    @State private var pendingServer: URL?

    init(url: URL) {
        _model = State(initialValue: ServerSettingsModel(url: url))
    }

    var body: some View {
        Form {
            Section {
                TextField("http://100.82.57.4:8000", text: $model.text)
                    .keyboardType(.URL)
                    .textContentType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                Button("Use the default") { model.text = GalleryDefaults.serverURL.absoluteString }
            } footer: {
                Text("The photo server on your PC, reached over Tailscale. The PC must be on and in Ubuntu.")
            }
            Section {
                Button("Check connection") { Task { await model.check() } }
                    .disabled(model.validURL == nil || model.isChecking)
                if model.isChecking { ProgressView() }
                if !model.status.isEmpty { Text(model.status) }
            }
        }
        .navigationTitle("Server address")
        .navigationBarTitleDisplayMode(.inline)
        .alert("Taps still on this phone", isPresented: Binding(
            get: { pendingServer != nil },
            set: { if !$0 { pendingServer = nil } }
        ), presenting: pendingServer) { url in
            Button("Switch server") {
                services.setServer(url)
                dismiss()
            }
            Button("Cancel", role: .cancel) { }
        } message: { _ in
            Text("Waiting taps resume when you switch back. Any refused taps stay with this server for you to review.")
        }
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") {
                    guard let url = model.validURL else { return }
                    if url != services.serverURL,
                       services.cullQueue.pending > 0 || (services.cullQueue.failure?.taps ?? 0) > 0 {
                        pendingServer = url
                    } else {
                        services.setServer(url)
                        dismiss()
                    }
                }
                .disabled(model.validURL == nil)
            }
        }
    }
}

@MainActor
private struct HighlightsServerView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @State private var text: String = HighlightsPreferences.customURLString
    @State private var checking = false
    @State private var status = ""

    private var effectiveURL: URL {
        HighlightsConfig.normalizedURL(text) ?? HighlightsConfig.defaultURL(from: services.serverURL)
    }

    private var isValid: Bool {
        text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty || HighlightsConfig.normalizedURL(text) != nil
    }

    var body: some View {
        Form {
            Section {
                TextField(HighlightsConfig.defaultURL(from: services.serverURL).absoluteString, text: $text)
                    .keyboardType(.URL)
                    .textContentType(.URL)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                if !text.isEmpty {
                    Button("Use default (\(HighlightsConfig.defaultURL(from: services.serverURL).absoluteString))") {
                        text = ""
                    }
                }
            } footer: {
                Text("Leave blank to use port 8797 on your Culling Bay server. Set a custom address if the TV gallery moves to another host (such as the N100).")
            }
            Section {
                Button("Check connection") {
                    Task {
                        checking = true
                        status = ""
                        let client = HighlightsClient(baseURL: effectiveURL, transport: URLSessionTransport())
                        let ok = await client.checkHealth()
                        status = ok ? "Connected to \(effectiveURL.absoluteString)." : "Could not reach \(effectiveURL.absoluteString)."
                        checking = false
                    }
                }
                .disabled(!isValid || checking)
                if checking { ProgressView() }
                if !status.isEmpty { Text(status).font(.footnote) }
            }
        }
        .navigationTitle("TV gallery server")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") {
                    services.setHighlightsServer(text)
                    dismiss()
                }
                .disabled(!isValid)
            }
        }
    }
}
