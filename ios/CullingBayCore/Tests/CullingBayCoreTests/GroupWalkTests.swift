import Foundation
import Testing
@testable import CullingBayCore

@MainActor
@Suite("Group walk")
struct GroupWalkTests {
    @Test func deciding_a_group_opens_the_next_in_the_lists_order() {
        var walk = GroupWalk(keys: [10, 20, 30])
        #expect(walk.decide(10) == 20)
        #expect(walk.decide(20) == 30)
        #expect(walk.decide(30) == nil)
        #expect(walk.finishedText == "No more groups to name.")
    }

    @Test func skipping_moves_on_and_keeps_the_group_for_the_list() {
        var walk = GroupWalk(keys: [10, 20, 30])
        #expect(walk.skip(10) == 20)
        #expect(walk.decide(20) == 30)
        #expect(walk.skip(30) == nil, "a skip does not wrap around to the first")
        #expect(walk.skipped == [10, 30])
        #expect(walk.finishedText == "No more groups. 2 skipped are still in the list.")
    }

    @Test func a_group_decided_out_of_order_is_not_offered_again() {
        var walk = GroupWalk(keys: [10, 20, 30])
        _ = walk.decide(20)
        #expect(walk.next(after: 10) == 30)
    }

    @Test func a_group_outside_the_walk_has_no_next() {
        let walk = GroupWalk(keys: [10, 20])
        #expect(walk.next(after: 99) == nil)
    }

    // MARK: The notice GroupModel gives the next screen

    private let listed = makeGroup(315, faces: 443, photos: 441, days: 36, cover: 14738)

    @Test func notices_say_what_happened() async {
        let server = PeopleServer()
        server.reply("POST /m/api/people", peopleJSON(makePerson(7, "Jo", photos: 441)), status: 201)
        server.reply("POST /m/api/people/2/add", peopleJSON(makePerson(2, "Alex", photos: 472)))
        server.reply("POST /m/api/people/group/315/hide", #"{"ok":true}"#)
        let named = GroupModel(key: 315, group: listed, client: server.client())
        #expect(named.endingNotice == nil)
        _ = await named.name("Jo")
        #expect(named.endingNotice == "Named Jo")
        let added = GroupModel(key: 315, group: listed, client: server.client())
        _ = await added.add(to: PersonRef(id: 2, name: "Alex"))
        #expect(added.endingNotice == "Added to Alex")
        let hidden = GroupModel(key: 315, group: listed, client: server.client())
        _ = await hidden.hide()
        #expect(hidden.endingNotice == "Hid this group")
    }

    @Test func a_failed_write_ends_nothing_so_the_walk_stays_put() async {
        let server = PeopleServer()
        server.reply("POST /m/api/people/group/315/hide", #"{"error":"busy"}"#, status: 503)
        let model = GroupModel(key: 315, group: listed, client: server.client())
        var walk = GroupWalk(keys: [315, 316])
        if await model.hide() { _ = walk.decide(315) }
        #expect(model.ending == nil && model.endingNotice == nil)
        #expect(model.message == "Couldn’t save that: busy")
        #expect(walk.next(after: 315) == 316 && walk.skipped.isEmpty)
    }
}
