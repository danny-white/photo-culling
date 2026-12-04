import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Observation

/// Platform operations only. The app implements PhotoKit and temporary-file handling.
@MainActor
public protocol PhotoExportService: AnyObject {
    func requestAddPermission() async -> Bool
    func download(_ item: SaveItem) async throws -> (file: URL, response: HTTPURLResponse)
    func addPhoto(file: URL, filename: String) async throws
    /// Adds the entire batch in one library transaction.
    func addPhotos(_ files: [(file: URL, filename: String)]) async throws
    func remove(file: URL)
}

@MainActor
@Observable
public final class ExportModel {
    public enum Action: Sendable { case save, share, shareOriginal }
    public static let shareLimit = 20
    public nonisolated static let defaultAutoLook = true
    public let action: Action
    public let photos: [Photo]
    public private(set) var needsChoice: Bool
    public private(set) var isRunning = false
    public private(set) var hasStarted = false
    public private(set) var permissionDenied = false
    public private(set) var progress: SaveProgress
    public private(set) var message = ""
    public var removeLocation = true
    public private(set) var shareFiles: [URL] = []
    @ObservationIgnored private let service: any PhotoExportService
    @ObservationIgnored private let client: CullingBayClient
    @ObservationIgnored private let perf: PerfReporter
    @ObservationIgnored private let presetChoice: RawChoice?
    @ObservationIgnored private let preparedJPEGs: [SaveItem]?
    @ObservationIgnored private var awaitingShareCompletion = false
    @ObservationIgnored private let onSuccess: (@MainActor () -> Void)?

    /// `rawChoice` settles JPEG or RAW in advance, so the sheet does not ask (the Practice tab
    /// always saves the RAW); `run(choice:)` then uses it whatever it is given. `onSuccess` is
    /// called once, when every photo is in the library or the files are ready to share.
    public convenience init(
        photos: [Photo], action: Action, client: CullingBayClient,
        perf: PerfReporter, service: any PhotoExportService, rawChoice: RawChoice? = nil,
        onSuccess: (@MainActor () -> Void)? = nil
    ) {
        self.init(photos: photos, action: action, client: client, perf: perf, service: service,
                  rawChoice: rawChoice, preparedJPEGs: nil, onSuccess: onSuccess)
    }

    /// JPEGs already rendered by Lightroom, with the location setting applied there.
    public convenience init(
        lightroomJPEGs: [SaveItem], action: Action, client: CullingBayClient, perf: PerfReporter,
        service: any PhotoExportService, onSuccess: @escaping @MainActor () -> Void
    ) {
        self.init(photos: [], action: action, client: client, perf: perf, service: service,
                  rawChoice: nil, preparedJPEGs: lightroomJPEGs, onSuccess: onSuccess)
    }

    private init(
        photos: [Photo], action: Action, client: CullingBayClient, perf: PerfReporter,
        service: any PhotoExportService, rawChoice: RawChoice?, preparedJPEGs: [SaveItem]?,
        onSuccess: (@MainActor () -> Void)?
    ) {
        self.photos = photos
        self.action = action
        self.client = client
        self.perf = perf
        self.service = service
        presetChoice = rawChoice
        self.preparedJPEGs = preparedJPEGs
        self.onSuccess = onSuccess
        needsChoice = action == .save && rawChoice == nil && SavePlan.needsRawChoice(photos)
        progress = SaveProgress(total: preparedJPEGs?.count ?? photos.count)
    }

    public var usesLightroomJPEGs: Bool { preparedJPEGs != nil }

    public var shareLimitMessage: String? {
        guard !usesLightroomJPEGs, action == .share, photos.count > Self.shareLimit else { return nil }
        return "You can share up to \(Self.shareLimit) photos at once. Select fewer photos and try again."
    }

