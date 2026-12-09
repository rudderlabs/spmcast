import XCTest
@testable import CoreKit

final class CoreKitTests: XCTestCase {
    func testNormalizesEventFieldsAndLoadsResource() {
        let record = EventRecord(name: "  App_Opened  ", source: " iOS ")
        XCTAssertEqual(record.name, "app_opened")
        XCTAssertEqual(record.source, "ios")
        XCTAssertEqual(EventRecord.defaultEnvironmentName(), "production")
        XCTAssertNotNil(
            CoreKitVersion.current.range(of: #"^\d+\.\d+\.\d+$"#, options: .regularExpression),
            "CoreKitVersion.current must stay valid SemVer"
        )
    }
}
