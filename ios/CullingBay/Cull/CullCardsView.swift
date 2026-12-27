import CullingBayCore
import SwiftUI
import UIKit

/// How the next card arrives, so a swipe to the next one slides in from the right and a decision
/// rises into place (`enter-next`, `enter-prev` and `enter-dec` in `app.css`).
private enum CullArrival {
    case decided, next, previous
}

/// The cards: a top bar, the card with its photo, and the controls. A tap on the photo hides
/// the bars and controls so the photo fills the screen. Mirrors `vCull` in `app.js`.
struct CullCardsView: View {
    private struct PanoPollID: Equatable {
        let lead: Int
        let revision: String
        let busy: Bool
    }

    @Environment(AppServices.self) private var services
    @Environment(CullRouter.self) private var router
    @Environment(\.dismiss) private var dismiss
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.dynamicTypeSize) private var typeSize
    @Environment(\.verticalSizeClass) private var verticalSize
    let session: CullSessionModel
    @State private var chrome = true
    @State private var fullCanvas = false
    @State private var arrival = CullArrival.decided
    /// The photo the (i) sheet is open for: the frame the card showed when the button was tapped.
    @State private var detailsFor: PhotoInfoTarget?
    @State private var showsGrid = false
    /// The scene-strip photo under the finger, drawn over the card for as long as it is held.
    @State private var heldScene: CullSceneItem?
    /// Lifted panorama render-job polling state so hiding chrome never cancels an active render poll.
    @State private var editingPano: PanoramaRenderTarget?
    @State private var panoJobs: [String: String] = [:]
    @State private var panoRetryStatus = false

    private var currentPano: (stack: Stack, pano: PanoramaReview)? {
        guard let stack = session.currentStack, let pano = stack.merged?.pano else { return nil }
        return (stack, pano)
    }

    private func panoJobState(for pano: PanoramaReview) -> String {
        panoJobs[pano.revision] ?? pano.job
    }

    private var panoPollID: PanoPollID? {
        guard let (stack, pano) = currentPano, pano.retry else { return nil }
        let state = panoJobState(for: pano)
        let busy = state == "queued" || state == "running"
        return PanoPollID(lead: stack.lead, revision: pano.revision, busy: busy)
    }

    /// On an iPhone turned sideways the buttons and the strip stand in a column at the side, so the
    /// photo gets the height.
    private var landscape: Bool { verticalSize == .compact }

    var body: some View {
        Group {
            if landscape { landscapeBody } else { portraitBody }
        }
        .statusBarHidden(!chrome)
        .task(id: session.cursor) { await prefetch() }
        .onChange(of: session.cursor) { _, _ in heldScene = nil }
        .sensoryFeedback(.impact(weight: .light), trigger: heldScene?.id) { _, new in new != nil }
        .task(id: panoPollID) { await pollPanoramaRender() }
        .sheet(item: $detailsFor) { PhotoInfoSheet(target: $0) }
        .sheet(isPresented: $showsGrid) { CullDayGridView(session: session) }
        .sheet(item: $editingPano) { target in
            PanoramaRenderSheet(stack: target.stack, pano: target.pano) { state in
                panoJobs[target.pano.revision] = state
            }
        }
        .onChange(of: router.dismissModalsToken) { _, _ in
            detailsFor = nil
            showsGrid = false
            editingPano = nil
        }
    }

    /// Set while the card asks Keep RAW, Use merge or Keep both; its answers take the controls' place
    /// and stay when the bars are hidden, since nothing else on that card brings them back.
    private var question: CullRawOrMerge? { session.card?.rawOrMerge }

    private var portraitBody: some View {
        VStack(spacing: 0) {
            if chrome { topBar }
            stage
                .onChange(of: session.currentStack?.lead) { _, _ in
                    fullCanvas = false
                    panoRetryStatus = false
                }
            if chrome, question == nil, let (stack, pano) = currentPano {
                PanoramaActions(
                    session: session, stack: stack, pano: pano,
                    jobState: panoJobState(for: pano), retryStatus: panoRetryStatus,
                    fullCanvas: $fullCanvas,
                    onEdit: { editingPano = PanoramaRenderTarget(stack: stack, pano: pano) })
            }
            if chrome || question != nil, session.stacks.count > 1 {
                CullFilmstripScrubber(session: session)
                    .padding(.top, 4)
            }
            if let question {
                CullRawOrMergeButtons(session: session, question: question)
                    .padding(.top, 8)
                    .padding(.bottom, 4)
            } else if let card = session.card, chrome {
                fileLineRow(card)
                if let note = session.panoramaNote {
                    Text(note)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                        .lineLimit(2)
                        .minimumScaleFactor(0.8)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 12)
                        .padding(.bottom, 2)
                }
                CullControlsView(session: session, card: card, held: $heldScene)
                    .padding(.bottom, 4)
            }
        }
    }

    /// The file line, centred and one line tall. The 44 pt button stands on its end and reaches up
    /// over the photo's edge, not down: the star row is right below, and a tap that slipped onto
    /// its fifth star would keep the photo with five.
    private func fileLineRow(_ card: CullCard) -> some View {
        Text(card.fileLine)
            .font(.system(.caption2, design: .monospaced))
            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .minimumScaleFactor(0.7)
            .frame(maxWidth: .infinity)
            .padding(.horizontal, 44)
            .padding(.top, 4)
            .padding(.bottom, 4)
            .accessibilityHidden(true)
            .overlay(alignment: .bottomTrailing) {
                PhotoInfoButton(iconAlignment: .bottom) {
                    detailsFor = PhotoInfoTarget(id: card.frame.id, file: card.frame.file)
                }
                .foregroundStyle(.secondary)
                .padding(.trailing, 4)
            }
    }

    // MARK: Landscape

    private var landscapeBody: some View {
        HStack(spacing: 0) {
            VStack(spacing: 0) {
                if chrome { landscapeTop }
                stage
                    .onChange(of: session.currentStack?.lead) { _, _ in
                        fullCanvas = false
                        panoRetryStatus = false
                    }
                if chrome, question == nil, let (stack, pano) = currentPano {
                    PanoramaActions(
                        session: session, stack: stack, pano: pano,
                        jobState: panoJobState(for: pano), retryStatus: panoRetryStatus,
                        fullCanvas: $fullCanvas,
                        onEdit: { editingPano = PanoramaRenderTarget(stack: stack, pano: pano) })
                }
                if chrome || question != nil, let card = session.card {
                    HStack(spacing: 0) {
                        if session.stacks.count > 1 { CullFilmstripScrubber(session: session) }
                        Text(card.fileLine)
                            .font(.system(.caption2, design: .monospaced))
                            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .minimumScaleFactor(0.7)
                            .frame(maxWidth: session.stacks.count > 1 ? 190 : .infinity)
                            .padding(.leading, 8)
                            .accessibilityHidden(true)
                        // 44 pt to touch, reaching over the rows around it, so the row stays thin.
                        PhotoInfoButton(iconAlignment: .center) {
                            detailsFor = PhotoInfoTarget(id: card.frame.id, file: card.frame.file)
                        }
                        .foregroundStyle(.secondary)
                        .padding(.vertical, -8)
                    }
                    .frame(height: 28)
                }
            }
            if let question {
                CullRawOrMergeButtons(session: session, question: question, vertical: true)
                    .padding(.trailing, 6)
            } else if chrome, let card = session.card {
                CullControlsView(session: session, card: card, vertical: true, held: $heldScene)
                    .padding(.trailing, 6)
            }
        }
    }

    /// One row for the title, the goal and the buttons, with the progress line under it. At
    /// accessibility sizes there is no room for that, so the portrait bar is used.
    @ViewBuilder
    private var landscapeTop: some View {
        if typeSize.isAccessibilitySize {
            topBar
        } else {
            VStack(spacing: 0) {
                HStack(spacing: 4) {
                    headerBackButton
                    headerTitle(alignment: .leading)
                    Spacer(minLength: 4)
                    if let bar = session.budgetBar {
                        CullBudgetBarView(bar: bar) { session.explainGoal() }
                            .frame(maxWidth: 280)
                    }
                    if let link = session.likelyRejectsLink { likelyRejects(link) }
                    headerTrailingButtons
                }
                .padding(.horizontal, 8)
                .frame(minHeight: 44)
                CullProgressBar(fraction: session.progressFraction)
                CullOfflineBanner(queue: session.queue)
                if let link = session.newMergesLink { CullNewMergesLink(session: session, text: link) }
            }
            .transition(.opacity)
        }
    }

    // MARK: Panorama render polling

    private func pollPanoramaRender() async {
        guard let (stack, pano) = currentPano, pano.retry else { return }
        let state = panoJobState(for: pano)
        let busy = state == "queued" || state == "running"
        if !busy {
            guard let next = try? await services.client.panoramaState(id: stack.lead),
                  !Task.isCancelled, session.screen == .cards else { return }
            if next == "done", pano.job != "done" { await session.refresh() }
            panoJobs[pano.revision] = next
            return
        }
        while !Task.isCancelled {
            do {
                try await Task.sleep(for: .seconds(8))
                let next = try await services.client.panoramaState(id: stack.lead)
                guard !Task.isCancelled else { return }
                panoRetryStatus = false
                if next == "done" {
                    guard session.screen == .cards, session.currentStack?.lead == stack.lead else { continue }
                    await session.refresh()
                    if session.currentStack?.merged?.pano?.revision == pano.revision {
                        panoRetryStatus = true
                        continue
                    }
                }
                panoJobs[pano.revision] = next
                if next != "queued" && next != "running" { return }
            } catch {
                if Task.isCancelled { return }
                panoRetryStatus = true
            }
        }
    }

    // MARK: Top

    private var topBar: some View {
        VStack(spacing: 0) {
            cardsHeader
            CullProgressBar(fraction: session.progressFraction)
            // At large text the goal wraps and the link goes under it, so neither is cut short.
            let goalLayout = typeSize.isAccessibilitySize
                ? AnyLayout(VStackLayout(alignment: .leading, spacing: 0)) : AnyLayout(HStackLayout(spacing: 0))
            goalLayout {
                if let bar = session.budgetBar {
                    CullBudgetBarView(bar: bar) { session.explainGoal() }
                } else if !typeSize.isAccessibilitySize {
                    Spacer(minLength: 0)
                }
                if let link = session.likelyRejectsLink { likelyRejects(link) }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            CullOfflineBanner(queue: session.queue)
            if let link = session.newMergesLink { CullNewMergesLink(session: session, text: link) }
        }
        .transition(.opacity)
    }

    /// The way into the Likely rejects pass, at the end of the goal's line. It is 44 pt tall to
    /// touch, reaching over the lines around it, without making the bar taller.
    private func likelyRejects(_ text: String) -> some View {
        Button { session.openRejects() } label: {
            HStack(spacing: 3) {
                Text(text).monospacedDigit()
                Image(systemName: "chevron.right").imageScale(.small)
            }
            .font(.caption.weight(.semibold))
            .foregroundStyle(Color.accentColor)
            .lineLimit(1)
            .fixedSize()
            .padding(.leading, 4)
            .padding(.trailing, 14)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .padding(.top, 6)
        .padding(.vertical, -14)
        .accessibilityHint("Goes through the lowest-scored photos together")
    }

    @ViewBuilder
    private var cardsHeader: some View {
        if typeSize.isAccessibilitySize {
            VStack(alignment: .leading, spacing: 2) {
                HStack {
                    headerBackButton
                    Spacer(minLength: 4)
                    headerTrailingButtons
                }
                headerTitle(alignment: .leading)
            }
            .padding(.horizontal, 12)
            .padding(.bottom, 4)
        } else {
            HStack(spacing: 4) {
                headerBackButton
                headerTitle(alignment: .center)
                    .frame(maxWidth: .infinity)
                headerTrailingButtons
            }
            .padding(.horizontal, 12)
            .frame(minHeight: 48)
        }
    }

    private var headerBackButton: some View {
        Button {
            if session.openedFromReview { session.backToReview() } else { dismiss() }
        } label: {
            HStack(spacing: 3) {
                Image(systemName: "chevron.left").font(.body.weight(.semibold))
                Text(session.openedFromReview ? "Review" : "Days")
            }
            .frame(minWidth: 44, minHeight: 44, alignment: .leading)
            .contentShape(Rectangle())
        }
        .foregroundStyle(Color.accentColor)
    }

    private func headerTitle(alignment: HorizontalAlignment) -> some View {
        VStack(alignment: alignment, spacing: 2) {
            Text(session.title)
                .font(.headline)
                .lineLimit(typeSize.isAccessibilitySize ? 2 : 1)
                .minimumScaleFactor(0.75)
            Group {
                if let chip = session.matchesChip {
                    HStack(spacing: 4) {
                        Button(chip) { session.explainMatches() }
                            .font(.caption2.weight(.bold))
                            .foregroundStyle(Color.black)
                            .padding(.horizontal, 7)
                            .padding(.vertical, 3)
                            .background(Color.accentColor, in: Capsule())
                        Text("· \(session.toGoText)")
                    }
                } else {
                    Text(session.toGoText)
                }
            }
            .font(.caption)
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .minimumScaleFactor(0.8)
        }
    }

    private var headerTrailingButtons: some View {
        HStack(spacing: 0) {
            Button { showsGrid = true } label: {
                Image(systemName: "square.grid.2x2")
                    .font(.body.weight(.medium))
                    .frame(width: 40, height: 44)
                    .contentShape(Rectangle())
            }
            .foregroundStyle(Color.accentColor)
            .accessibilityLabel("Day grid")
            .accessibilityHint("Opens all stacks in a contact sheet")

            if !session.openedFromReview {
                Button { session.openReview() } label: {
                    Image(systemName: "checklist")
                        .font(.body.weight(.medium))
                        .frame(width: 40, height: 44)
                        .contentShape(Rectangle())
                }
                .foregroundStyle(Color.accentColor)
                .accessibilityLabel("Day review")
                .accessibilityHint("Opens the mid-day summary and rejects")
            }

            CullAFToggle()
        }
    }

    // MARK: Stage

    private var stage: some View {
        ZStack {
            if let card = session.card, let question = card.rawOrMerge {
                CullRawOrMergeView(card: card, question: question) { browse($0) }
            } else if let card = session.card {
                CullCardPage(
                    card: card, crop: fullCanvas ? nil : card.stack.merged?.pano?.safeCrop,
                    viewURL: services.client.imageURL(id: card.frame.id, size: .view, hdr: card.stack.merged?.hdrValue?.inspection?.key, pano: card.stack.merged?.pano?.revision),
                    thumbURL: services.client.imageURL(id: card.frame.id, size: .thumb, pano: card.stack.merged?.pano?.revision),
                    chrome: chrome,
                    onToggleChrome: toggleChrome,
                    onDecide: { decide(card.stack.id, $0) },
                    onBrowse: browse,
                    canGoPrevious: session.cursor > 0,
                    onFocus: { session.openFocus(tapped: $0) },
                    inspect: { session.openFocus(region: $0) })
                    .id("\(card.frame.id)-\(card.stack.merged?.pano?.revision ?? "")")
                    .transition(transition)
            }
            if let held = heldScene { heldPhoto(held) }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        // A card dragged or sent away is cut off at the edge of the stage, not drawn over the bars.
        .clipped()
        .overlay(alignment: .bottomLeading) {
            if chrome, let other = session.lookAlike, session.card?.status.isDone == false, session.card?.rawOrMerge == nil {
                Button { move(.next) { session.showLookAlike() } } label: {
                    Label("Look-alike", systemImage: "square.on.square")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6)
                        .background(Color.black.opacity(0.7), in: Capsule())
                        .frame(minHeight: 44)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .padding(.leading, 8)
                .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
                .accessibilityHint("Goes to a similar photo from this day, in stack \(other.id + 1)")
            }
        }
        .overlay(alignment: .bottom) {
            CullToastView(session: session)
                .padding(.horizontal, 12)
                .padding(.bottom, 8)
        }
    }

    /// A photo of the scene strip held down, large in the card's place: the thumbnail at once and
    /// the full picture over it as it comes (the card prefetched the next ones already). The card
    /// and the decisions underneath are not touched.
    private func heldPhoto(_ item: CullSceneItem) -> some View {
        let client = services.client
        let hdr = item.stack.merged?.hdrValue?.inspection?.key, pano = item.stack.merged?.pano?.revision
        return ZStack(alignment: .topLeading) {
            Color.black
            RemoteImage(url: client.imageURL(id: item.frame.id, size: .thumb, pano: pano), fit: true, backing: .clear)
            RemoteImage(
                url: client.imageURL(id: item.frame.id, size: .view, hdr: hdr, pano: pano),
                maxPixel: ImagePixels.view, fit: true, backing: .clear)
            Text(item.label)
                .font(.caption.weight(.bold))
                .foregroundStyle(.black)
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(Color.yellow, in: Capsule())
                .padding(8)
                .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
        }
        .id(item.frame.id)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }

    private var transition: AnyTransition {
        guard !reduceMotion else { return .identity }
        switch arrival {
        case .decided:
            return .asymmetric(
                insertion: .opacity.combined(with: .offset(y: 16)).combined(with: .scale(scale: 0.98)),
                removal: .identity)
        case .next:
            return .asymmetric(insertion: .opacity.combined(with: .offset(x: 42)), removal: .identity)
        case .previous:
            return .asymmetric(insertion: .opacity.combined(with: .offset(x: -42)), removal: .identity)
        }
    }

    // MARK: Actions

    private func toggleChrome() {
        withAnimation(reduceMotion ? nil : .easeInOut(duration: 0.2)) { chrome.toggle() }
    }

    /// A swipe's decision, once the card has gone. If you decided it another way meanwhile (a
    /// button while it was flying), the swipe is dropped rather than landing on the next stack.
    private func decide(_ stackID: Int, _ action: CullAction) {
        guard session.card?.stack.id == stackID else { return }
        if action == .choose {
            session.openPicker()
            return
        }
        move(.decided) {
            switch action {
            case .keep: session.keep()
            case .reject: session.reject()
            case .choose: break
            }
        }
    }

    private func browse(_ delta: Int) {
        move(delta > 0 ? .next : .previous) { session.go(delta) }
    }

    private func move(_ how: CullArrival, _ change: () -> Void) {
        arrival = how
        withAnimation(reduceMotion ? nil : .easeOut(duration: 0.1), change)
    }

    // MARK: Prefetch

    /// The next two stacks' pictures, decoded and kept, so swiping to them is instant
    /// (`prefetch` in `app.js`); and the thumbnails of the strip under a burst.
    private func prefetch() async {
        // Not before the card on screen has started its own request.
        do { try await Task.sleep(for: .milliseconds(80)) } catch { return }
        let client = services.client, loader = services.loader
        var wanted: [(url: URL, pixels: Int)] = []
        for stack in session.stacks.dropFirst(session.cursor + 1).prefix(2) {
            let frame = Self.shownFrame(of: stack, decisions: session.decisions)
            wanted.append((client.imageURL(id: frame.id, size: .view, hdr: stack.merged?.hdrValue?.inspection?.key, pano: stack.merged?.pano?.revision), ImagePixels.view))
            if stack.frames.count > 1 {
                for member in stack.frames.prefix(6) {
                    wanted.append((client.imageURL(id: member.id, size: .thumb), ImagePixels.thumb))
                }
            }
        }
        await withTaskGroup(of: Void.self) { group in
            for item in wanted {
                group.addTask { _ = await ImagePipeline.load(item.url, maxPixel: item.pixels, loader: loader) }
            }
        }
    }

    /// The frame a card shows, as `CullBoard.shown` says: the one kept, else the lead.
    private static func shownFrame(of stack: Stack, decisions: [Int: Decision]) -> Frame {
        if stack.frames.count == 1 { return stack.frames[0] }
        return stack.frames.first { decisions[$0.id]?.flag == .pick }
            ?? stack.frames.first { $0.id == stack.lead } ?? stack.frames[0]
    }
}

/// Slim color-coded filmstrip scrubber bar for jumping quickly across large days without swiping
/// one stack at a time. Dragging shows a floating thumbnail + stack index preview and commits on release.
private struct CullFilmstripScrubber: View {
    @Environment(AppServices.self) private var services
    let session: CullSessionModel
    @State private var scrubIndex: Int?

    private var count: Int { session.stacks.count }
    private var activeIndex: Int { scrubIndex ?? session.cursor }

    var body: some View {
        GeometryReader { geometry in
            let verdicts = (0..<count).map { session.stackVerdict(at: $0) }
            let width = max(1, geometry.size.width)
            let fraction = count > 1 ? CGFloat(activeIndex) / CGFloat(count - 1) : 0
            let thumbX = min(max(7, fraction * width), max(7, width - 7))
            ZStack(alignment: .leading) {
                Canvas { context, size in
                    let total = verdicts.count
                    guard total > 0 else { return }
                    let segWidth = size.width / CGFloat(total)
                    for i in 0..<total {
                        let color: Color
                        switch verdicts[i] {
                        case .keep: color = Color.green.opacity(0.85)
                        case .hero: color = Color.yellow.opacity(0.95)
                        case .reject: color = Color.red.opacity(0.6)
                        case nil: color = Color.white.opacity(0.22)
                        }
                        let rect = CGRect(
                            x: CGFloat(i) * segWidth,
                            y: 0,
                            width: max(segWidth - (total <= 80 ? 1 : 0), 1),
                            height: size.height)
                        context.fill(Path(rect), with: .color(color))
                    }
                }
                .frame(height: 6)
                .clipShape(Capsule())

                Circle()
                    .fill(Color.white)
                    .shadow(color: .black.opacity(0.5), radius: 2)
                    .frame(width: scrubIndex == nil ? 12 : 16, height: scrubIndex == nil ? 12 : 16)
                    .position(x: thumbX, y: geometry.size.height / 2)
            }
            .contentShape(Rectangle())
            .gesture(
                DragGesture(minimumDistance: 0)
                    .onChanged { value in
                        let next = index(for: value.location.x, in: width)
                        if scrubIndex != next {
                            if scrubIndex == nil {
                                UIImpactFeedbackGenerator(style: .light).impactOccurred()
                            } else if abs((scrubIndex ?? next) - next) >= 1 && count <= 40 {
                                UISelectionFeedbackGenerator().selectionChanged()
                            }
                            scrubIndex = next
                        }
                    }
                    .onEnded { value in
                        let target = index(for: value.location.x, in: width)
                        scrubIndex = nil
                        if target != session.cursor {
                            session.jump(toStackAt: target)
                        }
                    }
            )
            .overlay(alignment: .topLeading) {
                if let idx = scrubIndex, let frame = session.shownFrame(at: idx) {
                    let previewWidth: CGFloat = 124
                    let clampedX = min(max(0, thumbX - previewWidth / 2), max(0, width - previewWidth))
                    HStack(spacing: 6) {
                        RemoteImage(url: services.client.imageURL(
                            id: frame.id, size: .thumb,
                            pano: session.stacks[idx].merged?.pano?.revision))
                            .id(frame.id)
                            .frame(width: 42, height: 28)
                            .clipShape(RoundedRectangle(cornerRadius: 4))
                        VStack(alignment: .leading, spacing: 1) {
                            Text("\(idx + 1)/\(count)")
                                .font(.caption2.weight(.bold).monospacedDigit())
                                .foregroundStyle(.white)
                            Text(CullFormat.stem(frame.file))
                                .font(.system(size: 9, design: .monospaced))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                        }
                    }
                    .padding(5)
                    .frame(width: previewWidth, alignment: .leading)
                    .background(Color(white: 0.12).opacity(0.95), in: RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(Color.white.opacity(0.2), lineWidth: 1))
                    .offset(x: clampedX, y: -46)
                    .allowsHitTesting(false)
                }
            }
        }
        .frame(height: 24)
        .padding(.horizontal, 14)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Stack scrubber")
        .accessibilityValue("Stack \(session.cursor + 1) of \(count)")
        .accessibilityAdjustableAction { direction in
            switch direction {
            case .increment: session.jump(toStackAt: min(count - 1, session.cursor + 1))
            case .decrement: session.jump(toStackAt: max(0, session.cursor - 1))
            @unknown default: break
            }
        }
    }

    private func index(for x: CGFloat, in width: CGFloat) -> Int {
        guard count > 1 else { return 0 }
        let ratio = min(max(x / max(width, 1), 0), 1)
        return Int((ratio * CGFloat(count - 1)).rounded())
    }
}

/// How many stacks are decided, as a thin line under the top bar.
struct CullProgressBar: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    let fraction: Double

    var body: some View {
        GeometryReader { geometry in
            ZStack(alignment: .leading) {
                Rectangle().fill(Color.white.opacity(0.2))
                Rectangle().fill(Color.white)
                    .frame(width: geometry.size.width * min(max(fraction, 0), 1))
            }
        }
        .frame(height: 2)
        .padding(.horizontal, 12)
        .animation(reduceMotion ? nil : .easeOut(duration: 0.25), value: fraction)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("Progress")
        .accessibilityValue("\(Int((fraction * 100).rounded())) percent decided")
    }
}

/// `Kept 4 of 5`, with a bar that fills as stacks are kept and turns amber over the goal. A tap
/// says what the goal is based on, in a toast; it decides nothing.
struct CullBudgetBarView: View {
    @Environment(\.dynamicTypeSize) private var typeSize
    let bar: CullBudgetBar
    let onExplain: () -> Void

    var body: some View {
        Button(action: onExplain) { content }
            .buttonStyle(.plain)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Goal")
            .accessibilityValue("\(bar.text). \(bar.explanation)")
            .accessibilityHint("Shows what the goal is based on")
            .accessibilityAddTraits(.isButton)
    }

    private var content: some View {
        // At large text the words wrap whole and the bar goes under them.
        let layout = typeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: 4)) : AnyLayout(HStackLayout(spacing: 10))
        return layout {
            Text(bar.text)
                .font(.caption.weight(.semibold))
                .foregroundStyle(bar.isOver ? Color.yellow : Color.primary)
                .lineLimit(typeSize.isAccessibilitySize ? nil : 1)
                .minimumScaleFactor(0.8)
                .fixedSize(horizontal: false, vertical: true)
                .multilineTextAlignment(.leading)
                .layoutPriority(1)
            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.white.opacity(0.2))
                    Capsule().fill(bar.isOver ? Color.yellow : Color.green)
                        .frame(width: geometry.size.width * min(max(bar.fraction, 0), 1))
                }
            }
            .frame(height: 4)
        }
        .padding(.horizontal, 14)
        .padding(.top, 6)
        .contentShape(Rectangle())
    }
}
