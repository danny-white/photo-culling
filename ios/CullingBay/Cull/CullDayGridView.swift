import CullingBayCore
import SwiftUI

/// Full-day contact sheet for jumping directly to any stack in the day, with All / Picks /
/// Rejects / Unflagged filters.
struct CullDayGridView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    let session: CullSessionModel
    /// False until the grid has appeared, so it opens on the remembered filter (or All when that is empty).
    @State private var restored = false

    /// The filter lives in the session, so it is still there when the grid opens again on this day.
    private var filter: CullSessionModel.GridFilter {
        restored ? session.gridFilter : session.restoredGridFilter
    }

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 3), count: 4)

    var body: some View {
        let counts = session.gridCounts()
        let items = session.gridItems(filter: filter)
        NavigationStack {
            VStack(spacing: 0) {
                filterBar(counts: counts)
                if session.canOrderByScore {
                    Picker("Order", selection: Binding(
                        get: { session.isBestFirst }, set: { session.setBestFirst($0) }
                    )) {
                        Text("Shot order").tag(false)
                        Text("Best scenes first").tag(true)
                    }
                    .pickerStyle(.segmented)
                    .padding(.horizontal, 10)
                    .padding(.bottom, 6)
                }
                if items.isEmpty {
                    Text(emptyMessage)
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ScrollViewReader { proxy in
                        ScrollView {
                            LazyVGrid(columns: columns, spacing: 3) {
                                ForEach(items) { item in
                                    Button {
                                        session.gridAnchorStackID = item.id
                                        session.jump(toStackAt: item.stackIndex)
                                        dismiss()
                                    } label: {
                                        gridCell(item)
                                    }
                                    .buttonStyle(.plain)
                                    .contextMenu { choiceButtons(item) }
                                    .accessibilityActions { choiceButtons(item) }
                                    // The stack, not its place: a place stays the same when the order changes.
                                    .id(item.id)
                                }
                            }
                            .padding(.horizontal, 8)
                            .padding(.vertical, 8)
                        }
                        .onAppear {
                            if let target = items.first(where: \.isCurrent)
                                ?? items.first(where: { $0.id == session.gridAnchorStackID }) {
                                proxy.scrollTo(target.id, anchor: .center)
                            }
                        }
                        .onChange(of: session.isBestFirst) {
                            if let first = session.gridItems(filter: filter).first {
                                proxy.scrollTo(first.id, anchor: .top)
                            }
                        }
                    }
                }
            }
            .background(Color.black)
            .overlay(alignment: .bottom) {
                CullToastView(session: session)
                    .padding(.horizontal, 12)
                    .padding(.bottom, 8)
            }
            .navigationTitle(session.title)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button("Review") {
                        dismiss()
                        session.openReview()
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") { dismiss() }
                }
            }
        }
        .preferredColorScheme(.dark)
        .onAppear {
            session.gridFilter = session.restoredGridFilter
            restored = true
        }
    }

    /// What a hold on a tile offers: the same choices, and the same decisions, as its card.
    @ViewBuilder
    private func choiceButtons(_ item: CullSessionModel.GridTile) -> some View {
        ForEach(session.gridChoices(forStackAt: item.stackIndex)) { choice in
            Button(role: choice == .reject ? .destructive : nil) {
                session.decideInGrid(choice, stackAt: item.stackIndex)
                if choice == .choose { dismiss() }
            } label: {
                Label(choiceTitle(choice, item), systemImage: choiceIcon(choice))
            }
        }
    }

    private func choiceTitle(_ choice: CullSessionModel.GridChoice, _ item: CullSessionModel.GridTile) -> String {
        switch choice {
        case .keep: "Keep"
        case .reject: item.stack.frames.count > 1 ? "Reject all \(item.stack.frames.count)" : "Reject"
        case .choose: item.stack.merged.map { "Sources (\($0.sourceCount))" } ?? "Choose"
        case .keepRaw: "Keep RAW"
        case .useMerge: "Use merge"
        case .keepBoth: "Keep both"
        }
    }

    private func choiceIcon(_ choice: CullSessionModel.GridChoice) -> String {
        switch choice {
        case .keep: "checkmark"
        case .reject: "xmark"
        case .choose: "rectangle.stack"
        case .keepRaw: "camera"
        case .useMerge: "rectangle.stack"
        case .keepBoth: "square.on.square"
        }
    }

    private func filterBar(counts: (all: Int, picks: Int, rejects: Int, unflagged: Int)) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                filterChip(.all, count: counts.all, tint: .white)
                filterChip(.unflagged, count: counts.unflagged, tint: Color(.systemGray))
                if session.likelyRejectCount > 0 || filter == .likelyRejects {
                    filterChip(.likelyRejects, count: session.likelyRejectCount, tint: .white)
                }
                filterChip(.picks, count: counts.picks, tint: .green)
                filterChip(.rejects, count: counts.rejects, tint: .red)
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 8)
        }
        .background(Color.black)
    }

    private func filterChip(_ kind: CullSessionModel.GridFilter, count: Int, tint: Color) -> some View {
        let active = filter == kind
        return Button {
            session.gridFilter = kind
            restored = true
        } label: {
            Text("\(kind.label) \(count)")
                .font(.caption.weight(.semibold))
                .monospacedDigit()
                .foregroundStyle(active ? Color.black : Color.white)
                .padding(.horizontal, 12)
                .frame(minHeight: 36)
                .background(active ? tint : Color.white.opacity(0.12), in: Capsule())
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(active ? .isSelected : [])
    }

    private func gridCell(_ item: CullSessionModel.GridTile) -> some View {
        let verdict = item.status.verdict
        return Color.black
            .aspectRatio(3 / 2, contentMode: .fit)
            .overlay {
                RemoteImage(url: services.client.imageURL(
                    id: item.frame.id, size: .thumb, pano: item.stack.merged?.pano?.revision))
                    .id(item.frame.id)
                    .opacity(verdict == .reject ? 0.42 : 1)
            }
            .overlay(alignment: .topLeading) {
                if item.status.source == .lightroom { LightroomSourceBadge() }
            }
            .overlay(alignment: .topTrailing) {
                if let verdict {
                    Image(systemName: verdict == .reject ? "xmark" : (verdict == .hero ? "star.fill" : "checkmark"))
                        .font(.system(size: 9, weight: .heavy))
                        .foregroundStyle(verdict == .reject ? Color.white : Color.black)
                        .padding(4)
                        .background(CullStyle.color(verdict), in: Circle())
                        .padding(3)
                }
            }
            .overlay(alignment: .bottomLeading) {
                if let merged = item.stack.merged {
                    Text(merged.label)
                        .font(.system(size: 9, weight: .bold))
                        .foregroundStyle(.white)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 2)
                        .background(Color.black.opacity(0.75), in: Capsule())
                        .padding(3)
                } else if item.stack.frames.count > 1 {
                    HStack(spacing: 2) {
                        Image(systemName: "rectangle.stack")
                        Text("\(item.stack.frames.count)")
                    }
                    .font(.system(size: 9, weight: .bold))
                    .foregroundStyle(.white)
                    .padding(.horizontal, 5)
                    .padding(.vertical, 2)
                    .background(Color.black.opacity(0.75), in: Capsule())
                    .padding(3)
                }
            }
            .overlay(alignment: .bottomTrailing) {
                if item.stars > 0 {
                    Text(CullFormat.starText(item.stars))
                        .font(.system(size: 8))
                        .foregroundStyle(.yellow)
                        .padding(.horizontal, 4)
                        .padding(.vertical, 1)
                        .background(Color.black.opacity(0.7), in: Capsule())
                        .padding(3)
                } else {
                    Text("\(item.stackIndex + 1)")
                        .font(.system(size: 9, weight: .semibold, design: .monospaced))
                        .foregroundStyle(Color.white.opacity(0.8))
                        .padding(.horizontal, 4)
                        .padding(.vertical, 1)
                        .background(Color.black.opacity(0.6), in: Capsule())
                        .padding(3)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 4))
            .overlay {
                if item.isCurrent {
                    RoundedRectangle(cornerRadius: 4)
                        .strokeBorder(Color.white, lineWidth: 2.5)
                } else if let verdict {
                    RoundedRectangle(cornerRadius: 4)
                        .strokeBorder(CullStyle.color(verdict).opacity(0.6), lineWidth: 1)
                }
            }
            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(cellAccessibilityLabel(item))
            .accessibilityHint("Jumps to this stack")
    }

    private func cellAccessibilityLabel(_ item: CullSessionModel.GridTile) -> String {
        var parts = ["Stack \(item.stackIndex + 1)", item.frame.file]
        if let verdict = item.status.verdict {
            parts.append(verdict == .reject ? "rejected" : (verdict == .hero ? "hero" : "kept"))
        } else {
            parts.append("unflagged")
        }
        if item.status.source == .lightroom { parts.append("Lightroom") }
        if item.isCurrent { parts.append("current") }
        return parts.joined(separator: ", ")
    }

    private var emptyMessage: String {
        switch filter {
        case .all: "No photos in this day."
        case .picks: "No picks yet."
        case .rejects: "No rejects yet."
        case .unflagged: "Every stack is decided."
        case .likelyRejects: "No likely rejects left."
        }
    }
}
