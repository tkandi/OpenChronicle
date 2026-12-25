import Darwin
import Foundation
import XCTest

@testable import OpenChronicleApp

final class RuntimeProbeTests: XCTestCase {
  private var root: URL!
  private var paths: RuntimePaths!

  override func setUpWithError() throws {
    root = FileManager.default.temporaryDirectory
      .appendingPathComponent(UUID().uuidString, isDirectory: true)
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    paths = RuntimePaths(root: root)
    try FileManager.default.createDirectory(
      at: paths.logsDirectory,
      withIntermediateDirectories: true
    )
    try FileManager.default.createDirectory(
      at: paths.captureBuffer,
      withIntermediateDirectories: true
    )
  }

  override func tearDownWithError() throws {
    try? FileManager.default.removeItem(at: root)
  }

  func testSnapshotRecognizesCurrentProcessAsManaged() throws {
    let pid = getpid()
    try Data("\(pid)\n".utf8).write(to: paths.pidFile)
    let snapshot = RuntimeProbe(paths: paths).snapshot(managedPID: pid)

    XCTAssertTrue(snapshot.isRunning)
    XCTAssertEqual(snapshot.pid, pid)
    XCTAssertEqual(snapshot.owner, .app)
  }

  func testSnapshotIgnoresStalePID() throws {
    try Data("999999\n".utf8).write(to: paths.pidFile)
    let snapshot = RuntimeProbe(paths: paths).snapshot(managedPID: nil)

    XCTAssertFalse(snapshot.isRunning)
    XCTAssertNil(snapshot.pid)
    XCTAssertEqual(snapshot.owner, .stopped)
  }

  func testPauseAndLatestCaptureAreReported() throws {
    let fileName = "2026-07-15T18-18-29p08-00.json"
    let capture = paths.captureBuffer.appendingPathComponent(fileName)
    try Data("{}".utf8).write(to: capture)
    try Data("paused".utf8).write(to: paths.pausedFlag)
    let log = "2026-07-15 18:18:29 [INFO] capture ok: \(fileName) trigger=manual\n"
    try Data(log.utf8).write(to: paths.captureLog)

    let snapshot = RuntimeProbe(paths: paths).snapshot(managedPID: nil)

    XCTAssertTrue(snapshot.isPaused)
    XCTAssertEqual(snapshot.lastCaptureFileName, fileName)
    XCTAssertNotNil(snapshot.lastCaptureDate)
  }

  func testBackendLocatorUsesExplicitOverrideFirst() throws {
    let executable = root.appendingPathComponent("openchronicle")
    FileManager.default.createFile(atPath: executable.path, contents: Data("#!/bin/sh\n".utf8))
    try FileManager.default.setAttributes(
      [.posixPermissions: 0o755],
      ofItemAtPath: executable.path
    )
    let locator = BackendLocator(
      environment: ["OPENCHRONICLE_BIN": executable.path],
      homeDirectory: root,
      bundleResources: nil
    )

    XCTAssertEqual(locator.locate()?.executableURL, executable)
  }

  func testWarningLogIsNotReportedAsSuccessfulCapture() throws {
    try Data("2026-10-26 18:00:00 [WARNING] capture skipped\n".utf8).write(to: paths.captureLog)
    let snapshot = RuntimeProbe(paths: paths).snapshot(managedPID: nil)
    XCTAssertNil(snapshot.lastCaptureDate)
    XCTAssertNil(snapshot.lastCaptureFileName)
  }

  private func storeHealth(_ fields: [String: Any]) throws -> URL {
    try FileManager.default.createDirectory(at: paths.runtimeDirectory, withIntermediateDirectories: true)
    let url = paths.runtimeDirectory.appendingPathComponent("pipeline-health.json")
    try JSONSerialization.data(withJSONObject: fields).write(to: url)
    return url
  }

