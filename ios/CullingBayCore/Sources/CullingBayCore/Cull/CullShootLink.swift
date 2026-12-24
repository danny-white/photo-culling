import Foundation

public enum CullShootLink {
    /// Resolves a dated shoot link to the day ID used by Cull.
    public static func dayID(from url: URL) -> String? {
        guard let components = URLComponents(url: url, resolvingAgainstBaseURL: false),
              components.scheme?.lowercased() == "co.dannywhite.cullingbay",
              components.host == "shoot",
              components.user == nil, components.password == nil, components.port == nil,
              components.query == nil, components.fragment == nil
        else { return nil }

        let parts = components.percentEncodedPath.split(separator: "/", omittingEmptySubsequences: false)
        guard parts.count == 3, parts[0].isEmpty, parts[1] == parts[2].prefix(4),
              let year = parseISODate(String(parts[2]))?.year, year > 0
        else { return nil }
        return "\(parts[1])/\(parts[2])"
    }
}
