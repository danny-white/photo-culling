import CullingBayCore
import SwiftUI

// DAN-541 and DAN-542: the card that asks Keep RAW, Use merge or Keep both, the New merges grid, and the link to it.

// MARK: The RAW or the merge

/// A merge that arrived after you picked one of its RAWs in Lightroom: both photos side by side, a tap on either
/// shows it large, and Undo, Keep RAW, Use merge and Keep both under them. It takes the card's place.
struct CullRawOrMergeView: View {
    @Environment(AppServices.self) private var services
    let session: CullSessionModel
    let card: CullCard
    let question: CullRawOrMerge
    @State private var large: Frame?

    var body: some View {
        VStack(spacing: 10) {
            Text(question.title)
                .font(.title3.weight(.bold))
                .frame(maxWidth: .infinity, alignment: .leading)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, 16)
                .padding(.top, 8)
            HStack(alignment: .top, spacing: 8) {
                side(question.raw, title: "RAW", note: question.rawNote, tint: .green)
                side(question.merge, title: question.kind, note: question.mergeNote, tint: .secondary)
            }
            .padding(.horizontal, 8)
            Text("Tap either photo to see it large")
                .font(.footnote)
                .foregroundStyle(.secondary)
            Spacer(minLength: 0)
            HStack(spacing: 8) {
                CullControlButton(title: "Undo", systemImage: "arrow.uturn.backward", tint: .secondary, isOn: false) {
                    session.undo()
                }
                .disabled(!session.canUndo)
                CullControlButton(title: "Keep RAW", systemImage: "camera", tint: .green, isOn: false) {
                    session.keepRaw()
                }
                .accessibilityHint("Rejects the merge and leaves the RAW as you picked it")
                CullControlButton(title: "Use merge", systemImage: "rectangle.stack", tint: .green, isOn: false) {
                    session.useMerge()
                }
                .accessibilityHint("Keeps the merge and saves its other source RAWs unflagged")
                CullControlButton(title: "Keep both", systemImage: "square.on.square", tint: .green, isOn: false) {
                    session.keepBoth()
                }
                .accessibilityHint("Keeps the merge and leaves the RAW alone")
            }
            .padding(.horizontal, 12)
            .padding(.bottom, 4)
            .dynamicTypeSize(...DynamicTypeSize.accessibility2)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .overlay {
            if let large {
                CullLargePhoto(frame: large, stack: card.stack) { self.large = nil }
            }
        }
    }

    private func side(_ frame: Frame, title: String, note: String, tint: Color) -> some View {
        VStack(spacing: 6) {
            RemoteImage(
                url: services.client.imageURL(id: frame.id, size: .thumb, pano: card.stack.merged?.pano?.revision),
                fit: true, backing: Color(.systemGray6))
                .id(frame.id)
                .frame(maxWidth: .infinity)
                .frame(height: 300)
                .clipShape(RoundedRectangle(cornerRadius: 10))
                .contentShape(Rectangle())
                .onTapGesture { large = frame }
                .accessibilityElement(children: .ignore)
                .accessibilityLabel("\(title), \(frame.file). \(note)")
                .accessibilityHint("Shows it large")
                .accessibilityAddTraits(.isButton)
            Text(title).font(.headline)
            Text(note).font(.subheadline).foregroundStyle(tint).multilineTextAlignment(.center)
        }
        .frame(maxWidth: .infinity)
        .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
    }
}

/// A photo large over the screen, the thumbnail at once and the full picture over it as it comes. A tap closes it.
private struct CullLargePhoto: View {
    @Environment(AppServices.self) private var services
    let frame: Frame
    let stack: Stack
    let close: () -> Void

    var body: some View {
        let client = services.client
        let pano = frame.isMerged == true ? stack.merged?.pano?.revision : nil
        let hdr = frame.isMerged == true ? stack.merged?.hdrValue?.inspection?.key : nil
        ZStack(alignment: .topLeading) {
            Color.black
            RemoteImage(url: client.imageURL(id: frame.id, size: .thumb, pano: pano), fit: true, backing: .clear)
            RemoteImage(
                url: client.imageURL(id: frame.id, size: .view, hdr: hdr, pano: pano),
                maxPixel: ImagePixels.view, fit: true, backing: .clear)
            Text(frame.file)
                .font(.caption.weight(.bold))
                .foregroundStyle(.black)
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(Color.yellow, in: Capsule())
                .padding(8)
                .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
        }
        .id(frame.id)
        .contentShape(Rectangle())
        .onTapGesture(perform: close)
        .accessibilityAddTraits(.isButton)
        .accessibilityLabel("\(frame.file) large")
        .accessibilityHint("Closes it")
    }
}

// MARK: The link on the cards

/// One line under the cards' bar: the new merges whose sources you rejected, and the way into the grid.
struct CullNewMergesLink: View {
    let session: CullSessionModel
    let text: String

