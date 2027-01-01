import Darwin
import Foundation

package struct ProcessState: Codable, Equatable {
    package let pid: Int32
    package let bundleID: String?
    package let owningBundleID: String?
    package var runningInput: Bool
    package var runningOutput: Bool

    package init(pid: Int32, bundleID: String?, owningBundleID: String?, runningInput: Bool, runningOutput: Bool) {
        self.pid = pid
        self.bundleID = bundleID
        self.owningBundleID = owningBundleID
        self.runningInput = runningInput
        self.runningOutput = runningOutput
    }

    var app: String { owningBundleID ?? bundleID ?? "PID \(pid)" }
}

package struct DeviceState: Codable, Equatable {
    package let objectID: UInt32
    package let transport: String?
    package let name: String?
    package let runningSomewhere: Bool?

    package init(objectID: UInt32, transport: String?, name: String?, runningSomewhere: Bool?) {
        self.objectID = objectID
        self.transport = transport
        self.name = name
        self.runningSomewhere = runningSomewhere
    }
}

package struct Event: Codable {
    package enum Kind: String, Codable {
        case start, heartbeat, mark, process, inputDevice, outputDevice
        case frontmost, launch, quit, sleep, wake, audioReadError, audioReadRecovered
    }

    package let kind: Kind
    package let timestamp: Date
    package let monotonicNanoseconds: UInt64
    package var session: UUID?
    package var objectID: UInt32?
    package var process: ProcessState?
    package var device: DeviceState?
    package var bundleID: String?
    package var text: String?

    package init(_ kind: Kind, timestamp: Date = Date(), monotonicNanoseconds: UInt64 = DispatchTime.now().uptimeNanoseconds) {
        self.kind = kind
        self.timestamp = timestamp
        self.monotonicNanoseconds = monotonicNanoseconds
    }
}

package struct AudioDiff {
    private var processes: [UInt32: ProcessState] = [:]
    private var input: DeviceState?
    private var output: DeviceState?
    private var initialized = false

    package init() {}

    package mutating func update(
        processIDs: Set<UInt32>?, observed: [UInt32: ProcessState],
        input: DeviceState?, output: DeviceState?
    ) -> [Event] {
        var events: [Event] = []
        for id in processes.keys.sorted() where processIDs?.contains(id) == false {
            var event = Event(.process)
            event.objectID = id
            events.append(event)
            processes.removeValue(forKey: id)
        }
        for id in observed.keys.sorted() {
            guard let state = observed[id], processes[id] != state else { continue }
            var event = Event(.process)
            event.objectID = id
            event.process = state
            events.append(event)
            processes[id] = state
        }
        if !initialized || self.input != input {
            var event = Event(.inputDevice)
            event.device = input
            events.append(event)
        }
        if !initialized || self.output != output {
            var event = Event(.outputDevice)
            event.device = output
            events.append(event)
        }
        self.input = input
        self.output = output
        initialized = true
        return events
    }
}

package struct JSONL {
    private let url: URL

    package init(url: URL) { self.url = url }

    package func append(_ event: Event) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        encoder.dateEncodingStrategy = .custom { date, encoder in
            var value = encoder.singleValueContainer()
            try value.encode(formatter.string(from: date))
        }
        var data = try encoder.encode(event)
        data.append(0x0A)
        let descriptor = open(url.path, O_WRONLY | O_APPEND | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw failure() }
        defer { _ = close(descriptor) }
        while flock(descriptor, LOCK_EX) != 0 {
            guard errno == EINTR else { throw failure() }
        }
        try data.withUnsafeBytes { bytes in
            guard let base = bytes.baseAddress else { return }
            var offset = 0
            while offset < bytes.count {
                let count = write(descriptor, base.advanced(by: offset), bytes.count - offset)
                if count < 0 && errno == EINTR { continue }
                guard count > 0 else { throw failure() }
                offset += count
            }
        }
    }

    package func read() throws -> [Event] {
        let decoder = JSONDecoder()
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        decoder.dateDecodingStrategy = .custom { decoder in
            let value = try decoder.singleValueContainer()
            let string = try value.decode(String.self)
            guard let date = formatter.date(from: string) else {
                throw DecodingError.dataCorruptedError(in: value, debugDescription: "Invalid UTC timestamp")
            }
            return date
        }
        let data = try Data(contentsOf: url)
        // A concurrent append or interruption can leave a partial final line.
        guard let end = data.lastIndex(of: 0x0A) else { return [] }
        return try data[...end].split(separator: 0x0A).map { try decoder.decode(Event.self, from: Data($0)) }
    }

    private func failure() -> NSError {
        NSError(domain: NSPOSIXErrorDomain, code: Int(errno))
    }
}

package struct Interval {
    package let app: String
    package let start: Event
    package let end: Event
    package let incomplete: Bool

    package var seconds: Double {
        guard end.monotonicNanoseconds >= start.monotonicNanoseconds else { return 0 }
        return Double(end.monotonicNanoseconds - start.monotonicNanoseconds) / 1_000_000_000
    }
}

package func microphoneIntervals(_ events: [Event]) -> [Interval] {
    var result: [Interval] = []
    let sessions = Dictionary(grouping: events.compactMap { event in
        event.session.map { ($0, event) }
    }, by: { $0.0 })
    for entries in sessions.values {
        var active: [UInt32: String] = [:]
        var starts: [String: Event] = [:]
        for (_, event) in entries {
            if event.kind == .sleep {
                for (app, start) in starts {
                    result.append(Interval(app: app, start: start, end: event, incomplete: true))
                }
                active.removeAll()
                starts.removeAll()
            }
            guard event.kind == .process, let id = event.objectID else { continue }
            let previous = active[id]
            let current = event.process.flatMap { $0.runningInput ? $0.app : nil }
            guard previous != current else { continue }
            active[id] = current
            if let previous, !active.values.contains(previous), let start = starts.removeValue(forKey: previous) {
                result.append(Interval(app: previous, start: start, end: event, incomplete: false))
            }
            if let current, starts[current] == nil { starts[current] = event }
        }
        if let end = entries.last?.1 {
            for (app, start) in starts {
                result.append(Interval(app: app, start: start, end: end, incomplete: true))
            }
        }
    }
    return result.sorted { ($0.app, $0.start.timestamp) < ($1.app, $1.start.timestamp) }
}
