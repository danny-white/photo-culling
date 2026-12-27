import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

@MainActor
private final class QuickService: PhotoExportService {
    var failDownload = false
    /// While true, downloads wait, so a test can act while a save runs.
    var held = false
    private(set) var downloads: [SaveItem] = []
    private(set) var added: [String] = []
    private(set) var permissionRequests = 0

    func requestAddPermission() async -> Bool {
        permissionRequests += 1
        return true
    }

    func download(_ item: SaveItem) async throws -> (file: URL, response: HTTPURLResponse) {
        downloads.append(item)
        while held { try await Task.sleep(for: .milliseconds(5)) }
        if failDownload { throw CullingBayError.http(status: 500, message: "boom") }
        let response = HTTPURLResponse(
            url: item.url, statusCode: 200, httpVersion: "HTTP/1.1", headerFields: nil)!
        return (URL(fileURLWithPath: "/tmp/cb-quick-\(item.filename)"), response)
    }

    func addPhoto(file: URL, filename: String) async throws { added.append(filename) }
    func remove(file: URL) {}
}

@MainActor
@Suite("Quick save")
struct QuickSaveModelTests {
    private let client = CullingBayClient(baseURL: testBaseURL, transport: fixedTransport())
    private let raw = galleryPhoto(1, file: "DSC00001.ARW", raw: true, bytes: 43_100_672)
    private let other = galleryPhoto(3, file: "DSC00003.ARW", raw: true)
    private let plain = galleryPhoto(2, file: "IMG_0002.JPG")

    private func make(
        _ memory: InMemorySaveFormat, _ service: QuickService
    ) -> QuickSaveModel {
        let client = client
        return QuickSaveModel(memory: memory, autoLook: { true }) { photo, choice in
            ExportModel(
                photos: [photo], action: .save, client: client,
                perf: PerfReporter(client: testBaseURL, transport: fixedTransport()),
                service: service, rawChoice: choice)
        }
    }

    private func settle(_ model: QuickSaveModel) async {
        for _ in 0..<400 where !model.saving.isEmpty { try? await Task.sleep(for: .milliseconds(5)) }
    }

    @Test func theFirstSaveOfARawAsksInTheSheet() async {
        let service = QuickService()
        let model = make(InMemorySaveFormat(), service)
        #expect(model.save(raw) == .needsSheet)
        #expect(service.downloads.isEmpty && model.notice == nil && model.saving.isEmpty)
    }

    @Test func aTapSavesInTheRememberedFormatWithoutAsking() async {
        for (remembered, kind, name) in [
            (RawChoice.jpeg, SaveKind.picture, "DSC00001.jpg"), (.raw, .raw, "DSC00001.ARW"),
        ] {
            let service = QuickService()
            let model = make(InMemorySaveFormat(remembered), service)
            #expect(model.save(raw) == .started)
            await settle(model)
            #expect(service.downloads.map(\.kind) == [kind])
            #expect(service.added == [name])
            #expect(model.notice?.kind == .saved(choice: remembered))
        }
    }

    @Test func theSheetsChoiceIsWhatTheNextTapUses() async {
        let memory = InMemorySaveFormat()
        let service = QuickService()
        let client = client
        let sheet = ExportModel(
            photos: [raw], action: .save, client: client,
            perf: PerfReporter(client: testBaseURL, transport: fixedTransport()),
            service: service, formatMemory: memory)
        #expect(sheet.needsChoice)
        await sheet.run(choice: .raw)
        #expect(memory.lastChoice == .raw)
        let model = make(memory, service)
        #expect(model.save(other) == .started)
        await settle(model)
        #expect(service.added.last == "DSC00003.ARW")
    }

    @Test func aPlainPhotoSavesAsItIsEvenBeforeAnyChoiceAndOffersNothing() async {
        let memory = InMemorySaveFormat()
        let service = QuickService()
        let model = make(memory, service)
        #expect(model.save(plain) == .started)
        await settle(model)
        #expect(service.added == ["IMG_0002.JPG"])
        #expect(model.notice?.text(current: 2) == "Saved")
        #expect(model.notice?.actionTitle == nil)
        #expect(memory.lastChoice == nil)
    }

