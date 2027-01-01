import Foundation
import SignalLog
import Testing

private func process(_ pid: Int32, input: Bool = true, output: Bool = false) -> ProcessState {
    ProcessState(pid: pid, bundleID: "example.helper", owningBundleID: "example.browser",
                 runningInput: input, runningOutput: output)
}

@Test func snapshotsLogOnlyChangesAndPreserveUnreadProcess() {
    var diff = AudioDiff()
    let input = DeviceState(objectID: 8, transport: "usb", name: nil, runningSomewhere: true)
    let initial = diff.update(processIDs: [3], observed: [3: process(20)], input: input, output: nil)
    #expect(initial.map(\.kind) == [.process, .inputDevice, .outputDevice])
    #expect(diff.update(processIDs: nil, observed: [:], input: input, output: nil).isEmpty)
    #expect(diff.update(processIDs: [3], observed: [:], input: input, output: nil).isEmpty)
    let outputStarted = diff.update(processIDs: [3], observed: [3: process(20, output: true)], input: input, output: nil)
    #expect(outputStarted.first?.process?.runningOutput == true)
    let removed = diff.update(processIDs: [], observed: [:], input: nil, output: nil)
    #expect(removed.map(\.kind) == [.process, .inputDevice])
    #expect(removed.first?.objectID == 3)
    #expect(removed.first?.process == nil)
}

@Test func summaryCombinesHelpersAndClosesAtSleepAndEnd() {
    let session = UUID()
    func event(_ kind: Event.Kind, _ seconds: UInt64, id: UInt32? = nil, state: ProcessState? = nil) -> Event {
        var event = Event(kind, timestamp: Date(timeIntervalSince1970: Double(seconds)),
                          monotonicNanoseconds: seconds * 1_000_000_000)
        event.session = session
        event.objectID = id
        event.process = state
        return event
    }
    let intervals = microphoneIntervals([
        event(.process, 1, id: 10, state: process(20)),
        event(.process, 2, id: 11, state: process(21)),
        event(.process, 3, id: 10, state: process(20, input: false)),
        event(.process, 5, id: 11),
        event(.process, 6, id: 10, state: process(20)),
        event(.sleep, 7),
        event(.wake, 8),
        event(.process, 9, id: 10, state: process(20)),
        event(.heartbeat, 11),
    ])
    #expect(intervals.map(\.app) == Array(repeating: "example.browser", count: 3))
    #expect(intervals.map(\.seconds) == [4, 1, 2])
    #expect(intervals.map(\.incomplete) == [false, true, true])
}

@Test func jsonlRoundTripKeepsAnnotationsOnOneLine() throws {
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: directory) }
    let url = directory.appendingPathComponent("signals.jsonl")
    let log = JSONL(url: url)
    let timestamp = Date(timeIntervalSince1970: 10.125)
    var annotation = Event(.mark, timestamp: timestamp, monotonicNanoseconds: 123)
    annotation.text = "joined\nmuted"
    try log.append(annotation)
    try log.append(Event(.heartbeat))
    let lines = try String(contentsOf: url, encoding: .utf8).split(separator: "\n")
    #expect(lines.count == 2)
    #expect(lines[0].contains("1970-01-01T00:00:10.125Z"))
    let events = try log.read()
    #expect(events.map(\.kind) == [.mark, .heartbeat])
    #expect(events.first?.text == annotation.text)
    #expect(events.first?.timestamp == timestamp)
    #expect(events.first?.monotonicNanoseconds == 123)
}
