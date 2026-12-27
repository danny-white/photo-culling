import Foundation

extension CullMerged {
    public var label: String { kind == "pano" ? "Pano" : "HDR" }
    public var badge: String { "\(label) · \(sourceCount) RAWs" }

    var keptText: String { "Kept \(label) · \(sourceCount) source RAW\(sourceCount == 1 ? "" : "s") saved" }
    /// A merge kept before 24 Dec 2026, when its sources were rejected.
    var keptRejectingText: String { "Kept \(label) · \(sourceCount) source RAWs rejected" }
    var rejectedText: String { "Rejected · merged + \(sourceCount) source RAWs" }
}

/// Strings and small helpers the Cull tab shares, ported from `app.js`. Pure and deterministic,
/// with no locale: the web app's text is English (British spelling) whatever the phone is set to.
public enum CullFormat {
    /// `1 frame`, `2 frames`.
    public static func count(_ n: Int, _ noun: String) -> String { "\(n) \(noun)" + (n == 1 ? "" : "s") }

    /// `2 stacks need a decision` (a day row, a Send all row, the Day reopened toast); `22 new merges
    /// need a decision` when `merges` of them are merges (see `left`).
    public static func needDecision(_ stacks: Int, merges: Int = 0) -> String {
        left(stacks: stacks, merges: merges) + (stacks == 1 ? " needs" : " need") + " a decision"
    }

    /// `22 new merges` or `1 new merge`.
    public static func newMerges(_ n: Int) -> String { count(n, "new merge") }

    /// What is left of a day, in words: `3 stacks`, `22 new merges` when every one is a merge, and
    /// `3 stacks and 22 new merges` for a mix. `merges` is how many of the `stacks` are merges; an
    /// older server that does not count them passes 0.
    public static func left(stacks: Int, merges: Int) -> String {
        let merges = min(max(0, merges), stacks)
        if merges == 0 { return count(stacks, "stack") }
        if merges == stacks { return newMerges(merges) }
        return count(stacks - merges, "stack") + " and " + newMerges(merges)
    }

    /// The toast when an Undo takes the finished mark off a day; `open` nil when the server could
    /// not count the stacks.
    public static func dayReopened(openStacks open: Int?) -> String {
        "Day reopened: " + (open.map { needDecision($0) } ?? "some stacks may need a decision")
    }

    static func customSelection(kept: Int, total: Int) -> String {
        "Custom · kept \(kept) of \(total) frames"
    }

    static let weekdays = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]
    /// `en-GB` short months, with `Sept` as current ICU prints it.
    static let months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec"]

    /// `stem` in app.js: a file name without its last extension, `DSC05040.ARW` to `DSC05040`.
    public static func stem(_ file: String) -> String {
        guard let dot = file.lastIndex(of: "."), file.index(after: dot) != file.endIndex else { return file }
        return String(file[..<dot])
    }

    /// `starText`: `"★★★"`, empty for 0.
    public static func starText(_ n: Int) -> String {
        n > 0 ? String(repeating: "★", count: n) : ""
    }

    /// `dayTitle`: `"Sat, 17 Oct 2026"` for a dated day, else the folder name.
    public static func dayTitle(date: String?, folder: String) -> String {
        guard let date, let parts = parseISODate(date), let year = parts.year, let month = parts.month,
              let day = parts.day
        else { return folder }
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(secondsFromGMT: 0)!
        guard let noon = calendar.date(from: DateComponents(year: year, month: month, day: day, hour: 12))
        else { return folder }
        return "\(weekdays[calendar.component(.weekday, from: noon) - 1]), \(day) \(months[month - 1]) \(year)"
    }

    /// `n.toLocaleString()` as en-US prints it: `1,234`.
    static func grouped(_ n: Int) -> String {
        var out = ""
        for (index, digit) in String(abs(n)).reversed().enumerated() {
            if index > 0, index % 3 == 0 { out.append(",") }
            out.append(digit)
        }
        return (n < 0 ? "-" : "") + String(out.reversed())
    }

    /// A number the way JavaScript prints it: `2`, not `2.0`.
    static func number(_ value: Double) -> String {
        value == value.rounded() && abs(value) < 1e15 ? String(Int(value)) : String(value)
    }

    /// `e.message` in app.js: the server's `error` text, else `HTTP <status>`.
    static func errorText(_ error: any Error) -> String {
        guard let error = error as? CullingBayError else { return error.localizedDescription }
        switch error {
        case .http(let status, let message): return message ?? "HTTP \(status)"
        case .conflict(let message, _): return message ?? "HTTP 409"
        case .unavailable(let message): return message ?? "HTTP 503"
        case .decoding(let message), .transport(let message): return message
        }
    }
}
