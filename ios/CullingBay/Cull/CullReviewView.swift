import CullingBayCore
import SwiftUI
import UIKit

/// Snapshot of rejects opened in the large rescue viewer so rescuing one doesn't shift indices.
private struct RejectRescueLaunch: Identifiable {
    let id = UUID()
    let frames: [Frame]
    let startIndex: Int
}

/// The end-of-day review: the counts, the budget, where the decisions have got to in Lightroom,
/// the kept stacks (with tap-to-drop when over budget), the unflagged photos, the rejects (with
/// large rescue viewer), Start over, and Send. Mirrors `vSummary` in `app.js`.
struct CullReviewView: View {
    @Environment(AppServices.self) private var services
    @Environment(CullRouter.self) private var router
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize
    let session: CullSessionModel
    @State private var isRefreshing = false
    @State private var confirmsReset = false
    @State private var rescueLaunch: RejectRescueLaunch?

    var body: some View {
        let summary = session.summary
        VStack(spacing: 0) {
            // A day with no photos has no cards to go back to.
            if let trim = session.trim {
                CullDayHeader(
                    title: "Trim " + session.title, backTitle: "Done", onBack: { session.endTrim() }
                ) {
                    Text(trim.subtitle)
                }
            } else {
                CullDayHeader(
                    title: session.title, backTitle: session.stacks.isEmpty ? nil : "Cards",
                    onBack: { session.backToCards() }
                ) {
                    Text(summary.subtitle)
                }
            }
            CullOfflineBanner(queue: session.queue)
            ScrollViewReader { scroller in
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        content(summary)
                    }
                    .padding(.horizontal, 12)
                    .padding(.bottom, 16)
                    .id("top")
                }
                .refreshable { await session.refresh() }
                // Trim opens on the stacks that can be dropped, wherever the review was scrolled to.
                .onChange(of: session.isTrimming) { _, _ in scroller.scrollTo("top", anchor: .top) }
                // Back from a photo's card: to where that photo is, not the top.
                .onAppear {
                    if let id = session.reviewFrameID { scroller.scrollTo(thumbID(id), anchor: .center) }
                }
            }
            .overlay(alignment: .bottom) {
                if rescueLaunch == nil {
                    CullToastView(session: session)
                        .padding(.horizontal, 12)
                        .padding(.bottom, 8)
                }
            }
            footer(summary)
        }
        // The receipts: which decisions Lightroom has taken. It waits for the taps to be saved first.
        .task { await session.refresh() }
        .onChange(of: router.dismissModalsToken) { _, _ in
            rescueLaunch = nil
            confirmsReset = false
        }
        .sheet(item: $rescueLaunch) { launch in
            CullRejectRescueView(
                session: session,
                frames: launch.frames,
                startIndex: launch.startIndex,
                onOpenCard: { frame in
                    rescueLaunch = nil
                    openCard(of: frame)
                })
        }
        .alert("Start this day over?", isPresented: $confirmsReset) {
            Button("Start over", role: .destructive) {
                Task {
                    if await session.resetDay() {
                        await services.cullDays.refresh()
                        services.offline.sync()
                    }
                }
            }
            Button("Cancel", role: .cancel) {}
        } message: {
            Text("This clears all phone decisions for this day and withdraws any queued Lightroom sync items.")
        }
    }

    // MARK: Content

    @ViewBuilder
    private func content(_ summary: CullSummary) -> some View {
        if let trim = session.trim {
            trimContent(trim)
        } else {
            reviewContent(summary)
        }
    }

    /// Trim: a tap drops a stack and a second tap puts it back. Stacks picked in Lightroom are
    /// shown below, out of reach.
    @ViewBuilder
    private func trimContent(_ trim: CullTrim) -> some View {
        Text(trim.hint)
            .font(.subheadline)
            .padding(.top, 10)
            .padding(.horizontal, 4)
        sectionLabel("Can be dropped here · \(trim.droppable.count)")
        if trim.droppable.isEmpty { noteText("Every kept stack is picked in Lightroom.") }
        grid {
            ForEach(trim.droppable) { item in
                Button { session.trimTap(stackAt: item.kept.stackIndex) } label: {
                    CullReviewThumb(
                        frame: item.kept.frame, label: item.kept.label,
                        style: item.isDropped ? .rejected : .dropTarget)
                }
                .buttonStyle(.plain)
                .accessibilityHint(item.isDropped ? "Puts this stack back" : "Drops this stack")
                .id(thumbID(item.kept.frame.id))
            }
        }
        if let note = trim.lightroomNote {
            sectionLabel("Picked in Lightroom · \(trim.lightroomPicked.count)")
            noteText(note)
            grid {
                ForEach(trim.lightroomPicked) { kept in
                    CullReviewThumb(
                        frame: kept.frame, label: kept.label, style: .locked, fromLightroom: true)
                }
            }
        }
    }

    @ViewBuilder
    private func reviewContent(_ summary: CullSummary) -> some View {
        // Taps the PC does not have yet, which a Send could not include. It goes once they are saved.
        let waiting = session.queue.pendingByDay[session.dayID] ?? 0
        if waiting > 0 {
            Text("\(waiting) tap" + (waiting == 1 ? "" : "s")
                + " on this phone, not saved to the PC yet. They go when the PC can be reached.")
                .font(.footnote)
                .foregroundStyle(Color.orange)
                .padding(.vertical, 6)
                .padding(.horizontal, 4)
        }
        if let problem = session.refreshError {
            Text(problem)
                .font(.footnote)
                .foregroundStyle(Color.yellow)
                .padding(.vertical, 6)
                .padding(.horizontal, 4)
        }
        if let text = summary.daySummary {
            Text(text)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .padding(.top, 4)
                .padding(.bottom, 10)
                .padding(.horizontal, 4)
        }
        counts(summary)
        if let heading = summary.budgetHeading {
            HStack(alignment: .firstTextBaseline) {
                sectionLabel(heading)
                Spacer(minLength: 8)
                Button(summary.trimLabel ?? "Trim") { session.startTrim() }
                .font(.caption.weight(.semibold))
                .foregroundStyle(Color.accentColor)
                .padding(.top, 16)
                .padding(.bottom, 8)
                .padding(.horizontal, 4)
            }
        } else if !summary.keptStacks.isEmpty {
            sectionLabel("Kept stacks")
        }
        if !summary.keptStacks.isEmpty {
            grid {
                ForEach(summary.keptStacks) { kept in
                    Button {
                        session.open(stackAt: kept.stackIndex, frameID: kept.frame.id)
                    } label: {
                        CullReviewThumb(
                            frame: kept.frame, label: kept.label, style: .kept,
                            fromLightroom: session.frameMark(kept.frame)?.fromLightroom == true)
                    }
                    .buttonStyle(.plain)
                    .contextMenu {
                        Button("Open card") {
                            session.open(stackAt: kept.stackIndex, frameID: kept.frame.id)
                        }
                    }
                    .id(thumbID(kept.frame.id))
                }
            }
        }
        if let note = summary.budgetNote {
            noteText(note)
        }
        // On a finished day these are the few that slipped through, so they come first. While
        // stacks are open there can be hundreds, so they go last.
        if summary.isFinished { unflaggedSection(summary) }
        if !summary.lightroomLines.isEmpty {
            sectionLabel("Lightroom")
            ForEach(Array(summary.lightroomLines.enumerated()), id: \.offset) { _, line in
                noteText(line)
            }
        }
        if !summary.won.isEmpty {
            sectionLabel("Your Lightroom flag won")
            grid {
                ForEach(summary.won) { won in
                    Button { openCard(of: won.frame) } label: {
                        CullReviewThumb(frame: won.frame, label: won.label, style: .won)
                    }
                    .buttonStyle(.plain)
                    .id(thumbID(won.frame.id))
                }
            }
            if let note = summary.wonNote {
                noteText(note)
            }
        }
        let allRejects = summary.rejectsFromBursts + summary.rejectsFromMerges + summary.rejectsOutright
        if allRejects.isEmpty {
            if summary.rejected == 0 { noteText("No rejects today.") }
        } else {
            Button {
                rescueLaunch = RejectRescueLaunch(frames: allRejects, startIndex: 0)
            } label: {
                HStack(spacing: 8) {
                    Image(systemName: "arrow.up.left.and.arrow.down.right")
                        .font(.subheadline.weight(.semibold))
                    Text("Review \(allRejects.count) reject\(allRejects.count == 1 ? "" : "s") large")
                        .font(.subheadline.weight(.semibold))
                    Spacer(minLength: 0)
                    Image(systemName: "chevron.right")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.tertiary)
                }
                .foregroundStyle(.white)
                .padding(.horizontal, 12)
                .frame(minHeight: 44)
                .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 12))
                .contentShape(RoundedRectangle(cornerRadius: 12))
            }
            .buttonStyle(.plain)
            .padding(.top, 14)

            if !summary.rejectsFromBursts.isEmpty {
                sectionLabel("From bursts · similar frame kept")
                rejectGrid(summary.rejectsFromBursts, allRejects: allRejects)
            }
            if !summary.rejectsFromMerges.isEmpty {
                sectionLabel("From HDR and panorama stacks")
                rejectGrid(summary.rejectsFromMerges, allRejects: allRejects)
            }
            if !summary.rejectsOutright.isEmpty {
                sectionLabel("Rejected outright")
                rejectGrid(summary.rejectsOutright, allRejects: allRejects)
            }
        }
        if !summary.mergeSources.isEmpty {
            sectionLabel("Merge sources · saved, not flagged")
            grid {
                ForEach(summary.mergeSources) { frame in
                    Button { openCard(of: frame) } label: {
                        CullReviewThumb(frame: frame, label: nil, style: .source)
                    }
                    .buttonStyle(.plain)
                    .id(thumbID(frame.id))
                }
            }
        }
        if !summary.isFinished { unflaggedSection(summary) }
        if !session.decisions.isEmpty && summary.landed == 0 && summary.conflicts == 0 {
            Button(role: .destructive) {
                confirmsReset = true
            } label: {
                HStack {
                    Spacer()
                    if session.isResetting {
                        ProgressView().tint(.red)
                    } else {
                        Label("Start this day over", systemImage: "arrow.counterclockwise")
                            .font(.subheadline.weight(.semibold))
                    }
                    Spacer()
                }
                .frame(minHeight: 46)
                .background(Color.red.opacity(0.14), in: RoundedRectangle(cornerRadius: 12))
                .overlay(RoundedRectangle(cornerRadius: 12).strokeBorder(Color.red.opacity(0.4), lineWidth: 1))
                .contentShape(RoundedRectangle(cornerRadius: 12))
            }
            .buttonStyle(.plain)
            .foregroundStyle(.red)
            .disabled(session.isResetting || session.isSending)
            .padding(.top, 20)
        }
    }

    /// The photos the Unflagged tile counts.
    @ViewBuilder
    private func unflaggedSection(_ summary: CullSummary) -> some View {
        if !summary.unflaggedFrames.isEmpty {
            sectionLabel("Unflagged")
            if summary.isFinished {
                noteText("All stacks are decided. These photos have no individual flag or rating.")
            }
            grid {
                ForEach(summary.unflaggedFrames) { item in
                    Button { openCard(of: item.frame) } label: {
                        CullReviewThumb(frame: item.frame, label: item.label, style: .unflagged)
                    }
                    .buttonStyle(.plain)
                    .id(thumbID(item.frame.id))
                }
            }
        }
    }

    private func counts(_ summary: CullSummary) -> some View {
        LazyVGrid(columns: [GridItem(.adaptive(minimum: typeSize.isAccessibilitySize ? 140 : 72), spacing: 6)], spacing: 6) {
            CullCountTile(value: summary.kept, label: "Kept")
            CullCountTile(value: summary.hero, label: "Hero")
            CullCountTile(value: summary.rejected, label: "Rejected")
            CullCountTile(value: summary.unflagged, label: "Unflagged")
        }
        .padding(.top, 6)
    }

    private func rejectGrid(_ frames: [Frame], allRejects: [Frame]) -> some View {
        grid {
            ForEach(frames) { frame in
                Button { openCard(of: frame) } label: {
                    CullReviewThumb(frame: frame, label: nil, style: .rejected,
                                    fromLightroom: session.frameMark(frame)?.fromLightroom == true)
                }
                .buttonStyle(.plain)
                .contextMenu {
                    Button("View large") {
                        let start = allRejects.firstIndex(where: { $0.id == frame.id }) ?? 0
                        rescueLaunch = RejectRescueLaunch(frames: allRejects, startIndex: start)
                    }
                    Button("Open card") { openCard(of: frame) }
                }
                .id(thumbID(frame.id))
            }
        }
    }

    /// Back to the card (or picker on the tapped sub-frame) of the stack this frame is in.
    private func openCard(of frame: Frame) {
        if let index = session.stackIndex(of: frame.id) { session.open(stackAt: index, frameID: frame.id) }
    }

    /// Where the page scrolls to for a photo. A string, so it can't be mistaken for a stack's position.
    private func thumbID(_ frameID: Int) -> String { "frame-\(frameID)" }

    private func grid<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        LazyVGrid(columns: Array(repeating: GridItem(.flexible(), spacing: 4), count: 4), spacing: 4) {
            content()
        }
    }

    private func sectionLabel(_ text: String) -> some View {
        Text(text)
            .font(.caption.weight(.bold))
            .textCase(.uppercase)
            .tracking(0.8)
            .foregroundStyle(.secondary)
            .padding(.top, 16)
            .padding(.bottom, 8)
            .padding(.horizontal, 4)
            .accessibilityAddTraits(.isHeader)
    }

    private func noteText(_ text: String) -> some View {
        Text(text)
            .font(.footnote)
            .foregroundStyle(.secondary)
            .padding(.vertical, 6)
            .padding(.horizontal, 4)
    }

    // MARK: Footer

    private func footer(_ summary: CullSummary) -> some View {
        if session.isTrimming {
            return AnyView(
                Button("Done trimming") { session.endTrim() }
                    .buttonStyle(CullFooterStyle(isPrimary: true))
                    .padding(.horizontal, 12)
                    .padding(.top, 10)
                    .padding(.bottom, 6)
                    .background(Color.black))
        }
        return AnyView(reviewFooter(summary))
    }

    private func reviewFooter(_ summary: CullSummary) -> some View {
        // With nothing to send, the way to the stacks left is the main button. With something
        // to send, Send stays the main button and the way to them is the row above it.
        let goesToOpen = summary.goToOpenLabel != nil && !summary.canSend
        return VStack(spacing: 8) {
            if let text = summary.statusText {
                Text(text)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity)
                    .padding(.vertical, 2)
            }
            if let label = summary.goToOpenLabel, summary.canSend {
                onwardRow(title: label, detail: nil) { session.goToFirstOpen() }
            } else if summary.isFinished, let next = services.cullDays.nextDay(after: session.dayID) {
                onwardRow(title: next.text, detail: nil) {
                    router.replaceCurrent(with: next.day, services: services)
                }
            }
            // At large text the main button has the row to itself and the other two share the one
            // below it, so the three take two rows rather than three.
            let main = Group {
                if goesToOpen, let label = summary.goToOpenLabel {
                    Button(label) { session.goToFirstOpen() }
                        .buttonStyle(CullFooterStyle(isPrimary: true))
                } else if summary.canSend {
                    Button {
                        Task {
                            await session.send()
                            // A sent day may no longer need keeping on the phone.
                            services.offline.sync()
                        }
                    } label: {
                        if session.isSending {
                            ProgressView().tint(.black)
                        } else {
                            Text(summary.sendLabel)
                        }
                    }
                    .buttonStyle(CullFooterStyle(isPrimary: true))
                    .disabled(!summary.canSend || session.isSending)
                    .accessibilityLabel(session.isSending ? "Sending" : summary.sendLabel)
                }
            }
            let back = Button("Back to days") { dismiss() }
                .buttonStyle(CullFooterStyle(isPrimary: false))
            if typeSize.isAccessibilitySize {
                VStack(spacing: 8) {
                    main
                    HStack(spacing: 8) {
                        back
                        refreshButton
                    }
                }
            } else {
                HStack(spacing: 8) {
                    back
                    refreshButton
                    main
                }
            }
        }
        .padding(.horizontal, 12)
        .padding(.top, 10)
        .padding(.bottom, 6)
        .background(Color.black)
    }

    /// A full-width row above the footer buttons that leads on: to the stacks left, or to the next day.
    private func onwardRow(title: String, detail: String?, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(title).font(.subheadline.weight(.semibold))
                    if let detail { Text(detail).font(.caption).foregroundStyle(.secondary) }
                }
                Spacer(minLength: 0)
                Image(systemName: "chevron.right")
                    .font(.footnote.weight(.semibold))
                    .foregroundStyle(Color.accentColor)
            }
            .foregroundStyle(.white)
            .padding(.horizontal, 14)
            .frame(maxWidth: .infinity, minHeight: 50, alignment: .leading)
            .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 14))
            .contentShape(RoundedRectangle(cornerRadius: 14))
        }
        .buttonStyle(.plain)
    }

    /// Loads the day again for the receipts, after waiting for the taps to be saved (the messages
    /// on this screen say to refresh). A small button beside the others, or a full one when the
    /// text is large.
    private var refreshButton: some View {
        Button {
            guard !isRefreshing else { return }
            isRefreshing = true
            Task {
                await session.refresh()
                isRefreshing = false
            }
        } label: {
            if isRefreshing {
                ProgressView().tint(.white)
            } else if typeSize.isAccessibilitySize {
                Text("Refresh")
            } else {
                Image(systemName: "arrow.clockwise")
            }
        }
        .buttonStyle(CullFooterStyle(isPrimary: false))
        .frame(maxWidth: typeSize.isAccessibilitySize ? .infinity : 58)
        .accessibilityLabel(isRefreshing ? "Refreshing" : "Refresh")
        .accessibilityHint("Checks what Lightroom has taken")
    }
}

