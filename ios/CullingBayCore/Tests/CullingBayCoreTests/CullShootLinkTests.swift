import Foundation
import Testing
@testable import CullingBayCore

struct CullShootLinkTests {
    @Test func opensTheExactShoot() throws {
        let url = try #require(URL(string: "co.dannywhite.cullingbay://shoot/2026/2026-09-29"))
        #expect(CullShootLink.dayID(from: url) == "2026/2026-09-29")
    }

    @Test(arguments: [
        "https://shoot/2026/2026-09-29",
        "co.dannywhite.cullingbay://send/2026/2026-09-29",
        "co.dannywhite.cullingbay://shoot/2025/2026-09-29",
        "co.dannywhite.cullingbay://shoot/2026/2026-02-29",
        "co.dannywhite.cullingbay://shoot/2026%2F2026-09-29",
        "co.dannywhite.cullingbay://shoot/2026/2026-09-29?send=1",
        "co.dannywhite.cullingbay://user@shoot/2026/2026-09-29",
        "co.dannywhite.cullingbay://shoot:8000/2026/2026-09-29",
        "co.dannywhite.cullingbay://shoot/2026/2026-09-29#send",
        "co.dannywhite.cullingbay://shoot/2026/2026-09-29/",
    ]) func ignoresMalformedOrUnsupportedLinks(_ string: String) throws {
        let url = try #require(URL(string: string))
        #expect(CullShootLink.dayID(from: url) == nil)
    }
}
