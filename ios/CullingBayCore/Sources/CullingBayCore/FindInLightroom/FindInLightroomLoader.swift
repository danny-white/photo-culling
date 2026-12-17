import Foundation
import Observation

/// What the Find in Lightroom sheet is asking about: a library photo (Practice) or a published file
/// (Highlights).
public enum FindInLightroomSubject: Sendable, Hashable {
    case library(id: Int)
    /// `name` as published (`20250118-DSC03308.jpg`) and `date` (`YYYY-MM-DD`, when known).
    case published(name: String, date: String?)
}

/// Loads the answer for the sheet. A PC that does not answer leaves the file-name search the sheet can
/// still offer (`FindInLightroomModel.offline`), never a blank. Nothing here writes anything.
@MainActor
@Observable
public final class FindInLightroomLoader {
    public enum Phase: Sendable, Equatable { case loading, loaded, failed }

    public private(set) var phase: Phase = .loading
    public private(set) var model: FindInLightroomModel
    public let fetch: @Sendable (FindInLightroomSubject) async throws -> FindInLightroomResult
    private var subject: FindInLightroomSubject
    private let original: FindInLightroomSubject

    public init(
        subject: FindInLightroomSubject,
        fetch: @escaping @Sendable (FindInLightroomSubject) async throws -> FindInLightroomResult
    ) {
        self.subject = subject
        original = subject
        self.fetch = fetch
        model = Self.fallback(for: subject)
    }

    /// The model before, or without, an answer: the file name for a published photo, nothing for a library
    /// photo (the app has no file name for it here).
    static func fallback(for subject: FindInLightroomSubject) -> FindInLightroomModel {
        switch subject {
        case .published(let name, let date): return .offline(file: name, date: date)
        case .library: return .offline(file: "", date: nil)
        }
    }

    public func load() async {
        phase = .loading
        do {
            let result = try await fetch(subject)
            model = FindInLightroomModel(result: result)
            phase = .loaded
        } catch {
            model = Self.fallback(for: original)
            phase = .failed
        }
    }

    /// An ambiguous answer's candidate, chosen by hand.
    public func choose(_ candidate: FindInLightroomResult.Candidate) async {
        subject = .library(id: candidate.id)
        await load()
    }
}

extension CullingBayClient {
    /// The loader's fetch for this client.
    public func findInLightroom(_ subject: FindInLightroomSubject) async throws -> FindInLightroomResult {
        switch subject {
        case .library(let id):
            return try await findInLightroom(id: id)
        case .published(let name, let date):
            guard let date else { throw CullingBayError.http(status: 400, message: "A published photo needs its date.") }
            return try await findInLightroom(name: name, date: date)
        }
    }
}