  func testDisabledAndReenabledInspectionIgnoreResidualBacklog() throws {
    let probe = RuntimeProbe(paths: paths)
    for text in ["[capture]\ncontent_privacy_enabled = false # disabled\n",
                 "capture.content_privacy_enabled = false\n", "[capture]\n"] {
      try Data(text.utf8).write(to: paths.configFile)
      _ = try storeHealth(["time": Date().timeIntervalSince1970, "state": "blocked", "pending_count": 9])
      let off = probe.snapshot(managedPID: nil)
      XCTAssertEqual(off.pipelineState, "disabled")
      XCTAssertEqual(off.pendingCaptures, 0)
    }

    try Data("[capture]\ncontent_privacy_enabled = true\n".utf8).write(to: paths.configFile)
    let old = try storeHealth(["time": Date().timeIntervalSince1970, "state": "blocked", "pending_count": 9])
    try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -5)], ofItemAtPath: old.path)
    XCTAssertNil(probe.snapshot(managedPID: nil).pipelineState)
    _ = try storeHealth(["time": Date().timeIntervalSince1970, "state": "disabled"])
    XCTAssertNil(probe.snapshot(managedPID: nil).pipelineState)
    let fresh = try storeHealth(["time": Date().timeIntervalSince1970, "state": "ready", "pending_count": 3])
    XCTAssertEqual(probe.snapshot(managedPID: nil).pendingCaptures, 3)
    try Data("999999".utf8).write(to: paths.pidFile)
    try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -5)], ofItemAtPath: fresh.path)
    XCTAssertNil(probe.snapshot(managedPID: nil).pipelineState)
  }

  func testUnusableHealthNeverReportsLiveWork() throws {
    try Data("[capture]\ncontent_privacy_enabled = true\n".utf8).write(to: paths.configFile)
    let probe = RuntimeProbe(paths: paths)
    let t = Date().timeIntervalSince1970
    let base: [String: Any] = ["state": "blocked", "time": t, "pending_count": 4]
    let invalid: [[String: Any]] = [
      ["time": t + 5], ["time": t - 180], ["time": "bad"], ["time": true],
      ["state": "bad"], ["pending_count": -1], ["pending_count": true],
      ["alerts": NSNull()], ["pending_count": NSNull()],
      ["alerts": [1]], ["alerts": [["code": "privacy_unavailable"]]],
    ]
    for fields in invalid {
      _ = try storeHealth(base.merging(fields) { _, new in new })
      let snapshot = probe.snapshot(managedPID: nil)
      XCTAssertNil(snapshot.pipelineState)
      XCTAssertEqual(snapshot.pendingCaptures, 0)
    }
  }

  func testOnlyTOMLBooleansInCaptureCanEnableLegacyHealth() throws {
    let probe = RuntimeProbe(paths: paths)
    let values = [
      ("capture = { content_privacy_enabled = true }\n", true),
      ("capture = { fps = 3, content_privacy_enabled = true } # enabled\n", true),
      ("[capture]\ncontent_privacy_enabled = \"true\"\n", false),
      ("notes = \"\"\"\n[capture]\ncontent_privacy_enabled = true\n\"\"\"\n", false),
      ("notes = '''\n[capture]\ncontent_privacy_enabled = true\n'''\n[capture]\ncontent_privacy_enabled=false", false),
      ("# [capture]\n[other]\ncontent_privacy_enabled = true", false),
    ]
    for (text, enabled) in values {
      try Data(text.utf8).write(to: paths.configFile)
      _ = try storeHealth(["time": Date().timeIntervalSince1970, "state": "blocked", "pending_count": 2])
      XCTAssertEqual(probe.snapshot(managedPID: nil).pipelineState, enabled ? "blocked" : "disabled")
    }
  }

  func testPrivacyNotificationMustStillMatchCurrentAlarmAtDelivery() throws {
    let probe = RuntimeProbe(paths: paths)
    let timestamp = "2026-07-18T20:00:00+08:00"
    let now = try XCTUnwrap(ISO8601DateFormatter().date(from: "2026-07-18T12:00:00Z"))
    try Data("capture.content_privacy_enabled=true".utf8).write(to: paths.configFile)
    let alert = ["code": "privacy_unavailable", "message": "synthetic"]
    let data: [String: Any] = ["time": now.timeIntervalSince1970, "state": "blocked", "alerts": [alert]]
    _ = try storeHealth(data)
    func allowed(_ age: Double, _ message: String = "synthetic") -> Bool {
      probe.allowsPrivacyNotification(timestamp: timestamp, message: message, now: now.addingTimeInterval(age))
    }
    XCTAssertTrue(allowed(0))
    XCTAssertTrue(allowed(179.99))
    XCTAssertFalse(allowed(-1))
    XCTAssertFalse(allowed(180))
    XCTAssertFalse(allowed(10, "other"))
    _ = try storeHealth(data.merging(["state": "ready"]) { _, new in new })
    XCTAssertFalse(allowed(10))
    try Data("capture.content_privacy_enabled=false".utf8).write(to: paths.configFile)
    _ = try storeHealth(data)
    XCTAssertFalse(allowed(10))
  }

  func testHealthUsesEpochSecondsAndHalfOpenThreeMinuteWindow() throws {
    let now = Date(timeIntervalSince1970: 1_800_000_000)
    let probe = RuntimeProbe(paths: paths)
    try Data("[\"capture\"]\n'content_privacy_enabled' = true # on\n".utf8).write(to: paths.configFile)
    for age in [-0.1, 0, 179.99, 180, 180.01] {
      _ = try storeHealth(["time": now.timeIntervalSince1970 - age, "state": "blocked", "pending_count": 7])
      let value = probe.snapshot(managedPID: nil, now: now)
      let fresh = age >= 0 && age < 180
      XCTAssertEqual(value.pipelineState, fresh ? "blocked" : nil)
      XCTAssertEqual(value.pendingCaptures, fresh ? 7 : 0)
    }
  }

  func testReplayUsesOriginalCaptureTimeAndReportsBlockedPipeline() throws {
    try Data("[capture]\ncontent_privacy_enabled = true\n".utf8).write(to: paths.configFile)
    let fileName = "2026-10-24T21-18-13p08-00.json"
    let capture = paths.captureBuffer.appendingPathComponent(fileName)
    try Data(#"{"timestamp":"2026-10-24T21:18:13+08:00"}"#.utf8).write(to: capture)
    try Data("2026-10-26 18:00:00 [INFO] capture ok: \(fileName)\n".utf8).write(to: paths.captureLog)
    try FileManager.default.createDirectory(at: paths.runtimeDirectory, withIntermediateDirectories: true)
    let health: [String: Any] = ["time": Date().timeIntervalSince1970, "state": "blocked", "pending_count": 1437]
    try JSONSerialization.data(withJSONObject: health).write(to: paths.runtimeDirectory.appendingPathComponent("pipeline-health.json"))
    let snapshot = RuntimeProbe(paths: paths).snapshot(managedPID: nil)
    XCTAssertEqual(snapshot.lastCaptureDate, ISO8601DateFormatter().date(from: "2026-10-24T21:18:13+08:00"))
    XCTAssertEqual(snapshot.pipelineState, "blocked")
    XCTAssertEqual(snapshot.pendingCaptures, 1437)
  }

  @MainActor
  func testBackendControllerHostsForegroundChildAndStopsIt() async throws {
    let executable = root.appendingPathComponent("fake-openchronicle")
    let script = """
      #!/bin/sh
      mkdir -p "$OPENCHRONICLE_ROOT/logs"
      echo $$ > "$OPENCHRONICLE_ROOT/.pid"
      trap 'rm -f "$OPENCHRONICLE_ROOT/.pid"; exit 0' TERM INT
      while true; do sleep 0.1; done
      """
    try Data(script.utf8).write(to: executable)
    try FileManager.default.setAttributes(
      [.posixPermissions: 0o755],
      ofItemAtPath: executable.path
    )
    let locator = BackendLocator(
      environment: ["OPENCHRONICLE_BIN": executable.path],
      homeDirectory: root,
      bundleResources: nil
    )
    let controller = BackendController(paths: paths, locator: locator)

    controller.startBackend()
    for _ in 0..<30 where !controller.snapshot.isRunning {
      try await Task.sleep(nanoseconds: 100_000_000)
      controller.refresh()
    }

    XCTAssertTrue(controller.snapshot.isRunning)
    XCTAssertEqual(controller.snapshot.owner, .app)
    let firstPID = try XCTUnwrap(controller.snapshot.pid)

    controller.restartBackend()
    for _ in 0..<50 {
      try await Task.sleep(nanoseconds: 100_000_000)
      controller.refresh()
      if controller.snapshot.isRunning, controller.snapshot.pid != firstPID {
        break
      }
    }

    XCTAssertTrue(controller.snapshot.isRunning)
    XCTAssertEqual(controller.snapshot.owner, .app)
    XCTAssertNotEqual(controller.snapshot.pid, firstPID)

    controller.stopBackend()
    for _ in 0..<40 where controller.snapshot.isRunning {
      try await Task.sleep(nanoseconds: 100_000_000)
      controller.refresh()
    }

    XCTAssertFalse(controller.snapshot.isRunning)
    controller.shutdownManagedBackend()
  }

  @MainActor
  func testBackendStartIsDeduplicatedBeforePIDFileAppears() async throws {
    let executable = root.appendingPathComponent("slow-openchronicle")
    let launches = root.appendingPathComponent("launches")
    let script = """
      #!/bin/sh
      echo launch >> "$OPENCHRONICLE_ROOT/launches"
      sleep 0.4
      echo $$ > "$OPENCHRONICLE_ROOT/.pid"
      trap 'rm -f "$OPENCHRONICLE_ROOT/.pid"; exit 0' TERM INT
      while true; do sleep 0.1; done
      """
    try Data(script.utf8).write(to: executable)
    try FileManager.default.setAttributes(
      [.posixPermissions: 0o755],
      ofItemAtPath: executable.path
    )
    let locator = BackendLocator(
      environment: ["OPENCHRONICLE_BIN": executable.path],
      homeDirectory: root,
      bundleResources: nil
    )
    let controller = BackendController(paths: paths, locator: locator)
    defer { controller.shutdownManagedBackend() }

    controller.startBackend()
    controller.startBackend()
    for _ in 0..<20 where !FileManager.default.fileExists(atPath: launches.path) {
      try await Task.sleep(nanoseconds: 50_000_000)
    }

    let launchText = try String(contentsOf: launches, encoding: .utf8)
    XCTAssertEqual(launchText.split(separator: "\n").count, 1)

    for _ in 0..<20 where !controller.snapshot.isRunning {
      try await Task.sleep(nanoseconds: 100_000_000)
      controller.refresh()
    }
    XCTAssertTrue(controller.snapshot.isRunning)

    controller.stopBackend()
    for _ in 0..<30 where controller.snapshot.isRunning {
      try await Task.sleep(nanoseconds: 100_000_000)
      controller.refresh()
    }
  }
}
