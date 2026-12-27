import CullingBayCore
import SwiftUI

/// Under the card: one row that is the strip of the scene on a single or merged card and the
/// strip of frames on a burst (so the buttons below never move between them), then Reject, Undo,
/// Choose, Keep all or Sources, and Keep, which on a burst is Keep this. A long press on Keep
/// offers the stars.
///
/// Holding a photo of the scene strip sets `held`, which the cards screen draws in the card's
/// place for as long as the finger stays. It decides nothing and moves nothing.
struct CullControlsView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dynamicTypeSize) private var typeSize
    let session: CullSessionModel
    let card: CullCard
    /// In landscape the strip stands on its end beside a column of the four buttons, so the photo
    /// gets the height.
    var vertical = false
    @Binding var held: CullSceneItem?
    /// The photo under the finger, by stack id.
    @State private var holding: Int?
    /// A hold has just happened, so the tap that its lifting looks like is not a go-to.
    @State private var recentHold = false

    var body: some View {
        Group {
            if vertical {
                HStack(spacing: 8) {
                    strip.frame(width: 64)
                    VStack(spacing: 8) { controlButtons }
                        .environment(\.cullButtonsFillHeight, true)
                        .frame(width: 84)
                }
                .padding(.vertical, 8)
            } else {
                VStack(spacing: 8) {
                    strip.frame(height: 44)
                    buttons
                }
                .padding(.horizontal, 12)
            }
        }
        // The labels grow with the text size, but not so far that the row breaks.
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
        .onDisappear { held = nil }        // turning the phone mid-hold
        .onChange(of: holding) { old, new in
            if let new {
                recentHold = true
                held = card.scene.first { $0.id == new }
            } else if old != nil {
                held = nil
                Task {
                    try? await Task.sleep(for: .milliseconds(350))
                    if holding == nil { recentHold = false }
                }
            }
        }
    }

    @ViewBuilder
    private var strip: some View {
        if card.isBurst { frameStrip } else { sceneStrip }
    }

    /// The strip's row, or its column in landscape; lazy either way.
    @ViewBuilder
    private func stripItems<Content: View>(@ViewBuilder _ content: () -> Content) -> some View {
        if vertical {
            LazyVStack(spacing: 4) { content() }.padding(.horizontal, 4).padding(.vertical, 6)
        } else {
            LazyHStack(spacing: 4) { content() }.padding(.horizontal, 6).padding(.vertical, 4)
        }
    }

    // MARK: Scene strip

    /// The stacks of the scene in shot order, each with its verdict, the card's own outlined and
    /// kept in view. A tap goes to that card; a hold shows it large over the card.
    private var sceneStrip: some View {
        ScrollViewReader { proxy in
            ScrollView(vertical ? .vertical : .horizontal, showsIndicators: false) {
                stripItems {
                    ForEach(card.scene) { item in
                        StripThumb(
                            url: services.client.imageURL(
                                id: item.frame.id, size: .thumb, pano: item.stack.merged?.pano?.revision),
                            verdict: item.verdict, isCurrent: item.isCurrent)
                            .contentShape(Rectangle())
                            .onTapGesture {
                                guard !recentHold, !item.isCurrent else { return }
                                session.jump(toStackAt: item.stackIndex)
                            }
                            .gesture(StripHold { holding = $0 ? item.id : nil })
                            .id(item.id)
                            .accessibilityElement(children: .ignore)
                            .accessibilityLabel(item.label)
                            .accessibilityValue(item.isCurrent ? "On the card" : "")
                            .accessibilityHint(item.isCurrent ? "" : "Goes to this photo")
                            .accessibilityAddTraits(item.isCurrent ? [.isButton, .isSelected] : .isButton)
                    }
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 12))
            .onAppear { center(proxy, animated: false) }
            .onChange(of: card.stack.id) { _, _ in center(proxy, animated: true) }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Same scene")
    }

    private func center(_ proxy: ScrollViewProxy, animated: Bool) {
        guard let current = card.scene.first(where: \.isCurrent) else { return }
        if animated {
            withAnimation(.easeOut(duration: 0.15)) { proxy.scrollTo(current.id, anchor: .center) }
        } else {
            proxy.scrollTo(current.id, anchor: .center)
        }
    }

    // MARK: Burst strip

    /// Every frame of the burst, the one on the card outlined, the kept ones ticked and the
    /// rejected ones dimmed. A tap shows that frame on the card. Where Keep all is suggested,
    /// Choose stays here at the end.
    private var frameStrip: some View {
        let layout = vertical ? AnyLayout(VStackLayout(spacing: 0)) : AnyLayout(HStackLayout(spacing: 0))
        return layout {
            ScrollViewReader { proxy in
                ScrollView(vertical ? .vertical : .horizontal, showsIndicators: false) {
                    stripItems {
                        ForEach(card.strip) { frameThumb($0) }
                    }
                }
                .onAppear { centerFrame(proxy) }
                .onChange(of: card.frame.id) { _, _ in centerFrame(proxy) }
            }
            if card.choosesInStrip {
                Button { session.openPicker(fromStart: false) } label: {
                    Text("Choose")
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(Color.accentColor)
                        .padding(.horizontal, 10)
                        .frame(maxWidth: vertical ? .infinity : nil, minHeight: vertical ? 36 : nil, maxHeight: vertical ? nil : .infinity)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityHint("Opens the burst to choose the frames to keep")
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 12))
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Burst of \(card.stack.frames.count) frames")
    }

    private func frameThumb(_ item: CullStripItem) -> some View {
        let verdict: StackStatus.Verdict? = item.mark == .pick ? .keep : item.mark == .reject ? .reject : nil
        return StripThumb(
            url: services.client.imageURL(id: item.frame.id, size: .thumb), verdict: verdict,
            isCurrent: item.isViewed, isSharpest: item.frame.id == card.stack.lead)
            .contentShape(Rectangle())
            .onTapGesture { session.showFrame(id: item.frame.id) }
            .id(item.id)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(item.frame.file)
            .accessibilityValue(
                [item.isViewed ? "On the card" : nil,
                 item.mark == .pick ? "Kept" : item.mark == .reject ? "Rejected" : nil]
                    .compactMap(\.self).joined(separator: ", "))
            .accessibilityHint(item.isViewed ? "" : "Shows this frame on the card")
            .accessibilityAddTraits(item.isViewed ? [.isButton, .isSelected] : .isButton)
    }

    private func centerFrame(_ proxy: ScrollViewProxy) {
        if let viewed = card.strip.first(where: \.isViewed) { proxy.scrollTo(viewed.id, anchor: .center) }
    }

    // MARK: Buttons

    @ViewBuilder
    private var buttons: some View {
        if typeSize.isAccessibilitySize {
            LazyVGrid(columns: [GridItem(.flexible(), spacing: 8), GridItem(.flexible(), spacing: 8)], spacing: 8) {
                controlButtons
            }
        } else {
            HStack(spacing: 8) {
                controlButtons
            }
        }
    }

    /// Fixed four-slot layout across single, burst, and merged cards so Reject stays pinned on the
    /// far left and Keep / Keep this stays pinned on the far right without shifting thumb muscle memory.
    @ViewBuilder
    private var controlButtons: some View {
        CullControlButton(
            title: "Reject", systemImage: "xmark", tint: .red, isOn: card.pressed.reject
        ) { session.tapReject() }
        CullControlButton(title: "Undo", systemImage: "arrow.uturn.backward", tint: .secondary, isOn: false) {
            session.undo()
        }
        .disabled(!session.canUndo)
        if card.stack.merged != nil {
            CullControlButton(
                title: card.keepAllLabel, systemImage: "rectangle.stack", tint: .accentColor, isOn: false
            ) { session.openPicker() }
        } else if card.isBurst {
            if card.choosesInStrip {
                CullControlButton(
                    title: card.keepAllLabel, systemImage: "rectangle.stack", tint: .accentColor,
                    isOn: card.pressed.keepAll, isSuggested: true
                ) { session.tapKeepAll() }
            } else {
                CullControlButton(
                    title: "Choose", systemImage: "rectangle.stack", tint: .accentColor, isOn: card.pressed.choose
                ) { session.openPicker(fromStart: false) }
                .accessibilityHint("Opens the burst to choose the frames to keep")
            }
        } else {
            CullControlButton(title: "1:1", systemImage: "magnifyingglass", tint: .secondary, isOn: false) {
                session.openFocus()
            }
            .accessibilityLabel("Check focus at 1:1")
        }
        CullControlButton(
            title: card.keepLabel, systemImage: "checkmark", tint: .green, isOn: card.pressed.keep,
            stars: { session.keep(stars: $0) }
        ) { session.tapKeep() }
    }
}

/// One photo of a strip: its thumbnail, a white outline when it is the one on the card, and a
/// tick or cross for what was decided (green, yellow for a hero, red dimmed for a reject).
private struct StripThumb: View {
    let url: URL
    let verdict: StackStatus.Verdict?
    let isCurrent: Bool
    var isSharpest = false

    var body: some View {
        RemoteImage(url: url)
            .frame(width: 51, height: 34)
            .clipShape(RoundedRectangle(cornerRadius: 4))
            .opacity(verdict == .reject ? 0.4 : 1)
            .overlay {
                if isCurrent {
                    RoundedRectangle(cornerRadius: 4).strokeBorder(Color.white, lineWidth: 2.5)
                } else if let verdict, verdict != .reject {
                    RoundedRectangle(cornerRadius: 4).strokeBorder(CullStyle.color(verdict), lineWidth: 2)
                }
            }
            .overlay(alignment: .topTrailing) {
                if let verdict {
                    Image(systemName: verdict == .reject ? "xmark.circle.fill" : "checkmark.circle.fill")
                        .font(.system(size: 13))
                        .foregroundStyle(.white, CullStyle.color(verdict))
                        .offset(x: 3, y: -3)
                }
            }
            .overlay(alignment: .bottomLeading) {
                if isSharpest {
                    Circle().fill(Color.yellow).frame(width: 6, height: 6).padding(3)
                }
            }
            // The tick sits over the corner, so the strip keeps room for it.
            .padding(.trailing, 3)
    }
}

/// A hold on a strip photo. A SwiftUI long press followed by a drag keeps the strip from scrolling;
/// UIKit's lets a finger that moves first scroll it, and one that rests hold.
private struct StripHold: UIGestureRecognizerRepresentable {
    let onHold: (Bool) -> Void

    func makeUIGestureRecognizer(context: Context) -> UILongPressGestureRecognizer {
        let press = UILongPressGestureRecognizer()
        press.minimumPressDuration = 0.2
        press.allowableMovement = 12
        return press
    }

    func handleUIGestureRecognizerAction(_ press: UILongPressGestureRecognizer, context: Context) {
        switch press.state {
        case .began: onHold(true)
        case .ended, .cancelled, .failed: onHold(false)
        default: break
        }
    }
}

private struct CullButtonsFillHeightKey: EnvironmentKey { static let defaultValue = false }
extension EnvironmentValues {
    /// Set for the landscape column, where the four buttons share the height between them.
    fileprivate var cullButtonsFillHeight: Bool {
        get { self[CullButtonsFillHeightKey.self] }
        set { self[CullButtonsFillHeightKey.self] = newValue }
    }
}

/// An icon over a short label. Pressed in the colour of its action once that is what was decided.
struct CullControlButton: View {
    let title: String
    let systemImage: String
    let tint: Color
    let isOn: Bool
    var isSuggested = false
    /// When set, a long press offers 5 to 1 stars, and VoiceOver gets them as actions.
    var stars: ((Int) -> Void)?
    let action: () -> Void
    @Environment(\.cullButtonsFillHeight) private var fillsHeight

    var body: some View {
        if let stars {
            Menu {
                ForEach((1...5).reversed(), id: \.self) { n in
                    Button { stars(n) } label: {
                        Label(n == 1 ? "1 star" : "\(n) stars", systemImage: "star.fill")
                    }
                }
            } label: { label } primaryAction: { action() }
            .menuStyle(.button)
            .buttonStyle(CullControlStyle(tint: tint, isOn: isOn, isSuggested: isSuggested))
            // A menu button reports itself selected on its own; only a decided card should.
            .accessibilityRemoveTraits(isOn ? [] : .isSelected)
            .accessibilityAddTraits(isOn ? .isSelected : [])
            .accessibilityAction(named: "Keep with 5 stars") { stars(5) }
            .accessibilityAction(named: "Keep with 4 stars") { stars(4) }
            .accessibilityAction(named: "Keep with 3 stars") { stars(3) }
            .accessibilityAction(named: "Keep with 2 stars") { stars(2) }
            .accessibilityAction(named: "Keep with 1 star") { stars(1) }
        } else {
            Button(action: action) { label }
                .buttonStyle(CullControlStyle(tint: tint, isOn: isOn, isSuggested: isSuggested))
                .accessibilityAddTraits(isOn ? .isSelected : [])
        }
    }

    private var label: some View {
        VStack(spacing: 5) {
            Image(systemName: systemImage)
                .font(.title3.weight(.semibold))
                // The same height for every icon, so the labels line up.
                .frame(minHeight: 28)
            Text(title)
                .font(.caption.weight(.semibold))
                .lineLimit(2)
                .minimumScaleFactor(0.7)
        }
        .frame(maxWidth: .infinity, minHeight: 58, maxHeight: fillsHeight ? .infinity : nil)
    }
}

private struct CullControlStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled
    let tint: Color
    let isOn: Bool
    let isSuggested: Bool

    func makeBody(configuration: Configuration) -> some View {
        let shape = RoundedRectangle(cornerRadius: 16)
        configuration.label
            .foregroundStyle(tint)
            .background {
                shape.fill(isOn ? tint.opacity(0.22) : isSuggested ? tint.opacity(0.16) : CullStyle.panel)
                if configuration.isPressed { shape.fill(Color.white.opacity(0.12)) }
            }
            .overlay {
                if isOn || isSuggested { shape.strokeBorder(tint, lineWidth: 1.5) }
            }
            .contentShape(shape)
            .opacity(isEnabled ? 1 : 0.35)
    }
}
