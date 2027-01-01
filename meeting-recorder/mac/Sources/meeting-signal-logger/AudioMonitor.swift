import AppKit
import CoreAudio
import Foundation
import SignalLog

final class AudioMonitor {
    private struct Property: Hashable {
        let object: AudioObjectID
        let selector: AudioObjectPropertySelector

        var address: AudioObjectPropertyAddress {
            AudioObjectPropertyAddress(mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                                       mElement: kAudioObjectPropertyElementMain)
        }

        func read<T>(_ initial: T) -> T? {
            var address = address
            var result = initial
            var size = UInt32(MemoryLayout<T>.size)
            let status = withUnsafeMutableBytes(of: &result) { bytes in
                AudioObjectGetPropertyData(object, &address, 0, nil, &size, bytes.baseAddress!)
            }
            return status == 0 ? result : nil
        }

        func string() -> String? {
            guard let value = read(nil as Unmanaged<CFString>?), let value else { return nil }
            let string = value.takeRetainedValue() as String
            return string.isEmpty ? nil : string
        }

        func objects() -> [AudioObjectID]? {
            var address = address
            var size: UInt32 = 0
            guard AudioObjectGetPropertyDataSize(object, &address, 0, nil, &size) == 0 else { return nil }
            let stride = MemoryLayout<AudioObjectID>.stride
            guard size > 0 else { return [] }
            var ids = [AudioObjectID](repeating: 0, count: Int(size) / stride)
            let status = ids.withUnsafeMutableBytes { bytes -> OSStatus in
                guard let base = bytes.baseAddress else { return -1 }
                return AudioObjectGetPropertyData(object, &address, 0, nil, &size, base)
            }
            return status == 0 ? Array(ids.prefix(Int(size) / stride)) : nil
        }
    }

    static let watched: Set<String> = [
        "com.microsoft.teams", "com.microsoft.teams2", "com.hnc.Discord", "com.discordapp.Discord",
        "com.apple.Safari", "com.google.Chrome", "org.mozilla.firefox", "com.microsoft.edgemac",
        "com.brave.Browser", "com.operasoftware.Opera", "com.vivaldi.Vivaldi", "company.thebrowser.Browser",
    ]

    private let system = AudioObjectID(kAudioObjectSystemObject)
    private let includeNames: Bool
    private let emit: (Event) -> Void
    private var diff = AudioDiff()
    private var listening: Set<Property> = []
    private var missingListener = false
    private var readError: String?
    private var sleeping = false
    private var input: DeviceState?
    private var output: DeviceState?
    private lazy var listener: AudioObjectPropertyListenerBlock = { [weak self] _, _ in self?.sample() }

    init(includeNames: Bool, emit: @escaping (Event) -> Void) {
        self.includeNames = includeNames
        self.emit = emit
    }

    func poll() {
        if missingListener || readError != nil { sample() }
    }

    func sleep() {
        sleeping = true
        diff = AudioDiff()
        input = nil
        output = nil
        updateListeners([])
    }

    func wake() {
        sleeping = false
        sample()
    }

    func sample() {
        guard !sleeping else { return }
        let list = Property(object: system, selector: kAudioHardwarePropertyProcessObjectList)
        let defaultInput = Property(object: system, selector: kAudioHardwarePropertyDefaultInputDevice)
        let defaultOutput = Property(object: system, selector: kAudioHardwarePropertyDefaultOutputDevice)
        var desired: Set<Property> = [list, defaultInput, defaultOutput]
        // Subscribe before the first read so changes during setup queue another sample.
        addListeners(desired)
        let ids = list.objects()
        let inputID = defaultInput.read(AudioObjectID(0))
        let outputID = defaultOutput.read(AudioObjectID(0))
        if let inputID, inputID != kAudioObjectUnknown {
            desired.insert(Property(object: inputID, selector: kAudioDevicePropertyDeviceIsRunningSomewhere))
        }
        for id in ids ?? [] {
            desired.insert(Property(object: id, selector: kAudioProcessPropertyIsRunningInput))
            desired.insert(Property(object: id, selector: kAudioProcessPropertyIsRunningOutput))
        }
        if ids == nil || inputID == nil { desired.formUnion(listening) }
        updateListeners(desired)

        var unavailable: [String] = []
        if ids == nil { unavailable.append("process list") }
        if inputID == nil { unavailable.append("default input") }
        if outputID == nil { unavailable.append("default output") }
        if let inputID { input = device(inputID, input: true, unavailable: &unavailable) }
        if let outputID { output = device(outputID, input: false, unavailable: &unavailable) }

        var observed: [AudioObjectID: ProcessState] = [:]
        for id in ids ?? [] {
            guard let state = process(id) else {
                unavailable.append("process state")
                continue
            }
            observed[id] = state
        }
        for event in diff.update(processIDs: ids.map { Set($0) }, observed: observed, input: input, output: output) {
            emit(event)
        }
        let error = unavailable.isEmpty ? nil : Set(unavailable).sorted().joined(separator: ", ")
        if readError != error {
            var event = Event(error == nil ? .audioReadRecovered : .audioReadError)
            event.text = error
            emit(event)
            readError = error
        }
    }

