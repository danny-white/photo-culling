import Foundation
import Testing
@testable import CullingBayCore

@Suite("Name suggestions")
struct NameSuggestionsTests {
    @Test func aPrefixOfTheFirstNameCompletesTheFullName() {
        #expect(NameSuggestions.completions(for: "sar", names: ["Sarah Smith"]) == ["Sarah Smith"])
    }

    @Test func aPrefixOfALaterWordCompletesTheFullName() {
        #expect(NameSuggestions.completions(for: "sm", names: ["Sarah Smith"]) == ["Sarah Smith"])
        #expect(NameSuggestions.completions(for: "jo", names: ["Sam Jones"]) == ["Sam Jones"])
    }

    @Test func aMultiWordFragmentMatchesTheWholeNamePrefix() {
        #expect(NameSuggestions.completions(for: "sarah sm", names: ["Sarah Smith"]) == ["Sarah Smith"])
    }

    @Test func earlierWordsAreKeptBeforeTheCompletedName() {
        #expect(NameSuggestions.completions(for: "beach sa", names: ["Sarah Smith"]) == ["beach Sarah Smith"])
        #expect(NameSuggestions.completions(for: "beach sm", names: ["Sarah Smith"]) == ["beach Sarah Smith"])
        #expect(NameSuggestions.completions(for: "beach  sa", names: ["Sarah Smith"]) == ["beach Sarah Smith"])
    }

    @Test func trailingWhitespaceGivesNoSuggestions() {
        #expect(NameSuggestions.completions(for: "sarah ", names: ["Sarah Smith"]).isEmpty)
        #expect(NameSuggestions.completions(for: " ", names: ["Sarah Smith"]).isEmpty)
    }

    @Test func anEmptyQueryGivesNoSuggestions() {
        #expect(NameSuggestions.completions(for: "", names: ["Sarah Smith"]).isEmpty)
    }

    @Test func accentsAreIgnoredWhenMatching() {
        #expect(NameSuggestions.completions(for: "Zoe", names: ["Zoë"]) == ["Zoë"])
    }

    @Test func atMostLimitSuggestionsAreReturnedInNameOrder() {
        let many = ["Cal", "Cam", "Cat", "Cap", "Can"]
        #expect(NameSuggestions.completions(for: "ca", names: many, limit: 3) == ["Cal", "Cam", "Can"])
        #expect(NameSuggestions.completions(for: "ca", names: many).count == 5)
        #expect(NameSuggestions.completions(for: "ca", names: many, limit: 0).isEmpty)
    }

    @Test func noSuggestionWhenTheFullNameIsAlreadyTyped() {
        #expect(NameSuggestions.completions(for: "Sarah Smith", names: ["Sarah Smith"]).isEmpty)
        #expect(NameSuggestions.completions(for: "sarah smith", names: ["Sarah Smith"]).isEmpty)
        #expect(NameSuggestions.completions(for: "beach Sarah Smith", names: ["Sarah Smith"]).isEmpty)
    }

    @Test func aLongerNameIsStillOfferedWhenAShorterOneIsTyped() {
        #expect(NameSuggestions.completions(for: "sam", names: ["Sam", "Samantha"]) == ["Samantha"])
    }

    @Test func blankNamesAreSkippedAndMatchesAreDeduplicated() {
        #expect(NameSuggestions.completions(for: "sa", names: ["", "  ", "Sarah Smith", "Sarah Smith"]) == ["Sarah Smith"])
    }
}
