import CullingBayCore
import SwiftUI

/// Rebuilding the staged DNG and choosing which RAWs to keep are independent.
struct PanoramaActions: View {
    @Environment(AppServices.self) private var services
    let session: CullSessionModel
    let stack: Stack
    let pano: PanoramaReview
    @Binding var fullCanvas: Bool
    @State private var editing = false
    @State private var job: String?
    @State private var retryStatus = false

    private var state: String { job ?? pano.job }
    private var busy: Bool { state == "queued" || state == "running" }

    var body: some View {
        VStack(spacing: 4) {
            if let width = pano.width, let height = pano.height {
                Text("\(pano.used ?? pano.included.count) of \(stack.frames.count - 1) RAWs · \(width) × \(height)" +
                     (pano.full ? " · Full resolution" : ""))
                    .font(.caption.monospacedDigit()).foregroundStyle(.secondary)
            }
            if !pano.weak.isEmpty || pano.fallback {
                HStack {
                    if pano.fallback { Text("Backup stitcher used") }
                    ForEach(pano.weak, id: \.self) { id in
                        if let index = stack.frames.firstIndex(where: { $0.id == id }) {
                            Button("Weak match · Check RAW \(index)") {
                                session.openPicker()
                                session.picker?.show(index)
                            }.frame(minHeight: 44)
                        }
                    }
                }
                .font(.caption.bold()).foregroundStyle(.yellow)
                .accessibilityHint("Weak alignment. Opens Sources at this frame.")
            }
            HStack {
                Button("Inspect") { session.openFocus() }
                if pano.safeCrop != nil {
                    Button(fullCanvas ? "Show crop" : "Full canvas") { fullCanvas.toggle() }
                }
                if pano.retry {
                    Button(state == "queued" ? "Queued" : state == "running" ? "Rendering…" : "Re-stitch") {
                        editing = true
                    }.disabled(busy)
                }
            }
            .font(.subheadline.weight(.medium))
            .buttonStyle(.bordered)
            .controlSize(.large)
            if state == "failed" {
                Text("Render failed. Previous panorama kept.").font(.caption).foregroundStyle(.yellow)
            } else if retryStatus {
                Text("Can’t check the render. Retrying…").font(.caption).foregroundStyle(.secondary)
            }
        }
        .sheet(isPresented: $editing) {
            PanoramaRenderSheet(stack: stack, pano: pano) { job = $0 }
        }
        .task(id: busy) {
            guard pano.retry else { return }
            if !busy {
                // The user may have browsed away or hidden the controls while a render ran.
                guard let next = try? await services.client.panoramaState(id: stack.lead),
                      !Task.isCancelled, session.screen == .cards else { return }
                if next == "done", pano.job != "done" { await session.refresh() }
                job = next
                return
            }
            while !Task.isCancelled {
                do {
                    try await Task.sleep(for: .seconds(8))
                    let next = try await services.client.panoramaState(id: stack.lead)
                    guard !Task.isCancelled else { return }
                    retryStatus = false
                    if next == "done" {
                        guard session.screen == .cards, session.currentStack?.lead == stack.lead else { continue }
                        await session.refresh()
                        if session.currentStack?.merged?.pano?.revision == pano.revision {
                            retryStatus = true
                            continue
                        }
                    }
                    job = next
                    if !busy { return }
                } catch {
                    if Task.isCancelled { return }
                    retryStatus = true
                }
            }
        }
    }
}

