import Foundation
import Observation

/// Save from the viewer with one tap: the photo goes to the library in the format used last, with
/// no sheet, and a short message says so. The saves belong to this model, not to the screen, so
/// swiping on neither cancels one nor moves its message to another photo.
@MainActor
@Observable
public final class QuickSaveModel {
    public enum Start: Sendable, Equatable {
        /// The save is running.
        case started
        /// A RAW and no format chosen yet: open the sheet, which asks.
        case needsSheet
        /// This photo is already being saved.
        case busy
    }

    /// What happened to one save.
    public struct Notice: Identifiable, Equatable {
        public enum Kind: Equatable {
            /// `choice` is nil for a photo that is not a RAW.
            case saved(choice: RawChoice?)
            case failed(String)
        }

        public let id: Int
        public let photo: Photo
        /// The format the save was made in.
        public let choice: RawChoice
        public let kind: Kind

        /// The photo's name without its extension.
        public var name: String {
            let stem = (photo.file as NSString).deletingPathExtension
            return stem.isEmpty ? photo.file : stem
        }

        /// "Saved as JPEG", or with the photo's name when the viewer has moved to another photo.
        public func text(current photoID: Int?) -> String {
            let here = photoID == photo.id
            switch kind {
            case .saved(let saved):
                let how = switch saved {
                case .jpeg: " as JPEG"
                case .raw: " as RAW"
                case nil: ""
                }
                return here ? "Saved\(how)" : "Saved \(name)\(how)"
            case .failed(let reason):
                let base = here ? "Couldn’t save" : "Couldn’t save \(name)"
                return reason.isEmpty ? base : "\(base). \(reason)"
            }
        }

        /// "Save the RAW too" after a JPEG of a RAW; "Try again" after a failure.
        public var actionTitle: String? {
            switch kind {
            case .saved(.jpeg?): photo.raw ? "Save the RAW too" : nil
            case .saved: nil
            case .failed: "Try again"
            }
        }
    }

    /// The result for the viewer to show. A failure stays until it is dismissed or tried again, so
    /// the next photo's success cannot hide it; otherwise it is the latest success.
    public var notice: Notice? { failures.first ?? success }
    private var failures: [Notice] = []
    private var success: Notice?
    /// Photos being saved now.
    public private(set) var saving: Set<Int> = []
    @ObservationIgnored private let memory: any SaveFormatMemory
    @ObservationIgnored private let autoLook: @MainActor () -> Bool
    @ObservationIgnored private let makeExport: @MainActor (Photo, RawChoice) -> ExportModel
    @ObservationIgnored private var nextNotice = 0

    /// `makeExport` builds the one-photo save with its format already settled.
    public init(
        memory: any SaveFormatMemory, autoLook: @escaping @MainActor () -> Bool = { ExportModel.defaultAutoLook },
        makeExport: @escaping @MainActor (Photo, RawChoice) -> ExportModel
    ) {
        self.memory = memory
        self.autoLook = autoLook
        self.makeExport = makeExport
    }

    /// What a tap on Save does for this photo. A photo that is not a RAW has no format to
    /// choose, so it is saved as it is even before the first choice.
    @discardableResult
    public func save(_ photo: Photo) -> Start {
        guard !saving.contains(photo.id) else { return .busy }
        if photo.raw && memory.lastChoice == nil { return .needsSheet }
        start(photo, memory.lastChoice ?? .jpeg)
        return .started
    }

    /// The notice's own button: the RAW as well, or the same save again. A RAW saved this way is
    /// extra, so it does not change the remembered format.
    public func perform(_ notice: Notice) {
        guard notice.actionTitle != nil, !saving.contains(notice.photo.id) else { return }
        switch notice.kind {
        case .saved: start(notice.photo, .raw)
        case .failed: start(notice.photo, notice.choice)
        }
    }

    public func dismiss(_ id: Int) {
        failures.removeAll { $0.id == id }
        if success?.id == id { success = nil }
    }

    private func start(_ photo: Photo, _ choice: RawChoice) {
        saving.insert(photo.id)
        failures.removeAll { $0.photo.id == photo.id }
        let export = makeExport(photo, choice)
        let look = autoLook()
        Task { [weak self] in
            await export.run(choice: choice, autoLook: look)
            self?.finish(photo, choice, export)
        }
    }

    private func finish(_ photo: Photo, _ choice: RawChoice, _ export: ExportModel) {
        saving.remove(photo.id)
        let worked = export.progress.isFinished && export.progress.failed.isEmpty && !export.permissionDenied
        nextNotice += 1
        let result = Notice(
            id: nextNotice, photo: photo, choice: choice,
            kind: worked ? .saved(choice: photo.raw ? choice : nil) : .failed(export.message))
        if worked { success = result } else { failures.append(result) }
    }
}