    @Test func aJpegOfARawOffersTheRawAndSavingItLeavesTheFormatAlone() async throws {
        let memory = InMemorySaveFormat(.jpeg)
        let service = QuickService()
        let model = make(memory, service)
        model.save(raw)
        await settle(model)
        let notice = try #require(model.notice)
        #expect(notice.text(current: 1) == "Saved as JPEG")
        #expect(notice.actionTitle == "Save the RAW too")
        model.perform(notice)
        await settle(model)
        #expect(service.added == ["DSC00001.jpg", "DSC00001.ARW"])
        #expect(model.notice?.actionTitle == nil)
        #expect(memory.lastChoice == .jpeg)
    }

    @Test func swipingOnLeavesTheSaveRunningAndNamesItsPhoto() async throws {
        let service = QuickService()
        service.held = true
        let model = make(InMemorySaveFormat(.jpeg), service)
        model.save(raw)
        #expect(model.saving == [1])
        // The viewer moves to photo 3 and saves that too; the first is still going.
        #expect(model.save(other) == .started)
        #expect(model.save(raw) == .busy)
        service.held = false
        await settle(model)
        #expect(Set(service.added) == ["DSC00001.jpg", "DSC00003.jpg"])
        let notice = try #require(model.notice)
        // Whichever finished last, its text names the photo when the viewer is elsewhere.
        #expect(notice.text(current: 99).contains(notice.name))
        #expect(notice.text(current: notice.photo.id) == "Saved as JPEG")
    }

    @Test func aFailureSaysSoAndCanBeRetried() async throws {
        let service = QuickService()
        service.failDownload = true
        let model = make(InMemorySaveFormat(.jpeg), service)
        model.save(raw)
        await settle(model)
        let failed = try #require(model.notice)
        guard case .failed = failed.kind else { Issue.record("expected a failure"); return }
        #expect(failed.text(current: 1).hasPrefix("Couldn’t save"))
        #expect(failed.actionTitle == "Try again")
        #expect(service.added.isEmpty)

        service.failDownload = false
        model.perform(failed)
        await settle(model)
        #expect(service.added == ["DSC00001.jpg"])
        #expect(model.notice?.kind == .saved(choice: .jpeg))
    }

    @Test func aLaterSuccessDoesNotHideAFailure() async throws {
        let service = QuickService()
        service.failDownload = true
        let model = make(InMemorySaveFormat(.jpeg), service)
        model.save(raw)
        await settle(model)
        service.failDownload = false
        model.save(other)
        await settle(model)
        let failed = try #require(model.notice)
        #expect(failed.photo.id == 1 && failed.actionTitle == "Try again")
        model.perform(failed)
        await settle(model)
        #expect(model.notice?.kind == .saved(choice: .jpeg) && model.notice?.photo.id == 1)
        #expect(service.added == ["DSC00003.jpg", "DSC00001.jpg"])
    }

    @Test func dismissingOnlyClearsTheNoticeItNames() async throws {
        let service = QuickService()
        let model = make(InMemorySaveFormat(.jpeg), service)
        model.save(raw)
        await settle(model)
        let id = try #require(model.notice?.id)
        model.dismiss(id + 1)
        #expect(model.notice != nil)
        model.dismiss(id)
        #expect(model.notice == nil)
    }

    @Test func theFormatIsKeptInUserDefaults() {
        let defaults = UserDefaults(suiteName: "quick-save-test-\(UUID().uuidString)")!
        let store = UserDefaultsSaveFormat(defaults: defaults)
        #expect(store.lastChoice == nil)
        store.lastChoice = .raw
        #expect(UserDefaultsSaveFormat(defaults: defaults).lastChoice == .raw)
        store.lastChoice = .jpeg
        #expect(store.lastChoice == .jpeg)
    }
}
