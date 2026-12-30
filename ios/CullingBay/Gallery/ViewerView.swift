import CullingBayCore
import SwiftUI
import UIKit

/// Full-screen paging over a results screen's photos. State lives in `ViewerModel`; each photo is
/// a `ViewerPage` that does the loading and zooming. Mirrors the viewer in `gallery.js`.
@MainActor
struct ViewerView: View {
    @Environment(AppServices.self) private var services
    @Environment(\.dismiss) private var dismiss
    @State private var viewer: ViewerModel
    @State private var showsInfo = true
    @State private var loadingHD = false
    @State private var export: ExportLaunch?
    /// The photo the Details sheet is open for. (`showsInfo` above means the bars are showing.)
    @State private var detailsFor: PhotoInfoTarget?
    /// The strip of photos (previous, current, next) is this far off centre while you swipe.
    @State private var stripOffset: CGFloat = 0
    /// A page turn is sliding the strip; the swap happens when it ends.
    @State private var turning = false
    /// Black between neighbouring photos while they slide, as in Photos.
    private static let gap: CGFloat = 16
    /// Pushes a results screen (Similar, Whole day) once the viewer has closed.
    let onOpen: (FeedModel.Source) -> Void

    init(
        photos: [Photo], index: Int, source: FeedModel.Source,
        onOpen: @escaping (FeedModel.Source) -> Void
    ) {
        _viewer = State(initialValue: ViewerModel(photos: photos, index: index, source: source))
        self.onOpen = onOpen
    }

    var body: some View {
        ZStack {
            Color.black.ignoresSafeArea()
            strip
            if showsInfo {
                VStack(spacing: 0) {
                    topBar
                    Spacer()
                    bottomBar
                }
                .transition(.opacity)
            } else if quickSave.notice != nil {
                VStack {
                    Spacer()
                    saveNotice.padding(.horizontal, 16).padding(.bottom, 16)
                }
            }
        }
        .preferredColorScheme(.dark)
        .statusBarHidden(!showsInfo)
        .task(id: viewer.current?.id) { await prefetch() }
        .task(id: viewer.index) { [client = services.client] in
            await viewer.loadFrames { try await client.stackFrames(of: $0) }
        }
        .sheet(item: $export) { launch in
            ExportSheet(launch: launch)
        }
        .sheet(item: $detailsFor) { PhotoInfoSheet(target: $0) }
    }

    // MARK: Strip

    /// The current photo with its neighbours either side, one screen width (plus the gap) apart,
    /// all moved by `stripOffset`, so the next photo slides in with the finger.
    private var strip: some View {
        GeometryReader { geometry in
            let pitch = geometry.size.width + Self.gap
            ZStack {
                ForEach([-1, 1], id: \.self) { side in
                    if let photo = neighbour(at: viewer.index + side) {
                        ViewerNeighbour(
                            photo: photo,
                            viewURL: services.client.imageURL(id: photo.id, size: .view),
                            thumbURL: services.client.imageURL(id: photo.id, size: .thumb))
                            .id(photo.id)
                            .offset(x: CGFloat(side) * pitch + stripOffset)
                    }
                }
                if let photo = viewer.current {
                    ViewerPage(
                        photo: photo, viewer: viewer, viewport: geometry.size,
                        viewURL: services.client.imageURL(id: photo.id, size: .view),
                        thumbURL: services.client.imageURL(id: photo.id, size: .thumb),
                        loadingHD: $loadingHD, stripOffset: $stripOffset,
                        canPage: { neighbour(at: viewer.index + $0) != nil },
                        onPage: { turn($0, pitch: pitch) }, onClose: { dismiss() }, onTap: toggleInfo)
                        .id(photo.id)
                        .allowsHitTesting(!turning)
                }
            }
            .frame(width: geometry.size.width, height: geometry.size.height)
        }
        .ignoresSafeArea()
    }

    private func neighbour(at index: Int) -> Photo? {
        viewer.photos.indices.contains(index) ? viewer.photos[index] : nil
    }

    // MARK: Chrome

