import CullingBayCore
import SwiftUI
import UIKit

/// The 1:1 focus check (`vFocus` in `app.js`): the frame at the camera's AF point, or where you
/// tapped, one source pixel to a device pixel, to pan around. Opened from a card it has Reject and
/// Keep (Keep this on a burst); opened from the burst picker it steps between the burst's frames, ticks
/// the one on screen, and with Linked on every frame is shown at the same spot and zoom. The state is `CullFocusModel`; the page is
/// `CullFocusPage`. The zoom is the Gallery viewer's (`ViewerZoomModel`, tiles from `/m/api/crop`).
struct CullFocusView: View {
    @Environment(AppServices.self) private var services
    let session: CullSessionModel
    let focus: CullFocusModel
    /// The current page's zoom. A new one for each frame, so a page starts from fit, and the one
    /// being left can still be read for linked zoom as it steps.
    @State private var zoom = ViewerZoomModel()
    @State private var showSeams = false
    @State private var seamIndex = -1
    private var pano: PanoramaReview? {
        guard let merged = session.currentStack?.merged, focus.frame.id == merged.id else { return nil }
        return merged.pano
    }
    /// Whether the page has put itself at its start yet, so there is a zoom worth carrying.
    @State private var placed = false
    /// Frames to step on by itself once the first page is in place: `-CBFocusStep`.
    @State private var launchSteps = LaunchOptions.focusSteps
    /// Exposure shift in stops for 1:1 RAW highlight/shadow inspection (`-2`, `0`, `+2.5`).
    @State private var evShift: Double
    /// Dedicated Hold Base press-and-hold state so 1-finger 1:1 panning never misfires compare.
    @GestureState private var isHoldingBaseGesture = false
    @State private var toggleCompareForAccessibility = false

    private var isHoldingCompare: Bool { isHoldingBaseGesture || toggleCompareForAccessibility }

    init(session: CullSessionModel, focus: CullFocusModel) {
        self.session = session
        self.focus = focus
        _evShift = State(initialValue: focus.initialShift)
    }

    var body: some View {
        GeometryReader { geometry in
            let isLandscapePano = pano != nil && geometry.size.width > geometry.size.height
            ZStack {
                VStack(spacing: 0) {
                    if !isLandscapePano {
                        CullDayHeader(title: focus.title, backTitle: "Back", onBack: { session.closeFocus() }) {
                            Text(pano == nil ? focus.subtitle : "Panorama · Drag to pan, pinch to zoom")
                                .lineLimit(2)
                                .multilineTextAlignment(.center)
                        }
                        CullOfflineBanner(queue: session.queue)
                        if let mark = focus.mark {
                            markLine(mark)
                        }
                    }
                    CullFocusPage(
                        focus: focus, frame: focus.frame, zoom: zoom, placed: $placed,
                        pano: pano, showSeams: showSeams,
                        evShift: evShift, compareBaseID: focus.compareBaseID,
                        isHoldingCompare: isHoldingCompare,
                        viewURL: services.client.imageURL(id: focus.frame.id, size: .view, hdr: focus.isMergedHDR ? focus.inspection?.key : nil, pano: pano?.revision),
                        thumbURL: services.client.imageURL(id: focus.frame.id, size: .thumb, pano: pano?.revision),
                        onStep: step, onClose: { session.closeFocus() }
                    )
                    .id(focus.frame.id)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    if !isLandscapePano {
                        if let pano {
                            PanoramaNavigator(
                                pano: pano, id: focus.frame.id, zoom: zoom,
                                showSeams: $showSeams, seamIndex: $seamIndex)
                            if focus.returnScreen != .picker, let note = session.panoramaNote {
                                Text(note).font(.caption).foregroundStyle(.secondary)
                            }
                        }
                        Text(focus.isMergedHDR
                            ? "Hold Base to compare · Double-tap to go back."
                            : "Double-tap the photo to go back.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .padding(.vertical, 6)
                        controls
                    }
                }
                if isLandscapePano, let pano {
                    landscapePanoOverlays(pano: pano)
                }
            }
            .frame(width: geometry.size.width, height: geometry.size.height)
            .background(Color.black.ignoresSafeArea())
        }
        .onChange(of: isHoldingBaseGesture) { _, holding in
            UIImpactFeedbackGenerator(style: holding ? .light : .soft).impactOccurred()
        }
        .onChange(of: placed) { _, isPlaced in
            if isPlaced, launchSteps > 0, focus.canStep {
                launchSteps -= 1
                step(1)
            }
        }
    }

    /// Floating chrome for landscape panorama focus so the panorama fills the viewport edge-to-edge
    /// instead of being crushed by stacked portrait controls.
    private func landscapePanoOverlays(pano: PanoramaReview) -> some View {
        ZStack {
            VStack(spacing: 4) {
                HStack(spacing: 8) {
                    Button { session.closeFocus() } label: {
                        HStack(spacing: 4) {
                            Image(systemName: "chevron.left").font(.caption.weight(.bold))
                            Text("Back").font(.caption.weight(.semibold))
                        }
                        .foregroundStyle(.white)
                        .padding(.horizontal, 12)
                        .frame(minHeight: 38)
                        .background(Color.black.opacity(0.72), in: Capsule())
                        .overlay(Capsule().strokeBorder(Color.white.opacity(0.2), lineWidth: 1))
                        .contentShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    if let mark = focus.mark {
                        CullMarkPill(mark: mark)
                    }
                    Spacer(minLength: 0)
                    if focus.canStep {
                        compactStepPills
                    }
                    if focus.returnScreen != .picker {
                        compactDecidePills
                    } else {
                        tickPill
                    }
                }
                CullOfflineBanner(queue: session.queue)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            .padding(.horizontal, 12)
            .padding(.top, 8)

            PanoramaMinimap(pano: pano, id: focus.frame.id, zoom: zoom, maxWidth: 168, maxHeight: 52)
                .padding(5)
                .background(Color.black.opacity(0.72), in: RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.white.opacity(0.2), lineWidth: 1))
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomLeading)
                .padding(.leading, 12)
                .padding(.bottom, 8)

            PanoramaActionPills(
                pano: pano, zoom: zoom, showSeams: $showSeams, seamIndex: $seamIndex, floating: true)
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomTrailing)
                .padding(.trailing, 12)
                .padding(.bottom, 8)
        }
        .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
    }

