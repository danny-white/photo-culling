import CullingBayCore
import SwiftUI

/// Search replaces the day sections, keeping the same filter and favorite controls.
struct CullDaysView: View {
    @Environment(AppServices.self) private var services
    @Environment(CullRouter.self) private var router

    private var model: CullDaysModel { services.cullDays }
    @AppStorage(CullPreferences.daysGrouping) private var groupingRaw = CullDaysModel.Grouping.date.rawValue
    @State private var selectedFilter: CullDaysModel.DaysFilter = .all
    @State private var sendAll: CullSendAllLaunch?
    @State private var openingSendAll = false
    /// The row a day was opened from, so the list can come back to it (see `scrollBack`).
    @State private var openedFrom: OpenedFrom?
    @State private var openPlaces: Set<String> = []
    @State private var initializedPlaces = false

    private var grouping: CullDaysModel.Grouping {
        CullDaysModel.Grouping(rawValue: groupingRaw) ?? .date
    }

    private struct OpenedFrom {
        let day: String
        let section: CullDaysModel.ListSection
    }

    /// A row's place to scroll to. The same day can have a row in more than one part of the list.
    private struct RowID: Hashable {
        let section: CullDaysModel.ListSection?
        let day: String
    }

    private struct YearHeaderID: Hashable {
        let year: String
    }

    private static let topID = "days-top"

