import CullingBayCore
import SwiftUI
import UIKit

// DAN-554: the RAW or merge card for an HDR whose comparison is ready: the photo (the HDR, the RAW while held),
// two tight crops of the same spot, and the Shadows and Highlights sliders that tone every picture alike.

struct CullCompareCard: View {
    let compare: CompareModel
    let question: CullRawOrMerge
    /// A swipe: 1 for the next card, -1 for the one before.
    let onBrowse: (Int) -> Void

    @Environment(\.verticalSizeClass) private var verticalSize
    @Environment(\.dynamicTypeSize) private var typeSize
    @Environment(\.displayScale) private var scale
    @State private var holdPhoto = false
    @State private var holdCrop: CompareSide?
    @State private var recentHold = false
    @State private var panStart: Point?
    @State private var zoomStart: Double?

    private let gap: CGFloat = 6

    var body: some View {
        Group {
            if typeSize.isAccessibilitySize {
                scrolling
            } else if verticalSize == .compact {
                landscape
            } else {
                portrait
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .accessibilityElement(children: .contain)
    }

    // MARK: Layouts

    private var portrait: some View {
        VStack(spacing: gap) {
            header.padding(.horizontal, 12)
            pictures
            controls.padding(.horizontal, 12)
        }
        .padding(.top, 4)
    }

    private var landscape: some View {
        HStack(alignment: .top, spacing: 8) {
            pictures
            VStack(spacing: gap) {
                header
                Spacer(minLength: 0)
                controls
            }
            .frame(width: 260)
            .padding(.trailing, 8)
        }
        .padding(.top, 2)
    }

    /// Larger text: the pictures keep their size and the page scrolls.
    private var scrolling: some View {
        GeometryReader { geo in
            let aspect = photoAspect
            ScrollView {
                VStack(spacing: gap) {
                    header.padding(.horizontal, 12)
                    picturesIn(CGSize(width: geo.size.width, height: geo.size.width / aspect + 190))
                        .frame(height: geo.size.width / aspect + 190)
                    controls.padding(.horizontal, 12)
                }
            }
        }
    }

    private var pictures: some View {
        GeometryReader { geo in picturesIn(geo.size) }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var photoAspect: CGFloat {
        guard let s = compare.photoSize, s.height > 0 else { return 1.5 }
        return CGFloat(s.width / s.height)
    }

    /// The photo, as large as fits while leaving the crops room, and the two crops under it.
    private func picturesIn(_ size: CGSize) -> some View {
        let minCrops: CGFloat = verticalSize == .compact ? 70 : 100
        let photoHeight = max(60, min(size.width / photoAspect, size.height * 0.62, size.height - minCrops - gap))
        let photoWidth = min(size.width, photoHeight * photoAspect)
        let cropsHeight = max(40, size.height - photoHeight - gap)
        let tile = CGSize(width: (size.width - 3 * 8) / 2, height: cropsHeight)
        return ZStack {
            VStack(spacing: gap) {
                photoView(CGSize(width: photoWidth, height: photoHeight))
                    .frame(maxWidth: .infinity)
                HStack(spacing: 8) {
                    cropTile(.raw, size: tile)
                    cropTile(.merge, size: tile)
                }
                .padding(.horizontal, 8)
                .frame(height: cropsHeight)
            }
            .frame(maxHeight: .infinity, alignment: .top)
            if compare.isLarge {
                largeTile(size)
            }
        }
        .frame(width: size.width, height: size.height)
        .onGeometryChange(for: CGSize.self, of: \.size) { new in
            compare.setLargeViewport(pixels(new))
        }
        .onGeometryChange(for: CGSize.self, of: { _ in tile }) { new in
            compare.setTileViewport(pixels(new))
        }
    }

    private func pixels(_ size: CGSize) -> Size {
        Size(width: (size.width * scale).rounded(), height: (size.height * scale).rounded())
    }

    // MARK: Header

    private var header: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(question.title)
                .font(.footnote.weight(.semibold))
                .lineLimit(2)
                .minimumScaleFactor(0.85)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 6) {
                Text(question.rawNote + " · " + question.mergeNote)
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                    .lineLimit(2)
                    .minimumScaleFactor(0.85)
                Spacer(minLength: 0)
                rawChoice
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
        .contentShape(Rectangle())
        .gesture(browse)
    }

    /// Which picked RAW the HDR is compared with, when there is more than one.
    @ViewBuilder
    private var rawChoice: some View {
        let choices = compare.rawChoices
        if choices.count > 1 {
            Menu {
                ForEach(choices.indices, id: \.self) { i in
                    Button {
                        compare.selectRaw(i)
                    } label: {
                        if i == compare.rawIndex {
                            Label(choices[i].file, systemImage: "checkmark")
                        } else {
                            Text(choices[i].file)
                        }
                    }
                }
            } label: {
                HStack(spacing: 3) {
                    Text("vs " + (compare.raw?.file ?? "")).lineLimit(1)
                    Image(systemName: "chevron.up.chevron.down").imageScale(.small)
                }
                .font(.caption2.weight(.semibold))
                .padding(.horizontal, 8)
                .frame(minHeight: 30)
                .background(CullStyle.panel, in: Capsule())
            }
            .accessibilityLabel("Compared with \(compare.raw?.file ?? "")")
            .accessibilityHint("Chooses which picked RAW to compare with")
        }
    }

    // MARK: The photo

    private var browse: some Gesture {
        DragGesture(minimumDistance: 24).onEnded { drag in
            let x = drag.translation.width
            guard !compare.isLarge, !holdPhoto, abs(x) > 50, abs(x) > abs(drag.translation.height) else { return }
            onBrowse(x < 0 ? 1 : -1)
        }
    }

    private func photoView(_ size: CGSize) -> some View {
        let side: CompareSide = holdPhoto ? .raw : .merge
        return Color.black
            .frame(width: size.width, height: size.height)
            .overlay {
                if let toned = compare.photo[side], let image = ToneImages.shared.image(toned) {
                    Image(uiImage: image).resizable().interpolation(.high)
                } else {
                    ProgressView().tint(.white)
                }
            }
            .overlay { cropFrame(size) }
            .overlay(alignment: .topLeading) { label(side, swapped: holdPhoto).padding(6) }
            .clipShape(RoundedRectangle(cornerRadius: 6))
            .contentShape(Rectangle())
            .onTapGesture(coordinateSpace: .local) { at in
                guard !recentHold, size.width > 0, size.height > 0 else { return }
                compare.move(to: Point(x: at.x / size.width, y: at.y / size.height))
            }
            .gesture(PhotoHold { on in hold(on) { holdPhoto = on } })
            .simultaneousGesture(browse)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel("Photo, \(label(for: side))")
            .accessibilityHint("Tap to look closer there. Hold to see the \(label(for: side.other)).")
            .accessibilityAddTraits(.isImage)
    }

    /// The frame that marks what the crops show.
    @ViewBuilder
    private func cropFrame(_ size: CGSize) -> some View {
        if let f = compare.frame {
            let w = max(f.width * size.width, 10), h = max(f.height * size.height, 10)
            Rectangle()
                .strokeBorder(Color.yellow, lineWidth: 2)
                .shadow(color: .black.opacity(0.6), radius: 1)
                .frame(width: w, height: h)
                .position(x: (f.x + f.width / 2) * size.width, y: (f.y + f.height / 2) * size.height)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
    }

    // MARK: The crops

    private func cropTile(_ side: CompareSide, size: CGSize) -> some View {
        let shown: CompareSide = holdCrop == side ? side.other : side
        return tile(shown: shown, swapped: holdCrop == side, size: size, large: false, holdSide: side)
    }

    private func largeTile(_ size: CGSize) -> some View {
        let shown: CompareSide = holdCrop != nil ? .raw : .merge
        return tile(shown: shown, swapped: holdCrop != nil, size: size, large: true, holdSide: .merge)
            .background(Color.black)
    }

    private func tile(shown: CompareSide, swapped: Bool, size: CGSize, large: Bool, holdSide: CompareSide) -> some View {
        Color(white: 0.12)
            .frame(width: size.width, height: size.height)
            .overlay(alignment: .topLeading) {
                // Under the crop, the whole photo at the same spot, so nothing is ever empty.
                if let toned = compare.photo[shown], let image = ToneImages.shared.image(toned),
                   let at = compare.photoPlacement(),
                   let part = image.visiblePart(
                       placedAt: CGRect(x: at.x, y: at.y, width: at.width, height: at.height),
                       in: CGSize(width: size.width * scale, height: size.height * scale)) {
                    Image(uiImage: part.image)
                        .resizable()
                        .interpolation(.high)
                        .frame(width: part.frame.width / scale, height: part.frame.height / scale)
                        .offset(x: part.frame.minX / scale, y: part.frame.minY / scale)
                }
            }
            .overlay(alignment: .topLeading) {
                if let crop = compare.crop, let toned = crop.images[shown], let image = ToneImages.shared.image(toned),
                   let at = compare.placement(of: crop),
                   let part = image.visiblePart(
                       placedAt: CGRect(x: at.x, y: at.y, width: at.width, height: at.height),
                       in: CGSize(width: size.width * scale, height: size.height * scale)) {
                    Image(uiImage: part.image)
                        .resizable()
                        .interpolation(compare.shownZoom > 1.5 ? .none : .high)
                        .frame(width: part.frame.width / scale, height: part.frame.height / scale)
                        .offset(x: part.frame.minX / scale, y: part.frame.minY / scale)
                }
            }
            .overlay(alignment: .topLeading) { label(shown, swapped: swapped).padding(5) }
            .overlay {
                if let why = compare.cropError {
                    Text("Couldn’t load this spot. \(why)").font(.caption).multilineTextAlignment(.center).padding(8)
                        .background(.black.opacity(0.7), in: RoundedRectangle(cornerRadius: 8)).padding(8)
                } else if compare.isLoadingCrop {
                    ProgressView().tint(.white)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 6))
            .contentShape(Rectangle())
            .onTapGesture {
                guard !recentHold else { return }
                compare.setLarge(!large)
            }
            .gesture(PhotoHold { on in hold(on) { holdCrop = on ? holdSide : nil } })
            .simultaneousGesture(pan)
            .simultaneousGesture(pinch)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(large ? "Large crop, \(label(for: shown))" : "Crop, \(label(for: shown))")
            .accessibilityHint(large ? "Tap to go back. Hold to see the \(label(for: shown.other))." : "Tap to make it large. Hold to see the \(label(for: shown.other)).")
            .accessibilityAddTraits(.isImage)
    }

    private var pan: some Gesture {
        DragGesture(minimumDistance: 2)
            .onChanged { drag in
                guard let photo = compare.photoSize else { return }
                let start = panStart ?? compare.center
                panStart = start
                compare.move(to: CompareGeometry.panned(
                    center: start, dx: drag.translation.width * scale, dy: drag.translation.height * scale,
                    zoom: compare.shownZoom, photo: photo))
            }
            .onEnded { _ in panStart = nil }
    }

    private var pinch: some Gesture {
        MagnifyGesture()
            .onChanged { pinch in
                let start = zoomStart ?? compare.shownZoom
                zoomStart = start
                compare.setZoom(start * pinch.magnification)
            }
            .onEnded { _ in zoomStart = nil }
    }

    /// A hold swaps the pictures at once; a tap that is the end of a hold is not a tap.
    private func hold(_ on: Bool, _ set: () -> Void) {
        set()
        if on {
            recentHold = true
            UIImpactFeedbackGenerator(style: .light).impactOccurred()
        } else {
            Task {
                try? await Task.sleep(for: .milliseconds(350))
                if !holdPhoto, holdCrop == nil { recentHold = false }
            }
        }
    }

    private func label(for side: CompareSide) -> String {
        side == .raw ? "RAW" : question.kind
    }

    /// Which photo is on screen. Yellow while it is not the one that is there at rest.
    private func label(_ side: CompareSide, swapped: Bool) -> some View {
        Text(label(for: side))
            .font(.caption2.weight(.bold))
            .foregroundStyle(swapped ? .black : .white)
            .padding(.horizontal, 7)
            .padding(.vertical, 3)
            .background(swapped ? Color.yellow : Color.black.opacity(0.65), in: Capsule())
            .dynamicTypeSize(...DynamicTypeSize.xxxLarge)
            .allowsHitTesting(false)
            .accessibilityHidden(true)
    }

    // MARK: Sliders and buttons

    private var controls: some View {
        VStack(spacing: 2) {
            slider("Shadows", value: Binding(get: { compare.shadows }, set: { compare.setShadows($0) }))
            slider("Highlights", value: Binding(get: { compare.highlights }, set: { compare.setHighlights($0) }))
            HStack(spacing: 6) {
                ForEach(CompareSpot.allCases, id: \.self) { spot in
                    Button { compare.jump(to: spot) } label: {
                        Text(spot.rawValue.capitalized)
                            .font(.footnote.weight(.semibold))
                            .lineLimit(1)
                            .minimumScaleFactor(0.8)
                            .frame(maxWidth: .infinity, minHeight: 36)
                            .background(CullStyle.panel, in: Capsule())
                    }
                    .buttonStyle(.plain)
                    .disabled(compare.point(of: spot) == nil)
                    .opacity(compare.point(of: spot) == nil ? 0.4 : 1)
                    .accessibilityLabel("Look at the \(spot.rawValue)")
                    .accessibilityHint("Moves both crops to the place the PC found")
                }
                Button { compare.toggleReset() } label: {
                    HStack(spacing: 4) {
                        Image(systemName: compare.canRestore ? "arrow.uturn.forward" : "arrow.counterclockwise")
                        if verticalSize != .compact { Text(compare.canRestore ? "Back" : "Reset") }
                    }
                        .font(.footnote.weight(.semibold))
                        .lineLimit(1)
                        .minimumScaleFactor(0.8)
                        .padding(.horizontal, 10)
                        .frame(minHeight: 36)
                        .background(CullStyle.panel, in: Capsule())
                }
                .buttonStyle(.plain)
                .disabled(compare.isReset && !compare.canRestore)
                .opacity(compare.isReset && !compare.canRestore ? 0.4 : 1)
                .accessibilityLabel(compare.canRestore ? "Bring the sliders back" : "Set both sliders to 0")
            }
            .padding(.top, 2)
        }
        .dynamicTypeSize(...DynamicTypeSize.accessibility2)
    }

    private func slider(_ title: String, value: Binding<Double>) -> some View {
        HStack(spacing: 8) {
            Text(title)
                .font(.footnote.weight(.semibold))
                .frame(width: typeSize > .xxxLarge ? nil : 74, alignment: .leading)
                .lineLimit(1)
                .minimumScaleFactor(0.8)
            Slider(value: value, in: 0...1)
                .accessibilityLabel(title)
                .accessibilityValue(String(format: "%.2f", value.wrappedValue))
            Text(String(format: "%.2f", value.wrappedValue))
                .font(.footnote.monospacedDigit())
                .foregroundStyle(.secondary)
                .frame(width: 36, alignment: .trailing)
                .accessibilityHidden(true)
        }
        .frame(minHeight: 34)
    }
}
