import CullingBayCore
import SwiftUI

/// The bar over both sides of the Likely rejects pass: back to the cull, how many are left, and
/// the switch between the grid and the cards.
private struct RejectsHeader: View {
    let session: CullSessionModel
    let showsCards: Bool

    var body: some View {
        let left = session.likelyRejectCount
        VStack(spacing: 0) {
            CullDayHeader(
                title: "Likely rejects", backTitle: session.stacksLeft == 0 ? "Review" : "Cull",
                onBack: { session.leaveRejects() }
            ) {
                Text("\(left) left").monospacedDigit()
            }
            Picker("View", selection: Binding(
                get: { showsCards },
                set: { cards in if cards { session.showRejectCards() } else { session.showRejectGrid() } }
            )) {
                Text("Grid").tag(false)
                Text("Cards").tag(true)
            }
            .pickerStyle(.segmented)
            .disabled(left == 0 && !showsCards)
            .padding(.horizontal, 12)
            .padding(.top, 2)
            .padding(.bottom, 8)
            CullOfflineBanner(queue: session.queue)
        }
    }
}

// MARK: Grid

/// The Likely rejects grid (`vPreGrid` in `app.js`): each scene with something flagged, in shot
/// order, with the shots around it faded. A tap marks or spares a stack, a long press shows it
/// large, and each scene has its own Reject and Undo.
struct CullRejectsGridView: View {
    let session: CullSessionModel

    private let columns = Array(repeating: GridItem(.flexible(), spacing: 5, alignment: .top), count: 3)

    var body: some View {
        VStack(spacing: 0) {
            RejectsHeader(session: session, showsCards: false)
            ScrollView {
                LazyVStack(spacing: 0) {
                    if session.likelyRejectCount == 0 {
                        finished
                    } else {
                        Text("Tap a photo to spare it or mark it. Hold to see it large.")
                            .font(.footnote)
                            .foregroundStyle(.secondary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 14)
                            .padding(.bottom, 10)
                    }
                    ForEach(session.rejectRows) { row in
                        section(row)
                    }
                }
                .padding(.bottom, 60)
            }
        }
        .overlay(alignment: .bottom) {
            CullToastView(session: session).padding(.horizontal, 12).padding(.bottom, 8)
        }
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
    }

    private var finished: some View {
        VStack(spacing: 6) {
            Text("No likely rejects left").font(.title3.weight(.semibold))
            Text(session.stacksLeft == 0 ? "Every stack is decided" : session.toGoText)
                .font(.subheadline)
                .foregroundStyle(.secondary)
            Button(session.stacksLeft == 0 ? "Review the day" : "Continue culling") { session.leaveRejects() }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .padding(.top, 12)
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 36)
    }

    private func section(_ row: RejectRow) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Divider()
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(row.title).font(.subheadline.weight(.semibold))
                Text(row.subtitle).font(.caption).foregroundStyle(.secondary)
                Spacer(minLength: 4)
                if row.canFold {
                    Button(row.isExpanded ? "Show less" : "Show all \(row.stackCount)") { session.toggleRow(row.id) }
                        .font(.footnote)
                        .foregroundStyle(Color.accentColor)
                        .frame(minHeight: 44)
                        .contentShape(Rectangle())
                }
            }
            .frame(minHeight: 40)
            .padding(.horizontal, 6)
            LazyVGrid(columns: columns, spacing: 4) {
                ForEach(row.items) { item in
                    switch item {
                    case .tile(let tile): RejectTileView(session: session, tile: tile)
                    case .more(_, let count): more(count, in: row)
                    }
                }
            }
            HStack(spacing: 8) {
                if row.canUndo {
                    action("Undo", tint: .accentColor) { session.undoRow(row.id) }
                }
                if row.markedStacks > 0 || !row.canUndo {
                    action(row.rejectLabel, tint: .red) { session.rejectRow(row.id) }
                        .disabled(row.markedStacks == 0)
                }
            }
            .padding(.horizontal, 6)
            .padding(.top, 4)
        }
        .padding(.horizontal, 8)
        .padding(.bottom, 14)
    }

    private func more(_ count: Int, in row: RejectRow) -> some View {
        Button { session.toggleRow(row.id) } label: {
            Color.clear
                .aspectRatio(3 / 2, contentMode: .fit)
                .overlay { Text("+\(count)").font(.subheadline.weight(.semibold)).foregroundStyle(Color.accentColor) }
                .overlay {
                    RoundedRectangle(cornerRadius: 5)
                        .strokeBorder(Color(.systemGray3), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
                }
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("Show \(count) more")
    }

    private func action(_ title: String, tint: Color, perform: @escaping () -> Void) -> some View {
        Button(action: perform) { Text(title).monospacedDigit().frame(maxWidth: .infinity) }
            .buttonStyle(RejectsRowStyle(tint: tint))
    }
}

private struct RejectsRowStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled
    let tint: Color

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.callout.weight(.semibold))
            .foregroundStyle(isEnabled ? tint : Color.secondary)
            .frame(minHeight: 48)
            .background(
                Color(configuration.isPressed ? .systemGray4 : .systemGray5), in: RoundedRectangle(cornerRadius: 14))
            .contentShape(RoundedRectangle(cornerRadius: 14))
            .opacity(isEnabled ? 1 : 0.5)
    }
}

