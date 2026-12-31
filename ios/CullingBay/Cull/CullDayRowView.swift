import CullingBayCore
import SwiftUI

/// One day in the list (`dayRow` in `app.js`): up to three thumbnails, the title, what is in it,
/// where, the day's summary or why a search found it, how far the culling has got, and a tag.
struct CullDayRowView: View {
    @Environment(AppServices.self) private var services
    let row: CullDayRow
    /// Frames of the day with a decision that only the phone has so far; 0 for none.
    var pendingTaps = 0
    let open: () -> Void
    @State private var asksToAdd = false
    @State private var isAdding = false
    @State private var addProblem: String?

    var body: some View {
        let days = services.cullDays
        let favorite = days.favoriteIDs.contains(row.id)
        HStack(spacing: 4) {
            VStack(alignment: .leading, spacing: 0) {
                Button(action: open) {
                    details
                }
                if let gap = CullLightroomGap(row.day) { lightroomChip(gap) }
            }
            VStack(spacing: 2) {
                Button {
                    days.toggleFavorite(row.id)
                    services.offline.selectionChanged()
                } label: {
                    Image(systemName: favorite ? "heart.fill" : "heart")
                        .font(.title3)
                        .foregroundStyle(favorite ? Color.pink : Color.secondary)
                        .frame(width: 44, height: 44)
                        .contentShape(Rectangle())
                }
                .accessibilityLabel(favorite ? "Remove \(row.title) from favorites" : "Favorite \(row.title)")
                status
            }
        }
        .buttonStyle(.plain)
        .padding(10)
        .background(Color(.secondarySystemBackground), in: RoundedRectangle(cornerRadius: 14))
    }

    private var details: some View {
        HStack(spacing: 12) {
            mosaic
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 3) {
                HStack(spacing: 5) {
                    Text(row.title).font(.subheadline.weight(.semibold))
                    if services.offline.savedDays.contains(row.day.day) {
                        Image(systemName: "arrow.down.circle.fill")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .accessibilityLabel("Saved on this phone")
                    }
                }
                Text(row.meta).font(.caption).foregroundStyle(.secondary)
                if let place = row.place {
                    Text(place).font(.caption).foregroundStyle(Color.accentColor)
                }
                if let why = row.why {
                    Text(why).font(.caption).lineLimit(2)
                } else if let summary = row.summary {
                    Text(summary).font(.caption).foregroundStyle(.secondary).lineLimit(3)
                }
                if row.showsBar {
                    CullDayBar(pc: row.pcFraction, phone: row.phoneFraction)
                        .padding(.top, 3)
                        .accessibilityLabel("Decided")
                        .accessibilityValue(row.barDescription)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }

    /// How many photos Lightroom doesn't have. A tap asks for them to be added.
    private func lightroomChip(_ gap: CullLightroomGap) -> some View {
        Button { asksToAdd = true } label: {
            HStack(spacing: 5) {
                if isAdding {
                    ProgressView().controlSize(.mini)
                } else {
                    Image(systemName: gap.isWaiting ? "clock" : "plus.circle")
                }
                Text(gap.text)
            }
            .font(.caption.weight(.semibold))
            .foregroundStyle(gap.isWaiting ? Color.secondary : Color.accentColor)
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .overlay(Capsule().strokeBorder(Color.secondary.opacity(0.5)))
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }
        .disabled(isAdding)
        .padding(.leading, 86)      // under the text, past the thumbnails
        .padding(.bottom, -8)
        .accessibilityHint(gap.isWaiting ? "Shows what it is waiting for" : "Adds them to Lightroom")
        .confirmationDialog(gap.question, isPresented: $asksToAdd, titleVisibility: .visible) {
            Button(gap.button) {
                isAdding = true
                Task {
                    addProblem = await services.cullDays.addToLightroom(row.id)
                    isAdding = false
                }
            }
        } message: {
            Text(gap.explanation)
        }
        .alert("Not added", isPresented: Binding(get: { addProblem != nil }, set: { if !$0 { addProblem = nil } })) {
            Button("OK", role: .cancel) {}
        } message: {
            Text(addProblem ?? "")
        }
    }

    @ViewBuilder
    private var status: some View {
        // Until the PC has the taps, that is the news, whatever else the row would say; the
        // percent and any Lightroom conflict warning stay visible above it.
        if pendingTaps > 0 {
            VStack(alignment: .trailing, spacing: 4) {
                if let tag = row.tag, tag.style == .normal || tag.style == .warn { CullTagView(tag: tag) }
                CullPhoneTagView(count: pendingTaps)
            }
        } else if let tag = row.tag {
            CullTagView(tag: tag)
        }
    }

    /// The first photo tall on the left, the next two stacked beside it.
    private var mosaic: some View {
        HStack(spacing: 2) {
            if let first = row.thumbs.first {
                thumb(first)
                    .frame(width: 38, height: 60)
                if row.thumbs.count > 1 {
                    VStack(spacing: 2) {
                        ForEach(Array(row.thumbs.dropFirst()), id: \.self) { id in
                            thumb(id)
                        }
                    }
                    .frame(width: 34, height: 60)
                }
            }
        }
        .frame(minWidth: 38, minHeight: 60)
        .background(Color.black)
        .clipShape(RoundedRectangle(cornerRadius: 8))
    }

    private func thumb(_ id: Int) -> some View {
        RemoteImage(url: services.client.imageURL(id: id, size: .thumb))
    }
}

/// `3 conflicts`, `Synced`, `Done`, or the percent decided.
struct CullTagView: View {
    let tag: CullDayRow.Tag

    var body: some View {
        Text(tag.text)
            .font(.caption2.weight(.bold))
            .lineLimit(1)
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .foregroundStyle(foreground)
            .background(background, in: Capsule())
    }

    private var foreground: Color {
        switch tag.style {
        case .warn: .black
        case .quiet: .secondary
        case .normal: .white
        }
    }

    private var background: Color {
        switch tag.style {
        case .warn: .yellow
        case .quiet: Color(.tertiarySystemFill)
        case .normal: .accentColor
        }
    }
}

/// How much of the day is decided: a gray track, green for what the PC has, then orange for what
/// only this phone has so far, in the colours of the tags.
struct CullDayBar: View {
    /// The PC's share, 0 to 1.
    let pc: Double
    /// The phone's share after it, 0 to 1.
    let phone: Double

    var body: some View {
        GeometryReader { geometry in
            let width = geometry.size.width
            let green = width * min(max(pc, 0), 1)
            let orange = width * min(max(phone, 0), 1 - min(max(pc, 0), 1))
            ZStack(alignment: .leading) {
                Capsule().fill(Color(.systemGray5))
                HStack(spacing: 0) {
                    Rectangle().fill(Color.green).frame(width: green)
                    Rectangle().fill(Color.orange).frame(width: orange)
                }
                .clipShape(Capsule())
            }
        }
        .frame(height: 4)
        .accessibilityElement(children: .ignore)
    }
}

/// `3 on this phone`: decisions the PC does not have yet. Orange, so it reads as not safe yet.
struct CullPhoneTagView: View {
    let count: Int

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: "iphone")
            Text("\(count) on this phone")
        }
        .font(.caption2.weight(.bold))
        .lineLimit(1)
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .foregroundStyle(Color.black)
        .background(Color.orange, in: Capsule())
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(count) on this phone, not saved to the PC yet")
    }
}
