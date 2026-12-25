import CullingBayCore
import SwiftUI
import UIKit

/// The card for one stack: the picture fitted inside the space it is given, with an optional panorama preview crop, with
/// its status line, badges and chip over it, and the swipes of `bindStage` in `app.js`.
///
/// - Drag up past 80 pt keeps a single, with a KEEP stamp fading in; on a burst it chooses
///   (CHOOSE) and the card springs back while the picker opens. Drag down rejects.
/// - Drag sideways 70 pt or more browses to the next (left) or previous (right) stack: the card
///   slides off that side first, so it is gone before the next one comes in (it used to spring
///   back while the next faded in over it). On the first stack a swipe back springs back.
/// - A shorter drag springs back. A single tap hides or shows the controls. A double tap opens
///   the 1:1 focus check, at the camera's AF point or where you tapped.
///
/// The drag state lives here, so a new card starts at rest. The card is made with `.id` of its
/// frame, so the next stack gets a new page.
struct CullCardPage: View {
    private static let decideDistance: CGFloat = 80
    private static let browseDistance: CGFloat = 70

    @Environment(AppServices.self) private var services
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    let card: CullCard
    let crop: Rect?
    let chrome: Bool
    let onToggleChrome: () -> Void
    let onDecide: (CullAction) -> Void
    let onBrowse: (Int) -> Void
    /// There is a stack before this one, so a swipe back goes somewhere.
    let canGoPrevious: Bool
    /// A double tap, as fractions of the photo.
    let onFocus: (Point) -> Void
    let inspect: (HDRInspection.Region) -> Void

    private let viewURL: URL
    private let thumbURL: URL
    @State private var image: UIImage?
    @State private var hasFullSize: Bool
    @State private var loadFailed = false
    private enum HDROverlay: Equatable {
        case none, map, clipped
    }

    @State private var overlayFailed = false
    @State private var baseFailed = false
    @State private var baseImage: UIImage?
    @State private var hdrMapImage: UIImage?
    @State private var hdrClipImage: UIImage?
    @State private var hdrOverlay: HDROverlay = .none
    @State private var hdrDetailExpanded = false
    @GestureState private var isHoldingCompare = false
    /// Prevents a slight thumb drift during 0 EV hold compare from committing a card swipe.
    @State private var suppressDragUntilRelease = false

    @GestureState private var isTouching = false
    @State private var dragOffset = CGSize.zero
    @State private var lockedAxis: Axis?
    /// The card is leaving after a swipe, so no other gesture counts.
    @State private var flying: CullAction?
    @State private var flightFade = 1.0
    /// The card is sliding off sideways after a browse swipe.
    @State private var sliding = false

    init(
        card: CullCard, crop: Rect? = nil, viewURL: URL, thumbURL: URL, chrome: Bool,
        onToggleChrome: @escaping () -> Void, onDecide: @escaping (CullAction) -> Void,
        onBrowse: @escaping (Int) -> Void, canGoPrevious: Bool = true, onFocus: @escaping (Point) -> Void,
        inspect: @escaping (HDRInspection.Region) -> Void
    ) {
        self.card = card
        self.crop = crop
        self.viewURL = viewURL
        self.thumbURL = thumbURL
        self.chrome = chrome
        self.onToggleChrome = onToggleChrome
        self.onDecide = onDecide
        self.onBrowse = onBrowse
        self.canGoPrevious = canGoPrevious
        self.onFocus = onFocus
        self.inspect = inspect
        // What swiping to a card prefetched is on screen in the first frame.
        let full = DecodedImageCache.shared.image(for: viewURL, maxPixel: ImagePixels.view)
        _hasFullSize = State(initialValue: full != nil)
        _image = State(
            initialValue: full ?? DecodedImageCache.shared.image(for: thumbURL, maxPixel: ImagePixels.thumb))
    }

