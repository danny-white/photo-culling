import CullingBayCore
import SwiftUI

/// Identifies a panorama re-stitch sheet opened from `CullCardsView`.
struct PanoramaRenderTarget: Identifiable {
    let stack: Stack
    let pano: PanoramaReview

    var id: String { "\(stack.lead)-\(pano.revision)" }
}

/// Compact panorama bar under the photo card. Render-job polling state lives on `CullCardsView` so
/// hiding chrome never cancels an active render poll.
struct PanoramaActions: View {
    let session: CullSessionModel
    let stack: Stack
    let pano: PanoramaReview
    let jobState: String
    let retryStatus: Bool
    @Binding var fullCanvas: Bool
    let onEdit: () -> Void

    private var busy: Bool { jobState == "queued" || jobState == "running" }

    var body: some View {
        VStack(spacing: 4) {
            if hasMetaLine {
                HStack(spacing: 6) {
                    if let width = pano.width, let height = pano.height {
                        Text("\(pano.used ?? pano.included.count)/\(max(0, stack.frames.count - 1)) RAWs · \(width)×\(height)" +
                             (pano.full ? " · Full" : ""))
                            .font(.caption2.monospacedDigit())
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .minimumScaleFactor(0.8)
                    }
                    if pano.fallback {
                        Text("Backup")
                            .font(.caption2.weight(.bold))
                            .foregroundStyle(.yellow)
                    }
                    if let firstWeak = pano.weak.first,
                       let index = stack.frames.firstIndex(where: { $0.id == firstWeak }) {
                        Button {
                            session.openPicker(fromStart: false, initialFrameID: firstWeak)
                        } label: {
                            Text(pano.weak.count == 1 ? "Weak RAW \(index)" : "\(pano.weak.count) weak RAWs")
                                .font(.caption2.weight(.bold))
                                .foregroundStyle(.yellow)
                                .padding(.horizontal, 6)
                                .padding(.vertical, 2)
                                .background(Color.yellow.opacity(0.16), in: Capsule())
                        }
                        .buttonStyle(.plain)
                        .accessibilityHint("Weak alignment. Opens Sources at this frame.")
                    }
                }
                .padding(.horizontal, 12)
            }
            HStack(spacing: 6) {
                Button("Inspect") { session.openFocus() }
                if pano.safeCrop != nil {
                    Button(fullCanvas ? "Show crop" : "Full canvas") { fullCanvas.toggle() }
                }
                if pano.retry {
                    Button(jobState == "queued" ? "Queued" : jobState == "running" ? "Rendering…" : "Re-stitch") {
                        onEdit()
                    }
                    .disabled(busy)
                }
            }
            .font(.caption.weight(.semibold))
            .buttonStyle(.bordered)
            .controlSize(.small)
            if jobState == "failed" {
                Text("Render failed. Previous panorama kept.").font(.caption2).foregroundStyle(.yellow)
            } else if retryStatus {
                Text("Can’t check the render. Retrying…").font(.caption2).foregroundStyle(.secondary)
            }
        }
        .padding(.top, 4)
    }

    private var hasMetaLine: Bool {
        (pano.width != nil && pano.height != nil) || pano.fallback || !pano.weak.isEmpty
    }
}

struct PanoramaRenderSheet: View {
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
        .preferredColorScheme(.dark)
    }
}

/// Interactive panorama thumbnail with live visible-region box. Used both in portrait footer and
/// floating bottom-leading in landscape focus mode.
struct PanoramaMinimap: View {
    @Environment(AppServices.self) private var services
    @Environment(\.displayScale) private var displayScale
    let pano: PanoramaReview
    let id: Int
    let zoom: ViewerZoomModel
    var maxWidth: Double = 216
    var maxHeight: Double = 75

    private func inspect(_ point: Point) {
        guard let size = zoom.sourceSize else { return }
        zoom.show(center: point, scale: CullFocusModel.oneToOneScale(
            source: size, fit: zoom.fitSize, screenScale: Double(displayScale)))
    }

