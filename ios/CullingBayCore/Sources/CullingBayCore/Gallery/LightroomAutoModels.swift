import Foundation
import Observation

@MainActor
@Observable
public final class LightroomAutoAction {
    public static let limit = 50
    public private(set) var isSending = false
    public private(set) var receipt: LightroomAutoReceipt?
    public private(set) var error: String?

    private let ids: [Int]
    private let client: CullingBayClient

    public init(ids: [Int], client: CullingBayClient) {
        self.ids = ids
        self.client = client
    }

    public var limitMessage: String? {
        ids.count > Self.limit ? "You can send up to \(Self.limit) photos to Lightroom at once." : nil
    }

    public var canSend: Bool {
        !ids.isEmpty && limitMessage == nil && !isSending && receipt == nil
    }

    public var confirmation: String? {
        receipt.map {
            "Queued \($0.count) photos for Lightroom. They'll be ready after Lightroom's next sync with Culling Bay."
        }
    }

    public var missingWarning: String? {
        guard let receipt, !receipt.notInLightroom.isEmpty else { return nil }
        return "\(receipt.notInLightroom.count) of them aren't in Lightroom yet and will come back missing."
    }

    public func send(removeLocation: Bool) async {
        guard canSend else { return }
        isSending = true
        error = nil
        defer { isSending = false }
        do {
            receipt = try await client.requestLightroomAuto(ids: ids, removeLocation: removeLocation)
        } catch {
            if !Task.isCancelled {
                self.error = lightroomAutoError(error, fallback: "Couldn't queue photos for Lightroom.")
            }
        }
    }
}

@MainActor
@Observable
public final class FromLightroomModel {
    public private(set) var requests: [LightroomAutoRequest] = []
    public private(set) var isLoading = false
    public private(set) var loadError: String?
    public private(set) var removingID: String?
    public private(set) var removeError: String?

    private let client: CullingBayClient
    private var pickedUp: Set<String>
    @ObservationIgnored private let storePickedUp: @MainActor (Set<String>) -> Void
    @ObservationIgnored private var removed: Set<String> = []
    @ObservationIgnored private var refreshNumber = 0

    public init(
        client: CullingBayClient, pickedUp: Set<String> = [],
        storePickedUp: @escaping @MainActor (Set<String>) -> Void = { _ in }
    ) {
        self.client = client
        self.pickedUp = pickedUp
        self.storePickedUp = storePickedUp
    }

    public var readyCount: Int {
        requests.count { $0.state == .done && !isPickedUp($0.id) }
    }

    public func isPickedUp(_ id: String) -> Bool { pickedUp.contains(id) }

    public func refresh() async {
        refreshNumber += 1
        let current = refreshNumber
        isLoading = true
        loadError = nil
        defer { if current == refreshNumber { isLoading = false } }
        do {
            let result = try await client.lightroomAutoRequests()
            guard current == refreshNumber, !Task.isCancelled else { return }
            requests = result.filter { !removed.contains($0.id) }.sorted {
                ($0.createdAt, $0.id) > ($1.createdAt, $1.id)
            }
        } catch {
            guard current == refreshNumber, !Task.isCancelled else { return }
            loadError = lightroomAutoError(error, fallback: "Couldn't load Lightroom requests.")
        }
    }

    public func exportItems(for request: LightroomAutoRequest) -> [SaveItem] {
        request.files.compactMap { file in
            guard let path = file.url, path.hasPrefix("/m/api/lr-auto/\(request.id)/"),
                  let url = URL(string: path, relativeTo: client.baseURL)?.absoluteURL else { return nil }
            return SaveItem(photoID: file.photoID, url: url, filename: url.lastPathComponent, kind: .picture)
        }
    }

    public func markPickedUp(_ id: String) {
        guard requests.contains(where: { $0.id == id && $0.state == .done }),
              pickedUp.insert(id).inserted else { return }
        storePickedUp(pickedUp)
    }

    public func remove(_ id: String) async {
        guard removingID == nil else { return }
        removingID = id
        removeError = nil
        defer { removingID = nil }
        do {
            try await client.deleteLightroomAuto(id: id)
        } catch CullingBayError.http(404, _) {
            // A previous attempt or another client already removed it.
        } catch {
            if !Task.isCancelled {
                removeError = lightroomAutoError(error, fallback: "Couldn't remove the Lightroom request.")
            }
            return
        }
        removed.insert(id)
        requests.removeAll { $0.id == id }
        if pickedUp.remove(id) != nil { storePickedUp(pickedUp) }
    }
}

private func lightroomAutoError(_ error: Error, fallback: String) -> String {
    switch error {
    case CullingBayError.transport(ServerLink.forcedMessage): ServerLink.forcedMessage
    case CullingBayError.transport(ServerLink.unreachableMessage): ServerLink.unreachableMessage
    case CullingBayError.unavailable, CullingBayError.http(503, _): "The Lightroom inbox is unavailable."
    default: fallback
    }
}