    var body: some View {
        GeometryReader { geometry in
            // A burst has its two stacked edges above the photo, so it leaves room for them.
            let edge: CGFloat = card.isBurst ? 14 : 0
            let fit = fitted(in: CGSize(width: geometry.size.width, height: geometry.size.height - edge))
            ZStack {
                Color.clear.contentShape(Rectangle())
                cardBody(fit)
                    .frame(width: fit.width, height: fit.height)
                    .offset(x: dragOffset.width, y: dragOffset.height + edge / 2)
                    .opacity(flightFade)
            }
            .frame(width: geometry.size.width, height: geometry.size.height)
            .gesture(taps(photo: photoRect(fit: fit, in: geometry.size, edge: edge)))
            .gesture(drag(stage: geometry.size))
            .simultaneousGesture(holdCompareGesture)
        }
        .onChange(of: isHoldingCompare) { _, holding in
            if holding {
                suppressDragUntilRelease = true
                lockedAxis = nil
                dragOffset = .zero
                UIImpactFeedbackGenerator(style: .light).impactOccurred()
            } else {
                UIImpactFeedbackGenerator(style: .soft).impactOccurred()
                Task { @MainActor in
                    if !isTouching && !isHoldingCompare { suppressDragUntilRelease = false }
                }
            }
        }
        .onChange(of: isTouching) { _, touching in
            // A drag the system cut short never calls `onEnded`; the card still has to come back.
            if !touching {
                if !isHoldingCompare { suppressDragUntilRelease = false }
                if flying == nil && !sliding { settle() }
            }
        }
        .onChange(of: services.link.state) { _, newState in
            guard newState == .online else { return }
            if !hasFullSize {
                loadFailed = false
                Task { await loadFullSize() }
            }
            if compareBaseID != nil && baseImage == nil {
                baseFailed = false
                Task { await loadCompareBase() }
            }
            if overlayFailed, hdrOverlay != .none {
                overlayFailed = false
                Task {
                    switch hdrOverlay {
                    case .map: await loadHDRMap()
                    case .clipped: await loadHDRClipped()
                    case .none: break
                    }
                    if !Task.isCancelled {
                        overlayFailed = (hdrOverlay == .map && hdrMapImage == nil) ||
                            (hdrOverlay == .clipped && hdrClipImage == nil)
                    }
                }
            }
        }
        .task(id: viewURL) { await loadFullSize() }
        .task(id: thumbURL) { await loadThumb() }
        .task(id: compareBaseID) { await loadCompareBase() }
        .task(id: hdrOverlay) {
            overlayFailed = false
            switch hdrOverlay {
            case .map: await loadHDRMap()
            case .clipped: await loadHDRClipped()
            case .none: break
            }
            if !Task.isCancelled {
                overlayFailed = (hdrOverlay == .map && hdrMapImage == nil) ||
                    (hdrOverlay == .clipped && hdrClipImage == nil)
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(card.fileLine)
        .accessibilityValue(statusValue)
        .accessibilityAddTraits(.isImage)
        .accessibilityHint("Swipe up or down with one finger to go to the next or previous photo")
        .accessibilityAdjustableAction { direction in
            switch direction {
            case .increment: onBrowse(1)
            case .decrement: onBrowse(-1)
            @unknown default: break
            }
        }
        // The buttons go when the controls are hidden, and the swipes are not for VoiceOver: these
        // do what a swipe up (Keep, or Choose on a burst) and a swipe down (Reject) do.
        .accessibilityAction(named: card.isBurst ? "Choose" : "Keep") {
            onDecide(card.isBurst ? .choose : .keep)
        }
        .accessibilityAction(named: "Reject") { onDecide(.reject) }
        // Outside the photo's gestures and its combined VoiceOver element so the merge pills
        // keep their own tap targets and stack cleanly above any card badges with no overlap.
        .overlay(alignment: .topLeading) {
            if chrome, showsMergeTopControls, let merged = card.stack.merged {
                VStack(alignment: .leading, spacing: 6) {
                    if merged.kind == "hdr" {
                        hdrControls(merged)
                    } else {
                        Button { onDecide(.choose) } label: {
                            Label(merged.badge, systemImage: "rectangle.stack")
                                .font(.caption.weight(.bold))
                                .foregroundStyle(.white)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 7)
                                .background(.black.opacity(0.75), in: Capsule())
                                .frame(minHeight: 44)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityHint("Review the merged photo and its source RAWs")
                    }
                    if !card.badges.isEmpty && !hdrDetailExpanded {
                        CullBadgesView(badges: card.badges)
                            .allowsHitTesting(false)
                    }
                }
                .padding(.leading, 8)
                .padding(.top, 4)
                .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
                .offset(dragOffset)
                .opacity(flightFade)
                .disabled(flying != nil || sliding)
            }
        }
    }

    private var showsMergeTopControls: Bool {
        guard let merged = card.stack.merged else { return false }
        return merged.pano == nil
    }

    // MARK: Drawing

    /// The picture's own shape inside `size`; 3:2 until the picture is known.
    private func fitted(in size: CGSize) -> CGSize {
        var ratio = image.map { $0.size.width / max($0.size.height, 1) } ?? 1.5
        if let crop { ratio *= crop.width / crop.height }
        guard size.width > 0, size.height > 0 else { return .zero }
        let width = min(size.width, size.height * ratio)
        return CGSize(width: width, height: width / ratio)
    }

    private func cardBody(_ fit: CGSize) -> some View {
        let verdict = card.status.verdict
        // A rejected photo is greyed, except when the controls are hidden and you want to see it.
        let greyed = verdict == .reject && chrome
        return ZStack {
            if card.isBurst {
                stackEdges(width: fit.width)
            }
            ZStack {
                Color.black
                if let shownImage = (isHoldingCompare ? (baseImage ?? image) : image) {
                    let region = crop ?? Rect(x: 0, y: 0, width: 1, height: 1)
                    Image(uiImage: shownImage)
                        .resizable()
                        .frame(width: fit.width / region.width, height: fit.height / region.height)
                        .offset(x: -region.x * fit.width / region.width, y: -region.y * fit.height / region.height)
                        .frame(width: fit.width, height: fit.height, alignment: .topLeading)
                        .clipped()
                        .grayscale(greyed ? 1 : 0)
                        .brightness(greyed ? -0.28 : 0)
                    if !isHoldingCompare {
                        let overlayImg = hdrOverlay == .map ? hdrMapImage : (hdrOverlay == .clipped ? hdrClipImage : nil)
                        if let overlayImg {
                            Image(uiImage: overlayImg)
                                .resizable()
                                .scaledToFit()
                                .allowsHitTesting(false)
                        }
                    }
                } else if loadFailed {
                    Text("Couldn’t load this photo. Tap to try again.")
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                        .padding(24)
                } else {
                    ProgressView().tint(.white)
                }
                if let action = stampAction {
                    action.tint
                        .opacity(0.25 * stampStrength)
                        .allowsHitTesting(false)
                    CullStampView(action: action, strength: stampStrength, note: stampNote(action))
                }
                if let verdict {
                    Rectangle()
                        .strokeBorder(CullStyle.color(verdict), lineWidth: 3)
                        .allowsHitTesting(false)
                }
                overlays
                topTrailingPills
            }
            .frame(width: fit.width, height: fit.height)
            .clipped()
        }
    }

    /// Top-trailing status pills kept in a single vertical stack so `"Base · 0 EV"` and
    /// `"On this phone"` never overlap. The compare pill stays visible even when chrome is hidden.
    @ViewBuilder
    private var topTrailingPills: some View {
        let showsPhone = isOnlyOnPhone && chrome
        if isHoldingCompare || showsPhone {
            VStack(alignment: .trailing, spacing: 4) {
                if isHoldingCompare {
                    Text(baseImage == nil ? (baseFailed ? "Base unavailable" : "Loading base…") : "Base · 0 EV")
                        .font(.caption.weight(.bold))
                        .foregroundStyle(.black)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6)
                        .background(Color.yellow, in: Capsule())
                }
                if showsPhone {
                    CullPhonePill()
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing)
            .padding(8)
            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
            .allowsHitTesting(false)
        }
    }

    /// The badges, the chip and the status line. They go when the controls do.
    private var overlays: some View {
        ZStack {
            if let line = card.statusLine {
                CullStatusLineView(line: line)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
            }
            if !card.badges.isEmpty && !showsMergeTopControls {
                CullBadgesView(badges: card.badges)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                    .padding(8)
            }
            if let af = card.frame.afPoint {
                CullAFBoxView(point: af)
            }
            if card.chip != nil || showsCompareCue {
                VStack(alignment: .trailing, spacing: 4) {
                    if showsCompareCue {
                        Label("Hold for 0 EV", systemImage: "circle.lefthalf.filled")
                            .font(.caption2.weight(.semibold))
                            .foregroundStyle(Color.white.opacity(0.82))
                            .padding(.horizontal, 8)
                            .padding(.vertical, 5)
                            .background(Color.black.opacity(0.58), in: Capsule())
                    }
                    if let chip = card.chip {
                        CullChipView(chip: chip)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomTrailing)
                // Over the status line when there is one.
                .padding(.bottom, card.statusLine == nil ? 8 : 40)
                .padding(.trailing, 8)
            }
        }
        // Labels on a photo stay a size that leaves the photo to look at.
        .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
        .opacity(chrome ? 1 : 0)
        .allowsHitTesting(false)
    }

    private var showsCompareCue: Bool {
        compareBaseID != nil && !isHoldingCompare && hdrOverlay == .none && !hdrDetailExpanded
    }

    /// Some frame of this stack has a decision the PC does not have yet.
    private var isOnlyOnPhone: Bool {
        card.stack.frames.contains { services.cullQueue.isPending(frameID: $0.id) }
    }

    private var statusValue: String {
        let status = card.statusLine?.text ?? "Not decided"
        return isOnlyOnPhone ? status + ", on this phone, not saved to the PC yet" : status
    }

    /// The two edges peeking over the top of a burst.
    private func stackEdges(width: CGFloat) -> some View {
        ZStack(alignment: .top) {
            RoundedRectangle(cornerRadius: 5)
                .fill(Color(white: 0.15))
                .frame(width: max(0, width - 52), height: 6)
                .offset(y: -13)
            RoundedRectangle(cornerRadius: 5)
                .fill(Color(white: 0.23))
                .frame(width: max(0, width - 24), height: 7)
                .offset(y: -7)
        }
        .frame(maxHeight: .infinity, alignment: .top)
        .opacity(chrome ? 1 : 0)
        .accessibilityHidden(true)
    }

    // MARK: Stamp

    /// What the drag so far would do.
    private var stampAction: CullAction? {
        if let flying { return flying }
        guard lockedAxis == .vertical, dragOffset.height != 0 else { return nil }
        return dragOffset.height < 0 ? (card.isBurst ? .choose : .keep) : .reject
    }

    private var stampStrength: Double {
        flying != nil ? 1 : min(1, Double(abs(dragOffset.height) / Self.decideDistance))
    }

    /// On a burst, a swipe up chooses: the line says what opens before you let go.
    private func stampNote(_ action: CullAction) -> String? {
        action == .choose ? "pick the keepers" : nil
    }

    // MARK: Gestures

    private func drag(stage: CGSize) -> some Gesture {
        DragGesture(minimumDistance: 8)
            .updating($isTouching) { _, state, _ in state = true }
            .onChanged { value in
                guard flying == nil, !sliding, !isHoldingCompare, !suppressDragUntilRelease else { return }
                let dx = value.translation.width, dy = value.translation.height
                if lockedAxis == nil {
                    lockedAxis = abs(dx) > abs(dy) ? .horizontal : .vertical
                }
                // The card follows the finger along the axis the drag started on.
                dragOffset = lockedAxis == .vertical
                    ? CGSize(width: 0, height: dy) : CGSize(width: dx * 0.7, height: 0)
            }
            .onEnded { value in
                guard flying == nil, !sliding else { return }
                if isHoldingCompare || suppressDragUntilRelease {
                    suppressDragUntilRelease = false
                    settle()
                    return
                }
                let dx = value.translation.width, dy = value.translation.height
                let axis = lockedAxis
                lockedAxis = nil
                switch axis {
                case .vertical where dy <= -Self.decideDistance && card.isBurst:
                    // A burst is chosen, not kept: the picker opens and the card comes back.
                    settle()
                    onDecide(.choose)
                case .vertical where dy <= -Self.decideDistance:
                    fly(.keep, from: stage.height)
                case .vertical where dy >= Self.decideDistance:
                    fly(.reject, from: stage.height)
                case .horizontal where abs(dx) >= Self.browseDistance && (dx < 0 || canGoPrevious):
                    slide(dx < 0 ? 1 : -1, across: stage.width)
                default:
                    settle()
                }
            }
    }

    /// A single tap dismisses an expanded HDR detail panel first, retries when no image loaded, or
    /// toggles the controls; a double tap opens the focus check, where the camera focused or, with
    /// no AF point, where you tapped (`photo` is where the picture is).
    private func taps(photo: CGRect) -> some Gesture {
        SpatialTapGesture(count: 2)
            .onEnded { value in
                guard flying == nil, !sliding, !isHoldingCompare else { return }
                let rect = Rect(
                    x: Double(photo.minX), y: Double(photo.minY), width: Double(photo.width), height: Double(photo.height))
                let point = CullFocusModel.imagePoint(x: Double(value.location.x), y: Double(value.location.y), in: rect)
                if let crop {
                    onFocus(Point(x: crop.x + point.x * crop.width, y: crop.y + point.y * crop.height))
                } else { onFocus(point) }
            }
            .exclusively(before: TapGesture().onEnded {
                guard flying == nil, !sliding, !isHoldingCompare else { return }
                if hdrDetailExpanded {
                    withAnimation(reduceMotion ? nil : .spring(duration: 0.28, bounce: 0.14)) {
                        hdrDetailExpanded = false
                    }
                } else if loadFailed && image == nil {
                    retry()
                } else {
                    onToggleChrome()
                }
            })
    }

    /// Where the picture sits in the stage: centred, a burst's edges above it pushing it down.
    private func photoRect(fit: CGSize, in stage: CGSize, edge: CGFloat) -> CGRect {
        CGRect(
            x: (stage.width - fit.width) / 2, y: (stage.height - fit.height) / 2 + edge / 2,
            width: fit.width, height: fit.height)
    }

    /// Sends the card off the top or bottom (the web version takes 0.1 s), then decides.
    private func fly(_ action: CullAction, from stageHeight: CGFloat) {
        guard !reduceMotion else {
            onDecide(action)
            settle()
            return
        }
        flying = action
        withAnimation(.easeIn(duration: 0.1), completionCriteria: .logicallyComplete) {
            dragOffset = CGSize(width: 0, height: (action == .keep ? -1 : 1) * stageHeight * 1.15)
            flightFade = 0
        } completion: {
            onDecide(action)
            // The card is normally gone by now. If the decision was refused, bring it back.
            var instant = Transaction()
            instant.disablesAnimations = true
            withTransaction(instant) {
                dragOffset = .zero
                flightFade = 1
                flying = nil
            }
        }
    }

    /// Slides the card off the side it was swiped towards (left for the next stack), then
    /// browses. The new card is made with its own `.id`, so this one is gone by then; if the
    /// browse went nowhere it comes straight back.
    private func slide(_ delta: Int, across width: CGFloat) {
        guard !reduceMotion else {
            onBrowse(delta)
            settle()
            return
        }
        sliding = true
        lockedAxis = nil
        withAnimation(.easeIn(duration: 0.1), completionCriteria: .logicallyComplete) {
            dragOffset = CGSize(width: -CGFloat(delta) * width * 1.05, height: 0)
        } completion: {
            onBrowse(delta)
            var instant = Transaction()
            instant.disablesAnimations = true
            withTransaction(instant) {
                dragOffset = .zero
                sliding = false
            }
        }
    }

    private func settle() {
        lockedAxis = nil
        withAnimation(reduceMotion ? nil : .spring(duration: 0.25)) { dragOffset = .zero }
    }

    // MARK: Loading

    private func loadFullSize() async {
        guard !hasFullSize else { return }
        loadFailed = false
        if let loaded = await ImagePipeline.load(viewURL, maxPixel: ImagePixels.view, loader: services.loader) {
            image = loaded.image
            hasFullSize = true
        } else if !Task.isCancelled {
            loadFailed = true
        }
    }

    /// The thumbnail is small, so it fills the card while the full picture comes.
    private func loadThumb() async {
        guard image == nil else { return }
        if let loaded = await ImagePipeline.load(thumbURL, maxPixel: ImagePixels.thumb, loader: services.loader),
           !hasFullSize {
            image = loaded.image
        }
    }

    private func retry() {
        loadFailed = false
        Task { await loadFullSize() }
    }

    private var compareBaseID: Int? {
        guard let merged = card.stack.merged, merged.kind == "hdr" else { return nil }
        return merged.hdrValue?.baseID ?? card.stack.frames.dropFirst().first?.id
    }

    private var holdCompareGesture: some Gesture {
        LongPressGesture(minimumDuration: 0.22, maximumDistance: 14)
            .sequenced(before: DragGesture(minimumDistance: 0))
            .updating($isHoldingCompare) { value, state, _ in
                guard compareBaseID != nil, flying == nil, !sliding else { return }
                if case .second(true, _) = value {
                    state = true
                }
            }
    }

    private func loadCompareBase() async {
        guard let baseID = compareBaseID else { baseImage = nil; return }
        baseFailed = false
        let url = services.client.imageURL(id: baseID, size: .view, hdr: card.stack.merged?.hdrValue?.inspection?.key)
        if let cached = DecodedImageCache.shared.image(for: url, maxPixel: ImagePixels.view) {
            baseImage = cached
            return
        }
        if let loaded = await ImagePipeline.load(url, maxPixel: ImagePixels.view, loader: services.loader) {
            baseImage = loaded.image
        } else if !Task.isCancelled { baseFailed = true }
    }

    private func loadHDRMap() async {
        guard let merged = card.stack.merged, merged.kind == "hdr", hdrMapImage == nil else { return }
        let url = services.client.hdrMapURL(id: merged.id, hdr: merged.hdrValue?.inspection?.key)
        if let cached = DecodedImageCache.shared.image(for: url, maxPixel: ImagePixels.view) {
            hdrMapImage = cached
            return
        }
        if let loaded = await ImagePipeline.load(url, maxPixel: ImagePixels.view, loader: services.loader) {
            hdrMapImage = loaded.image
        }
    }

    private func loadHDRClipped() async {
        guard let merged = card.stack.merged, merged.kind == "hdr", hdrClipImage == nil else { return }
        let url = services.client.hdrMapURL(id: merged.id, clipped: true, hdr: merged.hdrValue?.inspection?.key)
        if let cached = DecodedImageCache.shared.image(for: url, maxPixel: ImagePixels.view) {
            hdrClipImage = cached
            return
        }
        if let loaded = await ImagePipeline.load(url, maxPixel: ImagePixels.view, loader: services.loader) {
            hdrClipImage = loaded.image
        }
    }

    /// Upper-left vertical 3-stack for HDR merges: color-coded `HDR` pill (taps to expand detail),
    /// eye-only Map pill, and hazard-only Clipped pill. Tapping Map or Clipped hides the other two,
    /// highlights & expands the tapped pill to include its word at the top of the upper-left, and
    /// shows its legend directly underneath.
    @ViewBuilder
    private func hdrControls(_ merged: CullMerged) -> some View {
        let verdict = merged.hdrValue?.verdict ?? "optional"
        let tint = hdrValueColor(verdict)
        let isMap = hdrOverlay == .map
        let isClipped = hdrOverlay == .clipped
        let pillTransition: AnyTransition = .opacity.combined(with: .scale(scale: 0.86, anchor: .topLeading))

        VStack(alignment: .leading, spacing: 6) {
            if hdrOverlay == .none {
                Button {
                    guard merged.hdrValue != nil else { return }
                    hdrDetailExpanded.toggle()
                } label: {
                    HStack(spacing: 5) {
                        Circle()
                            .fill(tint)
                            .frame(width: 7, height: 7)
                        Text("HDR")
                        if merged.hdrValue?.warning == true {
                            Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(.yellow)
                        }
                        if merged.hdrValue != nil {
                            Image(systemName: "chevron.down")
                                .font(.system(size: 9, weight: .bold))
                                .rotationEffect(.degrees(hdrDetailExpanded ? 180 : 0))
                                .opacity(0.8)
                        }
                    }
                    .font(.caption.weight(.bold))
                    .foregroundStyle(tint)
                    .padding(.horizontal, 11)
                    .frame(minHeight: 44)
                    .background(hdrPillFill(verdict), in: Capsule())
                    .overlay(Capsule().strokeBorder(hdrPillBorder(verdict), lineWidth: 1))
                    .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityLabel("HDR")
                .accessibilityValue(merged.hdrValue?.summary ?? "")
                .accessibilityHint(merged.hdrValue == nil ? "" : (hdrDetailExpanded ? "Hide HDR detail" : "Show HDR detail"))
                .transition(pillTransition)

                if hdrDetailExpanded, let hv = merged.hdrValue {
                    if let data = hv.inspection {
                        HDRDetailPanel(data: data, inspect: inspect)
                    } else {
                        Text(hv.summary)
                            .font(.caption.bold()).padding(9)
                            .background(.black.opacity(0.85), in: Capsule())
                    }
                }
            }

            if !hdrDetailExpanded && (hdrOverlay == .none || isMap) {
                Button { hdrOverlay = isMap ? .none : .map } label: {
                    HStack(spacing: isMap ? 6 : 0) {
                        Image(systemName: isMap ? "eye.fill" : "eye")
                            .font(.caption.weight(.bold))
                        if isMap {
                            Text("Map")
                                .font(.caption.weight(.bold))
                                .transition(.opacity)
                        }
                    }
                    .foregroundStyle(isMap ? Color.black : Color.white)
                    .padding(.horizontal, isMap ? 12 : 0)
                    .frame(minWidth: 44, minHeight: 44)
                    .background(isMap ? Color.cyan : Color.black.opacity(0.75), in: Capsule())
                    .overlay {
                        if !isMap {
                            Capsule().strokeBorder(Color.white.opacity(0.14), lineWidth: 1)
                        }
                    }
                    .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(isMap ? "Hide HDR contribution map" : "Show HDR contribution map")
                .transition(pillTransition)
            }

            if !hdrDetailExpanded && (hdrOverlay == .none || isClipped) {
                Button { hdrOverlay = isClipped ? .none : .clipped } label: {
                    HStack(spacing: isClipped ? 6 : 0) {
                        Image(systemName: isClipped ? "exclamationmark.triangle.fill" : "exclamationmark.triangle")
                            .font(.caption.weight(.bold))
                        if isClipped {
                            Text("Clipped")
                                .font(.caption.weight(.bold))
                                .transition(.opacity)
                        }
                    }
                    .foregroundStyle(Color.white)
                    .padding(.horizontal, isClipped ? 12 : 0)
                    .frame(minWidth: 44, minHeight: 44)
                    .background(isClipped ? Color.red : Color.black.opacity(0.75), in: Capsule())
                    .overlay {
                        if !isClipped {
                            Capsule().strokeBorder(Color.white.opacity(0.14), lineWidth: 1)
                        }
                    }
                    .contentShape(Capsule())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(isClipped ? "Hide 0 EV clipped overlay" : "Show where 0 EV clipped")
                .transition(pillTransition)
            }

            if !isHoldingCompare && hdrOverlay != .none {
                HStack(spacing: 8) {
                    if overlayFailed {
                        Text("Overlay unavailable")
                    } else if (isMap && hdrMapImage == nil) || (isClipped && hdrClipImage == nil) {
                        Text("Loading overlay…")
                    } else if merged.hdrValue?.inspection == nil {
                        Text("Preview estimate")
                    } else if isMap {
                        Text("● Darker").foregroundStyle(.orange)
                        Text("● Brighter").foregroundStyle(.cyan)
                        Text("● Protected").foregroundStyle(Color(red: 0.86, green: 0.66, blue: 1))
                    } else {
                        Text("Base white").foregroundStyle(.red)
                        Text("Deep shadows").foregroundStyle(Color(red: 0.56, green: 0.7, blue: 1))
                        Text("Unresolved").foregroundStyle(.pink)
                    }
                }
                .font(.caption2.weight(.bold))
                .lineLimit(1).minimumScaleFactor(0.7)
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(Color.black.opacity(0.8), in: Capsule())
                .overlay(Capsule().strokeBorder(Color.white.opacity(0.12), lineWidth: 1))
                .allowsHitTesting(false)
                .transition(.opacity.combined(with: .move(edge: .top)).combined(with: .scale(scale: 0.94, anchor: .topLeading)))
            }
        }
        .animation(reduceMotion ? nil : .spring(duration: 0.32, bounce: 0.14), value: hdrOverlay)
        .animation(reduceMotion ? nil : .spring(duration: 0.28, bounce: 0.14), value: hdrDetailExpanded)
    }

    private func hdrValueColor(_ verdict: String) -> Color {
        switch verdict {
        case "worth": return .green
        case "caution": return .orange
        default: return Color(.systemGray2)
        }
    }

    private func hdrPillFill(_ verdict: String) -> Color {
        switch verdict {
        case "worth": return Color(red: 8 / 255, green: 24 / 255, blue: 14 / 255).opacity(0.78)
        case "caution": return Color(red: 28 / 255, green: 19 / 255, blue: 6 / 255).opacity(0.8)
        default: return Color(white: 0.08).opacity(0.78)
        }
    }

    private func hdrPillBorder(_ verdict: String) -> Color {
        switch verdict {
        case "worth": return Color.green.opacity(0.52)
        case "caution": return Color.orange.opacity(0.55)
        default: return Color.gray.opacity(0.42)
        }
    }
}

private struct HDRDetailPanel: View {
    let data: HDRInspection
    let inspect: (HDRInspection.Region) -> Void

    var body: some View {
        VStack(spacing: 0) {
            row(.highlights, "Highlights", percent(data.recoveredPct) + " recovered", .orange)
            Divider()
            row(.shadows, "Shadows", data.shadowPct < 0.1 ? "Little gain" :
                String(format: "~%.1f stops", data.shadowStops), .cyan)
            Divider()
            row(.motion, "Protected", percent(data.protectedPct), Color(red: 0.86, green: 0.66, blue: 1))
            if data.remainingPct > 0 {
                Divider()
                row(.remaining, "Unresolved", percent(data.remainingPct), .pink)
            }
            if data.excludedCount > 0 {
                Divider()
                Text("\(data.excludedCount) \(data.excludedCount == 1 ? "frame" : "frames") skipped · alignment")
                    .foregroundStyle(.yellow)
                    .frame(maxWidth: .infinity, minHeight: 34, alignment: .leading)
            }
        }
        .font(.caption.weight(.semibold))
        .monospacedDigit()
        .lineLimit(1).minimumScaleFactor(0.75)
        .padding(.horizontal, 12)
        .frame(maxWidth: 248)
        .background(Color.black.opacity(0.88), in: RoundedRectangle(cornerRadius: 12))
    }

    private func percent(_ x: Double) -> String {
        x > 0 && x < 0.1 ? "<0.1%" : String(format: "%.1f%%", x)
    }

    private func row(_ region: HDRInspection.Region, _ name: String, _ value: String, _ color: Color) -> some View {
        let available = data.point(for: region) != nil
        return Button { inspect(region) } label: {
            HStack(spacing: 5) {
                Text(name)
                Spacer(minLength: 2)
                Text(value)
                if available { Image(systemName: "chevron.right").font(.caption2) }
            }
            .foregroundStyle(color)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!available)
        .accessibilityHint(available ? "Inspect at 1:1" : "")
    }
}
