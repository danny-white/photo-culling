import Foundation
import Testing
@testable import CullingBayCore

@Suite("FindInLightroom: the model behind the action")
struct FindInLightroomTests {
    private func result(
        status: String = "in_picked", steps: [String] = ["check_sync"], match: String = "exact",
        state: String = "fresh", age: Int? = 120, lightroom: String? = nil, hint: String = "null",
        query: String? = nil
    ) throws -> FindInLightroomResult {
        let lr = lightroom ?? """
        {"catalog":"in","pick":1,"rating":3,"capture":"2025-01-18T13:13:02","in_smart":true,"in_picked":true,
         "virtual_copies":[]}
        """
        let q = query ?? """
        {"text":"DSC03308.ARW","file":"DSC03308.ARW","date":"2025-01-18","time":"13:13:02","syntax_verified":false}
        """
        let json = """
        {"match":"\(match)","photo":{"id":1,"folder":"2025-01-18","file":"DSC03308.ARW","date":"2025-01-18",
         "captured":"2025-01-18T13:13:02"},"candidates":[],
         "freshness":{"state":"\(state)","generated_at":"x","age_s":\(age.map(String.init) ?? "null")},
         "lightroom":\(lr),"status":"\(status)","next_steps":[\(steps.map { "\"\($0)\"" }.joined(separator: ","))],
         "query":\(q),"hint":\(hint),"cloud":"unconfirmed"}
        """
        return try JSONDecoder().decode(FindInLightroomResult.self, from: Data(json.utf8))
    }

    private func model(_ r: FindInLightroomResult) -> FindInLightroomModel { FindInLightroomModel(result: r) }

    // MARK: Query text and the copy payload

    @Test func theQueryIsTheWholeFileNameWithItsExtension() throws {
        let m = model(try result())
        #expect(m.queryText == "DSC03308.ARW")
        #expect(m.copyPayload == "DSC03308.ARW")
        #expect(m.canSearch)
        #expect(m.extensionNote == nil)      // the server named the file Lightroom Classic holds
    }

    @Test func theCaptureLineShowsTheDayAndTheTimeLightroomReported() throws {
        let m = model(try result())
        #expect(m.captureLine == "Sat, Jan 18 2025 · 13:13:02")
        #expect(m.detailText == "DSC03308.ARW · Sat, Jan 18 2025 · 13:13:02")
        #expect(m.fileName == "DSC03308.ARW")
    }

    @Test func aMissingTimeLeavesTheDayAlone() throws {
        let q = #"{"text":"DSC03308.ARW","file":"DSC03308.ARW","date":"2025-01-18","time":null,"syntax_verified":false}"#
        #expect(model(try result(query: q)).captureLine == "Sat, Jan 18 2025")
    }

    @Test func theSearchTextIsNeverPromisedAsALink() throws {
        let m = model(try result())
        #expect(m.result?.query?.syntaxVerified == false)
        #expect(FindInLightroomModel.searchHelp.contains("paste the name"))
    }

    @Test func aPublishedHighlightSearchesByNameAndSaysTheRawMayDiffer() {
        let m = FindInLightroomModel.offline(file: "20250118-DSC03308.jpg", date: "2025-01-18")
        #expect(m.queryText == "DSC03308.jpg")          // the whole published name, extension included
        #expect(m.copyPayload == "DSC03308.jpg")
        #expect(m.captureLine == "Sat, Jan 18 2025")
        #expect(m.fileName == "DSC03308.jpg")
        #expect(m.extensionNote?.contains("different extension") == true)   // never guesses the RAW's
        #expect(m.status == .unknown)
        #expect(m.title == "Can't reach Culling Bay")
        #expect(m.steps.map(\.action) == [.openMac])
        #expect(m.freshnessLine.contains("didn't answer"))
        #expect(m.facts.isEmpty)
    }

    @Test func aFileWithNoDatePrefixKeepsItsName() {
        #expect(FindInLightroomModel.offline(file: "DSC_0116.jpg", date: nil).queryText == "DSC_0116.jpg")
        #expect(FindInLightroomModel.offline(file: "20250118x-DSC1.jpg", date: nil).queryText == "20250118x-DSC1.jpg")
        #expect(FindInLightroomModel.offline(file: "DSC_0116.jpg", date: nil).captureLine == nil)
        #expect(FindInLightroomModel.offline(file: "", date: nil).extensionNote == nil)
    }

    // MARK: Status to next step

    @Test func everyStatusHasATitleAndAnExplanation() throws {
        for status in FindInLightroomStatus.allCases {
            let m = model(try result(status: status.rawValue))
            #expect(!m.title.isEmpty && !m.explanation.isEmpty)
            #expect(m.status == status)
        }
    }

