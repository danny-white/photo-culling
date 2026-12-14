import BackgroundTasks
import CullingBayCore
import Foundation

/// Registers and schedules an opportunistic iOS `BGProcessingTask` so new Highlights photos can
/// sync to the on-device cache and Apple Photos album while the phone is plugged in on Wi-Fi.
/// Foreground auto-sync on app open remains the primary, immediate sync trigger.
@MainActor
enum HighlightsBackgroundSync {
    static let taskIdentifier = "co.dannywhite.cullingbay.highlights-sync"
    private static var registered = false

    static func register(services: AppServices) {
        guard !registered else { return }
        registered = true
        BGTaskScheduler.shared.register(forTaskWithIdentifier: taskIdentifier, using: nil) { task in
            guard let processingTask = task as? BGProcessingTask else {
                task.setTaskCompleted(success: false)
                return
            }
            Task { @MainActor in
                await handle(processingTask, services: services)
            }
        }
    }

    static func scheduleIfNeeded() {
        let request = BGProcessingTaskRequest(identifier: taskIdentifier)
        request.requiresNetworkConnectivity = true
        request.requiresExternalPower = false
        request.earliestBeginDate = Date(timeIntervalSinceNow: 60 * 30)
        try? BGTaskScheduler.shared.submit(request)
    }

    private static func handle(_ task: BGProcessingTask, services: AppServices) async {
        // Re-schedule the next window right away.
        scheduleIfNeeded()

        let work = Task { @MainActor in
            await services.highlights.syncAndWait()
            if HighlightsPreferences.autoSyncToPhotos, !services.highlights.photos.isEmpty {
                await services.highlightsPhotosSync.syncAndWait(
                    photos: services.highlights.photos, interactive: false)
            }
        }

        task.expirationHandler = {
            work.cancel()
        }

        await work.value
        task.setTaskCompleted(success: !work.isCancelled)
    }
}
