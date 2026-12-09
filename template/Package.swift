// swift-tools-version: 5.9
import PackageDescription

// Development workspace manifest covering every package in the monorepo.
// Standalone release manifests are generated per package by `spmcast export`.
let package = Package(
    name: "AcmeSwiftMonorepo",
    platforms: [.iOS(.v15), .macOS(.v13)],
    products: [
        // @spmcast-products
        .library(name: "CoreKit", targets: ["CoreKit"]),
        .library(name: "NetworkingKit", targets: ["NetworkingKit"]),
        .library(name: "AnalyticsKit", targets: ["AnalyticsKit"]),
    ],
    dependencies: [
        // @spmcast-dependencies
    ],
    targets: [
        .target(
            name: "SharedHelpers",
            dependencies: [],
            path: "Shared/SharedHelpers/Sources/SharedHelpers"
        ),
        // @spmcast-targets
        .target(
            name: "CoreKit",
            dependencies: ["SharedHelpers"],
            path: "Packages/CoreKit/Sources/CoreKit",
            resources: [.process("Resources")]
        ),
        .testTarget(
            name: "CoreKitTests",
            dependencies: ["CoreKit"],
            path: "Packages/CoreKit/Tests/CoreKitTests"
        ),
        .target(
            name: "NetworkingKit",
            dependencies: ["CoreKit", "SharedHelpers"],
            path: "Packages/NetworkingKit/Sources/NetworkingKit"
        ),
        .testTarget(
            name: "NetworkingKitTests",
            dependencies: ["NetworkingKit"],
            path: "Packages/NetworkingKit/Tests/NetworkingKitTests"
        ),
        .target(
            name: "AnalyticsCore",
            dependencies: ["CoreKit", "SharedHelpers"],
            path: "Packages/AnalyticsKit/Sources/AnalyticsCore"
        ),
        .target(
            name: "AnalyticsKit",
            dependencies: ["AnalyticsCore", "NetworkingKit", "SharedHelpers"],
            path: "Packages/AnalyticsKit/Sources/AnalyticsKit"
        ),
        .testTarget(
            name: "AnalyticsKitTests",
            dependencies: ["AnalyticsKit"],
            path: "Packages/AnalyticsKit/Tests/AnalyticsKitTests"
        ),
    ]
)
