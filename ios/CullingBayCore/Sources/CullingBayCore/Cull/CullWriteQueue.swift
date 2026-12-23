import Foundation
import Observation

/// How the Cull models wait. Tests pass one that they release by hand.
public typealias CullSleep = @Sendable (Duration) async throws -> Void

public enum CullClock {
    /// Real time.
    public static let system: CullSleep = { try await Task.sleep(for: $0) }
}

/// Persists taps in order. A temporary PC refusal delays that write and the
/// writes that depend on it while independent taps continue.
@MainActor
@Observable
public final class CullWriteQueue {
    /// A write the server refused for good.
    public struct Drop: Sendable, Equatable, Identifiable {
        /// 1, 2, ...: tells one drop from the next.
        public let id: Int
        public let write: CullWrite
        public let error: CullingBayError
        /// `"Not saved: "` and the server's `error` text, or `HTTP <status>`.
        public let message: String
    }

    /// Writes not yet saved, the one in flight included.
    public var pending: Int { writes.count(where: \.isTap) }
    /// Every frame with a decision still waiting to be saved: the `CullChange.id` of each queued
    /// `decide`, the one in flight included. A frame leaves it when the server has the write.
    public var pendingFrameIDs: Set<Int> {
        var ids = Set<Int>()
        for frames in pendingFramesByDay.values { ids.formUnion(frames) }
        return ids
    }

    /// Per day, how many distinct frames have a decision waiting to be saved. A queued undo
    /// counts towards the day of the queued `decide` it takes back, with that decide's frames, so
    /// the day stays marked; an undo whose decide has already been saved says nothing about its
    /// day and is left out.
    public var pendingByDay: [String: Int] { pendingFramesByDay.mapValues(\.count) }

    /// Per day, the frames `pendingByDay` counts, by `CullChange.id`.
    public var pendingFramesByDay: [String: Set<Int>] {
        var frames: [String: Set<Int>] = [:]
        var decided: [String: (day: String, ids: [Int])] = [:]
        for write in writes {
            switch write {
            case .decide(let actionID, let day, _, let changes):
                let ids = changes.map(\.id)
                decided[actionID] = (day, ids)
                frames[day, default: []].formUnion(ids)
            case .undo(let actionID, let context):
                if let context {
                    frames[context.day, default: []].formUnion(context.changes.map(\.id))
                } else if let taken = decided[actionID] { frames[taken.day, default: []].formUnion(taken.ids) }
            case .progress:
                break
            }
        }
        return frames.filter { !$0.value.isEmpty }
    }

    /// The writes waiting, oldest first, the one in flight included: what a day opened before
    /// they are saved lays over the copy it loaded (`CullSessionModel`).
    public var queuedWrites: [CullWrite] { writes }

    /// Whether this frame has a decision waiting to be saved.
    public func isPending(frameID: Int) -> Bool {
        writes.contains { $0.frameIDs.contains(frameID) }
    }

    /// The last try failed to reach the server; the banner reads `Offline · N waiting to save`.
    public private(set) var isOffline = false
    /// The latest write the server refused; nil until one is.
    public private(set) var lastDrop: Drop?

    public var failure: CullSaveFailure? {
        guard let latest = failedWrites.last else { return legacyFailure }
        return CullSaveFailure(taps: failedWrites.count + (legacyFailure?.taps ?? 0), reason: latest.reason)
    }

    public var canRetryFailedWrites: Bool { failedWrites.contains(where: \.canRetry) }

    public var failedWritesThatCannotBeRetried: Int {
        failedWrites.count { !$0.canRetry } + (legacyFailure?.taps ?? 0)
    }

    public private(set) var refusal: String?
    public let recoveryWarning: String?

    private var writes: [CullWrite]
    private var failedWrites: [CullFailedWrite]
    private var legacyFailure: CullSaveFailure?

    @ObservationIgnored private let onSaved: @MainActor (CullWrite, CullAck) -> Void
    @ObservationIgnored private var stopped = false
    @ObservationIgnored private var needsRestart = false
    @ObservationIgnored private var inFlight: CullWrite?
    @ObservationIgnored private var deferred = Set<CullWrite>()
    @ObservationIgnored private var retryRound = 0

