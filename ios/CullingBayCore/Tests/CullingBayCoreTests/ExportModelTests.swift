import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking
#endif
import Testing
@testable import CullingBayCore

@MainActor
private final class FakeExportService: PhotoExportService {
    private let transport: any HTTPTransport
    var allowed = true
    var failDownloadFor: Set<Int> = []
    var failAddFor: Set<String> = []
    private(set) var downloads: [SaveItem] = []
    private(set) var added: [String] = []
    private(set) var removed: [URL] = []
    private(set) var permissionRequests = 0

    init(transport: any HTTPTransport = fixedTransport(headers: ["X-Culling-Bay-Location": "removed"])) {
        self.transport = transport
    }

    func requestAddPermission() async -> Bool {
        permissionRequests += 1
        return allowed
    }

    func download(_ item: SaveItem) async throws -> (file: URL, response: HTTPURLResponse) {
        downloads.append(item)
        if failDownloadFor.contains(item.photoID) { throw CullingBayError.http(status: 500, message: "boom") }
        let (_, response) = try await transport.send(URLRequest(url: item.url))
        let file = URL(fileURLWithPath: "/tmp/cb-\(item.photoID)-\(item.filename)")
        return (file, response)
    }

    func addPhoto(file: URL, filename: String) async throws {
        if failAddFor.contains(filename) { throw TestFailure() }
        added.append(filename)
    }

    func addPhotos(_ files: [(file: URL, filename: String)]) async throws {
        let filenames = files.map(\.filename)
        if filenames.contains(where: failAddFor.contains) { throw TestFailure() }
        added.append(contentsOf: filenames)
    }

    func remove(file: URL) { removed.append(file) }
}

@MainActor
@Suite("Export model")
struct ExportModelTests {
    private let client = CullingBayClient(baseURL: testBaseURL, transport: fixedTransport())
    private let perfTransport = fixedTransport()

    private let photos = [
        galleryPhoto(1, file: "DSC00001.ARW", raw: true, bytes: 43_100_672),
        galleryPhoto(2, file: "IMG_0002.JPG"),
    ]

    private func make(
        _ photos: [Photo], _ action: ExportModel.Action, service: FakeExportService,
        rawChoice: RawChoice? = nil, onSuccess: (@MainActor () -> Void)? = nil
    ) -> (ExportModel, PerfReporter) {
        let perf = PerfReporter(client: testBaseURL, transport: perfTransport)
        return (ExportModel(
            photos: photos, action: action, client: client, perf: perf, service: service,
            rawChoice: rawChoice, onSuccess: onSuccess), perf)
    }

    @Test func lightroomSaveUsesRenderedJPEGsAndCleansUp() async {
        let service = FakeExportService(transport: fixedTransport())
        let item = SaveItem(photoID: 1, url: testBaseURL.appendingPathComponent("001.jpg"),
                            filename: "001.jpg", kind: .picture)
        var pickups = 0
        let model = ExportModel(
            lightroomJPEGs: [item], action: .save, client: client,
            perf: PerfReporter(client: testBaseURL, transport: perfTransport), service: service,
            onSuccess: { pickups += 1 })
        await model.run()
        #expect(service.downloads == [item] && service.added == ["001.jpg"])
        #expect(service.removed.count == 1 && pickups == 1)
    }

