import Foundation
import Testing
@testable import CullingBayCore

/// The day grid: the filter it remembers, and Keep and Reject on a held tile.
@MainActor
@Suite("Cull: day grid")
struct CullGridTests {
    private func open(_ day: CullDay) async -> (CullSessionModel, CullRig) {
        let rig = CullRig(day: day)
        let model = rig.session()
        await model.load()
        return (model, rig)
    }

    @Test func theFilterIsKeptAndAnotherDayStartsAtAll() async {
        let (model, _) = await open(cullDay([cullStack(0, .single, [cullFrame(1)]), cullStack(1, .single, [cullFrame(2)])]))
        #expect(model.gridFilter == .all)
        model.gridFilter = .unflagged
        model.jump(toStackAt: 1)
        #expect(model.restoredGridFilter == .unflagged)
        let (other, _) = await open(cullDay([cullStack(0, .single, [cullFrame(1)])]))
        #expect(other.restoredGridFilter == .all)
    }

    @Test func aFilterWithNothingLeftOpensOnAll() async {
        let (model, _) = await open(cullDay([cullStack(0, .single, [cullFrame(1, decision: draft(.pick))])]))
        model.gridFilter = .unflagged
        #expect(model.restoredGridFilter == .all)
        model.gridFilter = .picks
        #expect(model.restoredGridFilter == .picks)
        model.gridFilter = .likelyRejects
        #expect(model.restoredGridFilter == .all)
    }
}
