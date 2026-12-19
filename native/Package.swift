// swift-tools-version:6.0
import PackageDescription

let package = Package(
    name: "BlinkerNative",
    platforms: [.macOS("26.0")],
    targets: [
        .executableTarget(
            name: "blinkerd",
            path: "Sources/blinkerd",
            swiftSettings: [.unsafeFlags(["-Ounchecked"])],
            linkerSettings: [.unsafeFlags(["-Xlinker", "-sectcreate", "-Xlinker", "__TEXT", "-Xlinker", "__info_plist", "-Xlinker", "Sources/blinkerd/Info.plist"])]
        ),
        .executableTarget(name: "arena", path: "Sources/arena"),
    ],
    swiftLanguageModes: [.v5]
)
