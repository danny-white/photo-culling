import Foundation
import Testing
@testable import CullingBayCore

/// DAN-554: the PC is asked for the next cards' comparisons ahead of time, nearest asked last.
@MainActor
@Suite("Compare: warming")
struct CompareWarmTests {
    /// Stack `id` is an HDR of three sources; the first source is picked in Lightroom, so the card asks RAW or merge.
    private func question(_ id: Int) -> Stack {
        let base = id * 100
        let info = CullMerged(id: base, file: "M\(id)-HDR.dng", kind: "hdr", staged: false, status: "ok", sourceCount: 3)
        let sources = (1...3).map { cullFrame(base + $0, lr: $0 == 1 ? lrByYou(pick: 1) : nil) }
        return Stack(id: id, kind: .bracket, lead: base, frames: [Frame(id: base, file: info.file, isMerged: true)] + sources, merged: info)
    }

    private func open(_ stacks: [Stack]) async -> (CullSessionModel, CullRig) {
        let rig = CullRig(day: cullDay(stacks))
        let model = rig.session(warmer: rig.warmer())
        await model.load()
        return (model, rig)
    }

    private func compareCalls(_ rig: CullRig) -> [RecordedCall] {
        rig.server.allCalls.filter { $0.path.hasPrefix("/m/api/compare") }
    }

    private func released(_ rig: CullRig, requests count: Int) async -> Bool {
        for _ in 0..<2000 {
            await rig.sleeper.release(CompareWarmer.delay)
            if compareCalls(rig).count >= count { return true }
            try? await Task.sleep(for: .milliseconds(1))
        }
        return false
    }

    @Test func theCardAndTheNextThreeAreAskedForFarthestFirst() async throws {
        let (model, rig) = await open((0..<6).map(question))
        #expect(model.card?.rawOrMerge != nil)
        #expect(await released(rig, requests: 4))
        let calls = compareCalls(rig)
        #expect(calls.map(\.path) == ["/m/api/compare/300/301", "/m/api/compare/200/201", "/m/api/compare/100/101", "/m/api/compare/0/1"])
        #expect(calls.allSatisfy { $0.query.contains("warm=1") && $0.method == "GET" && $0.timeout == 3 })
    }

    @Test func aCardThatIsNotThatQuestionIsLeftOut() async throws {
        let (model, rig) = await open([question(0), cullStack(1, .single, [cullFrame(900)]), question(2)])
        defer { withExtendedLifetime(model) {} }
        #expect(await released(rig, requests: 2))
        #expect(compareCalls(rig).map(\.path) == ["/m/api/compare/200/201", "/m/api/compare/0/1"])
    }

    @Test func movingOnAsksOnlyForWhatIsNew() async throws {
        let (model, rig) = await open((0..<6).map(question))
        #expect(await released(rig, requests: 4))
        model.go(1)
        #expect(await released(rig, requests: 5))
        #expect(compareCalls(rig).last?.path == "/m/api/compare/400/401")
    }

    @Test func aPanoramaIsNeverAsked() async throws {
        let info = CullMerged(id: 0, file: "M-Pano.dng", kind: "pano", staged: false, status: "ok", sourceCount: 3)
        let sources = (1...3).map { cullFrame($0, lr: $0 == 1 ? lrByYou(pick: 1) : nil) }
        let stack = Stack(id: 0, kind: .bracket, lead: 0, frames: [Frame(id: 0, file: info.file, isMerged: true)] + sources, merged: info)
        let (model, rig) = await open([stack])
        defer { withExtendedLifetime(model) {} }
        try? await Task.sleep(for: .milliseconds(50))
        #expect(await rig.sleeper.requested.contains(CompareWarmer.delay) == false)
        #expect(compareCalls(rig).isEmpty)
    }
}