    var body: some View {
        let rect = zoom.visible
        let ratio = Double(pano.width ?? 3) / max(1, Double(pano.height ?? 1))
        GeometryReader { g in
            RemoteImage(url: services.client.imageURL(id: id, size: .thumb, pano: pano.revision), fit: true)
                .id("\(id)-\(pano.revision)")
                .overlay(alignment: .topLeading) {
                    Rectangle().strokeBorder(.white, lineWidth: 2)
                        .frame(width: g.size.width * rect.width, height: g.size.height * rect.height)
                        .offset(x: g.size.width * rect.x, y: g.size.height * rect.y)
                }
                .onTapGesture { location in
                    inspect(Point(x: location.x / g.size.width, y: location.y / g.size.height))
                }
        }
        .frame(width: min(maxWidth, maxHeight * ratio), height: min(maxHeight, maxWidth / ratio))
        .accessibilityLabel("Visible area in panorama")
    }
}

/// Panorama Fit / 1:1 / Seams / Next seam controls. Tapping "Next seam" enables seam lines
/// automatically and displays `"Seam X / N"`.
struct PanoramaActionPills: View {
    @Environment(\.displayScale) private var displayScale
    let pano: PanoramaReview
    let zoom: ViewerZoomModel
    @Binding var showSeams: Bool
    @Binding var seamIndex: Int
    var floating: Bool = false

    private func inspect(_ point: Point) {
        guard let size = zoom.sourceSize else { return }
        zoom.show(center: point, scale: CullFocusModel.oneToOneScale(
            source: size, fit: zoom.fitSize, screenScale: Double(displayScale)))
    }

    private func stepNextSeam() {
        guard !pano.seams.isEmpty else { return }
        showSeams = true
        seamIndex = (seamIndex + 1) % pano.seams.count
        let points = pano.seams[seamIndex].filter { $0.count == 2 }
        if let p = points.min(by: { abs($0[1] - 0.5) < abs($1[1] - 0.5) }) {
            inspect(Point(x: p[0], y: p[1]))
        }
    }

    var body: some View {
        HStack(spacing: 6) {
            pillButton("Fit") { zoom.reset() }
            pillButton("1:1") { inspect(zoom.center) }
            if !pano.seams.isEmpty {
                pillButton(showSeams ? "Hide seams" : "Seams", active: showSeams) { showSeams.toggle() }
                let seamLabel = seamIndex >= 0 ? "Seam \(seamIndex + 1) / \(pano.seams.count)" : "Next seam"
                pillButton(seamLabel, active: seamIndex >= 0 && showSeams) { stepNextSeam() }
                    .accessibilityLabel(
                        seamIndex >= 0
                            ? "Next seam, showing seam \(seamIndex + 1) of \(pano.seams.count)"
                            : "Next seam")
            } else if !floating {
                Text("No saved seams").font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder
    private func pillButton(_ title: String, active: Bool = false, action: @escaping () -> Void) -> some View {
        if floating {
            Button(action: action) {
                Text(title)
                    .font(.caption.weight(.bold))
                    .monospacedDigit()
                    .lineLimit(1)
                    .foregroundStyle(active ? Color.black : Color.white)
                    .padding(.horizontal, 10)
                    .frame(minHeight: 36)
                    .background(active ? Color.yellow : Color.black.opacity(0.72), in: Capsule())
                    .overlay(
                        Capsule().strokeBorder(
                            active ? Color.clear : Color.white.opacity(0.22), lineWidth: 1)
                    )
                    .contentShape(Capsule())
            }
            .buttonStyle(.plain)
        } else {
            Button(action: action) {
                Text(title)
                    .monospacedDigit()
                    .lineLimit(1)
            }
            .font(.caption.bold())
            .buttonStyle(.bordered)
            .tint(active ? .yellow : .accentColor)
            .frame(minHeight: 44)
        }
    }
}

struct PanoramaNavigator: View {
    let pano: PanoramaReview
    let id: Int
    let zoom: ViewerZoomModel
    @Binding var showSeams: Bool
    @Binding var seamIndex: Int

    var body: some View {
        VStack(spacing: 4) {
            PanoramaMinimap(pano: pano, id: id, zoom: zoom)
            PanoramaActionPills(pano: pano, zoom: zoom, showSeams: $showSeams, seamIndex: $seamIndex)
        }
    }
}