    @Test(arguments: [
        ("in_picked", ["check_sync"], FindInLightroomStep.Action.checkSync),
        ("picked_not_mirrored", ["reconcile"], .reconcile),
        ("picked_mirror_unknown", ["reconcile"], .reconcile),
        ("unpicked_pending_removal", ["reconcile"], .reconcile),
        ("not_picked", ["use_cull"], .useCull),
        ("rejected", ["use_cull"], .useCull),
        ("not_imported", ["import"], .importPhoto),
        ("ambiguous", ["identify_manually"], .identifyManually),
        ("unmatched", ["identify_manually"], .identifyManually),
        ("unknown", ["open_mac"], .openMac),
    ])
    func eachStatusNamesItsNextStep(status: String, codes: [String], action: FindInLightroomStep.Action) throws {
        let m = model(try result(status: status, steps: codes))
        #expect(m.steps.first?.action == action)
        #expect(m.steps.first?.text.isEmpty == false)
    }

    @Test func aStaleAnswerKeepsTheLastKnownStateAndAddsTheMacStep() throws {
        let m = model(try result(steps: ["check_sync", "open_mac"], state: "stale", age: 3 * 3600))
        #expect(m.status == .inPicked)
        #expect(m.isStale)
        #expect(m.freshnessLine.contains("3 h ago") && m.freshnessLine.contains("out of date"))
        #expect(m.steps.map(\.action) == [.checkSync, .openMac])
    }

    @Test func anUnknownStepCodeIsLeftOutAndRepeatsAreFolded() throws {
        let m = model(try result(steps: ["use_cull", "teleport", "use_cull", "open_mac"]))
        #expect(m.steps.map(\.action) == [.useCull, .openMac])
    }

    @Test func anUnknownStatusReadsAsUnknownNotAsAnError() throws {
        let m = model(try result(status: "from_the_future", steps: []))
        #expect(m.status == .unknown)
        #expect(m.steps.isEmpty)
    }

    @Test func freshnessWords() throws {
        #expect(model(try result(age: 30)).freshnessLine == "Lightroom Classic last reported just now.")
        #expect(model(try result(age: 600)).freshnessLine == "Lightroom Classic last reported 10 min ago.")
        #expect(model(try result(state: "stale", age: 3 * 86400)).freshnessLine.contains("3 days ago"))
        #expect(model(try result(state: "unknown", age: nil)).freshnessLine.contains("hasn't reported"))
    }

    // MARK: Facts

    @Test func factsStateOnlyWhatLightroomReportedAndNeverTheCloud() throws {
        let m = model(try result())
        #expect(m.facts == ["Picked", "★★★", "In Smart Picked", "In Picked"])
        #expect(!m.explanation.contains("is on your phone"))
        #expect(m.result?.cloud == "unconfirmed")
    }

    @Test func virtualCopiesAreCountedAndExplained() throws {
        let lr = """
        {"catalog":"in","pick":1,"rating":4,"in_smart":true,"in_picked":true,
         "virtual_copies":[{"copy_name":"Copy 1","pick":1,"rating":4,"in_picked":false}]}
        """
        let m = model(try result(lightroom: lr))
        #expect(m.facts.contains("1 virtual copy"))
        #expect(m.virtualCopyNote?.contains("virtual copy") == true)
    }