    var body: some View {
        @Bindable var days = services.cullDays
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 0) {
                    // Work offline, or the taps waiting while the PC is out of reach.
                    CullOfflineBanner(queue: services.cullQueue)
                        .id(Self.topID)
                    if showsUnreachable {
                        UnreachableBanner(hasSavedDays: OfflinePreferences.isEnabled)
                    }
                    content(proxy: proxy)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.horizontal, 12)
            }
            .refreshable {
                // A pull asks the PC at once whether it is there, then loads the list.
                await services.link.checkNow()
                await days.refresh()
                services.offline.sync()
            }
            .task {
                await days.load()
                if !initializedPlaces && !days.places.isEmpty {
                    openPlaces = Set(days.places.prefix(3).map(\.name))
                    initializedPlaces = true
                }
                reconcileFilter()
                await scrollBack(proxy)
                if LaunchOptions.openSendAll && sendAll == nil { openSendAll() }
            }
            .task { await services.people.load() }
            .toolbar {
                ToolbarItem(placement: .topBarLeading) {
                    Button { services.showsSettings = true } label: {
                        Label("Settings", systemImage: "gearshape")
                    }
                }
                ToolbarItemGroup(placement: .topBarTrailing) {
                    Picker("Group by", selection: $groupingRaw) {
                        Text("Date").tag(CullDaysModel.Grouping.date.rawValue)
                        Text("Place").tag(CullDaysModel.Grouping.place.rawValue)
                    }
                    .pickerStyle(.segmented)
                    .frame(width: 118)

                    Menu {
                        Toggle("Show completed days", isOn: $days.showCompleted)
                        if grouping == .date && selectedFilter == .all && model.years.count > 1 {
                            Menu("Jump to year") {
                                ForEach(model.years) { year in
                                    Button(year.year) {
                                        jumpToYear(year.year, proxy: proxy)
                                    }
                                }
                            }
                        }
                    } label: {
                        Image(systemName: days.showCompleted ? "ellipsis.circle.fill" : "ellipsis.circle")
                            .accessibilityLabel("Display options")
                    }
                }
            }
        }
        .navigationTitle("Days")
        .searchable(
            text: $days.searchText, placement: .navigationBarDrawer(displayMode: .always),
            prompt: "Search who, what, where, when")
        .searchSuggestions {
            ForEach(NameSuggestions.completions(for: days.searchText, names: services.people.people.map(\.name)), id: \.self) { s in
                Text(s).searchCompletion(s)
            }
        }
        .onChange(of: router.dismissModalsToken) { _, _ in
            sendAll = nil
        }
        .onChange(of: days.places.count) { _, _ in
            if !initializedPlaces && !days.places.isEmpty {
                openPlaces = Set(days.places.prefix(3).map(\.name))
                initializedPlaces = true
            }
        }
        .onChange(of: days.availableFilters) { _, _ in
            reconcileFilter()
        }
        .sheet(item: $sendAll) { launch in
            CullSendAllView(model: launch.model, onSent: {
                await services.cullDays.refresh()
                // What was sent no longer needs keeping, which may make room for other days.
                services.offline.sync()
            })
        }
    }

    private func reconcileFilter() {
        if selectedFilter != .all && !model.availableFilters.contains(selectedFilter) {
            selectedFilter = .all
        }
    }

    private func jumpToYear(_ year: String, proxy: ScrollViewProxy) {
        withAnimation(.easeInOut(duration: 0.25)) {
            model.openYear(year)
            proxy.scrollTo(YearHeaderID(year: year), anchor: .top)
        }
    }

    /// The PC cannot be reached (and Work offline is off): the list says so, with Try now.
    private var showsUnreachable: Bool {
        let link = services.link
        if link.isWorkingOffline { return false }
        return link.state == .unreachable || (model.isServedOffline && model.phase == .loaded && !link.isOnline)
    }

    // MARK: Coming back

    /// Back from a day, culling may have moved its row out of its queue while the list kept its old
    /// offset. Keep the position if the row is still in the active view; otherwise return to top or
    /// its year row when viewing All.
    private func scrollBack(_ proxy: ScrollViewProxy) async {
        guard let from = openedFrom else { return }
        openedFrom = nil
        guard !model.isShowingSearch else { return }
        // The rows are laid out after the load, so let that happen before asking for one.
        await Task.yield()
        switch model.returnTarget(for: from.day, openedFrom: from.section) {
        case .stay: break
        case .top: proxy.scrollTo(Self.topID, anchor: .top)
        case .row(let section):
            if selectedFilter == .all {
                if case .year = section {
                    proxy.scrollTo(RowID(section: section, day: from.day), anchor: .center)
                } else {
                    let year = String(from.day.prefix(4))
                    if model.isYearOpen(year) {
                        proxy.scrollTo(RowID(section: .year(year), day: from.day), anchor: .center)
                    } else {
                        proxy.scrollTo(Self.topID, anchor: .top)
                    }
                }
            } else {
                proxy.scrollTo(Self.topID, anchor: .top)
            }
        }
    }

    // MARK: Send all

    /// Compact single-line Send to Lightroom bar shown when decisions are waiting to be sent.
    @ViewBuilder
    private var sendAllRow: some View {
        let waiting = model.unsentDays
        if !waiting.isEmpty {
            Button { openSendAll() } label: {
                HStack(spacing: 10) {
                    Image(systemName: "paperplane.fill")
                        .font(.subheadline)
                        .foregroundStyle(Color.accentColor)
                    HStack(spacing: 5) {
                        Text("Send to Lightroom")
                            .font(.subheadline.weight(.semibold))
                        Text("· \(waiting.count) day" + (waiting.count == 1 ? "" : "s") + " ready")
                            .font(.caption.weight(.medium))
                            .foregroundStyle(.secondary)
                    }
                    .lineLimit(1)
                    Spacer(minLength: 0)
                    if openingSendAll {
                        ProgressView()
                            .controlSize(.small)
                    } else {
                        Image(systemName: "chevron.right")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.tertiary)
                    }
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .frame(minHeight: 44)
                .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 12))
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(openingSendAll)
            .padding(.bottom, 8)
        }
    }

    /// Fresh counts first, so the sheet lists what is really waiting.
    private func openSendAll() {
        openingSendAll = true
        Task {
            await services.cullDays.refresh()
            let link = services.link
            sendAll = CullSendAllLaunch(model: CullSendAllModel(
                days: services.cullDays.unsentDays, client: services.client, queue: services.cullQueue,
                workingOffline: { link.isWorkingOffline }))
            openingSendAll = false
        }
    }

    // MARK: Phases

    @ViewBuilder
    private func content(proxy: ScrollViewProxy) -> some View {
        switch model.phase {
        case .idle, .loading:
            ProgressView("Loading…")
                .frame(maxWidth: .infinity)
                .padding(.top, 60)
        case .failed(let message):
            VStack(spacing: 12) {
                Text(message).multilineTextAlignment(.center).foregroundStyle(.secondary)
                Button("Try again") { Task { await model.load() } }
                    .buttonStyle(.bordered)
            }
            .frame(maxWidth: .infinity)
            .padding(.top, 60)
        case .loaded:
            if model.isShowingSearch {
                searchResults
            } else {
                loaded(proxy: proxy)
            }
        }
    }

    @ViewBuilder
    private func loaded(proxy: ScrollViewProxy) -> some View {
        if let problem = model.refreshError {
            Text(problem)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .padding(.vertical, 6)
        }
        filterChipBar
        sendAllRow

        if selectedFilter == .all {
            if grouping == .date {
                ForEach(Array(model.years.enumerated()), id: \.element.id) { index, year in
                    yearSection(year, isFirst: index == 0, proxy: proxy)
                }
            } else {
                ForEach(model.places) { group in
                    placeSection(group)
                }
            }
            if model.years.isEmpty && model.places.isEmpty {
                Text(model.showCompleted ? "No days found." : "No unfinished days.")
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity)
                    .padding(.top, 60)
            }
        } else {
            let filtered = model.rows(for: selectedFilter)
            sectionLabel(filterHeading(selectedFilter, count: filtered.count))
            if filtered.isEmpty {
                Text("No days in this view.")
                    .foregroundStyle(.secondary)
                    .frame(maxWidth: .infinity)
                    .padding(.top, 40)
            } else {
                rows(filtered, in: listSection(for: selectedFilter))
            }
        }
    }

    // MARK: Filter chips

    @ViewBuilder
    private var filterChipBar: some View {
        let filters = model.availableFilters
        if filters.count > 1 {
            ScrollView(.horizontal, showsIndicators: false) {
                HStack(spacing: 7) {
                    ForEach(filters) { filter in
                        let isSelected = selectedFilter == filter
                        Button {
                            selectedFilter = filter
                        } label: {
                            HStack(spacing: 5) {
                                Text(filterTitle(filter))
                                    .font(.caption.weight(.semibold))
                                if let count = model.count(for: filter) {
                                    Text("\(count)")
                                        .font(.caption2.weight(.bold))
                                        .monospacedDigit()
                                        .foregroundStyle(isSelected ? Color.white.opacity(0.85) : Color.secondary)
                                }
                            }
                            .foregroundStyle(isSelected ? Color.white : Color.primary)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 7)
                            .frame(minHeight: 36)
                            .background(
                                isSelected ? Color.accentColor : Color(.secondarySystemBackground),
                                in: Capsule()
                            )
                            .contentShape(Capsule())
                        }
                        .buttonStyle(.plain)
                        .accessibilityAddTraits(isSelected ? .isSelected : [])
                    }
                }
                .padding(.top, 2)
                .padding(.bottom, 8)
            }
        }
    }

    private func filterTitle(_ filter: CullDaysModel.DaysFilter) -> String {
        switch filter {
        case .all: "All"
        case .inProgress: "In progress"
        case .nearlyDone: "Nearly done"
        case .favorites: "Favorites"
        case .notInLightroom: "Not in Lightroom"
        case .onThisDay: "On this day"
        case .completed: "Completed"
        }
    }

    private func filterHeading(_ filter: CullDaysModel.DaysFilter, count: Int) -> String {
        switch filter {
        case .all: "All days"
        case .inProgress: "In progress · \(count)"
        case .nearlyDone: "Nearly done · \(count)"
        case .favorites: "Favorites · \(count)"
        case .notInLightroom: "Not in Lightroom · \(count)"
        case .onThisDay: "On this day · earlier years"
        case .completed: "Completed · \(count)"
        }
    }

    private func listSection(for filter: CullDaysModel.DaysFilter) -> CullDaysModel.ListSection? {
        switch filter {
        case .all: nil
        case .inProgress: .inProgress
        case .nearlyDone: .nearlyDone
        case .favorites: .favorites
        case .notInLightroom: .notInLightroom
        case .onThisDay: .onThisDay
        case .completed: .completed
        }
    }

    private func placeSection(_ group: CullPlaceGroup) -> some View {
        let open = openPlaces.contains(group.name)
        return VStack(alignment: .leading, spacing: 0) {
            Button {
                withAnimation(.easeInOut(duration: 0.2)) {
                    if !openPlaces.insert(group.name).inserted { openPlaces.remove(group.name) }
                }
            } label: {
                HStack(alignment: .firstTextBaseline, spacing: 10) {
                    Text(group.name)
                        .font(.title3.weight(.bold))
                        .lineLimit(1)
                    Text(group.subtitle)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                    Spacer(minLength: 0)
                    Image(systemName: open ? "minus" : "plus").foregroundStyle(.secondary)
                }
                .padding(.vertical, 10)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(open ? "Open" : "Closed")
            Divider()
            if open {
                Color.clear.frame(height: 8)
                rows(group.rows, in: .place(group.name))
            }
        }
    }

    // MARK: Search

    @ViewBuilder
    private var searchResults: some View {
        let result = model.searchResult
        if model.isSearching {
            HStack(spacing: 8) {
                ProgressView()
                Text("Searching…").font(.footnote).foregroundStyle(.secondary)
            }
            .padding(.vertical, 10)
            .padding(.horizontal, 4)
        }
        if let result {
            Group {
                Text(result.summary)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .padding(.vertical, 8)
                    .padding(.horizontal, 4)
                ForEach(Array(result.notes.enumerated()), id: \.offset) { _, note in
                    Text(note)
                        .font(.footnote)
                        .foregroundStyle(.secondary)
                        .padding(.vertical, 4)
                        .padding(.horizontal, 4)
                }
                rows(result.rows, in: nil)
            }
            // An answer to an older query stays up, dimmed, until the new one arrives.
            .opacity(model.isSearching ? 0.5 : 1)
        }
    }

    // MARK: Years, months, days

    private func yearSection(_ year: CullYear, isFirst: Bool, proxy: ScrollViewProxy) -> some View {
        let open = model.isYearOpen(year.year)
        return VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .center, spacing: 8) {
                Button {
                    withAnimation(.easeInOut(duration: 0.2)) { model.toggleYear(year.year) }
                } label: {
                    HStack(alignment: .firstTextBaseline, spacing: 10) {
                        Text(year.year).font(.title.weight(.heavy)).monospacedDigit()
                        Text(year.subtitle)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                        Spacer(minLength: 0)
                        if !(isFirst && model.years.count > 1) {
                            Image(systemName: open ? "minus" : "plus").foregroundStyle(.secondary)
                        }
                    }
                    .padding(.vertical, 8)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityValue(open ? "Open" : "Closed")

                if isFirst && model.years.count > 1 {
                    Menu {
                        ForEach(model.years) { item in
                            Button {
                                jumpToYear(item.year, proxy: proxy)
                            } label: {
                                Text("\(item.year) · \(item.subtitle)")
                            }
                        }
                    } label: {
                        HStack(spacing: 3) {
                            Text("Years")
                            Image(systemName: "chevron.down")
                                .font(.caption2.weight(.bold))
                        }
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(Color.accentColor)
                        .padding(.horizontal, 10)
                        .padding(.vertical, 6)
                        .background(Color(.secondarySystemBackground), in: Capsule())
                    }
                    .accessibilityLabel("Jump to year")
                }
            }
            .id(YearHeaderID(year: year.year))
            Divider()
            if open {
                ForEach(year.months) { month in
                    sectionLabel(month.title)
                    rows(month.rows, in: .year(year.year))
                }
            }
        }
    }

    /// `section` is where the rows are, so the list can come back to one after its day is open;
    /// nil for a search's hits, which come back as they were.
    private func rows(_ rows: [CullDayRow], in section: CullDaysModel.ListSection?) -> some View {
        // Decisions only on the phone so far, by day: the row says so until the PC has them, and
        // its bar shows them in orange after the PC's green.
        let pending = services.cullQueue.pendingByDay
        let pendingFrames = services.cullQueue.pendingFramesByDay
        return ForEach(rows) { row in
            CullDayRowView(
                row: model.row(row, pending: pendingFrames[row.id] ?? []),
                pendingTaps: pending[row.id] ?? 0,
                open: {
                    openedFrom = section.map { OpenedFrom(day: row.id, section: $0) }
                    router.open(row.id, match: row.match, services: services)
                })
            .padding(.bottom, 8)
            .id(RowID(section: section, day: row.day.day))
        }
    }

    private func sectionLabel(_ text: String) -> some View {
        Text(text)
            .font(.caption.weight(.bold))
            .textCase(.uppercase)
            .tracking(0.8)
            .foregroundStyle(.secondary)
            .padding(.top, 12)
            .padding(.bottom, 6)
            .padding(.horizontal, 4)
            .accessibilityAddTraits(.isHeader)
    }
}