/// One stack in the grid: the picture marks or spares, the line under it opens.
private struct RejectTileView: View {
    @Environment(AppServices.self) private var services
    let session: CullSessionModel
    let tile: RejectTile

    private var canMark: Bool { tile.side == nil && tile.verdict == nil }
    private var isBurst: Bool { tile.stack.frames.count > 1 }

    private func url(_ size: ImageSize) -> URL {
        services.client.imageURL(id: tile.frame.id, size: size, pano: tile.stack.merged?.pano?.revision)
    }

    var body: some View {
        VStack(spacing: 0) {
            if canMark {
                Button { session.toggleMark(lead: tile.stack.lead) } label: { picture }
                    .buttonStyle(.plain)
                    .accessibilityAddTraits(tile.isMarked ? .isSelected : [])
                    .accessibilityHint(tile.isMarked ? "Spares it" : "Marks it for rejecting")
                    .contextMenu { menu } preview: { preview }
            } else {
                picture.contextMenu { Text(caption) } preview: { preview }
            }
            line
        }
        .accessibilityElement(children: .contain)
    }

    private var picture: some View {
        Color(white: 0.05)
            .aspectRatio(3 / 2, contentMode: .fit)
            .overlay { RemoteImage(url: url(.thumb), fit: true).id(tile.frame.id) }
            .opacity(tile.verdict == .reject ? 0.3 : tile.side != nil ? 0.45 : 1)
            .overlay(alignment: .topLeading) {
                if tile.isMarked || tile.verdict == .reject {
                    mark("xmark", ink: .white, fill: .red)
                } else if tile.verdict != nil {
                    mark("checkmark", ink: .black, fill: .green)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 5))
            .overlay {
                if tile.isMarked { RoundedRectangle(cornerRadius: 5).strokeBorder(Color.red, lineWidth: 2) }
            }
            .contentShape(Rectangle())
            .accessibilityElement(children: .ignore)
            .accessibilityLabel([tile.side?.label, tile.frame.file].compactMap(\.self).joined(separator: ", "))
            .accessibilityValue(tile.isMarked ? "Marked" : tile.verdict.map { $0 == .reject ? "Rejected" : "Kept" } ?? "")
    }

    private func mark(_ symbol: String, ink: Color, fill: Color) -> some View {
        Image(systemName: symbol)
            .font(.system(size: 10, weight: .heavy))
            .foregroundStyle(ink)
            .frame(width: 22, height: 22)
            .background(fill, in: Circle())
            .padding(4)
    }

    private var caption: String {
        let word = tile.verdict.map { $0 == .reject ? "Rejected" : "Kept" }
        return [tile.side?.label, word].compactMap(\.self).joined(separator: " · ")
    }

    @ViewBuilder
    private var line: some View {
        if canMark {
            Button { session.openReject(lead: tile.stack.lead) } label: {
                HStack(spacing: 3) {
                    Text(CullFormat.stem(tile.frame.file).suffix(5)).foregroundStyle(.secondary)
                    Spacer(minLength: 2)
                    Group {
                        if isBurst {
                            Image(systemName: "rectangle.stack")
                            Text("\(tile.stack.frames.count)")
                        } else {
                            Text("Open")
                        }
                        Image(systemName: "chevron.right").imageScale(.small)
                    }
                    .fontWeight(.semibold)
                    .foregroundStyle(Color.accentColor)
                }
                .font(.caption2)
                .lineLimit(1)
                .padding(.horizontal, 3)
                .frame(minHeight: 38)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityLabel(
                "Open \(tile.frame.file)" + (isBurst ? ", burst of \(tile.stack.frames.count)" : ""))
        } else {
            Text(caption)
                .font(.caption2)
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity, minHeight: 38, alignment: .leading)
                .padding(.horizontal, 3)
        }
    }

