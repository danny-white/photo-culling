import Foundation
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Cull: merged HDR and panorama stacks")
struct CullMergedTests {
    @Test func decodeMergedAndLegacyStacks() throws {
        let json = """
        [
          {"id":0,"kind":"bracket","lead":99,
           "merged":{"id":99,"file":"A-HDR.dng","kind":"hdr","staged":true,"status":"ok","source_count":2},
           "frames":[
             {"id":99,"file":"A-HDR.dng","is_merged":true,"partners":[],"partner_ids":[],"badges":[]},
             {"id":1,"file":"A.ARW","is_merged":false,"partners":[],"partner_ids":[],"badges":[]},
             {"id":2,"file":"B.ARW","is_merged":false,"partners":[],"partner_ids":[],"badges":[]}
           ]},
          {"id":1,"kind":"single","lead":3,
           "frames":[{"id":3,"file":"C.ARW","partners":[],"partner_ids":[],"badges":[]}]}
        ]
        """
        let stacks = try JSONDecoder().decode([Stack].self, from: Data(json.utf8))
        #expect(stacks[0].merged == CullMerged(
            id: 99, file: "A-HDR.dng", kind: "hdr", staged: true, status: "ok", sourceCount: 2))
        #expect(stacks[0].frames.map(\.isMerged) == [true, false, false])
        #expect(stacks[1].merged == nil && stacks[1].frames[0].isMerged == nil)
    }

    private func open(pano: Bool = false) async -> (CullSessionModel, CullRig) {
        let merged = CullMerged(
            id: 99, file: pano ? "A-Pano.dng" : "A-HDR.dng", kind: pano ? "pano" : "hdr",
            staged: true, status: "ok", sourceCount: 3)
        let stack = Stack(
            id: 0, kind: pano ? .pano : .bracket, lead: 99,
            frames: [Frame(id: 99, file: merged.file, isMerged: true), cullFrame(1), cullFrame(2), cullFrame(3)],
            merged: merged)
        let rig = CullRig(day: cullDay([stack, cullStack(1, .single, [cullFrame(4)])]))
        let session = rig.session()
        await session.load()
        return (session, rig)
    }

    private func singleDecision(_ rig: CullRig) async throws -> [CullChange] {
        struct Body: Decodable { let changes: [CullChange] }
        await rig.settle()
        let calls = rig.server.calls("/m/api/decide")
        #expect(calls.count == 1)
        let call = try #require(calls.first)
        return try JSONDecoder().decode(Body.self, from: call.body).changes
    }

    @Test(arguments: [nil, 5] as [Int?])
    func cardKeepsOnlyDNG(stars: Int?) async throws {
        let (session, rig) = await open()
        let card = try #require(session.card)
        #expect(!card.isBurst && !card.suggestsKeepAll && card.badges.isEmpty)
        #expect(card.stack.merged?.badge == "HDR · 3 RAWs")
        #expect(card.keepLabel == "Keep" && card.keepAllLabel == "Sources (3)")
        session.keep(stars: stars)
        #expect(session.screen == .cards && session.picker == nil && session.cursor == 1)
        let changes = try await singleDecision(rig)
        let sources = [1, 2, 3].map {
            CullChange(id: $0, flag: .clear, note: "Merged into A-HDR.dng", via: .card)
        }
        #expect(changes == [CullChange(id: 99, flag: .pick, stars: stars, note: "", via: .card)] + sources)
        #expect(session.summary.mergeSources.map(\.id) == [1, 2, 3])
        #expect(session.summary.rejectsFromMerges.isEmpty && session.summary.rejected == 0)
        #expect(session.summary.unflaggedFrames.map(\.id) == [4])
        #expect(session.summary.rejectsFromBursts.isEmpty && session.summary.rejectsOutright.isEmpty)
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Kept HDR · 3 source RAWs saved")
        #expect(session.card?.stars == (stars ?? 0))
        #expect(session.card?.pressed.keep == true)
        session.undo()
        #expect(session.decisions.isEmpty && !session.canUndo)
    }

    @Test(arguments: [false, true])
    func rejectAll(fromTray: Bool) async throws {
        let (session, rig) = await open(pano: true)
        #expect(session.card?.stack.merged?.badge == "Pano · 3 RAWs")
        if fromTray {
            session.openPicker()
            let picker = try #require(session.picker)
            picker.tick()
            #expect(picker.keepLabel == "Reject all 4" && picker.canKeep)
            session.keepPicked()
        } else {
            session.reject()
        }
        let changes = try await singleDecision(rig)
        #expect(changes == [99, 1, 2, 3].map { CullChange(id: $0, flag: .reject, note: "", via: .card) })
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Rejected · merged + 3 source RAWs")
        session.openPicker()
        #expect(session.picker?.selected == [])
    }

    @Test func trayPresetsAndMergedCommit() async throws {
        let (session, rig) = await open(pano: true)
        session.openPicker()
        let picker = try #require(session.picker)
        #expect(picker.selected == [99] && !picker.viewed.isSharpest)
        #expect(picker.viewed.badges.first?.text == "Pano")
        picker.selectKeepAllSources()
        #expect(picker.selected == [1, 2, 3] && picker.keepLabel == "Keep 3 RAWs · reject merged")
        picker.selectMergedOnly()
        #expect(picker.selected == [99] && picker.keepLabel == "Keep merged · save 3 sources")
        picker.rate(stars: 4)
        session.keepPicked()
        let changes = try await singleDecision(rig)
        #expect(changes.first == CullChange(id: 99, flag: .pick, stars: 4, note: "", via: .burst))
        #expect(changes.dropFirst().map(\.id) == [1, 2, 3])
        #expect(changes.dropFirst().allSatisfy { $0.flag == .clear && $0.note == "Merged into A-Pano.dng" })
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Kept Pano · 3 source RAWs saved")
    }

    @Test func keepAllSourcesRejectsJustTheDNG() async throws {
        let (session, rig) = await open()
        session.openPicker()
        let picker = try #require(session.picker)
        picker.selectKeepAllSources()
        session.keepPicked()
        let changes = try await singleDecision(rig)
        let sources = [1, 2, 3].map { CullChange(id: $0, flag: .pick, note: "", via: .burst) }
        let rejected = CullChange(id: 99, flag: .reject, note: "Merged rejected · kept source RAW(s)", via: .burst)
        #expect(changes == sources + [rejected])
        #expect(session.summary.rejectsFromMerges.map(\.id) == [99])
    }

    @Test func sourceOverrideRestoresChecksAndCardKeepStillTargetsDNG() async throws {
        let (session, rig) = await open()
        session.openPicker()
        let picker = try #require(session.picker)
        picker.tick()
        picker.show(2)
        picker.rate(stars: 3)
        #expect(picker.keepLabel == "Keep 1 RAW · reject merged")
        session.keepPicked()
        let changes = try await singleDecision(rig)
        #expect(changes == [
            CullChange(id: 2, flag: .pick, stars: 3, note: "", via: .burst),
            CullChange(id: 99, flag: .reject, note: "Merged rejected · kept source RAW(s)", via: .burst),
            CullChange(id: 1, flag: .reject, note: "", via: .burst),
            CullChange(id: 3, flag: .reject, note: "", via: .burst),
        ])
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Custom · kept 1 of 4 frames")
        #expect(session.card?.frame.id == 99 && session.card?.pressed.keep == false)
        session.openPicker()
        #expect(session.picker?.selected == [2] && session.picker?.rates == [2: 3])
        session.closePicker()
        session.openFocus()
        session.keepFromFocus()
        #expect(session.picker == nil && session.decisions[99] == draft(.pick))
        #expect(session.decisions[2] == draft(.clear, note: "Merged into A-HDR.dng"))
    }

    @Test func mergedAndSourceAreACustomSelection() async throws {
        let (session, _) = await open()
        session.openPicker()
        let picker = try #require(session.picker)
        picker.show(1)
        picker.tick()
        #expect(picker.keepLabel == "Keep merged + 1 RAW")
        session.keepPicked()
        session.go(-1)
        #expect(session.card?.statusLine?.text == "Custom · kept 2 of 4 frames")
        #expect(session.decisions[99] == draft(.pick) && session.decisions[1] == draft(.pick))
        #expect(session.summary.mergeSources.map(\.id) == [2, 3])
    }

    /// Sources without a flag never hold a day open, wherever their merge is.
    @Test func savedSourcesFinishTheDay() async throws {
        let source = Decision(flag: .clear, note: "Merged into A-HDR.dng", state: .landed)
        let rig = CullRig(day: cullDay([
            cullStack(0, .single, [cullFrame(1)]), cullStack(1, .burst, [cullFrame(2), cullFrame(3)]),
            cullStack(2, .single, [cullFrame(4)]),
        ]))
        let session = rig.session()
        await session.load()
        var board = CullBoard(stacks: session.day?.stacks ?? [], decisions: [1: source, 2: source, 3: source], budget: 1)
        #expect(board.firstOpen() == 2 && board.keptCount == 0)
        #expect(board.statusLine(board.stacks[0])?.text == "Merge source")
        #expect(board.statusLine(board.stacks[1])?.text == "Merge sources")
        board.decisions[4] = Decision(flag: .pick, state: .draft)
        #expect(board.firstOpen() == nil && board.keptCount == 1)
        // A flag taken back leaves no note: that photo is open again.
        board.decisions[1] = Decision(flag: .clear, state: .draft)
        #expect(board.firstOpen() == 0)
    }

    @Test func aMergeKeptBeforeSourcesWereSavedStillSaysRejected() async throws {
        let (session, _) = await open()
        var board = CullBoard(stacks: session.day?.stacks ?? [], decisions: [99: Decision(flag: .pick, state: .landed)], budget: 0)
        for id in 1...3 { board.decisions[id] = Decision(flag: .reject, note: "Merged into A-HDR.dng", state: .landed) }
        #expect(board.statusLine(board.stacks[0])?.text == "Kept HDR · 3 source RAWs rejected")
    }
}