    private var topBar: some View {
        HStack {
            Button { dismiss() } label: {
                Image(systemName: "xmark")
                    .font(.body.weight(.semibold))
                    .frame(width: 44, height: 44)
            }
            .accessibilityLabel("Close")
            Spacer()
            Text(viewer.counter).font(.subheadline.monospacedDigit())
            Spacer()
            Text("HD…")
                .font(.caption.weight(.semibold))
                .frame(width: 44, height: 44)
                .opacity(loadingHD ? 1 : 0)
                .accessibilityHidden(!loadingHD)
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 8)
        .background(
            LinearGradient(colors: [.black.opacity(0.6), .clear], startPoint: .top, endPoint: .bottom)
                .ignoresSafeArea()
                .allowsHitTesting(false))
    }

    private var bottomBar: some View {
        VStack(alignment: .leading, spacing: 6) {
            saveNotice.padding(.bottom, 2)
            if viewer.stack != nil { frameStrip }
            Text(viewer.whenText).font(.subheadline.weight(.bold))
            if !viewer.whereText.isEmpty {
                Text(viewer.whereText).font(.footnote).opacity(0.85)
            }
            if !viewer.caption.isEmpty {
                Text(viewer.caption).font(.footnote).opacity(0.7)
            }
            HStack(spacing: 8) {
                ViewerButton(
                    title: saveIsRunning ? "Saving…" : "Save", systemImage: "square.and.arrow.down",
                    longPress: { openSaveSheet() },
                    longPressName: "Choose format and options"
                ) {
                    quickSaveCurrent()
                }
                .disabled(saveIsRunning)
                .accessibilityLabel("Save")
                ViewerButton(title: "Share", systemImage: "square.and.arrow.up") {
                    if let photo = viewer.current {
                        export = services.makeExport([photo], action: .share)
                    }
                }
                ViewerButton(title: "Similar", systemImage: "photo.on.rectangle.angled") {
                    if let photo = viewer.current {
                        open(.like(photo.id, file: photo.file))
                    }
                }
                if viewer.showsDayButton {
                    ViewerButton(title: "Whole day", systemImage: "calendar") {
                        if let photo = viewer.current {
                            open(.day(photo.day))
                        }
                    }
                }
                ViewerButton(title: "Details", systemImage: "info.circle") {
                    if let photo = viewer.current {
                        detailsFor = PhotoInfoTarget(id: photo.id, file: photo.file)
                    }
                }
                .accessibilityLabel("Photo details")
            }
            .padding(.top, 4)
            // Five labels share the width of an iPhone 17. "Whole day" is the longest, and from the next
            // size up it is cut short, so the row stops growing here (the larger sizes still read in full
            // in the text above, and VoiceOver reads each button's own label).
            .dynamicTypeSize(...DynamicTypeSize.xLarge)
        }
        .foregroundStyle(.white)
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 16)
        .padding(.top, 24)
        .padding(.bottom, 8)
        .background(
            LinearGradient(colors: [.clear, .black.opacity(0.7)], startPoint: .top, endPoint: .bottom)
                .ignoresSafeArea()
                .allowsHitTesting(false))
    }

    // MARK: Stack

    /// The frames of the stack the photo stands for, the one on screen outlined. A tap shows a frame,
    /// and Save, Share, Similar and Details then act on it. The row keeps its height while it loads.
    private var frameStrip: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(viewer.framesError ?? viewer.frameText)
                .font(.footnote.weight(.semibold))
                .lineLimit(1)
                .minimumScaleFactor(0.7)
            ScrollViewReader { proxy in
                ScrollView(.horizontal, showsIndicators: false) {
                    LazyHStack(spacing: 5) {
                        ForEach(Array(viewer.frames.enumerated()), id: \.element.id) { index, frame in
                            frameThumb(frame, at: index)
                        }
                    }
                    .padding(.horizontal, 2)
                }
                .onChange(of: viewer.frames) { _, _ in centerFrame(proxy, animated: false) }
                .onChange(of: viewer.frameIndex) { _, _ in centerFrame(proxy, animated: true) }
            }
            .frame(height: 48)
        }
        .padding(.bottom, 2)
    }

    private func frameThumb(_ frame: Photo, at index: Int) -> some View {
        let isShown = index == viewer.frameIndex
        return Button { viewer.showFrame(index) } label: {
            RemoteImage(url: services.client.imageURL(id: frame.id, size: .thumb))
                .frame(width: 63, height: 42)
                .clipShape(RoundedRectangle(cornerRadius: 4))
                .overlay(alignment: .bottomLeading) {
                    if index == 0, let merged = viewer.stack?.mergedLabel {
                        StackBadge(merged: merged, count: 0).padding(2)
                    }
                }
                .overlay {
                    RoundedRectangle(cornerRadius: 4)
                        .strokeBorder(isShown ? Color.white : Color.white.opacity(0.25), lineWidth: isShown ? 2.5 : 0.5)
                }
                .frame(height: 48)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .id(frame.id)
        .accessibilityLabel(viewer.frameLabel(index))
        .accessibilityAddTraits(isShown ? .isSelected : [])
    }

    private func centerFrame(_ proxy: ScrollViewProxy, animated: Bool) {
        guard let id = viewer.current?.id else { return }
        if animated {
            withAnimation(.easeOut(duration: 0.15)) { proxy.scrollTo(id, anchor: .center) }
        } else {
            proxy.scrollTo(id, anchor: .center)
        }
    }

    // MARK: Save

    private var quickSave: QuickSaveModel { services.quickSave }

    private var saveIsRunning: Bool {
        guard let id = viewer.current?.id else { return false }
        return quickSave.saving.contains(id)
    }

    @ViewBuilder
    private var saveNotice: some View {
        if let notice = quickSave.notice {
            SaveNoticeView(
                text: notice.text(current: viewer.current?.id), failed: notice.actionTitle == "Try again",
                actionTitle: notice.actionTitle, id: notice.id,
                perform: { quickSave.perform(notice) }, dismiss: { quickSave.dismiss(notice.id) })
        }
    }

    /// Saves in the format used last. The first save of a RAW opens the sheet, where the choice is made.
    private func quickSaveCurrent() {
        guard let photo = viewer.current else { return }
        if quickSave.save(photo) == .needsSheet { openSaveSheet() }
    }

    private func openSaveSheet() {
        if let photo = viewer.current { export = services.makeExport([photo], action: .save) }
    }

    // MARK: Actions

    private func toggleInfo() {
        withAnimation(.easeInOut(duration: 0.2)) { showsInfo.toggle() }
    }

    /// Slides the strip the rest of the way, then makes the neighbour the current photo with no
    /// animation, so it takes over where it already is.
    private func turn(_ delta: Int, pitch: CGFloat) {
        guard !turning, neighbour(at: viewer.index + delta) != nil else {
            withAnimation(.spring(duration: 0.25)) { stripOffset = 0 }
            return
        }
        turning = true
        withAnimation(.easeOut(duration: 0.18), completionCriteria: .logicallyComplete) {
            stripOffset = -CGFloat(delta) * pitch
        } completion: {
            var instant = Transaction()
            instant.disablesAnimations = true
            withTransaction(instant) {
                _ = viewer.step(delta)
                stripOffset = 0
            }
            turning = false
        }
    }

    private func open(_ source: FeedModel.Source) {
        onOpen(source)
        dismiss()
    }

    /// Two ahead in the direction of travel and one behind, as `ViewerModel` says.
    private func prefetch() async {
        let client = services.client
        let loader = services.loader
        let urls = viewer.prefetchIDs.map { client.imageURL(id: $0, size: .view) }
        await withTaskGroup(of: Void.self) { group in
            for url in urls {
                group.addTask { _ = try? await loader.data(for: url) }
            }
        }
    }
}

