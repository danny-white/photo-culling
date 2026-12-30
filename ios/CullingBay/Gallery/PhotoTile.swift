import CullingBayCore
import SwiftUI

/// One square thumbnail in a results grid, with its date (when the results span days), what stack
/// it stands for, and a tick while it is selected.
struct PhotoTile: View {
    @Environment(AppServices.self) private var services
    let photo: Photo
    let showsDate: Bool
    let isSelecting: Bool
    let isSelected: Bool
    let onLoad: (() -> Void)?

    var body: some View {
        Color.clear
            .aspectRatio(1, contentMode: .fit)
            .overlay {
                RemoteImage(url: services.client.imageURL(id: photo.id, size: .thumb), onLoad: onLoad)
            }
            .overlay(alignment: .bottomLeading) {
                let date = GalleryFormat.shortDate(photo.date)
                if showsDate, !date.isEmpty {
                    Text(date)
                        .font(.caption2.weight(.semibold))
                        .foregroundStyle(.white)
                        .shadow(color: .black, radius: 2, y: 1)
                        .padding(.leading, 5)
                        .padding(.bottom, 4)
                }
            }
            .overlay(alignment: .bottomTrailing) {
                if let stack = photo.stack {
                    StackBadge(merged: stack.mergedLabel, count: stack.count).padding(3)
                }
            }
            .overlay {
                if isSelected {
                    ZStack {
                        Color.black.opacity(0.35)
                        Image(systemName: "checkmark.circle.fill")
                            .font(.title)
                            .foregroundStyle(.white, Color.accentColor)
                    }
                } else if isSelecting {
                    Image(systemName: "circle")
                        .font(.title3)
                        .foregroundStyle(.white)
                        .shadow(color: .black, radius: 2)
                        .padding(6)
                        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing)
                }
            }
            .clipShape(RoundedRectangle(cornerRadius: 3))
            .contentShape(Rectangle())
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(accessibilityText)
            .accessibilityAddTraits(.isButton)
            .accessibilityAddTraits(isSelected ? .isSelected : [])
    }

    private var accessibilityText: String { GalleryFormat.tileDescription(photo) }
}

/// What a tile stands for: `HDR` or `Pano` for a merge, else how many frames the stack has.
struct StackBadge: View {
    let merged: String?
    let count: Int

    var body: some View {
        HStack(spacing: 2) {
            if merged == nil { Image(systemName: "rectangle.stack") }
            Text(merged ?? "\(count)")
        }
        .font(.system(size: 9, weight: .bold))
        .foregroundStyle(.white)
        .padding(.horizontal, 5)
        .padding(.vertical, 2)
        .background(Color.black.opacity(0.75), in: Capsule())
    }
}
