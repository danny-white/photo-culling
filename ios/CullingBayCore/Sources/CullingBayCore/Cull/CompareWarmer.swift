import Foundation

/// Asks the PC to make the HDR-and-RAW comparisons of the cards just ahead (`warm=1`), so that a card is rarely
/// seen waiting for its pair (DAN-554). Fire and forget, as `CullWarmer` is: a failure is ignored and the pair is
/// asked for again when it next comes up. It makes a pair in about 10 s and keeps 40, so only the next few are named.
@MainActor
public final class CompareWarmer {
    public static let delay: Duration = .milliseconds(250)
    public static let remembered = 40

    public struct Pair: Sendable, Hashable {
        public let merge: Int
        public let raw: Int
        public init(merge: Int, raw: Int) {
            self.merge = merge
            self.raw = raw
        }
    }

    private let client: CullingBayClient
    private let isOffline: @MainActor () -> Bool
    private let sleep: CullSleep
    private(set) var asked: [Pair] = []
    private var pending: Task<Void, Never>?

    public init(client: CullingBayClient, queue: CullWriteQueue, sleep: @escaping CullSleep = CullClock.system) {
        self.client = client
        self.isOffline = { queue.isOffline }
        self.sleep = sleep
    }

    /// `pairs` nearest first. A request still waiting for its delay is replaced: the user has moved on.
    public func warm(_ pairs: [Pair]) {
        pending?.cancel()
        pending = nil
        guard pairs.contains(where: { !asked.contains($0) }) else { return }
        let sleep = sleep
        pending = Task { [weak self] in
            do { try await sleep(Self.delay) } catch { return }
            guard !Task.isCancelled else { return }
            await self?.send(pairs)
        }
    }

    public func cancel() {
        pending?.cancel()
        pending = nil
    }

    private func send(_ pairs: [Pair]) async {
        pending = nil
        guard !isOffline() else { return }
        // The PC takes the latest asked for first, so the nearest card is asked for last.
        for pair in pairs.reversed() where !asked.contains(pair) {
            asked.append(pair)
            if asked.count > Self.remembered { asked.removeFirst(asked.count - Self.remembered) }
            do { try await client.warmCompare(merge: pair.merge, raw: pair.raw) } catch { asked.removeAll { $0 == pair } }
        }
    }
}
