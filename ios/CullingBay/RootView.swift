import SwiftUI

/// Four tabs in one app: Gallery and Cull (decision N15), Practice, and People.
struct RootView: View {
    private enum Tab {
        case gallery, cull, practice, people
    }

    @Environment(AppServices.self) private var services
    @Environment(\.scenePhase) private var scenePhase
    @State private var tab = LaunchOptions.startsOnPeople
        ? Tab.people : LaunchOptions.startsOnPractice
        ? Tab.practice : LaunchOptions.startsOnCull ? Tab.cull : Tab.gallery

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
        .sheet(isPresented: $services.showsSettings) {
            SettingsView()
        }
    }

    private var tabs: some View {
        TabView(selection: $tab) {
            GalleryTab()
                .id(services.generation)
                .tabItem { Label("Gallery", systemImage: "photo.on.rectangle") }
                .tag(Tab.gallery)
            CullTabView()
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
