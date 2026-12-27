import CullingBayCore
import SwiftUI

/// Five tabs in one app: Gallery, Highlights (offline-cached TV album), Cull, Practice, and People.
struct RootView: View {
    private enum Tab {
        case gallery, highlights, cull, practice, people
    }

    @Environment(AppServices.self) private var services
    @Environment(\.scenePhase) private var scenePhase
    @State private var tab = LaunchOptions.startsOnHighlights
        ? Tab.highlights : LaunchOptions.startsOnPeople
        ? Tab.people : LaunchOptions.startsOnPractice
        ? Tab.practice : LaunchOptions.startsOnCull ? Tab.cull : Tab.gallery
    @AppStorage(WorkflowNotifications.enabledKey) private var alertsEnabled = false
    @State private var linkedCullDay: String?

    var body: some View {
        @Bindable var services = services
        let importStatus = services.importStatus
        let canMonitorImport = scenePhase == .active && services.link.isOnline
        VStack(spacing: 0) {
            // Reserve a row so the banner cannot cover the tabs' navigation bars.
            if let banner = importStatus.banner {
                Label(banner, systemImage: "square.and.arrow.down")
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 12)
                    .padding(.vertical, 5)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity)
                    .background(.thinMaterial)
            }
            tabs
        }
        .task(id: canMonitorImport ? ObjectIdentifier(importStatus) : nil) {
            if canMonitorImport { await importStatus.monitor() }
        }
        .task(id: scenePhase == .active && alertsEnabled) {
            if scenePhase == .active && alertsEnabled { await WorkflowNotifications.shared.monitor() }
        }
        .onChange(of: WorkflowNotifications.shared.openManagement, initial: true) { _, open in
            if open { services.showsSettings = true }
        }
        .sheet(isPresented: $services.showsSettings, onDismiss: {
            WorkflowNotifications.shared.openManagement = false
        }) {
            SettingsView()
        }
        .onOpenURL { url in
            guard let day = CullShootLink.dayID(from: url) else { return }
            services.showsSettings = false
            linkedCullDay = day
            tab = .cull
        }
    }

    private var tabs: some View {
        TabView(selection: $tab) {
            GalleryTab()
                .id(services.generation)
                .tabItem { Label("Gallery", systemImage: "photo.on.rectangle") }
                .tag(Tab.gallery)
            HighlightsTab()
                .id(services.generation)
                .tabItem { Label("Highlights", systemImage: "sparkles") }
                .tag(Tab.highlights)
            CullTabView(linkedDay: $linkedCullDay)
                .id(services.generation)
                .tabItem { Label("Cull", systemImage: "rectangle.stack") }
                .tag(Tab.cull)
            PracticeTab()
                .id(services.generation)
                .tabItem { Label("Practice", systemImage: "slider.horizontal.3") }
                .tag(Tab.practice)
            PeopleTab()
                .id(services.generation)
                .tabItem { Label("People", systemImage: "person.2") }
                .tag(Tab.people)
        }
    }
}
