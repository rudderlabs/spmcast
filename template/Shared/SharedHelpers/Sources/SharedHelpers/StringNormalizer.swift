import Foundation

/// Shared internal helper vendored into published packages.
/// Must stay `package` or `internal` so vendored copies never leak public API symbols.
package enum StringNormalizer {
    package static func cleanKey(_ raw: String) -> String {
        raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    }
}
