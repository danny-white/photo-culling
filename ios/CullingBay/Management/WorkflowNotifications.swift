import BackgroundTasks
import CullingBayCore
import SwiftUI
import UserNotifications

/// SideStore builds can post local alerts. While suspended, iOS chooses the refresh time.
@MainActor
@Observable
final class WorkflowNotifications: NSObject, UNUserNotificationCenterDelegate {
    static let shared = WorkflowNotifications()
    static let identifier = "co.dannywhite.cullingbay.workflow-refresh"
    static let enabledKey = "workflowAlertsEnabled"
    private let seenKey = "workflowAlertIDs"
    private let center = UNUserNotificationCenter.current()
    private var fetching = false
    var openManagement = UserDefaults.standard.string(forKey: "CBStartTab") == "management"

    func register() {
        center.delegate = self
        BGTaskScheduler.shared.register(forTaskWithIdentifier: Self.identifier, using: .main) { task in
            Task { @MainActor in
                Self.shared.schedule()
                let work = Task { await Self.shared.refresh() }
                task.expirationHandler = { work.cancel() }
                let success = await work.value
                task.setTaskCompleted(success: success && !work.isCancelled)
            }
        }
    }

    func schedule() {
        guard UserDefaults.standard.bool(forKey: Self.enabledKey) else { return }
        let request = BGAppRefreshTaskRequest(identifier: Self.identifier)
        request.earliestBeginDate = Date(timeIntervalSinceNow: 15 * 60)
        try? BGTaskScheduler.shared.submit(request)
    }

    func monitor() async {
        while !Task.isCancelled {
            let success = await refresh()
            try? await Task.sleep(for: .seconds(success ? 10 : 45))
        }
    }

    private struct Inbox: Decodable { let alerts: [ManagementAlert] }

    private func refresh() async -> Bool {
        guard !fetching, UserDefaults.standard.bool(forKey: Self.enabledKey) else { return false }
        fetching = true
        defer { fetching = false }
        do {
            let url = ManagementClient.defaultBaseURL.appending(path: "api/intake-alerts")
            let (data, response) = try await URLSession.shared.data(for:
                URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 8))
            guard (response as? HTTPURLResponse)?.statusCode == 200 else { return false }
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            let inbox = try decoder.decode(Inbox.self, from: data)
            var seen = UserDefaults.standard.stringArray(forKey: seenKey) ?? []
            for alert in inbox.alerts.reversed() where !seen.contains(alert.id) {
                guard !Task.isCancelled, UserDefaults.standard.bool(forKey: Self.enabledKey) else { return false }
                guard alert.created.timeIntervalSinceNow > -3600 else { continue }
                let content = UNMutableNotificationContent()
                content.title = alert.title
                content.body = alert.message
                content.threadIdentifier = "photo-import"
                content.sound = .default
                try await center.add(UNNotificationRequest(identifier: alert.id, content: content, trigger: nil))
                seen.append(alert.id)
                UserDefaults.standard.set(Array(seen.suffix(100)), forKey: seenKey)
            }
            return true
        } catch { return false }
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
        willPresent notification: UNNotification) async -> UNNotificationPresentationOptions {
        [.banner, .list, .sound]
    }

    nonisolated func userNotificationCenter(_ center: UNUserNotificationCenter,
        didReceive response: UNNotificationResponse) async {
        if response.notification.request.content.threadIdentifier == "photo-import" {
            await MainActor.run { self.openManagement = true }
        }
    }
}

struct WorkflowNotificationSettings: View {
    @AppStorage(WorkflowNotifications.enabledKey) private var enabled = false
    @State private var denied = false

    var body: some View {
        Toggle("Card and import alerts", isOn: Binding(get: { enabled }, set: { desired in
            if !desired {
                enabled = false
                BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: WorkflowNotifications.identifier)
                return
            }
            Task {
                enabled = (try? await UNUserNotificationCenter.current()
                    .requestAuthorization(options: [.alert, .sound])) == true
                denied = !enabled
                if enabled { WorkflowNotifications.shared.schedule() }
            }
        }))
        .task {
            denied = await UNUserNotificationCenter.current().notificationSettings().authorizationStatus == .denied
            if denied { enabled = false }
        }
        if denied {
            Button("Allow notifications in Settings") {
                if let url = URL(string: UIApplication.openSettingsURLString) { UIApplication.shared.open(url) }
            }
        }
        Text("Checks every 10 seconds while open. Background alerts may arrive late. Check Management before pulling a card.")
            .font(.footnote).foregroundStyle(.secondary)
    }
}