    var body: some View {
        Button { session.openNewMerges() } label: {
            HStack(spacing: 3) {
                Text(text)
                Image(systemName: "chevron.right").imageScale(.small)
                Spacer(minLength: 0)
            }
            .font(.caption.weight(.semibold))
            .foregroundStyle(Color.accentColor)
            .lineLimit(1)
            .minimumScaleFactor(0.8)
            .padding(.horizontal, 14)
            .frame(minHeight: 32)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityHint("Goes through them together")
    }
}

// MARK: The grid

/// New merges (DAN-541): the open merges whose sources you all rejected, one tile each. A tap marks one to keep,
/// a hold shows it large, and one button keeps the marked and rejects the rest, with one Undo. One by one goes
/// to the cards. Nothing is rejected before the button.
struct CullNewMergesGridView: View {
    @Environment(AppServices.self) private var services
    let session: CullSessionModel
    @GestureState private var holding: Int?
    @State private var held: NewMergeTile?
    @State private var recentHold = false

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 5, alignment: .top), count: 3)

    var body: some View {
        let grid = session.newMergesGrid
        VStack(spacing: 0) {
            CullDayHeader(title: "New merges", backTitle: "Cull", onBack: { session.leaveNewMerges() }) {
                Text("\(session.title) · \(grid.tiles.count)")
            }
            CullOfflineBanner(queue: session.queue)
            ScrollView {
                VStack(alignment: .leading, spacing: 6) {
                    Text("These arrived after you went through their photos.")
                        .font(.subheadline)
                    Text(grid.heading.uppercased())
                        .font(.footnote.weight(.bold))
                        .foregroundStyle(.secondary)
                        .padding(.top, 8)
                    Text(grid.hint).font(.footnote).foregroundStyle(.secondary)
                    LazyVGrid(columns: columns, spacing: 5) {
                        ForEach(grid.tiles) { tile in self.tile(tile) }
                    }
                    .padding(.top, 4)
                }
                .padding(.horizontal, 14)
                .padding(.bottom, 12)
            }
            HStack(spacing: 8) {
                Button { session.leaveNewMerges() } label: {
                    Text("One by one")
                        .font(.headline)
                        .frame(maxWidth: .infinity, minHeight: 50)
                        .background(CullStyle.panel, in: Capsule())
                }
                .buttonStyle(.plain)
                .frame(maxWidth: 130)
                Button { session.applyNewMerges() } label: {
                    Text(grid.buttonLabel)
                        .font(.headline)
                        .foregroundStyle(.black)
                        .frame(maxWidth: .infinity, minHeight: 50)
                        .background(Color.white, in: Capsule())
                }
                .buttonStyle(.plain)
                .disabled(grid.tiles.isEmpty)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
        }
        .overlay { if let held { heldPhoto(held) } }
        .overlay(alignment: .bottom) {
            CullToastView(session: session).padding(.horizontal, 12).padding(.bottom, 72)
        }
        .onChange(of: holding) { old, new in
            if let new {
                recentHold = true
                held = session.newMergesGrid.tiles.first { $0.id == new }
            } else if old != nil {
                held = nil
                Task {
                    try? await Task.sleep(for: .milliseconds(350))
                    if holding == nil { recentHold = false }
                }
            }
        }
        .sensoryFeedback(.impact(weight: .light), trigger: held?.id) { _, new in new != nil }
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
    }

    private func tile(_ tile: NewMergeTile) -> some View {
        Color.black
            .aspectRatio(3 / 2, contentMode: .fit)
            .overlay {
                RemoteImage(url: services.client.imageURL(
                    id: tile.frame.id, size: .thumb, pano: tile.stack.merged?.pano?.revision))
                    .id(tile.frame.id)
            }
            .overlay(alignment: .topTrailing) {
                if tile.isKept {
                    Image(systemName: "checkmark")
                        .font(.system(size: 12, weight: .heavy))
                        .foregroundStyle(.black)
                        .padding(5)
                        .background(Color.green, in: Circle())
                        .padding(5)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 6))
            .overlay {
                if tile.isKept { RoundedRectangle(cornerRadius: 6).strokeBorder(Color.green, lineWidth: 3) }
            }
            .contentShape(Rectangle())
            .onTapGesture {
                guard !recentHold else { return }
                session.toggleKeepMerge(stackID: tile.id)
            }
            .gesture(
                LongPressGesture(minimumDuration: 0.2, maximumDistance: 12)
                    .sequenced(before: DragGesture(minimumDistance: 0))
                    .updating($holding) { value, state, _ in
                        if case .second(true, _) = value { state = tile.id }
                    })
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("\(tile.frame.file), " + (tile.isKept ? "keep" : "reject"))
            .accessibilityHint(tile.isKept ? "Marks it to reject" : "Marks it to keep")
            .accessibilityAddTraits(tile.isKept ? [.isButton, .isSelected] : .isButton)
    }

    private func heldPhoto(_ tile: NewMergeTile) -> some View {
        let client = services.client
        let hdr = tile.stack.merged?.hdrValue?.inspection?.key, pano = tile.stack.merged?.pano?.revision
        return ZStack(alignment: .topLeading) {
            Color.black
            RemoteImage(url: client.imageURL(id: tile.frame.id, size: .thumb, pano: pano), fit: true, backing: .clear)
            RemoteImage(
                url: client.imageURL(id: tile.frame.id, size: .view, hdr: hdr, pano: pano),
                maxPixel: ImagePixels.view, fit: true, backing: .clear)
            Text(tile.frame.file + (tile.isKept ? " · keep" : ""))
                .font(.caption.weight(.bold))
                .foregroundStyle(.black)
                .padding(.horizontal, 10)
                .padding(.vertical, 6)
                .background(Color.yellow, in: Capsule())
                .padding(8)
        }
        .id(tile.frame.id)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}
