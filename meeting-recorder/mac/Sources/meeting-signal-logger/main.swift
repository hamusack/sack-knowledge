import AppKit
import Foundation
import SignalLog

private let usage = """
Usage: meeting-signal-logger run [--log PATH] [--device-names]
       meeting-signal-logger mark [--log PATH] [--] TEXT
       meeting-signal-logger summary [--log PATH]
"""

private struct UsageError: Error, CustomStringConvertible {
    let description: String
}

private func run(log: JSONL, includeNames: Bool) {
    let session = UUID()
    func emit(_ event: Event) {
        var record = event
        record.session = session
        do { try log.append(record) }
        catch {
            FileHandle.standardError.write(Data("Cannot append log: \(error.localizedDescription)\n".utf8))
            exit(1)
        }
    }

    let workspace = NSWorkspace.shared
    let center = workspace.notificationCenter
    let audio = AudioMonitor(includeNames: includeNames, emit: emit)
    var lastFrontmost: String?
    var hasFrontmost = false
    func frontmost() {
        let id = workspace.frontmostApplication?.bundleIdentifier
        guard !hasFrontmost || id != lastFrontmost else { return }
        var event = Event(.frontmost)
        event.bundleID = id
        emit(event)
        hasFrontmost = true
        lastFrontmost = id
    }

    emit(Event(.start))
    let tokens = [
        center.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { _ in frontmost() },
        center.addObserver(forName: NSWorkspace.willSleepNotification, object: nil, queue: .main) { _ in
            emit(Event(.sleep))
            audio.sleep()
        },
        center.addObserver(forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { _ in
            emit(Event(.wake))
            audio.wake()
            frontmost()
        },
    ] + [(NSWorkspace.didLaunchApplicationNotification, Event.Kind.launch),
         (NSWorkspace.didTerminateApplicationNotification, Event.Kind.quit)].map { name, kind in
        center.addObserver(forName: name, object: nil, queue: .main) { notification in
            guard let app = notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication,
                  let id = app.bundleIdentifier, AudioMonitor.watched.contains(id) else { return }
            var event = Event(kind)
            event.bundleID = id
            emit(event)
            audio.sample()
        }
    }
    defer { tokens.forEach { center.removeObserver($0) } }
    frontmost()
    audio.sample()
    let polling = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { _ in audio.poll() }
    let heartbeat = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { _ in emit(Event(.heartbeat)) }
    defer {
        polling.invalidate()
        heartbeat.invalidate()
    }
    RunLoop.main.run()
}

private func main() throws {
    var arguments = Array(CommandLine.arguments.dropFirst())
    if arguments == ["--help"] || arguments == ["-h"] {
        print(usage)
        return
    }
    guard let command = arguments.first, ["run", "mark", "summary"].contains(command) else {
        throw UsageError(description: usage)
    }
    arguments.removeFirst()
    var logURL = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/meeting-signal-logger/signals.jsonl")
    var includeNames = false
    while let option = arguments.first, option.hasPrefix("--") {
        arguments.removeFirst()
        switch option {
        case "--log":
            guard let path = arguments.first, !path.isEmpty else { throw UsageError(description: usage) }
            arguments.removeFirst()
            logURL = URL(fileURLWithPath: (path as NSString).expandingTildeInPath)
        case "--device-names" where command == "run":
            includeNames = true
        case "--" where command == "mark":
            break
        default:
            throw UsageError(description: usage)
        }
        if option == "--" { break }
    }
    let log = JSONL(url: logURL)
    if command == "mark" {
        let annotation = arguments.joined(separator: " ")
        guard !annotation.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            throw UsageError(description: usage)
        }
        var event = Event(.mark)
        event.text = annotation
        try log.append(event)
        return
    }
    guard arguments.isEmpty else { throw UsageError(description: usage) }
    if command == "run" {
        run(log: log, includeNames: includeNames)
    } else {
        let date = ISO8601DateFormatter()
        date.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        for interval in microphoneIntervals(try log.read()) {
            let duration = String(format: "%.3f s", interval.seconds)
            let suffix = interval.incomplete ? "\t(incomplete)" : ""
            print("\(interval.app)\t\(date.string(from: interval.start.timestamp))\t\(date.string(from: interval.end.timestamp))\t\(duration)\(suffix)")
        }
    }
}

do { try main() }
catch {
    FileHandle.standardError.write(Data("\(error)\n".utf8))
    exit(1)
}
