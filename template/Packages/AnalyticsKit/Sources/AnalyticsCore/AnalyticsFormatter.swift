import Foundation
import CoreKit
import SharedHelpers

/// Internal multi-target module owned by the AnalyticsKit package.
public enum AnalyticsFormatter {
    public static func tag(for record: EventRecord) -> String {
        "\(StringNormalizer.cleanKey(record.source)):\(record.name)"
    }
}
