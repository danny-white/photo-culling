import CullingBayCore
import SwiftUI
import UIKit

/// `Offline · 3 waiting to save`, while the queue cannot reach the server. The taps are safe:
/// they are kept on the phone and go out when the server answers again. With Work offline on it is
/// the orange Work offline capsule instead, `Working offline · 3 waiting to save`, with Go online.
struct CullOfflineBanner: View {
    @Environment(AppServices.self) private var services
    let queue: CullWriteQueue

    var body: some View {
        VStack(spacing: 3) {
            if services.link.isWorkingOffline {
                WorkingOfflineBar(waiting: queue.pending)
            } else if queue.isOffline {
                status(queue.pending > 0 ? "Offline · \(queue.pending) waiting to save" : "Offline")
            } else if let refusal = queue.refusal {
                status("PC refused: \(refusal)")
                if queue.pending > 0 { status("\(queue.pending) waiting to save") }
            }
            if let failure = queue.failure {
                HStack {
                    Text(failure.taps == 0 ? "Position not saved" :
                        failure.taps == 1 ? "1 tap not saved" : "\(failure.taps) taps not saved")
                        .fontWeight(.semibold)
                    Spacer()
                    Button("Dismiss") { queue.dismissFailure() }
                        .frame(minHeight: 44)
                }
                Text("PC refused: \(failure.reason)")
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.bottom, 6)
            }
            if let warning = queue.recoveryWarning { status(warning) }
            if let warning = services.offline.recoveryWarning { status(warning) }
        }
        .font(.caption.weight(.medium))
        .foregroundStyle(Color.yellow)
        .padding(.horizontal, 12)
    }

    private func status(_ text: String) -> some View {
        Text(text)
            .multilineTextAlignment(.center)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 3)
            .accessibilityAddTraits(.isStaticText)
    }
}

/// What the day just did (`Rejected DSC05050 · Undo`). It goes after about 4 s, or on a tap (a
/// toast with Undo stays while VoiceOver is running).
struct CullToastView: View {
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.accessibilityVoiceOverEnabled) private var voiceOverRunning
    let session: CullSessionModel

    var body: some View {
        ZStack {
            if let toast = session.toast {
                HStack(spacing: 12) {
                    Text(toast.text)
                        .font(.footnote)
                        .foregroundStyle(.white)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if toast.offersUndo {
                        Button("Undo") { session.undo() }
                            .font(.footnote.weight(.bold))
                            .foregroundStyle(Color.accentColor)
                            .frame(minHeight: 44)
                    }
                }
                .padding(.horizontal, 14)
                .padding(.vertical, 4)
                .frame(minHeight: 44)
                .background(Color(.systemGray5).opacity(0.97), in: RoundedRectangle(cornerRadius: 14))
                .contentShape(RoundedRectangle(cornerRadius: 14))
                .onTapGesture { session.dismissToast() }
                .id(toast.id)
                .transition(reduceMotion ? .opacity : .opacity.combined(with: .offset(y: 8)))
                .task(id: toast.id) {
                    // A newer toast restarts this task, so each one gets its own 4 s. One with Undo
                    // stays while VoiceOver runs: there is time to find the button.
                    guard let lifetime = toast.lifetime(voiceOverRunning: voiceOverRunning) else { return }
                    do { try await Task.sleep(for: lifetime) } catch { return }
                    session.dismissToast()
                }
                .onAppear { AccessibilityNotification.Announcement(toast.text).post() }
            }
        }
        .animation(reduceMotion ? nil : .easeOut(duration: 0.18), value: session.toast?.id)
    }
}