    @ObservationIgnored private let client: CullingBayClient
    @ObservationIgnored private let store: any CullWriteStore
    @ObservationIgnored private let retryDelay: Duration
    @ObservationIgnored private let sleep: CullSleep
    @ObservationIgnored private var pumpTask: Task<Void, Never>?
    @ObservationIgnored private var retryTask: Task<Void, Never>?
    @ObservationIgnored private var waiters: [Int: DrainWaiter] = [:]
    @ObservationIgnored private var nextWaiter = 0
    @ObservationIgnored private var dropCount = 0
    @ObservationIgnored private var observers: [DropObserver] = []

    private struct DrainWaiter {
        let day: String?
        let continuation: CheckedContinuation<Bool, Never>
    }

    private struct DropObserver {
        weak var owner: AnyObject?
        let onRetry: @MainActor ([CullWrite]) -> Void
        let handler: @MainActor (Drop) -> Void
        let onReopen: @MainActor (Reopened) -> Void
    }

    /// An Undo that took the finished mark off a day, and why.
    public struct Reopened: Sendable, Equatable {
        public let day: String
        /// Stacks with no decision; nil when the server could not count them.
        public let openStacks: Int?
    }

    /// Takes what the store holds; `start()` sends it. `retryDelay` is the web app's 4 s.
    public init(
        client: CullingBayClient, store: any CullWriteStore, retryDelay: Duration = .seconds(4),
        sleep: @escaping CullSleep = CullClock.system,
        onSaved: @escaping @MainActor (CullWrite, CullAck) -> Void = { _, _ in }
    ) {
        self.client = client
        self.store = store
        self.retryDelay = retryDelay
        self.sleep = sleep
        self.onSaved = onSaved
        self.writes = Self.coalesced(store.load())
        self.legacyFailure = store.failure
        self.failedWrites = store.failedWrites
        self.recoveryWarning = store.recoveryWarning
    }

    /// Sends what was left from an earlier run. Call it when the app launches.
    public func start() { resume() }

    /// Adds a write to the end and tries to send.
    public func enqueue(_ write: CullWrite) {
        guard !stopped else { return }
        if write.isTap {
            // A new choice wins, even if its upload has not succeeded yet. Persist that fact
            // so retrying an older multi-frame tap after a relaunch cannot undo the new choice.
            let frames = Set(write.frameIDs)
            for i in failedWrites.indices where !frames.isDisjoint(with: failedWrites[i].write.frameIDs) {
                failedWrites[i].superseded = true
            }
        }
        if case .progress(let day, _, _, _, _) = write {
            writes.removeAll { old in
                !old.isTap && old.day == day && old != inFlight
            }
            deferred.formIntersection(writes)
        }
        if write != inFlight || write.isTap { writes.append(write) }
        persist()
        if isOffline {
            resume()
        } else {
            startPump()
        }
    }

    private static func coalesced(_ writes: [CullWrite]) -> [CullWrite] {
        var days = Set<String>()
        return writes.reversed().filter { write in
            guard case .progress(let day, _, _, _, _) = write else { return true }
            return days.insert(day).inserted
        }.reversed().map { $0 }
    }

    /// Tries now instead of waiting out the retry. On return to the foreground, the app can
    /// also discard an old connection attempt and replay its write on the current connection.
    public func resume(restartInFlight: Bool = false) {
        guard !stopped else { return }
        if let pumpTask {
            if restartInFlight, inFlight != nil {
                needsRestart = true
                pumpTask.cancel()
            }
            return
        }
        retryTask?.cancel()
        retryTask = nil
        deferred.removeAll()
        startPump()
    }

    /// Stops this instance before changing servers. In-flight work remains on disk and can
    /// safely be retried if the user switches back.
    public func stop() {
        stopped = true
        pumpTask?.cancel()
        retryTask?.cancel()
        retryTask = nil
        for id in Array(waiters.keys) { finishWaiter(id, drained: false) }
    }

