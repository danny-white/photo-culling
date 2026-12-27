import SwiftUI
import CullingBayCore

@MainActor
@Observable
final class ManagementViewModel {
    struct FeedbackBanner: Identifiable, Equatable {
        enum Kind: Equatable {
            case success
            case error
        }

        let id = UUID()
        let kind: Kind
        let title: String
        let message: String
    }

    struct PendingApproval: Identifiable, Equatable {
        let id = UUID()
        let actionID: ManagementActionID
        let count: Int
        let reason: String
    }

    private let client: any ManagementClientProtocol
    private var isRefreshing = false

    private(set) var snapshot: ManagementSnapshot?
    private(set) var isInitialLoading = false
    private(set) var lastUpdated: Date?
    private(set) var connectionError: ManagementError?
    private(set) var inFlightActionID: ManagementActionID?
    private(set) var isUpdatingAutoSync = false

    var feedbackBanner: FeedbackBanner?
    var pendingApproval: PendingApproval?
    var selectedAlert: ManagementAlert?

    init(client: any ManagementClientProtocol = ManagementClient()) {
        self.client = client
    }

    var isServiceOffline: Bool {
        connectionError != nil
    }

    var isBusy: Bool {
        inFlightActionID != nil || isUpdatingAutoSync
    }

    func refresh() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        if snapshot == nil {
            isInitialLoading = true
        }
        defer {
            isRefreshing = false
            isInitialLoading = false
        }

        do {
            let latest = try await client.fetchSnapshot()
            if let selectedAlert, !latest.alerts.contains(selectedAlert) { self.selectedAlert = nil }
            snapshot = latest
            connectionError = nil
            lastUpdated = Date()
        } catch is CancellationError {
            return
        } catch let error as ManagementError {
            selectedAlert = nil
            connectionError = error
        } catch {
            connectionError = .offline(error.localizedDescription)
        }
    }

    func pollWhileVisible() async {
        await refresh()

        while !Task.isCancelled {
            let hasActiveTasks = snapshot?.activeTasks.isEmpty == false
            let intervalSeconds: Double = hasActiveTasks ? 3 : 6
            try? await Task.sleep(for: .seconds(intervalSeconds))
            if Task.isCancelled { break }
            if !isUpdatingAutoSync {
                await refresh()
            }
        }
    }

    func triggerAction(_ actionID: ManagementActionID, approve: Int? = nil) async {
        guard !LaunchOptions.readOnly, !isBusy else { return }
        inFlightActionID = actionID
        feedbackBanner = nil
        defer { inFlightActionID = nil }

        do {
            let outcome = try await client.performAction(actionID, approve: approve)
            switch outcome {
            case .succeeded(let message):
                feedbackBanner = FeedbackBanner(
                    kind: .success,
                    title: actionID.displayTitle,
                    message: message ?? "Request accepted by Photo Workflow."
                )
                await refresh()
            case .requiresApproval(let count, let reason):
                pendingApproval = PendingApproval(
                    actionID: actionID,
                    count: count,
                    reason: reason
                )
            }
        } catch is CancellationError {
            return
        } catch {
            feedbackBanner = FeedbackBanner(
                kind: .error,
                title: "\(actionID.displayTitle) Failed",
                message: error.localizedDescription
            )
        }
    }

    func cancelPendingApproval() {
        pendingApproval = nil
    }

    func toggleAutoSyncPaused() async {
        guard !LaunchOptions.readOnly, let snapshot, snapshot.autoEnabled, !isBusy else { return }
        let nextPaused = !snapshot.autoPaused
        isUpdatingAutoSync = true
        feedbackBanner = nil
        defer { isUpdatingAutoSync = false }

        do {
            let outcome = try await client.setAutoSyncPaused(nextPaused)
            switch outcome {
            case .succeeded(let message):
                let title = nextPaused ? "Automatic Sync Paused" : "Automatic Sync Resumed"
                let fallback = nextPaused
                    ? "Automatic background sync has been paused."
                    : "Automatic background sync has resumed."
                feedbackBanner = FeedbackBanner(
                    kind: .success,
                    title: title,
                    message: message ?? fallback
                )
                await refresh()
            case .requiresApproval(_, let reason):
                feedbackBanner = FeedbackBanner(
                    kind: .error,
                    title: "Confirmation Required",
                    message: reason
                )
            }
        } catch is CancellationError {
            return
        } catch {
            feedbackBanner = FeedbackBanner(
                kind: .error,
                title: "Auto Sync Update Failed",
                message: error.localizedDescription
            )
        }
    }
}

// MARK: - ManagementView

public struct ManagementView: View {
    @State private var viewModel: ManagementViewModel