    @Test(arguments: [true, false])
    func failedLightroomBatchDoesNotAddPhotosAndCleansUp(downloadFails: Bool) async {
        let service = FakeExportService(transport: fixedTransport())
        let items = (1...2).map { id in
            SaveItem(photoID: id, url: testBaseURL.appendingPathComponent("\(id).jpg"),
                     filename: "\(id).jpg", kind: .picture)
        }
        if downloadFails {
            service.failDownloadFor = [2]
        } else {
            service.failAddFor = ["2.jpg"]
        }
        var pickups = 0
        let model = ExportModel(
            lightroomJPEGs: items, action: .save, client: client,
            perf: PerfReporter(client: testBaseURL, transport: perfTransport), service: service,
            onSuccess: { pickups += 1 })
        await model.run()
        #expect(service.added.isEmpty && pickups == 0 && model.progress.done == 0)
        #expect(service.removed.count == (downloadFails ? 1 : 2))
        #expect(model.message == (downloadFails
                ? "Couldn't download the Lightroom photos. Try again."
                : "Couldn't save the Lightroom photos. Try again."))
    }

    @Test(arguments: [true, false])
    func lightroomShareHandlesFullBatchWithoutLocationHeaderAndCountsOnlyCompletedShares(completed: Bool) async {
        let service = FakeExportService(transport: fixedTransport())
        let items = (1...50).map { id in
            SaveItem(photoID: id, url: testBaseURL.appendingPathComponent("\(id).jpg"),
                     filename: "\(id).jpg", kind: .picture)
        }
        var pickups = 0
        let model = ExportModel(
            lightroomJPEGs: items, action: .share, client: client,
            perf: PerfReporter(client: testBaseURL, transport: perfTransport), service: service,
            onSuccess: { pickups += 1 })
        await model.run()
        #expect(model.shareFiles.count == 50 && model.shareLimitMessage == nil)
        #expect(service.downloads == items && pickups == 0)
        model.shareCompleted(completed)
        model.shareCompleted(true)
        model.finishSharing()
        #expect(pickups == (completed ? 1 : 0))
        #expect(model.shareFiles.isEmpty && service.removed.count == 50)
    }

    @Test func aRawAsksForAChoiceFirst() {
        let (model, _) = make(photos, .save, service: FakeExportService())
        #expect(model.needsChoice && !model.hasStarted)
        let (plain, _) = make([photos[1]], .save, service: FakeExportService())
        #expect(!plain.needsChoice)
    }

    @Test func savingAsJpegAddsEveryPhotoAndRemovesItsFiles() async {
        let transport = fixedTransport()
        let service = FakeExportService(transport: transport)
        let (model, perf) = make(photos, .save, service: service)
        await model.run(choice: .jpeg)
        #expect(service.added == ["DSC00001.jpg", "IMG_0002.JPG"])
        #expect(await transport.requests.map { $0.url?.query } == ["look=auto", nil])
        #expect(service.removed.count == 2)
        #expect(model.progress.done == 2 && model.progress.isFinished)
        #expect(model.message == "Saved 2 photos")
        #expect(!model.isRunning && !model.needsChoice)
        let marks = await perf.pendingCount
        #expect(marks == 1)
    }

    @Test func turningOffAutoLookSavesThePlainJpeg() async {
        let transport = fixedTransport()
        let (model, _) = make([photos[0]], .save, service: FakeExportService(transport: transport))
        await model.run(choice: .jpeg, autoLook: false)
        let requests = await transport.requests
        #expect(requests.map { $0.url?.path } == ["/m/api/export/1"])
        #expect(requests.map { $0.url?.query } == [nil])
    }

    @Test func savingTheRawDownloadsOnlyTheRaw() async {
        let transport = fixedTransport()
        let service = FakeExportService(transport: transport)
        let (model, _) = make(photos, .save, service: service)
        await model.run(choice: .raw, autoLook: true)
        #expect(service.downloads.map(\.kind) == [.raw, .picture])
        #expect(await transport.requests.map { $0.url?.query } == ["s=original", nil])
        #expect(service.added == ["DSC00001.ARW", "IMG_0002.JPG"])
    }

    @Test func aDeniedPermissionSavesNothingAndSaysWhy() async {
        let service = FakeExportService()
        service.allowed = false
        let (model, _) = make(photos, .save, service: service)
        await model.run()
        #expect(model.permissionDenied)
        #expect(model.message.contains("Settings"))
        #expect(service.downloads.isEmpty)
        #expect(!model.isRunning)
    }

    @Test func oneFailureDoesNotStopTheRestAndIsCounted() async {
        let service = FakeExportService()
        service.failDownloadFor = [1]
        let (model, _) = make(photos, .save, service: service)
        await model.run()
        #expect(service.added == ["IMG_0002.JPG"])
        #expect(model.progress.failed == [1])
        #expect(model.message == "Saved 1 of 2 — 1 failed")
    }

    @Test func aFailedAddStillRemovesTheTempFile() async {
        let service = FakeExportService()
        service.failAddFor = ["IMG_0002.JPG"]
        let (model, _) = make([photos[1]], .save, service: service)
        await model.run()
        #expect(service.removed.count == 1)
        #expect(model.progress.failed == [2])
    }

    @Test func runningTwiceDoesNothingTheSecondTime() async {
        let service = FakeExportService()
        let (model, _) = make(photos, .save, service: service)
        await model.run()
        await model.run()
        #expect(service.permissionRequests == 1)
        #expect(service.added.count == 2)
    }

    @Test func sharingDownloadsAllLargeJpegsWithoutLocationAndKeepsThemUntilDismissed() async {
        let transport = fixedTransport(headers: ["X-Culling-Bay-Location": "removed"])
        let service = FakeExportService(transport: transport)
        let selected = photos + [galleryPhoto(3, file: "IMG_0003.HEIC"), galleryPhoto(4, file: "DSC00001.JPG")]
        let (model, _) = make(selected, .share, service: service)
        #expect(model.removeLocation && !model.needsChoice)
        await model.run()
        let requests = await transport.requests
        #expect(requests.map { $0.url?.path } == selected.map { "/m/api/export/\($0.id)" })
        #expect(requests.map { $0.url?.query } == Array(repeating: "s=large&gps=0&look=auto", count: selected.count))
        #expect(service.permissionRequests == 0)
        #expect(service.added.isEmpty && service.removed.isEmpty)
        #expect(model.progress.done == selected.count)
        #expect(model.shareFiles.map(\.lastPathComponent) == [
            "cb-1-DSC00001.jpg", "cb-2-IMG_0002.jpg", "cb-3-IMG_0003.jpg", "cb-4-DSC00001-2.jpg",
        ])
        let files = model.shareFiles
        model.finishSharing()
        model.finishSharing()
        #expect(model.shareFiles.isEmpty)
        #expect(service.removed == files)
    }

    @Test func turningOffRemoveLocationSharesTheLargeJpegWithLocation() async {
        let transport = fixedTransport()
        let service = FakeExportService(transport: transport)
        let (model, _) = make([photos[0]], .share, service: service)
        model.removeLocation = false
        await model.run(choice: .raw)
        #expect(await transport.requests.first?.url?.query == "s=large&look=auto")
        #expect(model.shareFiles.first?.lastPathComponent == "cb-1-DSC00001.jpg")
    }

    @Test func turningOffAutoLookSharesThePlainJpegAndStillRemovesLocation() async {
        let transport = fixedTransport(headers: ["X-Culling-Bay-Location": "removed"])
        let (model, _) = make([photos[0]], .share, service: FakeExportService(transport: transport))
        await model.run(autoLook: false)
        #expect(await transport.requests.map { $0.url?.query } == ["s=large&gps=0"])
        #expect(model.shareFiles.count == 1)
    }

    @Test func anOlderServerCannotShareAFileWithoutConfirmingRemoval() async {
        let transport = FakeTransport { request, index in
            let headers = index == 0 ? ["X-Culling-Bay-Location": "removed"] : [:]
            return (Data(), makeResponse(for: request, headers: headers))
        }
        let service = FakeExportService(transport: transport)
        let (model, _) = make(photos, .share, service: service)
        await model.run()
        #expect(model.shareFiles.isEmpty)
        #expect(model.progress.failed == [2])
        #expect(service.removed.count == 2)
        #expect(model.message == "The server did not confirm location removal.")
    }

    @Test func sharingAtTheLimitWorksAndSharingAboveItKeepsTheSelection() async {
        let service = FakeExportService()
        let limit = ExportModel.shareLimit
        let selected = (1...(limit + 1)).map { galleryPhoto($0) }
        let (over, _) = make(selected, .share, service: service)
        await over.run()
        #expect(over.photos == selected)
        #expect(over.message.contains("up to \(limit)"))
        #expect(service.downloads.isEmpty)
        let (at, _) = make(Array(selected.prefix(limit)), .share, service: service)
        await at.run()
        #expect(at.shareFiles.count == limit)
    }

    @Test func aFailedShareDownloadCleansUpAndDoesNotOpenTheShareSheet() async {
        let service = FakeExportService()
        service.failDownloadFor = [2]
        let (model, _) = make(photos, .share, service: service)
        await model.run()
        #expect(model.progress.done == 1 && model.progress.failed == [2])
        #expect(model.shareFiles.isEmpty)
        #expect(service.removed.map(\.lastPathComponent) == ["cb-1-DSC00001.jpg"])
    }

    @Test func cancellingDuringTheSecondDownloadCleansUpBothFiles() async {
        let transport = GatedTransport { request, _ in
            (Data(), makeResponse(for: request, headers: ["X-Culling-Bay-Location": "removed"]))
        }
        let service = FakeExportService(transport: transport)
        var calls = 0
        let (model, _) = make(photos, .share, service: service, onSuccess: { calls += 1 })
        let task = Task { await model.run() }
        await transport.waitForRequests(1)
        #expect(model.isRunning && model.progress.done == 0)
        await transport.release(0)
        await transport.waitForRequests(2)
        #expect(model.progress.fraction == 0.5 && model.shareFiles.isEmpty)
        task.cancel()
        await transport.release(1)
        await task.value
        #expect(model.message == "Cancelled." && !model.isRunning)
        #expect(model.shareFiles.isEmpty && calls == 0)
        #expect(service.removed.count == 2)
    }

    // MARK: Preset choice

    @Test func aPresetRawChoiceSkipsTheQuestion() {
        let (model, _) = make([photos[0]], .save, service: FakeExportService(), rawChoice: .raw)
        #expect(!model.needsChoice && !model.hasStarted)
        let (jpeg, _) = make([photos[0]], .save, service: FakeExportService(), rawChoice: .jpeg)
        #expect(!jpeg.needsChoice)
    }

    @Test func aPresetRawChoicePlansTheRaw() async {
        let transport = fixedTransport()
        let service = FakeExportService(transport: transport)
        let (model, _) = make([photos[0]], .save, service: service, rawChoice: .raw)
        await model.run()                                       // the sheet runs it without a choice
        #expect(service.downloads.map(\.kind) == [.raw])
        #expect(await transport.requests.map { $0.url?.query } == ["s=original"])
        #expect(service.added == ["DSC00001.ARW"])
        #expect(model.progress.done == 1 && model.message == "Saved 1 photo")
    }

    @Test func aPresetBeatsTheChoiceGivenToRun() async {
        let service = FakeExportService()
        let (model, _) = make([photos[0]], .save, service: service, rawChoice: .raw)
        await model.run(choice: .jpeg)
        #expect(service.downloads.map(\.kind) == [.raw])
    }

    @Test func practiceCanStillShareOriginalFilesForEditing() async {
        let service = FakeExportService(transport: fixedTransport())
        let (share, _) = make(photos, .shareOriginal, service: service)
        #expect(!share.needsChoice)
        await share.run()
        #expect(service.downloads.map(\.url.query) == ["s=original", nil])
        #expect(share.shareFiles.map(\.lastPathComponent) == ["cb-1-DSC00001.ARW", "cb-2-IMG_0002.JPG"])
    }

    @Test func withoutAPresetTheChoiceStillRules() async {
        let service = FakeExportService()
        let (model, _) = make([photos[0]], .save, service: service, rawChoice: nil)
        #expect(model.needsChoice)
        await model.run(choice: .jpeg)
        #expect(service.downloads.map(\.kind) == [.picture])
    }

    // MARK: Success hook

    @Test func aFinishedSaveCallsOnSuccessOnce() async {
        var calls = 0
        let (model, _) = make(photos, .save, service: FakeExportService(), onSuccess: { calls += 1 })
        await model.run(choice: .raw)
        #expect(calls == 1)
        await model.run(choice: .raw)                          // a second run does nothing
        #expect(calls == 1)
    }

    @Test func sharingCallsOnSuccessWhenAllFilesAreReady() async {
        var calls = 0
        let (model, _) = make(photos, .share, service: FakeExportService(), onSuccess: { calls += 1 })
        await model.run()
        #expect(model.shareFiles.count == 2)
        #expect(calls == 1)
    }

    @Test func aDeniedPermissionDoesNotCallOnSuccess() async {
        var calls = 0
        let service = FakeExportService()
        service.allowed = false
        let (model, _) = make([photos[0]], .save, service: service, rawChoice: .raw, onSuccess: { calls += 1 })
        await model.run()
        #expect(model.permissionDenied && calls == 0)
    }

    @Test func aFailedDownloadDoesNotCallOnSuccess() async {
        var calls = 0
        let service = FakeExportService()
        service.failDownloadFor = [1]
        let (save, _) = make([photos[0]], .save, service: service, rawChoice: .raw, onSuccess: { calls += 1 })
        await save.run()
        let (share, _) = make([photos[0]], .share, service: service, rawChoice: .raw, onSuccess: { calls += 1 })
        await share.run()
        #expect(save.progress.failed == [1] && share.shareFiles.isEmpty)
        #expect(calls == 0)
    }

    @Test func aFailedAddDoesNotCallOnSuccess() async {
        var calls = 0
        let service = FakeExportService()
        service.failAddFor = ["IMG_0002.JPG"]
        let (model, _) = make([photos[1]], .save, service: service, onSuccess: { calls += 1 })
        await model.run()
        #expect(calls == 0)
    }

    @Test func aCancelledSaveDoesNotCallOnSuccess() async {
        var calls = 0
        let (model, _) = make(photos, .save, service: FakeExportService(), rawChoice: .raw, onSuccess: { calls += 1 })
        let task = Task { await model.run() }
        task.cancel()
        await task.value
        #expect(model.message == "Cancelled." && calls == 0)
    }
}