    @ViewBuilder
    private var menu: some View {
        Button(tile.isMarked ? "Spare" : "Mark", systemImage: tile.isMarked ? "arrow.uturn.backward" : "xmark") {
            session.toggleMark(lead: tile.stack.lead)
        }
        Button(isBurst ? "Open burst of \(tile.stack.frames.count)" : "Open", systemImage: "rectangle.stack") {
            session.openReject(lead: tile.stack.lead)
        }
    }

    /// Takes the shape of the thumbnail, which is on screen already.
    private var preview: some View {
        let size = DecodedImageCache.shared.image(for: url(.thumb), maxPixel: ImagePixels.thumb)?.size
            ?? CGSize(width: 3, height: 2)
        let scale = min(370 / size.width, 520 / size.height)
        return ZStack {
            RemoteImage(url: url(.thumb), fit: true)
            RemoteImage(url: url(.view), maxPixel: ImagePixels.view, fit: true, backing: .clear)
        }
        .frame(width: size.width * scale, height: size.height * scale)
        .environment(services)
    }
}

// MARK: Card

/// One likely reject, large, over the shots around it (`vPreCard` in `app.js`). Holding one of
/// those shows it in the big photo's place. The swipes are the normal card's: up keeps or
/// chooses, down rejects, sideways goes to the next or previous likely reject.
struct CullRejectCardView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.verticalSizeClass) private var verticalSize
    let session: CullSessionModel
    /// The neighbour under the finger, by its label.
    @GestureState private var held: String?
    @State private var detailsFor: PhotoInfoTarget?

    var body: some View {
        let neighbours = session.rejectNeighbours
        VStack(spacing: 0) {
            RejectsHeader(session: session, showsCards: true)
            if let card = session.card {
                if verticalSize == .compact {
                    HStack(spacing: 8) {
                        stage(card, neighbours)
                        VStack(spacing: 6) {
                            HStack(spacing: 6) { ForEach(neighbours) { side($0) } }
                            controls(card)
                        }
                        .frame(maxWidth: 360)
                        .padding(.trailing, 12)
                    }
                } else {
                    stage(card, neighbours)
                    HStack(spacing: 6) { ForEach(neighbours) { side($0) } }
                        .frame(height: 132)
                        .padding(.horizontal, 12)
                        .padding(.top, 8)
                    Text("Hold one to compare it in place")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .padding(.top, 2)
                        .accessibilityHidden(true)
                    fileLine(card)
                    controls(card).padding(.horizontal, 12).padding(.bottom, 4)
                }
            }
        }
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
        .task(id: session.passStep) { await prefetch(neighbours) }
        .sheet(item: $detailsFor) { PhotoInfoSheet(target: $0) }
        .sensoryFeedback(.impact(weight: .light), trigger: held) { _, new in new != nil }
    }

    private func imageURL(_ stack: Stack, _ frame: Frame, _ size: ImageSize) -> URL {
        services.client.imageURL(id: frame.id, size: size, pano: stack.merged?.pano?.revision)
    }

    private func stage(_ card: CullCard, _ neighbours: [RejectNeighbour]) -> some View {
        ZStack {
            CullCardPage(
                card: card, crop: card.stack.merged?.pano?.safeCrop,
                viewURL: services.client.imageURL(
                    id: card.frame.id, size: .view, hdr: card.stack.merged?.hdrValue?.inspection?.key,
                    pano: card.stack.merged?.pano?.revision),
                thumbURL: imageURL(card.stack, card.frame, .thumb), chrome: true, onToggleChrome: {},
                onDecide: { decide(card.stack.id, $0) }, onBrowse: { session.stepReject($0) },
                onFocus: { session.openFocus(tapped: $0) }, inspect: { session.openFocus(region: $0) })
                // A new page for each step, also when the only one left comes round to itself.
                .id("\(session.passStep)-\(card.frame.id)")
                .transition(reduceMotion ? .identity : .asymmetric(insertion: .opacity, removal: .identity))
            if let neighbour = neighbours.first(where: { $0.label == held }) {
                ZStack(alignment: .topLeading) {
                    Color.black
                    RemoteImage(url: imageURL(neighbour.stack, neighbour.frame, .thumb), fit: true, backing: .clear)
                    RemoteImage(
                        url: imageURL(neighbour.stack, neighbour.frame, .view), maxPixel: ImagePixels.view, fit: true,
                        backing: .clear)
                    Text(neighbour.label)
                        .font(.caption.weight(.bold))
                        .foregroundStyle(.black)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6)
                        .background(Color.yellow, in: Capsule())
                        .padding(8)
                }
                .id(neighbour.frame.id)
                .allowsHitTesting(false)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .clipped()
        .overlay(alignment: .bottom) {
            CullToastView(session: session).padding(.horizontal, 12).padding(.bottom, 8)
        }
    }

    private func side(_ neighbour: RejectNeighbour) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            RemoteImage(url: imageURL(neighbour.stack, neighbour.frame, .thumb), fit: true)
                .id(neighbour.frame.id)
                .opacity(neighbour.verdict == .reject ? 0.35 : 1)
                .clipShape(RoundedRectangle(cornerRadius: 6))
                .overlay {
                    if held == neighbour.label {
                        RoundedRectangle(cornerRadius: 6).strokeBorder(Color.white, lineWidth: 2)
                    }
                }
            Text(neighbour.label + (neighbour.verdict.map { $0 == .reject ? " · Rejected" : " · Kept" } ?? ""))
                .font(.caption)
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
        }
        .contentShape(Rectangle())
        .gesture(DragGesture(minimumDistance: 0).updating($held) { _, state, _ in state = neighbour.label })
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("\(neighbour.label), \(neighbour.frame.file)")
        .accessibilityValue(neighbour.verdict.map { $0 == .reject ? "Rejected" : "Kept" } ?? "")
        .accessibilityAddTraits(.isImage)
    }

    private func fileLine(_ card: CullCard) -> some View {
        Text(session.rejectFileLine)
            .font(.system(.caption2, design: .monospaced))
            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
            .foregroundStyle(.secondary)
            .lineLimit(1)
            .minimumScaleFactor(0.7)
            .frame(maxWidth: .infinity)
            .padding(.horizontal, 44)
            .padding(.vertical, 6)
            .overlay(alignment: .bottomTrailing) {
                PhotoInfoButton(iconAlignment: .bottom) {
                    detailsFor = PhotoInfoTarget(id: card.frame.id, file: card.frame.file)
                }
                .foregroundStyle(.secondary)
                .padding(.trailing, 4)
                .padding(.bottom, 4)
            }
    }

    private func controls(_ card: CullCard) -> some View {
        let count = card.stack.frames.count
        return HStack(spacing: 8) {
            CullControlButton(
                title: card.isBurst ? "Reject \(count)" : "Reject", systemImage: "xmark", tint: .red, isOn: false
            ) { session.tapReject() }
            CullControlButton(title: "Undo", systemImage: "arrow.uturn.backward", tint: .secondary, isOn: false) {
                session.undo()
            }
            .disabled(!session.canUndo)
            CullControlButton(title: "Not sure", systemImage: "questionmark", tint: .secondary, isOn: false) {
                session.skipReject()
            }
            .disabled(!session.canSkip)
            CullControlButton(
                title: card.isBurst ? "Choose" : card.keepLabel, systemImage: card.isBurst ? "rectangle.stack" : "checkmark", tint: .green,
                isOn: false
            ) { if card.isBurst { session.openPicker() } else { session.tapKeep() } }
        }
    }

    /// A swipe's decision, dropped when a button already moved on to another stack.
    private func decide(_ stackID: Int, _ action: CullAction) {
        guard session.screen == .rejectCard, session.currentStack?.id == stackID else { return }
        switch action {
        case .keep: session.keep()
        case .reject: session.reject()
        case .choose: session.openPicker()
        }
    }

    /// The neighbours large, so a hold shows them at once.
    private func prefetch(_ neighbours: [RejectNeighbour]) async {
        do { try await Task.sleep(for: .milliseconds(80)) } catch { return }
        let loader = services.loader
        let urls = neighbours.map { imageURL($0.stack, $0.frame, .view) }
        await withTaskGroup(of: Void.self) { group in
            for url in urls {
                group.addTask { _ = await ImagePipeline.load(url, maxPixel: ImagePixels.view, loader: loader) }
            }
        }
    }
}