extension CullMergedTests {
    @Test func measuredBaseOverridesShootingOrderAndFocusUsesEvidence() async throws {
        let json = """
        {"verdict":"worth","summary":"Check merge","warning":true,"base_id":2,
         "inspection":{"key":"revision","recovered_pct":3.6,"shadow_pct":48.1,
          "shadow_stops":2.6,"protected_pct":6.2,"remaining_pct":0,"excluded_count":1,
          "highlights":[0.2,0.3],"shadows":[0.6,0.5],"motion":[0.1,0.9]}}
        """
        let hv = try JSONDecoder().decode(CullHDRValue.self, from: Data(json.utf8))
        #expect(hv.warning == true)
        let merged = CullMerged(id: 99, file: "A-HDR.dng", kind: "hdr", staged: true,
                                status: "ok", sourceCount: 3, hdrValue: hv)
        let stack = Stack(id: 0, kind: .bracket, lead: 99, frames: [
            Frame(id: 99, file: merged.file, af: [0.8,0.9], isMerged: true),
            cullFrame(1), cullFrame(2), cullFrame(3)], merged: merged)
        let rig = CullRig(day: cullDay([stack,cullStack(1,.single,[cullFrame(4)])]))
        let session = rig.session()
        await session.load()
        session.openFocus(region: .highlights)
        #expect(session.focus?.entry == .point(Point(x: 0.2, y: 0.3)))
        #expect(session.focus?.initialShift == -2)
        #expect(session.focus?.compareBaseID == 2)
        session.closeFocus()
        session.openFocus(region: .shadows)
        #expect(session.focus?.initialShift == 2.5)
        session.closeFocus()
        session.openPicker()
        let picker = try #require(session.picker)
        picker.selectBaseOnly()
        #expect(picker.selected == [2] && picker.viewed.id == 2)
        session.keepPicked()
        let changes = try await singleDecision(rig)
        #expect(changes.filter { $0.flag == .pick }.map(\.id) == [2])
        #expect(changes.count == 4)
        session.undo()
        #expect(session.decisions.isEmpty)
    }

    @Test func panoramaBothAndReratingPreservesSourceStars() async throws {
        let (session, rig) = await open(pano: true)
        #expect(session.panoramaNote?.contains("Saves 3 source RAWs") == true)
        session.openPicker()
        let picker = try #require(session.picker)
        picker.selectBoth()
        picker.show(1)
        picker.rate(stars: 3)
        session.keepPicked()
        await rig.settle()
        session.go(-1)
        #expect(session.panoramaNote?.contains("3 selected RAWs") == true)
        session.keep(stars: 5)
        await rig.settle()
        #expect(session.decisions[99]?.stars == 5)
        #expect(session.decisions[1]?.stars == 3)
        #expect(session.decisions[2]?.flag == .pick)
        #expect(session.decisions[3]?.flag == .pick)
    }
}
