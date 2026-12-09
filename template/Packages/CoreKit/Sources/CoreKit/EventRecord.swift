import Foundation
import SharedHelpers

public struct EventRecord: Equatable, Sendable {
    public let name: String
    public let source: String

    public init(name: String, source: String = "default") {
        self.name = StringNormalizer.cleanKey(name)
        self.source = StringNormalizer.cleanKey(source)
    }

    public static func defaultEnvironmentName() -> String {
        guard let url = Bundle.module.url(forResource: "defaults", withExtension: "json"),
              let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: String],
              let env = object["environment"] else {
            return "unknown"
        }
        return env
    }
}