    public func retryFailedWrites() {
        guard !stopped, canRetryFailedWrites else { return }
        let retry = failedWrites.filter(\.canRetry).flatMap { [$0.write] + ($0.undo.map { [$0] } ?? []) }
        failedWrites.removeAll(where: \.canRetry)
        writes.append(contentsOf: retry)
        persist()
        observers.removeAll { $0.owner == nil }
        for observer in observers { observer.onRetry(retry) }
        resume()
    }

    public func discardFailedWrites() {
        guard !stopped else { return }
        failedWrites.removeAll()
        legacyFailure = nil
        persist()
    }

    private func startPump() {
        guard !stopped, pumpTask == nil, !writes.isEmpty else { return }
        pumpTask = Task { await pump() }
    }

    /// Waits for taps, optionally just the taps for one day. Position saves go out independently.
    public func drain(timeout: Duration, day: String? = nil) async -> Bool {
        guard !stopped else { return false }
        resume()
        guard pendingTaps(for: day) > 0 else { return true }
        let id = nextWaiter
        nextWaiter += 1
        let sleep = self.sleep
        let timer = Task {
            do { try await sleep(timeout) } catch { return }
            finishWaiter(id, drained: false)
        }
        let drained = await withCheckedContinuation {
            waiters[id] = DrainWaiter(day: day, continuation: $0)
        }
        timer.cancel()
        return drained
    }

    public func pendingTaps(for day: String?) -> Int {
        writes.count { $0.isTap && (day == nil || $0.day == nil || $0.day == day) }
    }

    /// Calls `handler` for each write the server refuses, until `owner` goes away or calls
    /// `stopObservingDrops(_:)`. The Cull session uses it to put back an undo the server refused.
    public func observeDrops(
        _ owner: AnyObject,
        onRetry: @escaping @MainActor ([CullWrite]) -> Void = { _ in },
        onReopen: @escaping @MainActor (Reopened) -> Void = { _ in },
        _ handler: @escaping @MainActor (Drop) -> Void
    ) {
        observers.removeAll { $0.owner == nil }
        observers.append(DropObserver(owner: owner, onRetry: onRetry, handler: handler, onReopen: onReopen))
    }

    public func stopObservingDrops(_ owner: AnyObject) {
        observers.removeAll { $0.owner == nil || $0.owner === owner }
    }

    // MARK: Sending

    private enum Outcome {
        case sent(CullAck)
        case offline
        case refused(CullingBayError)
        case drop(CullingBayError)
    }

    private func pump() async {
        defer {
            pumpTask = nil
            if needsRestart {
                needsRestart = false
                resume()
            }
        }
        while !stopped, let write = nextWrite() {
            inFlight = write
            let outcome = await attempt(write)
            inFlight = nil
            guard !stopped else { return }
            let superseded = !write.isTap && writes.contains { !$0.isTap && $0.day == write.day && $0 != write }
            if Task.isCancelled {
                if superseded { remove(write) }
                return
            }
            if case .offline = outcome {
                if superseded { remove(write) }
                isOffline = true
                break
            }
            isOffline = false
            switch outcome {
            case .sent(let ack):
                switch write {
                case .undo where ack.replay:
                    // The server did not change the day. Any completion since that Undo stands.
                    break
                default:
                    onSaved(write, ack)
                    if case .undo(_, let context?) = write, ack.reopened {
                        observers.removeAll { $0.owner == nil }
                        let reopened = Reopened(day: context.day, openStacks: ack.openStacks)
                        for observer in observers { observer.onReopen(reopened) }
                    }
                }
                remove(write)
            case .drop(let error):
                recordFailure(write, error)
            case .refused(let error):
                // A newer position has already superseded this one.
                if superseded {
                    remove(write)
                } else {
                    deferred.insert(write)
                    refusal = CullFormat.errorText(error)
                }
            case .offline:
                break
            }
        }
        guard !stopped else { return }
        if writes.isEmpty {
            retryTask?.cancel()
            retryTask = nil
            retryRound = 0
        } else {
            scheduleRetry()
        }
    }

