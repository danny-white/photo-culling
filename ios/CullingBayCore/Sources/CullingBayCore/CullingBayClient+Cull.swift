import Foundation

/// The Cull tab's routes. Reads go through the same ETag cache as the Gallery's. Writes never
/// do; a successful one drops the cached `GET /m/api/day/<day>` it made stale.
extension CullingBayClient {
    // MARK: Reads

    /// `day` is the day id such as `2026/2026-10-01`; the slash stays a path separator.
    public func cullDay(_ day: String) async throws -> CullDay {
        try await fetchCullDay(day).value
    }

    public func fetchCullDay(_ day: String) async throws -> Fetched<CullDay> {
        try await fetch(path: "/m/api/day/\(day)")
    }

    /// Days to review for a query, each with its matching photo ids.
    public func daySearch(_ q: String) async throws -> DaySearchResult {
        let fetched: Fetched<DaySearchResult> = try await fetch(
            path: "/m/api/search", query: [("q", q)])
        return fetched.value
    }

    /// Other days with photos like this one.
    public func dayLike(_ id: Int) async throws -> DaySearchResult {
        let fetched: Fetched<DaySearchResult> = try await fetch(path: "/m/api/like/\(id)")
        return fetched.value
    }

    // MARK: Writes

    private static let tapTimeout: TimeInterval = 10

    /// A fresh action id for `decide`: a UUID string.
    public nonisolated static func newActionID() -> String { UUID().uuidString }

    /// One tap: the changes made together, saved as one action that `undo(actionID:)` takes back.
    ///
    /// `actionID` makes a retry safe. Keep it, and resend the same call with the same id after a
    /// dropped response: a repeated id answers `replay` and changes nothing, even if the changes
    /// differ. Don't reuse an id after an undo, or the new decision is ignored.
    /// `label` is free text kept with the action; the server never reads it back.
    @discardableResult
    public func decide(
        actionID: String, day: String, label: String = "", changes: [CullChange]
    ) async throws -> CullAck {
        try await writeJSON(
            method: "POST", path: "/m/api/decide",
            body: DecideBody(actionID: actionID, day: day, label: label, changes: changes),
            staling: .day(day), timeout: Self.tapTimeout)
    }

    /// `decide` with a freshly generated action id, which it returns so the tap can be undone.
    public func decide(
        day: String, label: String = "", changes: [CullChange]
    ) async throws -> (actionID: String, ack: CullAck) {
        let actionID = Self.newActionID()
        let ack = try await decide(actionID: actionID, day: day, label: label, changes: changes)
        return (actionID, ack)
    }

    /// Puts the rows back as they were before that action. The id doesn't say which day it was
    /// for, so every cached cull day is dropped.
    @discardableResult
    public func undo(actionID: String) async throws -> CullAck {
        try await writeJSON(
            method: "POST", path: "/m/api/undo", body: UndoBody(actionID: actionID),
            staling: .allDays, timeout: Self.tapTimeout)
    }

    /// Saves where the session stopped. `pass` is 1 or 2 and `cursor` a `Stack.id`. `finished`
    /// marks the day finished; a successful Undo or reset clears it. `lead` is that
    /// stack's `Stack.lead`: the server keeps it, so the cursor stays on the same stack when
    /// photos are added to the day. It is left out of the request when nil.
    @discardableResult
    public func saveProgress(
        day: String, pass: Int, cursor: Int, finished: Bool = false, lead: Int? = nil
    ) async throws -> CullAck {
        try await writeJSON(
            method: "PUT", path: "/m/api/day/\(day)/progress",
            body: ProgressBody(pass: pass, cursor: cursor, finished: finished, lead: lead),
            staling: .day(day), timeout: Self.tapTimeout)
    }

    /// Queues the day's unsent decisions for the next Lightroom sync. Throws `.unavailable` when
    /// the inbox share isn't mounted on the PC.
    /// `POST /m/api/send`: Send to Lightroom for these days in one write to the inbox.
    public func sendDays(_ days: [String]) async throws -> SendAllResult {
        struct Body: Encodable, Sendable { let days: [String] }
        return try await writeJSON(method: "POST", path: "/m/api/send", body: Body(days: days), staling: .allDays)
    }

    public func send(day: String) async throws -> SendResult {
        try await writeJSON(
            method: "POST", path: "/m/api/day/\(day)/send", body: EmptyBody(), staling: .day(day))
    }

    /// Asks the Lightroom plug-in to add the day's missing photos, whatever their flag. Asking again is
    /// safe. Throws `.unavailable` when the inbox share isn't mounted on the PC.
    @discardableResult
    public func addToLightroom(day: String) async throws -> AddToLightroomResult {
        try await writeJSON(
            method: "POST", path: "/m/api/day/\(day)/lightroom", body: EmptyBody(), staling: .day(day))
    }

    /// Starts the day over on the phone. Throws `.conflict` (with `applied`) once any of its
    /// decisions has reached Lightroom, and `.unavailable` when queued rows can't be withdrawn.
    public func reset(day: String) async throws -> ResetResult {
        try await writeJSON(
            method: "POST", path: "/m/api/day/\(day)/reset", body: EmptyBody(), staling: .day(day))
    }
}

private struct DecideBody: Encodable, Sendable {
    let actionID: String
    let day: String
    let label: String
    let changes: [CullChange]

    enum CodingKeys: String, CodingKey {
        case actionID = "action_id"
        case day, label, changes
    }
}

private struct UndoBody: Encodable, Sendable {
    let actionID: String

    enum CodingKeys: String, CodingKey {
        case actionID = "action_id"
    }
}

private struct ProgressBody: Encodable, Sendable {
    let pass: Int
    let cursor: Int
    let finished: Bool
    let lead: Int?
}

struct EmptyBody: Encodable, Sendable {}

extension CullingBayClient {
    private struct RenderRequest: Encodable, Sendable {
        let revision: String
        let included: [Int]
        let full: Bool
    }
    private struct RenderState: Decodable, Sendable { let state: String }

    public func renderPanorama(id: Int, revision: String, included: [Int], full: Bool) async throws -> String {
        let result: RenderState = try await writeJSON(
            method: "POST", path: "/m/api/pano/\(id)",
            body: RenderRequest(revision: revision, included: included, full: full),
            staling: .allDays, timeout: 15)
        return result.state
    }

    public func panoramaState(id: Int) async throws -> String {
        let result: Fetched<RenderState> = try await fetch(path: "/m/api/pano/\(id)")
        return result.value.state
    }
}
