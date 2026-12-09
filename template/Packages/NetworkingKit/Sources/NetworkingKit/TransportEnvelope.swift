import Foundation
import CoreKit
import SharedHelpers

public struct TransportEnvelope: Equatable, Sendable {
    public let endpoint: String
    public let record: EventRecord

    public init(endpoint: String, record: EventRecord) {
        self.endpoint = StringNormalizer.cleanKey(endpoint)
        self.record = record
    }
}
