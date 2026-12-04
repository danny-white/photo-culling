import SwiftUI
import UIKit

/// The system share sheet.
struct ActivityView: UIViewControllerRepresentable {
    let items: [URL]
    var onComplete: (@MainActor @Sendable (Bool) -> Void)?

    func makeUIViewController(context: Context) -> UIActivityViewController {
        let controller = UIActivityViewController(activityItems: items, applicationActivities: nil)
        if let onComplete {
            controller.completionWithItemsHandler = { @Sendable _, completed, _, _ in
                Task { @MainActor in onComplete(completed) }
            }
        }
        return controller
    }

    func updateUIViewController(_ controller: UIActivityViewController, context: Context) {}
}

@MainActor
enum SystemSettings {
    /// This app's page in the Settings app, where Photos access can be changed.
    static var appURL: URL? {
        URL(string: UIApplication.openSettingsURLString)
    }
}