    public init(client: any ManagementClientProtocol = ManagementClient()) {
        _viewModel = State(initialValue: ManagementViewModel(client: client))
    }

    public var body: some View {
        List {
            if let error = viewModel.connectionError {
                offlineSection(error: error)
            } else if viewModel.snapshot?.macOnline == false {
                macOfflineSection
            }

            if let banner = viewModel.feedbackBanner {
                feedbackSection(banner: banner)
            }

            if let snapshot = viewModel.snapshot {
                if !snapshot.alerts.isEmpty && !viewModel.isServiceOffline { alertsSection(snapshot: snapshot) }
                statusSection(snapshot: snapshot)
                publishSection(snapshot: snapshot)
                if !snapshot.activeTasks.isEmpty { jobsSection(snapshot: snapshot) }
                manualOverridesSection(snapshot: snapshot)
                if snapshot.activeTasks.isEmpty { jobsSection(snapshot: snapshot) }
            } else if viewModel.isInitialLoading {
                Section {
                    HStack(spacing: 12) {
                        ProgressView()
                        Text("Connecting to Photo Workflow…")
                            .foregroundStyle(.secondary)
                    }
                    .padding(.vertical, 6)
                }
            }

            Section {
                WorkflowNotificationSettings()
            } header: {
                Text("Notifications")
            }
        }
        .listStyle(.insetGrouped)
        .navigationTitle("Management")
        .navigationBarTitleDisplayMode(.inline)
        .toolbar {
            ToolbarItem(placement: .topBarTrailing) {
                Button {
                    Task { await viewModel.refresh() }
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .disabled(viewModel.isInitialLoading)
                .accessibilityLabel("Refresh management status")
            }
        }
        .refreshable {
            await viewModel.refresh()
        }
        .task {
            await viewModel.pollWhileVisible()
        }
        .alert(
            approvalTitle,
            isPresented: approvalIsPresented,
            presenting: viewModel.pendingApproval
        ) { pending in
            Button("Cancel", role: .cancel) {
                viewModel.cancelPendingApproval()
            }
            Button("Confirm (\(pending.count))", role: .destructive) {
                Task { await viewModel.triggerAction(pending.actionID, approve: pending.count) }
            }
        } message: { pending in
            Text(pending.reason)
        }
        .sheet(item: $viewModel.selectedAlert) { alert in
            AlertDetailSheet(alert: alert)
        }
    }

    // MARK: - Approval Binding

    private var approvalIsPresented: Binding<Bool> {
        Binding(
            get: { viewModel.pendingApproval != nil },
            set: { isPresented in
                if !isPresented {
                    viewModel.cancelPendingApproval()
                }
            }
        )
    }

    private var approvalTitle: String {
        guard let pending = viewModel.pendingApproval else {
            return "Confirm Action"
        }
        return "Confirm \(pending.actionID.displayTitle)"
    }

    // MARK: - Sections

    private func offlineSection(error: ManagementError) -> some View {
        Section {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 10) {
                    Image(systemName: "wifi.slash")
                        .font(.title3)
                        .foregroundStyle(.red)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Photo Workflow Offline")
                            .font(.headline)
                        Text(error.localizedDescription)
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                    }
                }

                if viewModel.snapshot != nil {
                    Text("Showing last received status. Actions are paused until the connection returns.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                Button {
                    Task { await viewModel.refresh() }
                } label: {
                    Label("Retry Connection", systemImage: "arrow.clockwise")
                        .font(.subheadline.weight(.medium))
                }
                .buttonStyle(.bordered)
                .padding(.top, 2)
            }
            .padding(.vertical, 4)
        }
    }

    private var macOfflineSection: some View {
        Section {
            HStack(spacing: 10) {
                Image(systemName: "exclamationmark.triangle.fill")
                    .font(.title3)
                    .foregroundStyle(.orange)
                VStack(alignment: .leading, spacing: 2) {
                    Text("Mac Offline")
                        .font(.headline)
                    Text("Photo Workflow on the Mini PC is online, but your Mac is currently unreachable.")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }
            }
            .padding(.vertical, 4)
        }
    }

    private func feedbackSection(banner: ManagementViewModel.FeedbackBanner) -> some View {
        Section {
            HStack(alignment: .top, spacing: 10) {
                Image(systemName: banner.kind == .success ? "checkmark.circle.fill" : "xmark.octagon.fill")
                    .foregroundStyle(banner.kind == .success ? .green : .red)
                    .font(.title3)

                VStack(alignment: .leading, spacing: 2) {
                    Text(banner.title)
                        .font(.subheadline.weight(.semibold))
                    Text(banner.message)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                }

                Spacer(minLength: 8)

                Button {
                    viewModel.feedbackBanner = nil
                } label: {
                    Image(systemName: "xmark.circle.fill")
                        .foregroundStyle(.tertiary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel("Dismiss message")
            }
            .padding(.vertical, 2)
        }
    }

    private func statusSection(snapshot: ManagementSnapshot) -> some View {
        Section {
            LabeledContent("Mac") {
                HStack(spacing: 6) {
                    Circle()
                        .fill(snapshot.macOnline ? Color.green : Color.orange)
                        .frame(width: 8, height: 8)
                    Text(snapshot.macOnline ? "Online" : "Offline")
                        .foregroundStyle(snapshot.macOnline ? Color.primary : Color.orange)
                }
            }

            if snapshot.autoEnabled {
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Automatic Sync")
                        Text(snapshot.autoPaused ? "Paused" : "Enabled")
                            .font(.caption)
                            .foregroundStyle(snapshot.autoPaused ? .orange : .green)
                    }

                    Spacer()

                    Button {
                        Task { await viewModel.toggleAutoSyncPaused() }
                    } label: {
                        if viewModel.isUpdatingAutoSync {
                            ProgressView()
                        } else {
                            Text(snapshot.autoPaused ? "Resume" : "Pause")
                        }
                    }
                    .buttonStyle(.bordered)
                    .tint(snapshot.autoPaused ? .green : .orange)
                    .disabled(LaunchOptions.readOnly || !snapshot.macOnline || viewModel.isBusy || viewModel.isServiceOffline)
                }
            } else {
                LabeledContent("Automatic Sync") {
                    Text("Disabled")
                        .foregroundStyle(.secondary)
                }
            }
        } header: {
            Text("Workflow Status")
        } footer: {
            if let lastUpdated = viewModel.lastUpdated {
                Text("Updated \(lastUpdated.formatted(.relative(presentation: .named)))")
            }
        }
    }

    @ViewBuilder
    private func publishSection(snapshot: ManagementSnapshot) -> some View {
        if let publishAction = snapshot.publishAction {
            Section {
                actionRow(action: publishAction, isProminent: true)
            } header: {
                Text("Publish")
            } footer: {
                Text("Publish runs manually when you are ready to export Lightroom photos.")
            }
        }
    }

    private func manualOverridesSection(snapshot: ManagementSnapshot) -> some View {
        Section {
            if snapshot.manualOverrideActions.isEmpty {
                Text("No manual overrides reported by Photo Workflow.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(snapshot.manualOverrideActions) { action in
                    actionRow(action: action, isProminent: false)
                }
            }
        } header: {
            Text("Manual Overrides")
        } footer: {
            Text("The mini PC checks Taildrop and imports cards on insertion. Use these controls to retry or run a step now.")
        }
    }

    private func actionRow(action: ManagementAction, isProminent: Bool) -> some View {
        let isRunningThis = viewModel.inFlightActionID == action.id
        let isDisabled = LaunchOptions.readOnly || !action.enabled || viewModel.isBusy || viewModel.isServiceOffline

        return Button {
            Task { await viewModel.triggerAction(action.id) }
        } label: {
            HStack(spacing: 12) {
                Image(systemName: action.id.systemImage)
                    .font(isProminent ? .title3 : .body)
                    .foregroundStyle(isDisabled ? Color.secondary : (isProminent ? Color.accentColor : Color.primary))
                    .frame(width: 28)

                VStack(alignment: .leading, spacing: 3) {
                    HStack(spacing: 6) {
                        Text(action.id.displayTitle)
                            .font(isProminent ? .headline : .body)
                            .foregroundStyle(isDisabled ? .secondary : .primary)

                        if let hostBadge = action.id.hostBadge {
                            Text(hostBadge)
                                .font(.caption2.weight(.medium))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(Color.secondary.opacity(0.15), in: Capsule())
                                .foregroundStyle(.secondary)
                        }
                    }

                    if let reason = action.reason, !reason.isEmpty {
                        Text(reason)
                            .font(.caption)
                            .foregroundStyle(action.enabled ? Color.secondary : Color.orange)
                    } else {
                        Text(action.id.subtitle)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }

                Spacer(minLength: 8)

                if isRunningThis {
                    ProgressView()
                } else {
                    Text("Run")
                        .font(.subheadline.weight(.semibold))
                        .foregroundStyle(isDisabled ? Color.secondary : Color.accentColor)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(isDisabled)
    }

    private func jobsSection(snapshot: ManagementSnapshot) -> some View {
        Section {
            if snapshot.tasks.isEmpty {
                Text("No active or recent jobs.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(snapshot.activeTasks) { task in
                    TaskRow(task: task)
                }
                ForEach(snapshot.recentTasks) { task in
                    TaskRow(task: task)
                }
            }
        } header: {
            HStack {
                Text("Jobs")
                if !snapshot.activeTasks.isEmpty {
                    Text("(\(snapshot.activeTasks.count) running)")
                        .foregroundStyle(.secondary)
                }
            }
        }
    }

    private func alertsSection(snapshot: ManagementSnapshot) -> some View {
        Section {
            if snapshot.alerts.isEmpty {
                Label("No import alerts", systemImage: "checkmark.seal")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(snapshot.alerts) { alert in
                    Button {
                        viewModel.selectedAlert = alert
                    } label: {
                        HStack(alignment: .top, spacing: 10) {
                            Image(systemName: alert.title == "Safe to remove the card" ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                                .foregroundStyle(alert.title == "Safe to remove the card" ? Color.green : Color.orange)
                                .padding(.top, 2)

                            VStack(alignment: .leading, spacing: 3) {
                                HStack {
                                    Text(alert.title)
                                        .font(.subheadline.weight(.semibold))
                                        .foregroundStyle(.primary)
                                    Spacer()
                                    Text(alert.created, format: .relative(presentation: .named))
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                }

                                Text(alert.message)
                                    .font(.caption)
                                    .foregroundStyle(.secondary)
                                    .lineLimit(2)
                            }

                            Image(systemName: "chevron.right")
                                .font(.caption)
                                .foregroundStyle(.tertiary)
                                .padding(.top, 4)
                        }
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                }
            }
        } header: {
            HStack {
                Text("Import Alerts")
                if !snapshot.alerts.isEmpty {
                    Text("(\(snapshot.alerts.count))")
                        .foregroundStyle(.secondary)
                }
            }
        }
    }
}

// MARK: - Supporting Views

private struct TaskRow: View {
    let task: ManagementTask

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                if task.active {
                    ProgressView()
                        .controlSize(.small)
                } else {
                    Image(systemName: stateSymbol)
                        .foregroundStyle(stateColor)
                        .font(.subheadline)
                }

                Text(task.title)
                    .font(.subheadline.weight(.semibold))

                Spacer(minLength: 8)

                Text(task.source)
                    .font(.caption2.weight(.medium))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(sourceColor.opacity(0.14), in: Capsule())
                    .foregroundStyle(sourceColor)
            }

            HStack(alignment: .firstTextBaseline) {
                Text(task.state)
                    .font(.caption.weight(.medium))
                    .foregroundStyle(stateColor)

                if !task.detail.isEmpty {
                    Text("• \(task.detail)")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }

                Spacer(minLength: 8)

                Text(task.updated, format: .relative(presentation: .named))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            }

            if let progress = task.clampedProgress, task.active {
                ProgressView(value: progress)
                    .progressViewStyle(.linear)
            }
        }
        .padding(.vertical, 2)
    }

    private var sourceColor: Color {
        task.source.localizedCaseInsensitiveContains("manual") ? .blue : .secondary
    }

    private var stateColor: Color {
        let lower = task.state.lowercased()
        if task.active || lower.contains("running") || lower.contains("progress") {
            return .blue
        }
        if lower.contains("fail") || lower.contains("error") {
            return .red
        }
        if lower.contains("incomplete") || lower.contains("interrupt") || lower.contains("warn") || lower.contains("skip") || lower.contains("stall") {
            return .orange
        }
        if lower.contains("done") || lower.contains("complete") || lower.contains("success") || lower.contains("ok") {
            return .green
        }
        return .secondary
    }

    private var stateSymbol: String {
        let lower = task.state.lowercased()
        if lower.contains("fail") || lower.contains("error") {
            return "xmark.circle.fill"
        }
        if lower.contains("incomplete") || lower.contains("interrupt") || lower.contains("warn") || lower.contains("stall") {
            return "exclamationmark.circle.fill"
        }
        if lower.contains("done") || lower.contains("complete") || lower.contains("success") || lower.contains("ok") {
            return "checkmark.circle.fill"
        }
        return "clock"
    }
}

private struct AlertDetailSheet: View {
    @Environment(\.dismiss) private var dismiss
    let alert: ManagementAlert

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    HStack(spacing: 10) {
                        Image(systemName: alert.title == "Safe to remove the card" ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                            .font(.title2)
                            .foregroundStyle(alert.title == "Safe to remove the card" ? Color.green : Color.orange)
                        VStack(alignment: .leading, spacing: 2) {
                            Text(alert.title)
                                .font(.headline)
                            Text(alert.created.formatted(date: .abbreviated, time: .shortened))
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                    }

                    Divider()

                    Text(alert.message)
                        .font(.body)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding()
            }
            .navigationTitle("Import Alert")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        dismiss()
                    }
                }
            }
        }
    }
}
