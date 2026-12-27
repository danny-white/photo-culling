import CullingBayCore
import Observation
import SwiftUI

/// What the People tab's navigation stack can hold.
enum PeopleRoute: Hashable {
    case person(Int)
    /// An unnamed group, by its key.
    case group(Int)
    /// A person's faces, for fixing. Carries the person so its title and counts are there at once.
    case manage(Person)
    /// A results screen a viewer button asked for (Similar, Whole day).
    case results(FeedModel.Source)
}

/// The People tab's path. A screen that ends by becoming another (a named group becomes its person)
/// swaps itself with `replaceTop`.
@MainActor
@Observable
final class PeopleRouter {
    var path: [PeopleRoute] = []
    /// The unnamed groups Danny is going through, from the first one he opened.
    private(set) var walk: GroupWalk?
    /// A line shown over the tab, such as "Named Alex" with See photos.
    var toast: PersonToast?
    private var toastCount = 0

    func push(_ route: PeopleRoute) {
        path.append(route)
    }

    func pop() {
        if !path.isEmpty { path.removeLast() }
    }

    /// Opens a group from the list, and starts a walk through `keys`, the groups as the list shows them.
    func openGroup(_ key: Int, among keys: [Int]) {
        walk = GroupWalk(keys: keys)
        push(.group(key))
    }

    /// Whether Skip has somewhere to go.
    func hasNextGroup(after key: Int) -> Bool { walk?.next(after: key) != nil }

    /// The group `key` is decided (`notice` says how, `person` is who it went to, for See photos) or, with
    /// no notice, skipped. The next group opens in its place; after the last one the list comes back.
    func leaveGroup(_ key: Int, notice: String?, person: Int?) {
        var current = walk ?? GroupWalk(keys: [key])
        let next = notice == nil ? current.skip(key) : current.decide(key)
        walk = current
        var text = notice
        if let next {
            replaceTop(with: .group(next))
        } else {
            pop()
            walk = nil
            text = [notice, current.finishedText].compactMap { $0 }.joined(separator: ". ")
        }
        guard let text else { return }
        toastCount += 1
        let see: (() -> Void)? = person.map { id in { [weak self] in self?.push(.person(id)) } }
        toast = PersonToast(id: toastCount, text: text, undo: see, actionTitle: "See photos")
    }

    func replaceTop(with route: PeopleRoute) {
        pop()
        path.append(route)
    }
}

/// The People tab: the named people and the groups still to name, and the screens pushed from them.
/// The state lives in `PeopleHomeModel` and the screen models of `CullingBayCore`; the views bind to
/// them. People needs the PC and keeps nothing on the phone.
struct PeopleTab: View {
    @Environment(AppServices.self) private var services
    @State private var router = PeopleRouter()
    @State private var openedLaunchPerson = false

    var body: some View {
        NavigationStack(path: $router.path) {
            PeopleHomeView()
                .navigationDestination(for: PeopleRoute.self) { route in
                    switch route {
                    case .person(let id):
                        PersonScreen(id: id, services: services)
                    case .group(let key):
                        GroupScreen(key: key, services: services).id(key)
                    case .manage(let person):
                        ManageFacesView(person: person, services: services)
                    case .results(let source):
                        ResultsView(source: source, services: services, onOpen: { router.push(.results($0)) })
                    }
                }
        }
        .overlay(alignment: .bottom) {
            PersonToastView(toast: router.toast) { router.toast = nil }
                .padding(.horizontal, 12)
                .padding(.bottom, 8)
        }
        .environment(router)
        .task {
            // `-CBOpenPerson`, for looking at a person in the simulator.
            guard !openedLaunchPerson, let id = LaunchOptions.openPerson else { return }
            openedLaunchPerson = true
            router.push(.person(id))
        }
    }
}