    private var compactStepPills: some View {
        HStack(spacing: 4) {
            Button { step(-1) } label: {
                Image(systemName: "chevron.left").frame(width: 34, height: 38)
            }
            .disabled(focus.index == 0)
            Text(focus.counter)
                .font(.caption.monospaced().weight(.semibold))
            Button { step(1) } label: {
                Image(systemName: "chevron.right").frame(width: 34, height: 38)
            }
            .disabled(focus.index == focus.frames.count - 1)
        }
        .buttonStyle(.plain)
        .foregroundStyle(.white)
        .padding(.horizontal, 6)
        .background(Color.black.opacity(0.72), in: Capsule())
        .overlay(Capsule().strokeBorder(Color.white.opacity(0.2), lineWidth: 1))
    }

    /// Opened from the picker: ticks the frame on screen, as the tick on its thumbnail does.
    private var tickPill: some View {
        let on = session.focusIsTicked
        return Button { session.tickFromFocus() } label: {
            Label(on ? "Ticked" : "Tick to keep", systemImage: on ? "checkmark.circle.fill" : "checkmark.circle")
                .font(.caption.weight(.bold))
                .foregroundStyle(on ? Color.black : Color.green)
                .padding(.horizontal, 12)
                .frame(minHeight: 38)
                .background(on ? Color.green : Color.black.opacity(0.72), in: Capsule())
                .overlay(Capsule().strokeBorder(Color.green.opacity(0.7), lineWidth: 1.2))
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(on ? .isSelected : [])
        .accessibilityHint(on ? "Unticks this frame" : "Ticks this frame to keep it")
    }

    private var compactDecidePills: some View {
        let card = session.card
        let rejectOn = card?.pressed.reject == true
        let isBurst = card?.isBurst == true
        let keepOn = card?.pressed.keep == true
        return HStack(spacing: 6) {
            Button { session.rejectFromFocus() } label: {
                Label(rejectOn ? "Rejected" : "Reject", systemImage: rejectOn ? "checkmark.circle.fill" : "xmark")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(rejectOn ? Color.white : Color.red)
                    .padding(.horizontal, 12)
                    .frame(minHeight: 38)
                    .background(rejectOn ? Color.red : Color.black.opacity(0.72), in: Capsule())
                    .overlay(Capsule().strokeBorder(Color.red.opacity(0.7), lineWidth: 1.2))
            }
            .buttonStyle(.plain)
            .accessibilityAddTraits(rejectOn ? .isSelected : [])
            Button { session.keepFromFocus() } label: {
                Label(
                    isBurst ? (keepOn ? "Kept" : "Keep this") : (keepOn ? "Kept" : "Keep"),
                    systemImage: keepOn ? "checkmark.circle.fill" : "checkmark")
                    .font(.caption.weight(.bold))
                    .foregroundStyle(keepOn ? Color.black : Color.green)
                    .padding(.horizontal, 12)
                    .frame(minHeight: 38)
                    .background(keepOn ? Color.green : Color.black.opacity(0.72), in: Capsule())
                    .overlay(Capsule().strokeBorder(Color.green.opacity(0.7), lineWidth: 1.2))
            }
            .buttonStyle(.plain)
            .accessibilityAddTraits(keepOn ? .isSelected : [])
        }
    }

    // MARK: Words

    /// `✓ Kept ★★`, `✕ Rejected`: what the frame is marked as.
    private func markLine(_ mark: FrameMark) -> some View {
        let stars = mark.stars > 0 ? " " + CullFormat.starText(mark.stars) : ""
        return Text((mark.verdict == .reject ? "✕ " : "✓ ") + mark.text + stars)
            .font(.caption.weight(.bold))
            .foregroundStyle(CullStyle.color(mark.verdict))
            .padding(.bottom, 6)
    }

    // MARK: Controls

    @ViewBuilder
    private var controls: some View {
        VStack(spacing: 8) {
            if focus.isMergedHDR { evShiftBar }
            if focus.canStep { stepRow }
            if focus.returnScreen != .picker { decideRow } else { tickRow }
        }
        .padding(.horizontal, 14)
        .padding(.bottom, 8)
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
    }

    private var evShiftBar: some View {
        let choices: [(label: String, ev: Double, tint: Color)] = [
            ("−2 EV", -2.0, Color.orange),
            ("0 EV", 0.0, Color.white),
            ("+2.5 EV", 2.5, Color.cyan),
        ]
        return HStack(spacing: 6) {
            ForEach(choices, id: \.ev) { choice in
                let active = abs(evShift - choice.ev) < 0.05
                Button {
                    evShift = choice.ev
                } label: {
                    Text(choice.label)
                        .font(.caption.weight(.bold))
                        .monospacedDigit()
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                        .foregroundStyle(active ? Color.black : choice.tint.opacity(0.9))
                        .frame(maxWidth: .infinity)
                        .frame(minHeight: 44)
                        .background(
                            active ? choice.tint : Color.white.opacity(0.10),
                            in: Capsule()
                        )
                        .overlay(
                            Capsule().strokeBorder(
                                active ? Color.clear : choice.tint.opacity(0.35),
                                lineWidth: 1
                            )
                        )
                        .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(active ? .isSelected : [])
                .accessibilityLabel("Inspect at \(choice.label)")
            }
            holdBaseControl
        }
    }

    private var holdBaseControl: some View {
        Text("Hold Base")
            .font(.caption.weight(.bold))
            .lineLimit(1)
            .minimumScaleFactor(0.8)
            .foregroundStyle(isHoldingCompare ? Color.black : Color.yellow)
            .padding(.horizontal, 12)
            .frame(minHeight: 44)
            .background(
                isHoldingCompare ? Color.yellow : Color.yellow.opacity(0.14),
                in: Capsule()
            )
            .overlay(
                Capsule().strokeBorder(
                    isHoldingCompare ? Color.clear : Color.yellow.opacity(0.55),
                    lineWidth: 1
                )
            )
            .contentShape(Capsule())
            .gesture(
                DragGesture(minimumDistance: 0)
                    .updating($isHoldingBaseGesture) { _, state, _ in
                        state = true
                    }
            )
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Hold Base")
            .accessibilityValue(isHoldingCompare ? "Showing 0 EV base" : "Showing HDR")
            .accessibilityHint("Press and hold to compare with the 0 EV base photo")
            .accessibilityAddTraits(.isButton)
            .accessibilityAction { toggleCompareForAccessibility.toggle() }
    }

    /// Back and forward through the burst, and the Linked switch.
    private var stepRow: some View {
        HStack(spacing: 10) {
            Button { step(-1) } label: { Image(systemName: "chevron.left").frame(width: 44, height: 44) }
                .disabled(focus.index == 0)
                .accessibilityLabel("Previous frame")
            Text(focus.counter)
                .font(.system(.subheadline, design: .monospaced))
                .frame(minWidth: 44)
                .accessibilityLabel("Frame \(focus.index + 1) of \(focus.frames.count)")
            Button { step(1) } label: { Image(systemName: "chevron.right").frame(width: 44, height: 44) }
                .disabled(focus.index == focus.frames.count - 1)
                .accessibilityLabel("Next frame")
            Spacer(minLength: 0)
            linkedToggle
        }
        .buttonStyle(.plain)
        .font(.body.weight(.semibold))
        .foregroundStyle(Color.accentColor)
    }

    /// With it on, stepping to another frame keeps the same spot and zoom, to compare them.
    private var linkedToggle: some View {
        Button { focus.setLinked(!focus.linked) } label: {
            Label("Linked", systemImage: "link")
                .font(.subheadline.weight(.bold))
                .foregroundStyle(focus.linked ? Color.black : Color.accentColor)
                .padding(.horizontal, 14)
                .frame(minHeight: 44)
                .background(focus.linked ? Color.accentColor : Color.clear, in: Capsule())
                .overlay(Capsule().strokeBorder(Color.accentColor, lineWidth: 1.5))
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(focus.linked ? .isSelected : [])
        .accessibilityHint("Keeps the same spot and zoom when you go to another frame")
    }

    private var decideRow: some View {
        let card = session.card
        let rejectOn = card?.pressed.reject == true
        let isBurst = card?.isBurst == true
        let keepOn = card?.pressed.keep == true
        let rejectTitle = rejectOn ? "Rejected" : session.focusRejectLabel
        let keepTitle = keepOn ? "Kept" : isBurst ? "Keep this" : "Keep"
        return HStack(spacing: 8) {
            focusDecisionButton(
                title: rejectTitle,
                systemImage: rejectOn ? "checkmark.circle.fill" : "xmark",
                tint: .red,
                isOn: rejectOn,
                hint: rejectOn ? "Untags this stack" : "Rejects this stack"
            ) {
                session.rejectFromFocus()
            }
            focusDecisionButton(
                title: keepTitle,
                systemImage: keepOn ? "checkmark.circle.fill" : "checkmark",
                tint: .green,
                isOn: keepOn,
                hint: keepOn ? "Untags this photo"
                    : (isBurst ? "Keeps this frame and rejects the others" : "Keeps this photo")
            ) {
                session.keepFromFocus()
            }
        }
    }

    /// Opened from the picker, where nothing is decided yet: ticks or unticks the frame on screen.
    /// The picker is behind this screen and shows the same ticks on Back.
    private var tickRow: some View {
        let on = session.focusIsTicked
        return focusDecisionButton(
            title: on ? "Ticked · tap to untick" : "Tick to keep",
            systemImage: on ? "checkmark.circle.fill" : "checkmark.circle",
            tint: .green, isOn: on,
            hint: on ? "Unticks this frame" : "Ticks this frame to keep it"
        ) {
            session.tickFromFocus()
        }
    }

    private func focusDecisionButton(
        title: String, systemImage: String, tint: Color, isOn: Bool, hint: String,
        action: @escaping () -> Void
    ) -> some View {
        let shape = RoundedRectangle(cornerRadius: 14)
        return Button(action: action) {
            HStack(spacing: 6) {
                Image(systemName: systemImage)
                    .font(.subheadline.weight(.bold))
                Text(title)
                    .font(.subheadline.weight(.semibold))
                    .lineLimit(1)
                    .minimumScaleFactor(0.8)
            }
            .foregroundStyle(tint)
            .frame(maxWidth: .infinity, minHeight: 50)
            .padding(.horizontal, 10)
            .background(isOn ? tint.opacity(0.24) : CullStyle.panel, in: shape)
            .overlay {
                if isOn { shape.strokeBorder(tint, lineWidth: 1.5) }
            }
            .contentShape(shape)
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(isOn ? .isSelected : [])
        .accessibilityHint(hint)
    }

    // MARK: Stepping

    /// Moves to another frame of the burst. The page being left says where it is looking and how
    /// far it is zoomed, for Linked to carry to the next one.
    private func step(_ delta: Int) {
        let state = placed ? CullZoomState(center: zoom.center, scale: zoom.scale, fit: zoom.fitSize) : nil
        let viewport = zoom.viewport
        guard focus.step(delta, from: state) else { return }
        let next = ViewerZoomModel()
        next.resize(viewport)
        zoom = next
        placed = false
        evShift = 0
        toggleCompareForAccessibility = false
        seamIndex = -1
    }
}

/// One frame at 1:1: the 1616 px picture as a base, zoomed to the start point, with full-resolution
/// tiles over it from `/m/api/crop`, as in the Gallery's viewer. The tiles go through the app's crop
/// gate, a couple at a time and nearest the middle first, and are let go when they leave the screen.
@MainActor
private struct CullFocusPage: View {
    private struct TileTaskID: Equatable {
        let level: TilePlan.Level
        let evShift: Double
    }

    @Environment(AppServices.self) private var services
    @Environment(\.displayScale) private var displayScale
    let focus: CullFocusModel
    let frame: Frame
    let zoom: ViewerZoomModel
    let pano: PanoramaReview?
    let showSeams: Bool
    @Binding var placed: Bool
    let evShift: Double
    let compareBaseID: Int?
    let isHoldingCompare: Bool
    let onStep: (Int) -> Void
    let onClose: () -> Void
    @AppStorage(CullPreferences.showAFPoint) private var showAF = false

    private let viewURL: URL
    private let thumbURL: URL
    @State private var thumb: UIImage?
    @State private var sharp: UIImage?
    @State private var comparisonFailed = false
    @State private var hdrFit: UIImage?
    @State private var baseFit: UIImage?
    @State private var fitShift: Double?
    @State private var tiles: [String: UIImage] = [:]
    @State private var compareTiles: [String: UIImage] = [:]
    @State private var haveImage = false
    @State private var failure: String?
    /// The 1:1 crop the phone saved at the AF point, shown when the PC cannot make one now.
    @State private var savedCrop: UIImage?
    @State private var isDragging = false

    init(
        focus: CullFocusModel, frame: Frame, zoom: ViewerZoomModel, placed: Binding<Bool>,
        pano: PanoramaReview?, showSeams: Bool, evShift: Double, compareBaseID: Int?,
        isHoldingCompare: Bool,
        viewURL: URL, thumbURL: URL, onStep: @escaping (Int) -> Void, onClose: @escaping () -> Void
    ) {
        self.focus = focus
        self.frame = frame
        self.zoom = zoom
        self.pano = pano
        self.showSeams = showSeams
        _placed = placed
        self.evShift = evShift
        self.compareBaseID = compareBaseID
        self.isHoldingCompare = isHoldingCompare
        self.viewURL = viewURL
        self.thumbURL = thumbURL
        self.onStep = onStep
        self.onClose = onClose
        _sharp = State(initialValue: DecodedImageCache.shared.image(for: viewURL, maxPixel: ImagePixels.view))
        _thumb = State(initialValue: DecodedImageCache.shared.image(for: thumbURL, maxPixel: ImagePixels.thumb))
    }

    private var plan: TilePlan { zoom.plan(screenScale: Double(displayScale)) }

    private func tileKey(_ tileID: String, ev: Double = 0) -> String {
        let rounded = abs(ev) < 0.05 ? 0.0 : (ev * 10).rounded() / 10
        return "\(rounded):\(tileID)"
    }

    private var inspectionKey: String? { compareBaseID == nil ? nil : focus.inspection?.key }

    private var hasVisibleTiles: Bool {
        if compareBaseID == nil {
            return plan.tiles.contains { tiles[tileKey($0.id, ev: evShift)] != nil }
        }
        if plan.tiles.isEmpty { return fitShift == evShift && hdrFit != nil }
        return plan.tiles.allSatisfy { tiles[tileKey($0.id, ev: evShift)] != nil }
    }

    private var hasVisibleCompareTiles: Bool {
        guard hasVisibleTiles else { return false }
        if plan.tiles.isEmpty { return fitShift == evShift && baseFit != nil }
        return plan.tiles.allSatisfy { compareTiles[tileKey($0.id, ev: evShift)] != nil }
    }

    var body: some View {
        GeometryReader { geometry in
            ZStack {
                Color.black
                pictureStack
                    .scaleEffect(zoom.scale)
                    .offset(x: zoom.offset.x, y: zoom.offset.y)
                afBox
                status
                compareBadge
            }
            .frame(width: geometry.size.width, height: geometry.size.height)
            .clipped()
            .contentShape(Rectangle())
            .gesture(TapGesture(count: 2).onEnded { onClose() })
            .gesture(drag.simultaneously(with: magnify))
            // The saved crop has its own gestures; these would move a picture that is not shown.
            .allowsHitTesting(savedCrop == nil)
            .onAppear { resize(geometry.size) }
            .onChange(of: geometry.size) { _, size in resize(size) }
        }
        .overlay {
            if let savedCrop {
                CullSavedCropView(image: savedCrop, onClose: onClose)
            }
        }
        .task { await loadBase() }
        .task { await loadSourceSize() }
        .task(id: TileTaskID(level: plan.level, evShift: evShift)) {
            await loadTiles(for: plan.level, ev: evShift)
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("1:1 view of \(frame.file)")
        .accessibilityHint("Drag to look around, pinch to zoom, double-tap to go back")
        .accessibilityAddTraits(.isImage)
        .accessibilityAction(named: "Back") { onClose() }
    }

    // MARK: Drawing

    /// The picture at its fit size, with any full-resolution tiles laid over it.
    private var pictureStack: some View {
        let fit = zoom.fitSize
        let showingCompare = isHoldingCompare && compareBaseID != nil && hasVisibleCompareTiles
        let fitImage = fitShift == evShift ? (showingCompare ? baseFit : hdrFit) : nil
        return ZStack(alignment: .topLeading) {
            if let base = fitImage ?? sharp ?? thumb {
                Image(uiImage: base)
                    .resizable()
                    .frame(width: fit.width, height: fit.height)
            }
            ForEach(hasVisibleTiles ? plan.tiles : []) { tile in
                let key = tileKey(tile.id, ev: evShift)
                let image = showingCompare ? compareTiles[key] : tiles[key]
                if let image {
                    Image(uiImage: image)
                        .resizable()
                        .frame(
                            width: fit.width * tile.normalizedRect.width,
                            height: fit.height * tile.normalizedRect.height)
                        .offset(x: fit.width * tile.normalizedRect.x, y: fit.height * tile.normalizedRect.y)
                }
            }
            if showSeams, let pano {
                Path { path in
                    for line in pano.seams {
                        for (index, point) in line.enumerated() where point.count == 2 {
                            let p = CGPoint(x: point[0] * fit.width, y: point[1] * fit.height)
                            if index == 0 { path.move(to: p) } else { path.addLine(to: p) }
                        }
                    }
                }
                .stroke(.yellow, lineWidth: 2 / zoom.scale)
                .allowsHitTesting(false)
            }
        }
        .frame(width: fit.width, height: fit.height, alignment: .topLeading)
    }

    @ViewBuilder
    private var compareBadge: some View {
        if compareBaseID != nil, isHoldingCompare || abs(evShift) >= 0.05 {
            VStack {
                HStack {
                    Spacer()
                    if isHoldingCompare {
                        HStack(spacing: 6) {
                            if !hasVisibleCompareTiles && !comparisonFailed {
                                ProgressView().controlSize(.mini).tint(.black)
                            }
                            Text(hasVisibleCompareTiles ? evShiftLabel(prefix: "Base") : (comparisonFailed ? "Base unavailable" : "Loading base…"))
                                .font(.caption.weight(.bold))
                                .monospacedDigit()
                                .foregroundStyle(.black)
                        }
                        .padding(.horizontal, 10)
                        .padding(.vertical, 5)
                        .background(Color.yellow.opacity(0.95), in: Capsule())
                    } else {
                        Text(hasVisibleTiles ? evShiftLabel(prefix: "HDR") : "Loading HDR…")
                            .font(.caption.weight(.bold))
                            .monospacedDigit()
                            .foregroundStyle(.black)
                            .padding(.horizontal, 10)
                            .padding(.vertical, 5)
                            .background(
                                (evShift < 0 ? Color.orange : Color.cyan).opacity(0.92),
                                in: Capsule()
                            )
                    }
                }
                .padding(.top, 10)
                .padding(.trailing, 12)
                Spacer()
            }
            .allowsHitTesting(false)
        }
    }

    private func evShiftLabel(prefix: String) -> String {
        if abs(evShift) < 0.05 {
            return prefix == "Base" ? "Base · 0 EV" : prefix
        }
        let evText = evShift < 0
            ? String(format: "−%.0f EV", abs(evShift))
            : String(format: "+%.1f EV", evShift)
        return "\(prefix) · \(evText)"
    }

    /// The camera's AF box, at the size of the zoomed frame but with a line of its own width, so
    /// it sits outside the scaled picture.
    @ViewBuilder
    private var afBox: some View {
        if showAF, let af = frame.afPoint, haveImage {
            let fit = zoom.fitSize
            let width = fit.width * zoom.scale, height = fit.height * zoom.scale
            let box = width * CullFocusModel.afBoxWidth
            Rectangle()
                .strokeBorder(Color.yellow, lineWidth: 2)
                .shadow(color: .black.opacity(0.45), radius: 0.6)
                .frame(width: box, height: box / CullFocusModel.afBoxAspect)
                .position(
                    x: zoom.viewport.width / 2 + zoom.offset.x + (af.x - 0.5) * width,
                    y: zoom.viewport.height / 2 + zoom.offset.y + (af.y - 0.5) * height)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    /// `Decoding the RAW…` until the first tile is in, or why there will not be one.
    @ViewBuilder
    private var status: some View {
        if savedCrop != nil {
            EmptyView()
        } else if let failure {
            Text(failure)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .padding(10)
                .background(Color.black.opacity(0.7), in: RoundedRectangle(cornerRadius: 10))
        } else if !hasVisibleTiles && (!placed || !plan.tiles.isEmpty) {
            HStack(spacing: 8) {
                ProgressView().tint(.white)
                Text(abs(evShift) >= 0.05 ? "Applying \(evShiftLabel(prefix: "RAW"))…" : "Decoding the RAW…")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
            }
            .padding(10)
            .background(Color.black.opacity(0.7), in: RoundedRectangle(cornerRadius: 10))
            .allowsHitTesting(false)
        }
    }

    // MARK: Gestures

    /// One finger pans; a sideways swipe with the frame at fit size steps to the next one.
    private var drag: some Gesture {
        DragGesture(minimumDistance: 10, coordinateSpace: .global)
            .onChanged { value in
                if !isDragging {
                    isDragging = true
                    zoom.beginDrag()
                }
                zoom.pan(Point(x: value.translation.width, y: value.translation.height))
            }
            .onEnded { value in
                guard isDragging else { return }
                isDragging = false
                let delta = zoom.endPan(Point(x: value.translation.width, y: value.translation.height))
                if delta != 0, focus.canStep { onStep(delta) }
            }
    }

    private var magnify: some Gesture {
        MagnifyGesture()
            .onChanged { value in
                zoom.pinch(
                    value.magnification,
                    anchor: Point(x: value.startLocation.x, y: value.startLocation.y))
            }
            .onEnded { _ in
                withAnimation(.easeOut(duration: 0.15)) { zoom.endPinch() }
            }
    }

    // MARK: Placing

    private func resize(_ size: CGSize) {
        let viewport = Size(width: Double(size.width), height: Double(size.height))
        if zoom.viewport != viewport {
            zoom.resize(viewport)       // which puts the zoom back to fit
            placed = false
        }
        placeIfReady()
    }

    /// Puts the page at its start: 1:1 on the point, or the zoom the last frame had when Linked.
    /// Waits for the picture's shape, the viewport, and (for 1:1) the full-resolution size.
    private func placeIfReady() {
        guard !placed, haveImage, zoom.viewport.width > 1,
              let start = focus.start(fit: zoom.fitSize, source: zoom.sourceSize, screenScale: Double(displayScale))
        else { return }
        zoom.show(center: start.center, scale: start.scale)
        placed = true
    }

    private func adopt(_ image: UIImage) {
        zoom.setImageSize(Size(width: Double(image.size.width), height: Double(image.size.height)))
        haveImage = true
        placeIfReady()
    }

    // MARK: Loading

    /// The thumbnail, then the 1616 px picture, which the card or the strip usually has decoded.
    private func loadBase() async {
        if let base = sharp ?? thumb { adopt(base) }
        if sharp != nil { return }
        if thumb == nil,
           let loaded = await ImagePipeline.load(thumbURL, maxPixel: ImagePixels.thumb, loader: services.loader),
           !Task.isCancelled {
            thumb = loaded.image
            if !haveImage { adopt(loaded.image) }
        }
        if let loaded = await ImagePipeline.load(viewURL, maxPixel: ImagePixels.view, loader: services.loader),
           !Task.isCancelled {
            sharp = loaded.image
            adopt(loaded.image)
        }
    }

    /// The first crop says how big the frame really is (`X-Crop-Box`), which 1:1 and the tile plan
    /// need. Frames the burst's other pages have asked about are known already.
    private func loadSourceSize() async {
        if let known = focus.sourceSize(for: frame.id) {
            zoom.setSourceSize(known)
            placeIfReady()
            return
        }
        // While the PC cannot be reached (or Work offline is on), at once: the saved 1:1 if the
        // phone has one, or why there is none. With a saved 1:1 and the queue offline, straight to
        // it too; otherwise a short wait for the PC (over Tailscale a PC that has gone away may not
        // refuse the connection, and the default wait is a minute).
        let hasSaved = services.offline.hasSavedCrop(for: frame.id)
        if pcIsAway || (hasSaved && services.cullQueue.isOffline) {
            await useSavedCropOrFail()
            return
        }
        let url = services.client.cropURL(id: frame.id, centerX: 0.5, centerY: 0.5,
                                          width: 64, height: 64, hdr: inspectionKey, pano: pano?.revision)
        let timeout: TimeInterval = hasSaved ? 8 : 60
        let network = services.network
        do {
            let box = try await services.cropGate.run(urgent: true) {
                try await CropProbe.load(url: url, timeout: timeout, transport: network)
            }
            focus.setSourceSize(box.sourceSize, for: frame.id)
            zoom.setSourceSize(box.sourceSize)
            placeIfReady()
        } catch {
            if !Task.isCancelled { await useSavedCropOrFail() }
        }
    }

    /// The PC cannot be reached, or Work offline is on: the 1:1 cannot come from it.
    private var pcIsAway: Bool {
        services.link.state == .unreachable || services.link.isWorkingOffline
    }

    /// The 1:1 cannot come from the PC (it cannot be reached, or will not decode this frame). If
    /// the phone saved one at the AF point, that stands in for it; if not, the page says why.
    private func useSavedCropOrFail() async {
        if let data = await services.offline.savedCrop(for: frame.id) {
            let decoded = await Task.detached(priority: .userInitiated) {
                ImagePipeline.decode(data, maxPixel: ImagePixels.tile)
            }.value
            if let decoded, !Task.isCancelled {
                savedCrop = decoded.image
                return
            }
        }
        guard !Task.isCancelled else { return }
        if services.link.isWorkingOffline {
            failure = "The 1:1 needs the PC. Turn off Work offline to see the 1:1."
        } else if services.link.state == .unreachable {
            failure = "The 1:1 needs the PC, which can't be reached right now."
        } else {
            failure = "Could not decode this frame."
        }
    }

    /// Full-resolution tiles, nearest the middle first. Tiles that have left the screen are
    /// dropped, and a task for tiles no longer wanted is cancelled, which stops their requests.
    private func loadTiles(for level: TilePlan.Level, ev: Double) async {
        comparisonFailed = false
        if compareBaseID != nil { failure = nil }
        guard case .tiles(let wanted) = level else {
            guard let baseID = compareBaseID else { return }
            let key = inspectionKey
            let client = services.client, loader = services.loader
            func url(_ id: Int) -> URL {
                let url = client.imageURL(id: id, size: .view, hdr: key)
                return key != nil && ev != 0 ? url.appending(queryItems: [URLQueryItem(name: "ev", value: String(ev))]) : url
            }
            async let hdrTask = ImagePipeline.load(url(frame.id), maxPixel: ImagePixels.view, loader: loader)
            async let baseTask = ImagePipeline.load(url(baseID), maxPixel: ImagePixels.view, loader: loader)
            let (hdr, base) = await (hdrTask, baseTask)
            guard !Task.isCancelled else { return }
            hdrFit = hdr?.image
            baseFit = base?.image
            fitShift = ev
            comparisonFailed = base == nil || hdr == nil
            if hdr == nil { failure = "Comparison unavailable." }
            return
        }
        guard placed else { return }
        let keepWantedIDs = Set(wanted.map(\.id))
        tiles = tiles.filter { entry in
            guard let colon = entry.key.firstIndex(of: ":") else { return false }
            return keepWantedIDs.contains(String(entry.key[entry.key.index(after: colon)...]))
        }
        compareTiles = compareTiles.filter { entry in
            guard let colon = entry.key.firstIndex(of: ":") else { return false }
            return keepWantedIDs.contains(String(entry.key[entry.key.index(after: colon)...]))
        }
        let client = services.client, loader = services.loader, gate = services.cropGate
        let id = frame.id
        let missing = wanted.filter { tiles[tileKey($0.id, ev: ev)] == nil }
        await withTaskGroup(of: (String, LoadedImage?).self) { group in
            for tile in missing {
                let url = client.cropURL(
                    id: id, centerX: tile.centerX, centerY: tile.centerY,
                    width: Double(tile.width), height: Double(tile.height), ev: ev, hdr: inspectionKey, pano: pano?.revision)
                let key = tileKey(tile.id, ev: ev)
                group.addTask {
                    // Not kept decoded: a crop is large, and the compressed data is cached by the loader.
                    let loaded = try? await gate.run(urgent: true) {
                        await ImagePipeline.load(url, maxPixel: ImagePixels.tile, loader: loader, cacheDecoded: false)
                    }
                    return (key, loaded)
                }
            }
            for await (key, loaded) in group {
                if let loaded { tiles[key] = loaded.image }
            }
        }
        guard !Task.isCancelled else { return }
        if !hasVisibleTiles && !wanted.isEmpty && abs(ev) < 0.05 { await useSavedCropOrFail() }
        // Preload matching 0 EV tiles at the same spot & EV shift so press-and-hold flips instantly.
        if let baseID = compareBaseID {
            let missingCompare = wanted.filter { compareTiles[tileKey($0.id, ev: ev)] == nil }
            await withTaskGroup(of: (String, LoadedImage?).self) { group in
                for tile in missingCompare {
                    let url = client.cropURL(
                        id: baseID, centerX: tile.centerX, centerY: tile.centerY,
                        width: Double(tile.width), height: Double(tile.height), ev: ev, hdr: inspectionKey, pano: pano?.revision)
                    let key = tileKey(tile.id, ev: ev)
                    group.addTask {
                        let loaded = try? await gate.run {
                            await ImagePipeline.load(url, maxPixel: ImagePixels.tile, loader: loader, cacheDecoded: false)
                        }
                        return (key, loaded)
                    }
                }
                for await (key, loaded) in group {
                    if let loaded { compareTiles[key] = loaded.image }
                }
            }
            guard !Task.isCancelled else { return }
            comparisonFailed = !hasVisibleCompareTiles
            if !hasVisibleTiles && savedCrop == nil { failure = "HDR crop unavailable. Zoom or pan to retry." }
        }
        await warmNeighbours()
    }

    /// Once this frame is in, asks the PC about the frames either side (a 64 px crop each), after
    /// everything that is on screen. The PC then has their RAWs decoded and their sizes are known
    /// when you step to them.
    private func warmNeighbours() async {
        guard focus.canStep else { return }
        let client = services.client, gate = services.cropGate
        for delta in [1, -1] {
            let index = focus.index + delta
            guard focus.frames.indices.contains(index) else { continue }
            let other = focus.frames[index].id
            guard focus.sourceSize(for: other) == nil else { continue }
            let url = client.probeCropURL(id: other, center: Point(x: 0.5, y: 0.5))
            let network = services.network
            guard let box = try? await gate.run({ try await CropProbe.load(url: url, transport: network) }),
                  !Task.isCancelled
            else { return }
            focus.setSourceSize(box.sourceSize, for: other)
        }
    }
}

/// The 1:1 crop the phone saved at the frame's AF point, standing in for the full-resolution tiles
/// while the PC cannot make them. It fits the page (1200 px across is about one source pixel to a
/// device pixel on an iPhone), pinch zooms it, a drag pans it and a double tap goes back.
@MainActor
private struct CullSavedCropView: View {
    private static let maxScale: CGFloat = 6

    let image: UIImage
    let onClose: () -> Void
    @State private var scale: CGFloat = 1
    @State private var settledScale: CGFloat = 1
    @State private var offset = CGSize.zero
    @State private var settledOffset = CGSize.zero

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .bottom) {
                Color.black
                Image(uiImage: image)
                    .resizable()
                    .scaledToFit()
                    .frame(width: geometry.size.width, height: geometry.size.height)
                    .scaleEffect(scale)
                    .offset(offset)
                Text("Saved 1:1 at the AF point")
                    .font(.caption2.weight(.medium))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 4)
                    .background(Color.black.opacity(0.7), in: Capsule())
                    .padding(.bottom, 8)
                    .allowsHitTesting(false)
            }
            .frame(width: geometry.size.width, height: geometry.size.height)
            .clipped()
            .contentShape(Rectangle())
            .gesture(TapGesture(count: 2).onEnded { onClose() })
            .gesture(drag(in: geometry.size).simultaneously(with: magnify(in: geometry.size)))
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Saved 1:1 view at the AF point")
        .accessibilityHint("Drag to look around, pinch to zoom, double-tap to go back")
        .accessibilityAddTraits(.isImage)
        .accessibilityAction(named: "Back") { onClose() }
    }

    private func drag(in area: CGSize) -> some Gesture {
        DragGesture(minimumDistance: 10)
            .onChanged { value in
                offset = limited(
                    CGSize(
                        width: settledOffset.width + value.translation.width,
                        height: settledOffset.height + value.translation.height),
                    scale: scale, in: area)
            }
            .onEnded { _ in settledOffset = offset }
    }

    private func magnify(in area: CGSize) -> some Gesture {
        MagnifyGesture()
            .onChanged { value in
                scale = min(max(settledScale * value.magnification, 1), Self.maxScale)
                offset = limited(offset, scale: scale, in: area)
            }
            .onEnded { _ in
                settledScale = scale
                settledOffset = offset
            }
    }

    /// Keeps the picture from being dragged off the page: no further than its own edge.
    private func limited(_ offset: CGSize, scale: CGFloat, in area: CGSize) -> CGSize {
        let ratio = image.size.width / max(image.size.height, 1)
        let width = min(area.width, area.height * ratio)
        let height = width / max(ratio, 0.001)
        let slackX = max(0, (width * scale - area.width) / 2)
        let slackY = max(0, (height * scale - area.height) / 2)
        return CGSize(
            width: min(max(offset.width, -slackX), slackX), height: min(max(offset.height, -slackY), slackY))
    }
}
