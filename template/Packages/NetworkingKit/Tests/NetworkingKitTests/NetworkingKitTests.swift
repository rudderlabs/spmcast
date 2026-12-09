import XCTest
import CoreKit
@testable import NetworkingKit

final class NetworkingKitTests: XCTestCase {
    func testBuildsNormalizedEnvelope() {
        let record = EventRecord(name: "Checkout", source: "Web")
        let envelope = TransportEnvelope(endpoint: "  /V1/Batch ", record: record)
        XCTAssertEqual(envelope.endpoint, "/v1/batch")
        XCTAssertEqual(envelope.record.name, "checkout")
        XCTAssertNotNil(
            NetworkingKitVersion.current.range(of: #"^\d+\.\d+\.\d+$"#, options: .regularExpression),
            "NetworkingKitVersion.current must stay valid SemVer"
        )
    }
}
