import Foundation
import AnalyticsCore
import CoreKit
import NetworkingKit
import SharedHelpers

public struct AnalyticsClient: Sendable {
    public let endpoint: String

    public init(endpoint: String = "/v1/track") {
        self.endpoint = StringNormalizer.cleanKey(endpoint)
    }

    public func makeEnvelope(eventName: String, source: String = "app") -> (TransportEnvelope, String) {
        let record = EventRecord(name: eventName, source: source)
        let envelope = TransportEnvelope(endpoint: endpoint, record: record)
        let tag = AnalyticsFormatter.tag(for: record)
        return (envelope, tag)
    }
}
