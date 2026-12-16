import Foundation

/// Completes the last words of a search with people's names: "beach sa" offers "beach Sarah
/// Smith". Pure, so a test can pin it.
public enum NameSuggestions {
    /// Names that the trailing words of `query` could become, each prefixed by the words before it.
    /// Empty when the query is empty, ends in whitespace, or nothing matches.
    public static func completions(for query: String, names: [String], limit: Int = 5) -> [String] {
        guard limit > 0, let last = query.last, !last.isWhitespace else { return [] }
        let tokens = query.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        guard !tokens.isEmpty else { return [] }
        let trimmedQuery = tokens.joined(separator: " ")

        for k in stride(from: min(3, tokens.count), through: 1, by: -1) {
            let fragment = tokens.suffix(k).joined(separator: " ")
            let earlier = tokens.dropLast(k).joined(separator: " ")
            var matched: [String] = []
            var seen = Set<String>()
            var typedInFull = false
            for name in names {
                let full = name.trimmingCharacters(in: .whitespacesAndNewlines)
                guard !full.isEmpty, matches(full, fragment: fragment, wordPrefix: k == 1) else { continue }
                let completion = earlier.isEmpty ? full : earlier + " " + full
                guard completion.compare(trimmedQuery, options: .caseInsensitive) != .orderedSame else {
                    typedInFull = true
                    continue
                }
                guard seen.insert(folded(completion)).inserted else { continue }
                matched.append(full)
            }
            if !matched.isEmpty {
                matched.sort { $0.localizedCaseInsensitiveCompare($1) == .orderedAscending }
                return matched.prefix(limit).map { earlier.isEmpty ? $0 : earlier + " " + $0 }
            }
            // A name already typed in full: a shorter fragment ("smith") would only offer the
            // name again on top of itself ("Sarah Sarah Smith").
            if typedInFull { return [] }
        }
        return []
    }

    /// Whether the full name starts with the fragment, or (for a one-word fragment) one of its
    /// words does. Case and accents aside.
    private static func matches(_ name: String, fragment: String, wordPrefix: Bool) -> Bool {
        let needle = folded(fragment)
        if folded(name).hasPrefix(needle) { return true }
        guard wordPrefix else { return false }
        return name.split(whereSeparator: { $0.isWhitespace }).contains { folded(String($0)).hasPrefix(needle) }
    }

    private static func folded(_ text: String) -> String {
        text.folding(options: [.caseInsensitive, .diacriticInsensitive], locale: nil)
    }
}