    public func run(choice: RawChoice = .jpeg, autoLook: Bool = defaultAutoLook) async {
        guard !hasStarted else { return }
        hasStarted = true
        needsChoice = false
        if let shareLimitMessage {
            message = shareLimitMessage
            return
        }
        guard progress.total > 0 else { return }
        isRunning = true
        var staged: [URL] = []
        defer {
            for file in staged { service.remove(file: file) }
            isRunning = false
        }
        if action == .save {
            let allowed = await service.requestAddPermission()
            if Task.isCancelled { message = "Cancelled."; return }
            if !allowed {
                permissionDenied = true
                message = "Allow Culling Bay to add photos in Settings, then try saving again."
                return
            }
        }
        let strip = !usesLightroomJPEGs && action == .share && removeLocation
        let items: [SaveItem]
        if let preparedJPEGs {
            items = preparedJPEGs
        } else {
            switch action {
            case .save:
                items = SavePlan.items(for: photos, rawChoice: presetChoice ?? choice, autoLook: autoLook, client: client)
            case .share:
                items = SavePlan.shareItems(for: photos, removeLocation: strip, autoLook: autoLook, client: client)
            case .shareOriginal:
                items = SavePlan.items(for: photos, rawChoice: .raw, client: client)
            }
        }
        let savesBatch = action == .save && usesLightroomJPEGs
        let start = ContinuousClock.now
        var marked = false
        for item in items {
            do {
                try Task.checkCancellation()
                let (file, response) = try await service.download(item)
                var retained = false
                defer { if !retained { service.remove(file: file) } }
                try Task.checkCancellation()
                try Self.validate(response, removeLocation: strip)
                if !marked {
                    marked = true
                    let elapsed = ContinuousClock.now - start
                    await perf.mark(PerfMarks.saveReady(ms: Self.milliseconds(elapsed), url: item.url, count: items.count))
                    try Task.checkCancellation()
                }
                if action == .save && !savesBatch {
                    try await service.addPhoto(file: file, filename: item.filename)
                } else {
                    staged.append(file)
                    retained = true
                }
                progress.recordSaved()
            } catch {
                if Task.isCancelled { message = "Cancelled."; return }
                progress.recordFailed(item.photoID)
                if savesBatch {
                    failLightroomSave(items, message: "Couldn't download the Lightroom photos. Try again.")
                    return
                }
                message = error.localizedDescription
                if action != .save { return }
            }
        }
        if Task.isCancelled { message = "Cancelled."; return }
        if action == .save {
            if savesBatch {
                do {
                    try await service.addPhotos(zip(staged, items).map { file, item in (file, item.filename) })
                } catch {
                    failLightroomSave(items, message: "Couldn't save the Lightroom photos. Try again.")
                    return
                }
            }
            message = progress.summary
            if progress.failed.isEmpty && progress.isFinished { onSuccess?() }
        } else {
            shareFiles = staged
            staged.removeAll()
            message = "Ready to share."
            if usesLightroomJPEGs {
                awaitingShareCompletion = true
            } else {
                onSuccess?()
            }
        }
    }

    private func failLightroomSave(_ items: [SaveItem], message: String) {
        progress = SaveProgress(total: items.count)
        for item in items { progress.recordFailed(item.photoID) }
        self.message = message
    }

    public func shareCompleted(_ completed: Bool) {
        guard awaitingShareCompletion else { return }
        awaitingShareCompletion = false
        if completed { onSuccess?() }
    }

    public func finishSharing() {
        for file in shareFiles { service.remove(file: file) }
        shareFiles = []
    }

    private struct DownloadFailure: LocalizedError {
        let errorDescription: String?
    }

    private static func validate(_ response: HTTPURLResponse, removeLocation: Bool) throws {
        let status = response.statusCode
        guard (200..<300).contains(status) else {
            throw DownloadFailure(errorDescription: status == 404
                ? "That photo isn’t on the server any more."
                : "The server couldn’t send that photo (HTTP \(status)).")
        }
        if removeLocation, response.value(forHTTPHeaderField: "X-Culling-Bay-Location") != "removed" {
            throw DownloadFailure(errorDescription: "The server did not confirm location removal.")
        }
    }

    private static func milliseconds(_ duration: Duration) -> Double {
        Double(duration.components.seconds) * 1000 + Double(duration.components.attoseconds) / 1e15
    }
}