    private func addListeners(_ desired: Set<Property>) {
        for property in desired.subtracting(listening) {
            var address = property.address
            if AudioObjectAddPropertyListenerBlock(property.object, &address, .main, listener) == 0 {
                listening.insert(property)
            }
        }
    }

    private func updateListeners(_ desired: Set<Property>) {
        for property in listening.subtracting(desired) {
            var address = property.address
            _ = AudioObjectRemovePropertyListenerBlock(property.object, &address, .main, listener)
            listening.remove(property)
        }
        addListeners(desired)
        missingListener = !desired.isSubset(of: listening)
    }

    private func process(_ id: AudioObjectID) -> ProcessState? {
        guard let pid = Property(object: id, selector: kAudioProcessPropertyPID).read(pid_t(0)),
              let input = Property(object: id, selector: kAudioProcessPropertyIsRunningInput).read(UInt32(0)),
              let output = Property(object: id, selector: kAudioProcessPropertyIsRunningOutput).read(UInt32(0))
        else { return nil }
        let app = NSRunningApplication(processIdentifier: pid)
        let bundle = Property(object: id, selector: kAudioProcessPropertyBundleID).string() ?? app?.bundleIdentifier
        return ProcessState(pid: pid, bundleID: bundle, owningBundleID: owner(bundle: bundle, pid: pid, app: app),
                            runningInput: input != 0, runningOutput: output != 0)
    }

    private func owner(bundle: String?, pid: pid_t, app: NSRunningApplication?) -> String? {
        if let bundle, Self.watched.contains(bundle) { return bundle }
        // Prefer the enclosing running application's bundle over helper naming conventions.
        var executable = app?.executableURL?.path
        if executable == nil, pid > 0 {
            var path = [CChar](repeating: 0, count: 4096)
            let length = path.withUnsafeMutableBytes { proc_pidpath(pid, $0.baseAddress, UInt32($0.count)) }
            if length > 0 { executable = String(cString: path) }
        }
        if let executable {
            return NSWorkspace.shared.runningApplications.compactMap { running -> (String, String)? in
                guard let id = running.bundleIdentifier, Self.watched.contains(id),
                      let path = running.bundleURL?.path, executable.hasPrefix(path + "/")
                else { return nil }
                return (id, path)
            }.max(by: { $0.1.count < $1.1.count })?.0
        }
        return nil
    }

    private func device(_ id: AudioObjectID, input isInput: Bool, unavailable: inout [String]) -> DeviceState? {
        guard id != kAudioObjectUnknown else { return nil }
        let transport = Property(object: id, selector: kAudioDevicePropertyTransportType).read(UInt32(0))
        let running = isInput ? Property(object: id, selector: kAudioDevicePropertyDeviceIsRunningSomewhere).read(UInt32(0)) : nil
        if transport == nil || (isInput && running == nil) { unavailable.append("device state") }
        return DeviceState(objectID: id, transport: transport.map { value in
            if value == 0 { return "unknown" }
            let bytes = [24, 16, 8, 0].map { UInt8(truncatingIfNeeded: value >> $0) }
            return String(bytes: bytes, encoding: .ascii)?.trimmingCharacters(in: .whitespaces)
                ?? String(format: "0x%08X", value)
        }, name: includeNames ? Property(object: id, selector: kAudioObjectPropertyName).string() : nil,
           runningSomewhere: running.map { $0 != 0 })
    }
}
