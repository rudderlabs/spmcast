import XCTest
@testable import AnalyticsKit

final class AnalyticsKitTests: XCTestCase {
    func testBuildsEnvelopeAcrossThreeLayerDAG() {
        let client = AnalyticsClient(endpoint: "  /V1/Track ")
        let (envelope, tag) = client.makeEnvelope(eventName: " Purchase ", source: " Store ")
        XCTAssertEqual(envelope.endpoint, "/v1/track")
        XCTAssertEqual(tag, "store:purchase")
        XCTAssertNotNil(
            AnalyticsKitVersion.current.range(of: #"^\d+\.\d+\.\d+$"#, options: .regularExpression),
            "AnalyticsKitVersion.current must stay valid SemVer"
        )
    }
}
