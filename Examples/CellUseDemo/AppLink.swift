import UIKit

@MainActor final class PairedLauncher {
    private var pendingLaunch: UInt64?
    private(set) var pickupMs: Int?
    private(set) var serviceMs: Int?
    func cancelLaunch() {
        if let id = pendingLaunch { _ = skydive_launch_poll(id,true) }
        pendingLaunch = nil
    }

    // The app service can bring an existing app forward without needing
    // that app to register a URL scheme. Only a fresh screen verifies it.
    func openTarget(_ target: UInt32, valid: () -> Bool) async throws -> (Bool,GlideReport.LinkPath) {
        pickupMs = nil
        serviceMs = nil
        try Task.checkCancellation()
        guard valid() else { throw GlideError("Launch cancelled.") }
        guard skydive_launch_available() else { return (false,.serviceUnavailable) }
        let id = skydive_launch_begin(target)
        guard id != 0 else { return (false,.launchExpired) }
        pendingLaunch = id
        defer {
            if pendingLaunch == id {
                let pickup = skydive_launch_ms(id,false)
                let service = skydive_launch_ms(id,true)
                if pickup >= 0 { pickupMs = Int(pickup) }
                if service >= 0 { serviceMs = Int(service) }
                cancelLaunch()
            }
        }
        let deadline = ContinuousClock.now.advanced(by:.milliseconds(4000))
        while pendingLaunch == id && valid() {
            try Task.checkCancellation()
            switch skydive_launch_poll(id,false) {
            case 1: return (true,.paired)
            case -2: return (false,.serviceUnavailable)
            case -3: return (false,.launchRejected)
            case 0:
                guard ContinuousClock.now < deadline else { return (false,.launchTimeout) }
                try await Task.sleep(for:.milliseconds(10))
            case -4: return (false,.launchTimeout)
            default: return (false,.launchExpired)
            }
        }
        throw GlideError("Launch cancelled.")
    }

    func openApp(_ app:QuickLaunch, valid: () -> Bool) async throws -> (Bool,GlideReport.LinkPath) {
        guard let target = app.pairedTarget else {
            pickupMs = nil
            serviceMs = nil
            try Task.checkCancellation()
            guard valid() else { throw GlideError("Launch cancelled.") }
            guard UIApplication.shared.applicationState == .active else { return (false,.launchExpired) }
            return (await UIApplication.shared.open(QuickLaunch.routineURL,options:[:]),.alarmShortcut)
        }
        return try await openTarget(target, valid: valid)
    }

    func openDirectApp(_ app: DirectAppLaunch, valid: () -> Bool) async throws -> (Bool, GlideReport.LinkPath) {
        try await openTarget(app.pairedTarget, valid: valid)
    }
}
