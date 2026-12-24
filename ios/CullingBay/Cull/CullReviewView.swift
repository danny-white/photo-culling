import CullingBayCore
import SwiftUI

/// The end-of-day review: the counts, the budget, where the decisions have got to in Lightroom,
/// the kept stacks, the unflagged photos and the rejects, and Send. Mirrors `vSummary` in `app.js`. Tapping any small
/// card goes back to that stack's card, to look again or change it there. Dropping a stack over
/// budget and Start over come in phase 4.
struct CullReviewView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @Environment(\.dynamicTypeSize) private var typeSize
    let session: CullSessionModel
    @State private var isRefreshing = false

    var body: some View {
        let summary = session.summary
        VStack(spacing: 0) {
            // A day with no photos has no cards to go back to.
            CullDayHeader(
                title: session.title, backTitle: session.stacks.isEmpty ? nil : "Cards",
                onBack: { session.backToCards() }
            ) {
                Text(summary.subtitle)
            }
            CullOfflineBanner(queue: session.queue)
            ScrollViewReader { scroller in
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        content(summary)
                    }
                    .padding(.horizontal, 12)
                    .padding(.bottom, 16)
                }
                .refreshable { await session.refresh() }
                // Back from a photo's card: to where that photo is, not the top.
                .onAppear {
                    if let id = session.reviewFrameID { scroller.scrollTo(thumbID(id), anchor: .center) }
                }
            }
            .overlay(alignment: .bottom) {
                CullToastView(session: session)
                    .padding(.horizontal, 12)
                    .padding(.bottom, 8)
            }
            footer(summary)
        }
        // The receipts: which decisions Lightroom has taken. It waits for the taps to be saved first.
        .task { await session.refresh() }
    }

    // MARK: Content

    @ViewBuilder
    private func content(_ summary: CullSummary) -> some View {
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
            sectionLabel(heading)
        } else if !summary.keptStacks.isEmpty {
            sectionLabel("Kept")
        }
        if !summary.keptStacks.isEmpty {
            grid {
                ForEach(summary.keptStacks) { kept in
                    Button { session.open(stackAt: kept.stackIndex, frameID: kept.frame.id) } label: {
                        CullReviewThumb(frame: kept.frame, label: kept.label, style: .kept)
                    }
                    .buttonStyle(.plain)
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
        if summary.rejectsFromBursts.isEmpty && summary.rejectsFromMerges.isEmpty && summary.rejectsOutright.isEmpty {
            noteText("No rejects today.")
        } else {
            if !summary.rejectsFromBursts.isEmpty {
                sectionLabel("From bursts · similar frame kept")
                rejectGrid(summary.rejectsFromBursts)
            }
            if !summary.rejectsFromMerges.isEmpty {
                sectionLabel("From HDR and panorama stacks")
                rejectGrid(summary.rejectsFromMerges)
            }
            if !summary.rejectsOutright.isEmpty {
                sectionLabel("Rejected outright")
                rejectGrid(summary.rejectsOutright)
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
    }

    /// The photos the Unflagged tile counts.
    @ViewBuilder
    private func unflaggedSection(_ summary: CullSummary) -> some View {
        if !summary.unflaggedFrames.isEmpty {
            sectionLabel("Unflagged")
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

    private func rejectGrid(_ frames: [Frame]) -> some View {
        grid {
            ForEach(frames) { frame in
                Button { openCard(of: frame) } label: {
                    CullReviewThumb(frame: frame, label: nil, style: .rejected)
                }
                .buttonStyle(.plain)
                .id(thumbID(frame.id))
            }
        }
    }

    /// Back to the card of the stack this frame is in.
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
        let layout = typeSize.isAccessibilitySize
            ? AnyLayout(VStackLayout(spacing: 8)) : AnyLayout(HStackLayout(spacing: 8))
        return layout {
            Button("Back to days") { dismiss() }
                .buttonStyle(CullFooterStyle(isPrimary: false))
            refreshButton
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
        .padding(.horizontal, 12)
        .padding(.top, 10)
        .padding(.bottom, 6)
        .background(Color.black)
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
        case kept, rejected, won, unflagged, source
    }

    @Environment(AppServices.self) private var services
    let frame: Frame
    let label: String?
    let style: Style

    var body: some View {
        Color.black
            .aspectRatio(3 / 2, contentMode: .fit)
            .overlay {
                RemoteImage(url: services.client.imageURL(id: frame.id, size: .thumb))
                    .opacity(style == .rejected ? 0.55 : style == .won ? 0.8 : 1)
            }
            .overlay(alignment: .topTrailing) {
                if style == .kept {
                    Image(systemName: "checkmark")
                        .font(.system(.caption2, weight: .heavy))
                        .foregroundStyle(Color.black)
                        .padding(4)
                        .background(Color.green, in: Circle())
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
            .accessibilityLabel(accessibilityText)
            .accessibilityHint("Opens its card")
            .accessibilityAddTraits(.isButton)
    }

    private var accessibilityText: String {
        switch style {
        case .kept: "\(frame.file), kept" + (label.map { ", \($0)" } ?? "")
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