private struct PanoramaRenderSheet: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    let stack: Stack
    let pano: PanoramaReview
    let queued: (String) -> Void
    @State private var selected: Set<Int>
    @State private var full: Bool
    @State private var sending = false
    @State private var failed = false

    init(stack: Stack, pano: PanoramaReview, queued: @escaping (String) -> Void) {
        self.stack = stack
        self.pano = pano
        self.queued = queued
        _selected = State(initialValue: Set(pano.included))
        _full = State(initialValue: pano.full)
    }

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Toggle("Full resolution", isOn: $full)
                } footer: {
                    Text("Full resolution takes longer and makes a larger DNG. A successful render replaces the staged panorama. Source files and picks stay unchanged.")
                }
                Section("Select at least 3 overlapping RAWs") {
                    ForEach(Array(stack.frames.dropFirst())) { frame in
                        Button {
                            if !selected.insert(frame.id).inserted { selected.remove(frame.id) }
                        } label: {
                            HStack {
                                RemoteImage(url: services.client.imageURL(id: frame.id, size: .thumb), fit: true)
                                    .frame(width: 52, height: 48)
                                VStack(alignment: .leading) {
                                    Text(frame.file).foregroundStyle(.primary)
                                    if pano.weak.contains(frame.id) {
                                        Text("Weak match").font(.caption).foregroundStyle(.yellow)
                                    }
                                }
                                Spacer()
                                if selected.contains(frame.id) { Image(systemName: "checkmark") }
                            }
                        }
                        .accessibilityValue(selected.contains(frame.id) ? "Included" : "Excluded")
                    }
                }
                if failed { Text("Couldn’t confirm the render. Reopen the day to check.").foregroundStyle(.yellow) }
            }
            .disabled(sending)
            .navigationTitle("Re-stitch panorama")
            .navigationBarTitleDisplayMode(.inline)
            .interactiveDismissDisabled(sending)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) { Button("Cancel") { dismiss() }.disabled(sending) }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Queue render") {
                        sending = true
                        Task {
                            defer { sending = false }
                            do {
                                let state = try await services.client.renderPanorama(
                                    id: stack.lead, revision: pano.revision, included: selected.sorted(), full: full)
                                queued(state)
                                dismiss()
                            } catch { failed = true }
                        }
                    }.disabled(sending || selected.count < 3)
                }
            }
        }
    }
}

struct PanoramaNavigator: View {
    @Environment(AppServices.self) private var services
    @Environment(\.displayScale) private var displayScale
    let pano: PanoramaReview
    let id: Int
    let zoom: ViewerZoomModel
    @Binding var showSeams: Bool
    @State private var index = -1

    private func inspect(_ point: Point) {
        guard let size = zoom.sourceSize else { return }
        zoom.show(center: point, scale: CullFocusModel.oneToOneScale(
            source: size, fit: zoom.fitSize, screenScale: Double(displayScale)))
    }

    var body: some View {
        VStack(spacing: 4) {
            let rect = zoom.visible
            let ratio = Double(pano.width ?? 3) / max(1, Double(pano.height ?? 1))
            GeometryReader { g in
                RemoteImage(url: services.client.imageURL(id: id, size: .thumb, pano: pano.revision), fit: true)
                    .overlay(alignment: .topLeading) {
                        Rectangle().strokeBorder(.white, lineWidth: 2)
                            .frame(width: g.size.width * rect.width, height: g.size.height * rect.height)
                            .offset(x: g.size.width * rect.x, y: g.size.height * rect.y)
                    }
                    .onTapGesture { location in
                        inspect(Point(x: location.x / g.size.width, y: location.y / g.size.height))
                    }
            }
            .frame(width: min(216, 75 * ratio), height: min(75, 216 / ratio))
            .accessibilityLabel("Visible area in panorama")
            HStack {
                Button("Fit") { zoom.reset() }
                Button("1:1") { inspect(zoom.center) }
                if !pano.seams.isEmpty {
                    Button(showSeams ? "Hide seams" : "Seams") { showSeams.toggle() }
                    Button("Next seam") {
                        index = (index + 1) % pano.seams.count
                        let points = pano.seams[index].filter { $0.count == 2 }
                        if let p = points.min(by: { abs($0[1] - 0.5) < abs($1[1] - 0.5) }) {
                            inspect(Point(x: p[0], y: p[1]))
                        }
                    }
                } else {
                    Text("No saved seams").foregroundStyle(.secondary)
                }
            }
            .font(.caption.bold()).buttonStyle(.bordered).frame(minHeight: 44)
        }
    }
}
