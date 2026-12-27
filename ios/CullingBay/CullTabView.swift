import CullingBayCore
import SwiftUI
import UIKit

/// The Cull tab: the days list, and the day pushed from it. The state lives in `CullDaysModel`
/// and `CullSessionModel`; the views here bind to them (decision N15).
struct CullTabView: View {
    @Binding var linkedDay: String?
    @Environment(AppServices.self) private var services
    @Environment(\.scenePhase) private var scenePhase
    @State private var router = CullRouter()
    @State private var openedLaunchDay = false

    var body: some View {
        NavigationStack(path: $router.path) {
            CullDaysView()
                .navigationDestination(for: CullDayRoute.self) { route in
                    CullDayView(session: route.session)
                        // Swapping the open day for the next one is a new screen, so it loads.
                        .id(ObjectIdentifier(route.session))
                }
        }
        .environment(router)
        .task {
            // `-CBOpenDay`, for looking at a day in the simulator.
            guard !openedLaunchDay, let day = LaunchOptions.openDay else { return }
            openedLaunchDay = true
            router.open(day, services: services)
        }
        .onChange(of: linkedDay, initial: true) { _, day in
            guard let day else { return }
            linkedDay = nil
            router.dismissModalsToken += 1
            if let current = router.path.last?.session, current.dayID == day {
                current.dismissOverlaysForDeepLink()
                return
            }
            router.path.removeAll()
            // Allow presented sheets/modals on the previous screen to begin dismissing before pushing.
            Task { @MainActor in
                await Task.yield()
                router.open(day, services: services)
            }
        }
        .onAppear {
            updateScreenAwake()
            services.offline.setCropsPaused(router.isDayOpen)
        }
        .onDisappear { UIApplication.shared.isIdleTimerDisabled = false }
        .onChange(of: router.isDayOpen) {
            updateScreenAwake()
            // The saved days' 1:1 crops wait while a day is open, so its own 1:1 checks have the PC.
            services.offline.setCropsPaused(router.isDayOpen)
        }
        .onChange(of: scenePhase) { updateScreenAwake() }
    }

    /// The screen stays on while a day is open, so the phone does not lock between taps.
    private func updateScreenAwake() {
        UIApplication.shared.isIdleTimerDisabled = router.isDayOpen && scenePhase == .active
    }
}
