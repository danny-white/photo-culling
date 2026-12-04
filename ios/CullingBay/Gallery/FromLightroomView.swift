import CullingBayCore
import SwiftUI

@MainActor
struct FromLightroomView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.scenePhase) private var scenePhase
    @State private var export: ExportLaunch?

    private var model: FromLightroomModel { services.fromLightroom }

    var body: some View {
        List {
            if services.link.isWorkingOffline {
                WorkingOfflineBar()
            } else if services.link.state == .unreachable {
                UnreachableBanner(hasSavedDays: false)
            } else if let error = model.loadError {
                Text(error).foregroundStyle(.secondary)
            }
            if let error = model.removeError {
                Text(error).foregroundStyle(.secondary)
            }
            if model.requests.isEmpty && model.isLoading {
                ProgressView("Loading…")
            } else if model.requests.isEmpty && model.loadError == nil && services.link.isOnline {
                Text("No Lightroom requests yet.").foregroundStyle(.secondary)
            }
            ForEach(model.requests) { request in
                Section {
                    requestContent(request)
                }
            }
        }
        .navigationTitle("From Lightroom")
        .navigationBarTitleDisplayMode(.inline)
        .task(id: scenePhase == .active ? services.link.recoveries : nil) {
            guard scenePhase == .active else { return }
            await model.refresh()
        }
        .refreshable {
            if services.link.state == .unreachable { await services.link.checkNow() }
            await model.refresh()
        }
        .sheet(item: $export) { launch in
            ExportSheet(launch: launch)
        }
    }

    @ViewBuilder
    private func requestContent(_ request: LightroomAutoRequest) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(request.state == .waiting ? "Waiting for Lightroom" : "Finished")
                .font(.headline)
            let count = request.count == 1 ? "1 photo" : "\(request.count) photos"
            Text(count + " · " + (request.doneAt ?? request.createdAt).formatted(date: .abbreviated, time: .shortened))
                .font(.footnote)
                .foregroundStyle(.secondary)
        }
        if request.state == .done {
            finishedContent(request)
        }
    }

    @ViewBuilder
    private func finishedContent(_ request: LightroomAutoRequest) -> some View {
        let items = model.exportItems(for: request)
        if !items.isEmpty {
            ScrollView(.horizontal) {
                LazyHStack(spacing: 6) {
                    ForEach(items) { item in
                        RemoteImage(url: item.url, maxPixel: 192)
                            .id(services.link.recoveries)
                            .frame(width: 64, height: 64)
                            .clipShape(RoundedRectangle(cornerRadius: 6))
                            .accessibilityLabel(item.filename)
                    }
                }
            }
            .scrollIndicators(.hidden)
        }
        ForEach(request.files) { file in
            if let reason = file.issue {
                Text("Photo \(file.photoID): \(reason)")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
        }
        if !items.isEmpty {
            Button("Save all to phone") { export = services.makeLightroomExport(request, action: .save) }
                .disabled(!services.link.isOnline || model.removingID == request.id)
            Button("Share") { export = services.makeLightroomExport(request, action: .share) }
                .disabled(!services.link.isOnline || model.removingID == request.id)
        }
        Button("Remove", role: .destructive) {
            Task { await model.remove(request.id) }
        }
        .disabled(!services.link.isOnline || model.removingID != nil)
    }
}
