import Foundation

/// A disk collection can recover its readable items even if a newer app wrote some items
/// this build does not recognize. A newer collection version is kept intact.
struct RecoverableItems<Item: Codable>: Codable {
    let items: [Item]
    let skipped: Int

    init(_ items: [Item]) {
        self.items = items
        self.skipped = 0
    }

    init(from decoder: any Decoder) throws {
        var container = try decoder.unkeyedContainer()
        var items: [Item] = []
        var skipped = 0
        while !container.isAtEnd {
            let item = try container.superDecoder()
            do { items.append(try Item(from: item)) } catch { skipped += 1 }
        }
        self.items = items
        self.skipped = skipped
    }

    func encode(to encoder: any Encoder) throws {
        var container = encoder.unkeyedContainer()
        for item in items { try container.encode(item) }
    }
}

enum UnreadableFile {
    static func preserve(_ file: URL) throws {
        let name = file.lastPathComponent + ".unreadable-" + UUID().uuidString
        try FileManager.default.moveItem(
            at: file, to: file.deletingLastPathComponent().appendingPathComponent(name))
    }

    static func hasBackup(of file: URL) -> Bool {
        let names = (try? FileManager.default.contentsOfDirectory(
            atPath: file.deletingLastPathComponent().path)) ?? []
        return names.contains { $0.hasPrefix(file.lastPathComponent + ".unreadable-") }
    }
}
