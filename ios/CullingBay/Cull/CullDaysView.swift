import CullingBayCore
import SwiftUI

/// Search replaces the day sections, keeping the same filter and favorite controls.
struct CullDaysView: View {
    @Environment(AppServices.self) private var services
    @Environment(CullRouter.self) private var router

    private var model: CullDaysModel { services.cullDays }
    @AppStorage(CullPreferences.daysGrouping) private var groupingRaw = CullDaysModel.Grouping.date.rawValue
    @State private var sendAll: CullSendAllLaunch?
    @State private var openingSendAll = false
    /// The row a day was opened from, so the list can come back to it (see `scrollBack`).
    @State private var openedFrom: OpenedFrom?
    @State private var openPlaces: Set<String> = []
    @State private var initializedPlaces = false
    @State private var showAllFavorites = false
    @State private var showAllStarted = false
    @State private var showAllNearlyDone = false
    private let previewCount = 3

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
                    if days.phase == .loaded {
                        Toggle("Show completed cull days", isOn: $days.showCompleted)
                            .font(.subheadline)
                            .padding(.horizontal, 4)
                            .frame(minHeight: 44)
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
                await scrollBack(proxy)
                if LaunchOptions.openSendAll && sendAll == nil { openSendAll() }
            }
            .task { await services.people.load() }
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
        .toolbar {
            ToolbarItem(placement: .topBarLeading) {
                Button { services.showsSettings = true } label: {
                    Label("Settings", systemImage: "gearshape")
                }
            }
            ToolbarItem(placement: .topBarTrailing) {
                Picker("Group by", selection: $groupingRaw) {
                    Text("Date").tag(CullDaysModel.Grouping.date.rawValue)
                    Text("Place").tag(CullDaysModel.Grouping.place.rawValue)
                }
                .pickerStyle(.segmented)
                .frame(width: 128)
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
        .sheet(item: $sendAll) { launch in
            CullSendAllView(model: launch.model, onSent: {
                await services.cullDays.refresh()
                // What was sent no longer needs keeping, which may make room for other days.
                services.offline.sync()
            })
        }
    }

    /// The PC cannot be reached (and Work offline is off): the list says so, with Try now.
    private var showsUnreachable: Bool {
        let link = services.link
        if link.isWorkingOffline { return false }
        return link.state == .unreachable || (model.isServedOffline && model.phase == .loaded && !link.isOnline)
    }

    // MARK: Coming back

    /// Back from a day, culling may have moved its row (into In progress, or out of it when the
    /// day is finished) while the list kept its old offset, so the day is off screen. Take the
    /// list to the row's new place; a row that did not move leaves the list as it was.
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
            if section == .inProgress && !model.inProgress.prefix(previewCount).contains(where: { $0.id == from.day }) {
                showAllStarted = true
                await Task.yield()
            }
            proxy.scrollTo(RowID(section: section, day: from.day), anchor: .center)
        }
    }

    // MARK: Send all

    /// Send to Lightroom for every day with decisions not yet sent; shown when there are some.
    @ViewBuilder
    private var sendAllRow: some View {
        let waiting = model.unsentDays
        if !waiting.isEmpty {
            Button { openSendAll() } label: {
                HStack(spacing: 12) {
                    Image(systemName: "paperplane.fill")
                        .font(.title3)
                        .foregroundStyle(Color.accentColor)
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Send to Lightroom").font(.subheadline.weight(.semibold))
                        Text("\(waiting.count) day" + (waiting.count == 1 ? "" : "s") + " with decisions not sent yet")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                    Spacer(minLength: 0)
                    if openingSendAll {
                        ProgressView()
                    } else {
                        Image(systemName: "chevron.right").font(.footnote.weight(.semibold)).foregroundStyle(.tertiary)
                    }
                }
                .padding(12)
                .background(CullStyle.panel, in: RoundedRectangle(cornerRadius: 12))
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .disabled(openingSendAll)
            .padding(.top, 8)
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
        if grouping == .date && model.years.count > 1 {
            yearJumpBar(proxy: proxy)
        }
        sendAllRow
        preview("Favorites", model.favorites, in: .favorites, expanded: $showAllFavorites)
        preview("Nearly done", model.nearlyDone, in: .nearlyDone, expanded: $showAllNearlyDone)
        preview("In progress", model.inProgress, in: .inProgress, expanded: $showAllStarted)
        if grouping == .date {
            if !model.onThisDay.isEmpty {
                sectionLabel("On this day · earlier years")
                rows(model.onThisDay, in: .onThisDay)
            }
            ForEach(model.years) { year in
                yearSection(year)
            }
        } else {
            ForEach(model.places) { group in
                placeSection(group)
            }
        }
        if model.inProgress.isEmpty && model.onThisDay.isEmpty && model.years.isEmpty && model.places.isEmpty {
            Text(model.showCompleted ? "No days found." : "No unfinished days.")
                .foregroundStyle(.secondary)
                .frame(maxWidth: .infinity)
                .padding(.top, 60)
        }
    }

    @ViewBuilder
    private func preview(
        _ title: String, _ items: [CullDayRow], in section: CullDaysModel.ListSection, expanded: Binding<Bool>
    ) -> some View {
        if !items.isEmpty {
            HStack(alignment: .firstTextBaseline) {
                sectionLabel("\(title) · \(items.count)")
                Spacer()
                if items.count > previewCount {
                    Button(expanded.wrappedValue ? "Show less" : "Show all") {
                        expanded.wrappedValue.toggle()
                    }
                    .font(.subheadline.weight(.medium))
                    .frame(minHeight: 44)
                    .accessibilityLabel((expanded.wrappedValue ? "Show fewer " : "Show all ") + title.lowercased())
                }
            }
            rows(expanded.wrappedValue ? items : Array(items.prefix(previewCount)), in: section)
        }
    }

    private func yearJumpBar(proxy: ScrollViewProxy) -> some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                ForEach(model.years) { year in
                    let isOpen = model.isYearOpen(year.year)
                    Button {
                        withAnimation(.easeInOut(duration: 0.25)) {
                            model.openYear(year.year)
                            proxy.scrollTo(YearHeaderID(year: year.year), anchor: .top)
                        }
                    } label: {
                        Text(year.year)
                            .font(.caption.weight(.semibold))
                            .monospacedDigit()
                            .foregroundStyle(isOpen ? Color.white : Color.primary)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 6)
                            .background(
                                isOpen ? Color.accentColor : Color(.secondarySystemBackground),
                                in: Capsule()
                            )
                            .frame(minHeight: 36)
                            .contentShape(Capsule())
                    }
                    .buttonStyle(.plain)
                    .accessibilityLabel("Jump to \(year.year)")
                }
            }
            .padding(.vertical, 6)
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

    private func yearSection(_ year: CullYear) -> some View {
        let open = model.isYearOpen(year.year)
        return VStack(alignment: .leading, spacing: 0) {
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
                    Image(systemName: open ? "minus" : "plus").foregroundStyle(.secondary)
                }
                .padding(.vertical, 10)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityValue(open ? "Open" : "Closed")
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
            .padding(.top, 16)
            .padding(.bottom, 8)
            .padding(.horizontal, 4)
            .accessibilityAddTraits(.isHeader)
    }
}