    private func nextWrite() -> CullWrite? {
        if deferred.isEmpty { return writes.first }
        var blockedFrames = Set<Int>()
        var blockedDays = Set<String>()
        var blockedActions = Set<String>()
        for write in writes {
            let frames = write.frameIDs
            let dependsOnFailure: Bool
            switch write {
            case .decide:
                dependsOnFailure = !blockedFrames.isDisjoint(with: frames)
            case .undo(let actionID, let context):
                dependsOnFailure = blockedActions.contains(actionID) ||
                    !blockedFrames.isDisjoint(with: frames) || (context == nil && !blockedFrames.isEmpty)
            case .progress(let day, _, _, _, _):
                dependsOnFailure = blockedDays.contains(day)
            }
            if !deferred.contains(write) && !dependsOnFailure { return write }
            blockedFrames.formUnion(frames)
            if let day = write.day { blockedDays.insert(day) }
            if case .decide(let actionID, _, _, _) = write { blockedActions.insert(actionID) }
        }
        return nil
    }

    private func attempt(_ write: CullWrite) async -> Outcome {
        do {
            let ack: CullAck
            switch write {
            case .decide(let actionID, let day, let label, let changes):
                ack = try await client.decide(actionID: actionID, day: day, label: label, changes: changes)
            case .undo(let actionID, _):
                ack = try await client.undo(actionID: actionID)
            case .progress(let day, let pass, let cursor, let finished, let lead):
                ack = try await client.saveProgress(
                    day: day, pass: pass, cursor: cursor, finished: finished, lead: lead)
            }
            return ack.ok ? .sent(ack) : .drop(.decoding("The PC did not confirm the save."))
        } catch let error as CullingBayError {
            switch error {
            case .transport: return .offline
            case .unavailable: return .refused(error)
            case .http(let status, _): return status >= 500 ? .refused(error) : .drop(error)
            case .conflict: return .drop(error)
            case .decoding: return .drop(.decoding("The PC did not confirm the save."))
            }
        } catch {
            return .offline
        }
    }

    private func remove(_ write: CullWrite) {
        if let index = writes.firstIndex(of: write) { writes.remove(at: index) }
        persist()
        if deferred.isEmpty { refusal = nil }
        if writes.isEmpty { isOffline = false }
        let ready = waiters.filter { pendingTaps(for: $0.value.day) == 0 }.keys
        for id in ready { finishWaiter(id, drained: true) }
    }

    private func persist() {
        guard !stopped else { return }
        store.failure = legacyFailure
        store.failedWrites = failedWrites
        store.save(writes)
    }

    private func scheduleRetry() {
        guard retryTask == nil else { return }
        let delay = isOffline ? retryDelay : retryDelay * (1 << min(retryRound, 4))
        if !isOffline { retryRound += 1 }
        let sleep = self.sleep
        retryTask = Task { [weak self] in
            do { try await sleep(delay) } catch { return }
            guard !Task.isCancelled else { return }
            self?.retryTask = nil
            self?.resume()
        }
    }

    private func finishWaiter(_ id: Int, drained: Bool) {
        waiters.removeValue(forKey: id)?.continuation.resume(returning: drained)
    }

    private func recordFailure(_ write: CullWrite, _ error: CullingBayError) {
        let reason = CullFormat.errorText(error)
        if write.isTap {
            let later = writes.drop { $0 != write }.dropFirst()
            let undo = later.first { pending in
                if case .decide(let actionID, _, _, _) = write, case .undo(let target, _) = pending {
                    return target == actionID
                }
                return false
            }
            let frames = Set(write.frameIDs)
            let superseded = later.contains { $0 != undo && !frames.isDisjoint(with: $0.frameIDs) }
            failedWrites.append(CullFailedWrite(write: write, undo: undo, reason: reason, superseded: superseded))
            if let undo { writes.removeAll { $0 == undo } }
        } else if failure == nil {
            legacyFailure = CullSaveFailure(taps: 0, reason: reason)
        }
        remove(write)

        dropCount += 1
        let drop = Drop(
            id: dropCount, write: write, error: error,
            message: "Not saved: " + reason)
        lastDrop = drop
        observers.removeAll { $0.owner == nil }
        for observer in observers { observer.handler(drop) }
    }
}
