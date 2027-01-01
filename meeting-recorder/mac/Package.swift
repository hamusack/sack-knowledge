// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "MeetingSignalLogger",
    platforms: [.macOS(.v26)],
    targets: [
        .target(name: "SignalLog"),
        .executableTarget(name: "meeting-signal-logger", dependencies: ["SignalLog"]),
        .testTarget(name: "SignalLogTests", dependencies: ["SignalLog"]),
    ],
    swiftLanguageModes: [.v5]
)