/// Large reject review & rescue viewer (matching desktop `vLarge`): step through rejected photos
/// large with `←`/`→` or horizontal swipe, inspect camera details, and tap Rescue to pull a photo
/// back from the reject pile (`via: .rescue`).
private struct CullRejectRescueView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    let session: CullSessionModel
    let frames: [Frame]
    let onOpenCard: (Frame) -> Void
    @State private var index: Int
    @State private var dragOffset: CGFloat = 0
    @State private var detailsFor: PhotoInfoTarget?

    init(
        session: CullSessionModel, frames: [Frame], startIndex: Int,
        onOpenCard: @escaping (Frame) -> Void
    ) {
        self.session = session
        self.frames = frames
        self.onOpenCard = onOpenCard
        let clamped = frames.isEmpty ? 0 : min(max(startIndex, 0), frames.count - 1)
        _index = State(initialValue: clamped)
    }

    private var current: Frame? { frames.indices.contains(index) ? frames[index] : nil }

    var body: some View {
        NavigationStack {
            VStack(spacing: 0) {
                if let frame = current {
                    let decision = session.decisions[frame.id]
                    let isRescued = decision?.flag == .pick
                    let fromLR = session.frameMark(frame)?.fromLightroom == true
                    ZStack {
                        Color.black
                        RescueLargePhoto(
                            viewURL: rescueImageURL(for: frame, size: .view),
                            thumbURL: rescueImageURL(for: frame, size: .thumb))
                            .id(frame.id)
                            .offset(x: dragOffset)
                            .gesture(swipeGesture)
                        if isRescued {
                            Text("Rescued")
                                .font(.caption.weight(.bold))
                                .foregroundStyle(.black)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .background(Color.green, in: Capsule())
                                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing)
                                .padding(12)
                                .allowsHitTesting(false)
                        }
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .clipped()
                    .overlay(alignment: .bottom) {
                        CullToastView(session: session)
                            .padding(.horizontal, 12)
                            .padding(.bottom, 8)
                    }

                    VStack(spacing: 8) {
                        HStack(spacing: 4) {
                            VStack(alignment: .leading, spacing: 2) {
                                Text(frame.file)
                                    .font(.system(.caption, design: .monospaced).weight(.semibold))
                                    .foregroundStyle(.white)
                                    .lineLimit(1)
                                if fromLR {
                                    Text("Rejected · LR. Change this flag in Lightroom.")
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                } else if let note = decision?.note, !note.isEmpty {
                                    Text(note)
                                        .font(.caption2)
                                        .foregroundStyle(.secondary)
                                        .lineLimit(1)
                                }
                            }
                            Spacer(minLength: 4)
                            PhotoInfoButton {
                                detailsFor = PhotoInfoTarget(id: frame.id, file: frame.file)
                            }
                            .foregroundStyle(.secondary)
                        }
                        .padding(.horizontal, 14)

                        HStack(spacing: 8) {
                            Button { step(-1) } label: {
                                Image(systemName: "chevron.left")
                                    .font(.body.weight(.semibold))
                                    .frame(width: 50, height: 50)
                                    .background(Color(.systemGray5), in: RoundedRectangle(cornerRadius: 14))
                            }
                            .buttonStyle(.plain)
                            .foregroundStyle(.white)
                            .disabled(index == 0)
                            .opacity(index == 0 ? 0.35 : 1)
                            .accessibilityLabel("Previous reject")

                            Button {
                                if isRescued || fromLR {
                                    onOpenCard(frame)
                                } else {
                                    session.rescue(frameID: frame.id)
                                    advanceToNextRejected()
                                }
                            } label: {
                                Label(
                                    fromLR ? "Open card" : isRescued ? "Rescued · Open card" : "Rescue",
                                    systemImage: fromLR ? "photo" : isRescued ? "checkmark.circle.fill" : "arrow.uturn.up")
                                    .font(.subheadline.weight(.semibold))
                                    .foregroundStyle(isRescued ? Color.green : Color.black)
                                    .frame(maxWidth: .infinity, minHeight: 50)
                                    .background(
                                        isRescued ? Color.green.opacity(0.22) : Color.green,
                                        in: RoundedRectangle(cornerRadius: 14))
                                    .overlay {
                                        if isRescued {
                                            RoundedRectangle(cornerRadius: 14)
                                                .strokeBorder(Color.green, lineWidth: 1.5)
                                        }
                                    }
                            }
                            .buttonStyle(.plain)

                            Button { step(1) } label: {
                                Image(systemName: "chevron.right")
                                    .font(.body.weight(.semibold))
                                    .frame(width: 50, height: 50)
                                    .background(Color(.systemGray5), in: RoundedRectangle(cornerRadius: 14))
                            }
                            .buttonStyle(.plain)
                            .foregroundStyle(.white)
                            .disabled(index >= frames.count - 1)
                            .opacity(index >= frames.count - 1 ? 0.35 : 1)
                            .accessibilityLabel("Next reject")
                        }
                        .padding(.horizontal, 14)
                        .padding(.bottom, 8)
                    }
                    .padding(.top, 6)
                    .background(Color.black)
                }
            }
            .background(Color.black)
            .navigationTitle(frames.isEmpty ? "Rejects" : "Reject \(index + 1) of \(frames.count)")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    if let frame = current {
                        Button("Open card") { onOpenCard(frame) }
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .preferredColorScheme(.dark)
        .task(id: index) { await prefetchNeighbours() }
        .sheet(item: $detailsFor) { PhotoInfoSheet(target: $0) }
    }

    private var swipeGesture: some Gesture {
        DragGesture(minimumDistance: 12)
            .onChanged { value in
                let dx = value.translation.width, dy = value.translation.height
                guard abs(dx) > abs(dy) else { return }
                let atStart = index == 0 && dx > 0
                let atEnd = index >= frames.count - 1 && dx < 0
                dragOffset = (atStart || atEnd) ? dx * 0.25 : dx * 0.8
            }
            .onEnded { value in
                let dx = value.translation.width, dy = value.translation.height
                let predicted = value.predictedEndTranslation.width
                if abs(dx) > abs(dy), (abs(dx) > 45 || abs(predicted) > 120) {
                    let delta = dx < 0 ? 1 : -1
                    if frames.indices.contains(index + delta) {
                        step(delta)
                        dragOffset = 0
                        return
                    }
                }
                withAnimation(.spring(duration: 0.22)) { dragOffset = 0 }
            }
    }

    private func step(_ delta: Int) {
        let next = min(max(index + delta, 0), max(0, frames.count - 1))
        guard next != index else { return }
        withAnimation(.easeOut(duration: 0.14)) { index = next }
    }

    private func advanceToNextRejected() {
        for candidate in (index + 1)..<frames.count {
            if session.frameMark(frames[candidate])?.verdict == .reject {
                step(candidate - index)
                return
            }
        }
    }

    private func rescueImageURL(for frame: Frame, size: ImageSize) -> URL {
        let stack = session.stackIndex(of: frame.id).map { session.stacks[$0] }
        let merged = stack?.merged
        let pano = merged?.id == frame.id ? merged?.pano?.revision : nil
        let hdr: String?
        if size == .view, let merged, merged.kind == "hdr",
           let key = merged.hdrValue?.inspection?.key,
           merged.id == frame.id || merged.hdrValue?.baseID == frame.id {
            hdr = key
        } else {
            hdr = nil
        }
        return services.client.imageURL(id: frame.id, size: size, hdr: hdr, pano: pano)
    }

    private func prefetchNeighbours() async {
        do { try await Task.sleep(for: .milliseconds(80)) } catch { return }
        let loader = services.loader
        for neighbor in [index + 1, index - 1] where frames.indices.contains(neighbor) {
            let url = rescueImageURL(for: frames[neighbor], size: .view)
            _ = await ImagePipeline.load(url, maxPixel: ImagePixels.view, loader: loader)
        }
    }
}

private struct RescueLargePhoto: View {
    @Environment(AppServices.self) private var services
    let viewURL: URL
    let thumbURL: URL
    @State private var image: UIImage?

    init(viewURL: URL, thumbURL: URL) {
        self.viewURL = viewURL
        self.thumbURL = thumbURL
        _image = State(
            initialValue: DecodedImageCache.shared.image(for: viewURL, maxPixel: ImagePixels.view)
                ?? DecodedImageCache.shared.image(for: thumbURL, maxPixel: ImagePixels.thumb))
    }

    var body: some View {
        ZStack {
            if let image {
                Image(uiImage: image)
                    .resizable()
                    .scaledToFit()
            } else {
                ProgressView().tint(.white)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .task {
            if DecodedImageCache.shared.image(for: viewURL, maxPixel: ImagePixels.view) != nil { return }
            if image == nil,
               let thumb = await ImagePipeline.load(thumbURL, maxPixel: ImagePixels.thumb, loader: services.loader),
               !Task.isCancelled, image == nil {
                image = thumb.image
            }
            if let full = await ImagePipeline.load(viewURL, maxPixel: ImagePixels.view, loader: services.loader),
               !Task.isCancelled {
                image = full.image
            }
        }
    }
}

/// A number over a word: how many frames were kept, rejected and so on.
private struct CullCountTile: View {
    let value: Int
    let label: String

    var body: some View {
        VStack(spacing: 2) {
            Text("\(value)")
                .font(.system(.title, design: .default).weight(.heavy))
                .monospacedDigit()
                .minimumScaleFactor(0.6)
                .lineLimit(1)
            Text(label).font(.caption2).foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 10)
        .padding(.horizontal, 4)
        .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 12))
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(label), \(value)")
    }
}

/// One frame in a review list. A reject is dimmed with a red cross; a frame whose Lightroom flag
/// won shows what that flag was. An undecided frame has no mark.
private struct CullReviewThumb: View {
    enum Style {
        case kept, dropTarget, rejected, won, unflagged, source, locked
    }

    @Environment(AppServices.self) private var services
    let frame: Frame
    let label: String?
    let style: Style
    var fromLightroom = false

    var body: some View {
        Color.black
            .aspectRatio(3 / 2, contentMode: .fit)
            .overlay {
                RemoteImage(url: services.client.imageURL(id: frame.id, size: .thumb))
                    .opacity(style == .rejected ? 0.55 : style == .won ? 0.8 : style == .locked ? 0.5 : 1)
            }
            .overlay(alignment: .topLeading) {
                if fromLightroom { LightroomSourceBadge() }
            }
            .overlay(alignment: .topTrailing) {
                if style == .kept {
                    Image(systemName: "checkmark")
                        .font(.system(.caption2, weight: .heavy))
                        .foregroundStyle(Color.black)
                        .padding(4)
                        .background(Color.green, in: Circle())
                        .padding(3)
                } else if style == .dropTarget {
                    Image(systemName: "minus")
                        .font(.system(.caption2, weight: .heavy))
                        .foregroundStyle(Color.black)
                        .padding(4)
                        .background(Color.yellow, in: Circle())
                        .padding(3)
                } else if style == .rejected {
                    Image(systemName: "xmark")
                        .font(.system(.caption2, weight: .heavy))
                        .foregroundStyle(Color.white)
                        .padding(4)
                        .background(Color.red, in: Circle())
                        .padding(3)
                }
            }
            .overlay(alignment: .bottom) {
                if let label {
                    Text(label)
                        .font(.system(.caption2, weight: .semibold))
                        .lineLimit(2)
                        .minimumScaleFactor(0.8)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 4)
                        .padding(.vertical, 2)
                        .frame(maxWidth: .infinity)
                        .background(Color.black.opacity(0.7), in: RoundedRectangle(cornerRadius: 4))
                        .padding(3)
                }
            }
            // Labels on a thumbnail stay a size that leaves the picture to look at.
            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
            .clipShape(RoundedRectangle(cornerRadius: 4))
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(accessibilityText + (fromLightroom ? ", Lightroom" : ""))
            .accessibilityHint(style == .dropTarget ? "Drops this stack to trim over budget" : "Opens its card")
            .accessibilityAddTraits(style == .locked ? [] : .isButton)
    }

    private var accessibilityText: String {
        switch style {
        case .locked: "\(frame.file), picked in Lightroom, can't be dropped here" + (label.map { ", \($0)" } ?? "")
        case .kept, .dropTarget: "\(frame.file), kept" + (label.map { ", \($0)" } ?? "")
        case .rejected: "\(frame.file), rejected"
        case .won: "\(frame.file), \(label ?? "your Lightroom flag won")"
        case .source: "\(frame.file), merge source"
        case .unflagged: "\(frame.file), unflagged" + (label.map { ", \($0)" } ?? "")
        }
    }
}

/// The two buttons at the foot of the review, the picker and a card's focus check.
struct CullFooterStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled
    let isPrimary: Bool

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.subheadline.weight(.semibold))
            .multilineTextAlignment(.center)
            .foregroundStyle(isPrimary ? Color.black : Color.white)
            .frame(maxWidth: .infinity, minHeight: 50)
            .padding(.horizontal, 10)
            .background(
                isPrimary ? Color.white : Color(.systemGray5), in: RoundedRectangle(cornerRadius: 14))
            .overlay {
                if configuration.isPressed {
                    RoundedRectangle(cornerRadius: 14).fill(Color.gray.opacity(0.3))
                }
            }
            .opacity(isEnabled ? 1 : 0.4)
    }
}