    @Test func aPhotoNotInTheCatalogHasNoFacts() throws {
        let m = model(try result(status: "not_imported", steps: ["import"], lightroom: #"{"catalog":"absent"}"#))
        #expect(m.facts.isEmpty && m.virtualCopyNote == nil)
    }

    // MARK: Ambiguous and hinted

    @Test func anAmbiguousAnswerListsCandidatesAndHasNothingToSearchFor() throws {
        let json = """
        {"match":"ambiguous","photo":null,"candidates":[
          {"id":7,"folder":"2025-01-18","file":"DSC03314.ARW","date":"2025-01-18","captured":null},
          {"id":8,"folder":"2025-01-18","file":"DSC03314.JPG","date":"2025-01-18","captured":null}],
         "freshness":{"state":"fresh","generated_at":"x","age_s":5},"lightroom":null,"status":"ambiguous",
         "next_steps":["identify_manually"],"query":null,"hint":null,"cloud":"unconfirmed"}
        """
        let m = model(try JSONDecoder().decode(FindInLightroomResult.self, from: Data(json.utf8)))
        #expect(m.result?.candidates.map(\.id) == [7, 8])
        #expect(!m.canSearch)
        #expect(m.copyPayload.isEmpty)
        #expect(m.title == "More than one photo fits")
    }

    @Test func aRenameHintIsOfferedAsAHintInTheStepText() throws {
        let m = model(try result(
            status: "not_imported", steps: ["identify_manually", "import"],
            lightroom: #"{"catalog":"absent"}"#,
            hint: #"{"file":"DSC03320-renamed.ARW","captured":"2025-01-18T13:19:00"}"#))
        #expect(m.steps.first?.text.contains("DSC03320-renamed.ARW") == true)
        #expect(m.steps.first?.text.contains("if that is this photo") == true)
    }

    @Test func anAnswerWithAnUnreadableLightroomObjectStillDecodes() throws {
        let m = model(try result(lightroom: #"{"nope":1}"#))
        #expect(m.result?.lightroom == nil)
        #expect(m.facts.isEmpty)
    }
}

@Suite("FindInLightroom: which scheme opens Lightroom")
struct LightroomAppLinkTests {
    @Test func theCandidatesAreTheSchemesAdobeHasShipped() {
        #expect(LightroomAppLink.candidateSchemes == ["lightroom", "adobelightroom", "lrmobile"])
        for scheme in LightroomAppLink.candidateSchemes {
            #expect(LightroomAppLink.url(forScheme: scheme)?.absoluteString == "\(scheme)://")
        }
    }

    @Test func theFirstSchemeThePhoneOpensWins() {
        var asked: [String] = []
        let url = LightroomAppLink.firstOpenable { asked.append($0.absoluteString); return true }
        #expect(url?.absoluteString == "lightroom://")
        #expect(asked == ["lightroom://"])          // it stops at the first that answers yes
    }

    @Test func aSchemeThePhoneCannotOpenIsSkipped() {
        var asked: [String] = []
        let url = LightroomAppLink.firstOpenable { asked.append($0.absoluteString); return asked.count > 1 }
        #expect(url?.absoluteString == "adobelightroom://")
        #expect(asked == ["lightroom://", "adobelightroom://"])
    }

    @Test func theLeastLikelyCandidateIsStillTried() {
        let url = LightroomAppLink.firstOpenable { $0.absoluteString == "lrmobile://" }
        #expect(url?.absoluteString == "lrmobile://")
    }

    @Test func noInstalledAppMeansNoButtonAtAll() {
        var asked = 0
        #expect(LightroomAppLink.firstOpenable { _ in asked += 1; return false } == nil)
        #expect(asked == LightroomAppLink.candidateSchemes.count)   // every one is asked, none is promised
    }

    /// iOS answers `canOpenURL` only for the schemes the app's own Info.plist lists, so a candidate
    /// missing from the XcodeGen spec would leave the button hidden on a phone that has Lightroom.
    @Test func everyCandidateIsDeclaredInTheAppSpec() throws {
        let spec = URL(fileURLWithPath: #filePath)      // ios/CullingBayCore/Tests/CullingBayCoreTests/
            .deletingLastPathComponent()                // CullingBayCoreTests
            .deletingLastPathComponent()                // Tests
            .deletingLastPathComponent()                // CullingBayCore
            .deletingLastPathComponent()                // ios
            .appendingPathComponent("project.yml")
        let text = try String(contentsOf: spec, encoding: .utf8)
        #expect(text.contains("LSApplicationQueriesSchemes:"))
        for scheme in LightroomAppLink.candidateSchemes {
            #expect(text.contains("- \(scheme)\n"), "\(scheme) is missing from ios/project.yml")
        }
    }
}

@Suite("FindInLightroom: the loader")
@MainActor
struct FindInLightroomLoaderTests {
    private nonisolated static let json = """
    {"match":"exact","photo":{"id":1,"folder":"f","file":"DSC1.ARW","date":null,"captured":null},"candidates":[],
     "freshness":{"state":"fresh","generated_at":"x","age_s":1},"lightroom":null,"status":"not_picked",
     "next_steps":["use_cull"],"query":{"text":"DSC1.ARW","file":"DSC1.ARW","date":null,"time":null,
     "syntax_verified":false},"hint":null,"cloud":"unconfirmed"}
    """

    @Test func anAnswerBecomesTheModel() async throws {
        let loader = FindInLightroomLoader(subject: .library(id: 1)) { _ in
            try JSONDecoder().decode(FindInLightroomResult.self, from: Data(Self.json.utf8))
        }
        await loader.load()
        #expect(loader.phase == .loaded)
        #expect(loader.model.queryText == "DSC1.ARW")
        #expect(loader.model.status == .notPicked)
    }

    @Test func aPCThatDoesNotAnswerLeavesThePublishedFileNameSearchable() async {
        let loader = FindInLightroomLoader(subject: .published(name: "20250118-DSC03308.jpg", date: "2025-01-18")) { _ in
            throw CullingBayError.transport("offline")
        }
        await loader.load()
        #expect(loader.phase == .failed)
        #expect(loader.model.queryText == "DSC03308.jpg")
        #expect(loader.model.steps.map(\.action) == [.openMac])
    }

    @Test func aLibraryPhotoWithoutAnAnswerHasNothingToSearchFor() async {
        let loader = FindInLightroomLoader(subject: .library(id: 3)) { _ in throw CullingBayError.transport("x") }
        await loader.load()
        #expect(!loader.model.canSearch)
    }

    @Test func choosingACandidateAsksAgainByItsId() async {
        let seen = Seen()
        let loader = FindInLightroomLoader(subject: .published(name: "20250118-DSC1.jpg", date: "2025-01-18")) { subject in
            await seen.add(subject)
            return try JSONDecoder().decode(FindInLightroomResult.self, from: Data(Self.json.utf8))
        }
        await loader.load()
        let candidate = FindInLightroomResult.Candidate(id: 8, folder: "f", file: "DSC1.JPG", date: nil, captured: nil)
        await loader.choose(candidate)
        #expect(await seen.all == [.published(name: "20250118-DSC1.jpg", date: "2025-01-18"), .library(id: 8)])
    }

    private actor Seen {
        var all: [FindInLightroomSubject] = []
        func add(_ s: FindInLightroomSubject) { all.append(s) }
    }
}