/// A photo beside the current one in the strip: just the picture at fit size, the 1616 px one
/// when it is decoded (the viewer prefetches it), else the thumbnail. It takes no touches.
private struct ViewerNeighbour: View {
    @Environment(AppServices.self) private var services
    let photo: Photo
    let viewURL: URL
    let thumbURL: URL
    @State private var image: UIImage?
    @State private var isSharp: Bool

    init(photo: Photo, viewURL: URL, thumbURL: URL) {
        self.photo = photo
        self.viewURL = viewURL
        self.thumbURL = thumbURL
        let sharp = DecodedImageCache.shared.image(for: viewURL, maxPixel: ImagePixels.view)
        _image = State(initialValue: sharp ?? DecodedImageCache.shared.image(for: thumbURL, maxPixel: ImagePixels.thumb))
        _isSharp = State(initialValue: sharp != nil)
    }

    var body: some View {
        ZStack {
            if let image {
                Image(uiImage: image)
                    .resizable()
                    .scaledToFit()
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .allowsHitTesting(false)
        .accessibilityHidden(true)
        .task(id: photo.id) {
            guard !isSharp else { return }
            if image == nil, let thumb = await ImagePipeline.load(
                thumbURL, maxPixel: ImagePixels.thumb, loader: services.loader) {
                if !isSharp { image = thumb.image }
            }
            if let sharp = await ImagePipeline.load(viewURL, maxPixel: ImagePixels.view, loader: services.loader) {
                image = sharp.image
                isSharp = true
            }
        }
    }
}

/// An icon over a short label, for the viewer's bottom row. `longPress` adds a second action for a
/// press and hold, and for VoiceOver under `longPressName`.
private struct ViewerButton: View {
    let title: String
    let systemImage: String
    var longPress: (() -> Void)?
    var longPressName = ""
    let action: () -> Void
    @Environment(\.isEnabled) private var isEnabled

    init(
        title: String, systemImage: String, longPress: (() -> Void)? = nil, longPressName: String = "",
        action: @escaping () -> Void
    ) {
        self.title = title
        self.systemImage = systemImage
        self.longPress = longPress
        self.longPressName = longPressName
        self.action = action
    }

    var body: some View {
        if let longPress {
            face
                .onTapGesture { if isEnabled { action() } }
                .onLongPressGesture(minimumDuration: 0.5) { if isEnabled { longPress() } }
                .accessibilityElement(children: .combine)
                .accessibilityAddTraits(.isButton)
                .accessibilityAction { action() }
                .accessibilityAction(named: longPressName) { longPress() }
        } else {
            Button(action: action) { face }
                .buttonStyle(.plain)
        }
    }

    private var face: some View {
        VStack(spacing: 4) {
            Image(systemName: systemImage).font(.title3)
            // One size for the whole row: scaling each label to fit made the same word a
            // different size from one photo to the next, as the row gained or lost a button.
            Text(title).font(.caption2).lineLimit(1)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 8)
        .background(Color.white.opacity(0.14), in: RoundedRectangle(cornerRadius: 10))
        .opacity(isEnabled ? 1 : 0.6)
        .contentShape(RoundedRectangle(cornerRadius: 10))
    }
}

/// What the last one-tap Save did, over the viewer's bottom bar, with its one follow-up button.
/// A success goes after a few seconds (and stays while VoiceOver runs, so the button can be reached);
/// a failure stays until it is tapped or tried again.
private struct SaveNoticeView: View {
    @Environment(\.accessibilityVoiceOverEnabled) private var voiceOverRunning
    let text: String
    let failed: Bool
    let actionTitle: String?
    let id: Int
    let perform: () -> Void
    let dismiss: () -> Void

    var body: some View {
        HStack(spacing: 12) {
            Image(systemName: failed ? "exclamationmark.triangle.fill" : "checkmark")
                .foregroundStyle(failed ? Color.orange : Color.green)
                .font(.body.weight(.semibold))
            Text(text)
                .font(.subheadline)
                .foregroundStyle(.white)
                .frame(maxWidth: .infinity, alignment: .leading)
                .onTapGesture { dismiss() }
            if let actionTitle {
                Button(actionTitle) {
                    perform()
                }
                .font(.subheadline.weight(.semibold))
                .foregroundStyle(Color.accentColor)
                .frame(minHeight: 44)
            }
        }
        .padding(.horizontal, 16)
        .frame(minHeight: 48)
        .background(Color(white: 0.17), in: RoundedRectangle(cornerRadius: 14))
        .id(id)
        .task(id: id) {
            if failed || (actionTitle != nil && voiceOverRunning) { return }
            do { try await Task.sleep(for: .seconds(5)) } catch { return }
            dismiss()
        }
        .onAppear { AccessibilityNotification.Announcement(text).post() }
    }
}
