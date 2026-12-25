import Darwin
import Foundation

enum RuntimeOwner: Equatable {
  case stopped
  case app
  case external

  var label: String {
    switch self {
    case .stopped:
      return "Stopped"
    case .app:
      return "Managed by OpenChronicle.app"
    case .external:
      return "Started outside the app"
    }
  }
}

struct RuntimeSnapshot: Equatable {
  var pid: Int32?
  var isRunning: Bool
  var isPaused: Bool
  var owner: RuntimeOwner
  var lastCaptureDate: Date?
  var lastCaptureFileName: String?
  var pipelineState: String? = nil
  var pendingCaptures: Int = 0

  static let stopped = RuntimeSnapshot(
    pid: nil,
    isRunning: false,
    isPaused: false,
    owner: .stopped,
    lastCaptureDate: nil,
    lastCaptureFileName: nil
  )
}

struct RuntimePaths {
  let root: URL

  var pidFile: URL { root.appendingPathComponent(".pid") }
  var pausedFlag: URL { root.appendingPathComponent(".paused") }
  var configFile: URL { root.appendingPathComponent("config.toml") }
  var captureBuffer: URL { root.appendingPathComponent("capture-buffer", isDirectory: true) }
  var logsDirectory: URL { root.appendingPathComponent("logs", isDirectory: true) }
  var eventsDirectory: URL { root.appendingPathComponent("events", isDirectory: true) }
  var runtimeDirectory: URL { root.appendingPathComponent("runtime", isDirectory: true) }
  var privacyDiagnosticsSocket: URL {
    runtimeDirectory.appendingPathComponent("privacy-diagnostics.sock")
  }
  var captureLog: URL { logsDirectory.appendingPathComponent("capture.log") }
  var appHostLog: URL { logsDirectory.appendingPathComponent("app-host.log") }
  var modelFailureEvents: URL {
    eventsDirectory.appendingPathComponent("model-failures.jsonl")
  }

  static func live(fileManager: FileManager = .default) -> RuntimePaths {
    if let override = ProcessInfo.processInfo.environment["OPENCHRONICLE_ROOT"],
      !override.isEmpty
    {
      return RuntimePaths(
        root: URL(fileURLWithPath: NSString(string: override).expandingTildeInPath)
      )
    }
    return RuntimePaths(
      root: fileManager.homeDirectoryForCurrentUser.appendingPathComponent(
        ".openchronicle",
        isDirectory: true
      )
    )
  }
}

struct RuntimeProbe {
  let paths: RuntimePaths
  var fileManager: FileManager = .default

  func snapshot(managedPID: Int32?, now: Date = Date()) -> RuntimeSnapshot {
    let pid = readPID()
    let running = pid.map(Self.isProcessAlive) ?? false
    let capture = latestCaptureFromLog()
    let pipeline = pipelineHealth(now: now)
    let owner: RuntimeOwner
    if !running {
      owner = .stopped
    } else if pid == managedPID {
      owner = .app
    } else {
      owner = .external
    }

    return RuntimeSnapshot(
      pid: running ? pid : nil,
      isRunning: running,
      isPaused: fileManager.fileExists(atPath: paths.pausedFlag.path),
      owner: owner,
      lastCaptureDate: capture.date,
      lastCaptureFileName: capture.fileName,
      pipelineState: pipeline.state,
      pendingCaptures: pipeline.pending
    )
  }

  func readPID() -> Int32? {
    guard let data = try? Data(contentsOf: paths.pidFile),
      let value = String(data: data, encoding: .utf8)?.trimmingCharacters(
        in: .whitespacesAndNewlines
      ),
      let pid = Int32(value),
      pid > 0
    else {
      return nil
    }
    return pid
  }

  static func isProcessAlive(_ pid: Int32) -> Bool {
    guard pid > 0 else { return false }
    if Darwin.kill(pid, 0) == 0 {
      return true
    }
    return errno == EPERM
  }

  func latestCaptureFromLog() -> (date: Date?, fileName: String?) {
    guard let handle = try? FileHandle(forReadingFrom: paths.captureLog) else {
      return (nil, nil)
    }
    defer { try? handle.close() }

    guard let attributes = try? fileManager.attributesOfItem(atPath: paths.captureLog.path),
      let sizeNumber = attributes[.size] as? NSNumber
    else {
      return (nil, nil)
    }

    let size = sizeNumber.uint64Value
    let tailSize = min(size, 64 * 1024)
    do {
      try handle.seek(toOffset: size - tailSize)
      let data = try handle.readToEnd() ?? Data()
      guard let text = String(data: data, encoding: .utf8) else {
        return (nil, nil)
      }
      for line in text.split(separator: "\n", omittingEmptySubsequences: true).reversed() {
        guard let marker = line.range(of: "capture ok: ") else { continue }
        let suffix = line[marker.upperBound...]
        guard let token = suffix.split(whereSeparator: \.isWhitespace).first else { continue }
        let fileName = String(token)
        let captureURL = paths.captureBuffer.appendingPathComponent(fileName)
        if let data = try? Data(contentsOf: captureURL), data.count < 2_000_000,
          let payload = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let timestamp = payload["timestamp"] as? String,
          let date = captureDate(timestamp)
        {
          return (date, fileName)
        }
        let stem = String(fileName.dropLast(5))
        let pattern = #"^(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})(\.\d+)?([pm])(\d{2})-(\d{2})$"#
        let iso = stem.replacingOccurrences(of: pattern, with: "$1T$2:$3:$4$5$6$7:$8", options: .regularExpression)
          .replacingOccurrences(of: "p", with: "+").replacingOccurrences(of: "m", with: "-")
        return (captureDate(iso), fileName)
      }
      return (nil, nil)
    } catch {
      return (nil, nil)
    }
  }

  private func captureDate(_ timestamp: String) -> Date? {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let date = formatter.date(from: timestamp) { return date }
    formatter.formatOptions = [.withInternetDateTime]
    return formatter.date(from: timestamp)
  }

  // Older snapshots don't identify the config revision. Only recognize a literal
  // capture switch there, ignoring comments, quoted values and multiline strings.
  private static let tomlLiterals = try! NSRegularExpression(
    pattern: #"#.*|"""(?:\\[\s\S]|(?!""")[\s\S])*"""|'''[\s\S]*?'''|"(?:\\.|[^"\\])*"|'[^']*'"#
  )

  private func legacyInspectionEnabled() -> Bool {
    guard let text = try? String(contentsOf: paths.configFile, encoding: .utf8) else { return false }
    let clean = NSMutableString(string: text)
    let range = NSRange(location: 0, length: clean.length)
    for match in Self.tomlLiterals.matches(in: text, range: range).reversed() {
      let token = clean.substring(with: match.range)
      let name = String(token.dropFirst().dropLast())
      let isKey = name == "capture" || name == "content_privacy_enabled"
      clean.replaceCharacters(in: match.range, with: token.hasPrefix("#") ? "" : (isKey ? name : "_"))
    }
    var section = ""
    for raw in (clean as String).split(whereSeparator: \.isNewline) {
      let line = raw.filter { !$0.isWhitespace }
      if line.hasPrefix("[") { section = line; continue }
      let flag = "content_privacy_enabled=true"
      if section == "[capture]" && line == flag { return true }
      if section.isEmpty {
        if line == "capture." + flag { return true }
        if line.hasPrefix("capture={"), line.hasSuffix("}") {
          let fields = line.dropFirst("capture={".count).dropLast()
          return !fields.contains("{") && fields.split(separator: ",").contains(Substring(flag))
        }
      }
    }
    return false
  }

  private struct PipelineHealth: Decodable {
    struct Alert: Decodable {
      let code: String
      let message: String
      var valid: Bool {
        ["privacy_unavailable", "queue_expiring", "queue_capacity", "records_lost"].contains(code)
          && !message.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
      }
    }
    let time: Double
    let state: String
    let pending: Int
    let alerts: [Alert]
    let configRevision: Int64?

    enum Keys: String, CodingKey { case time, state, pending_count, alerts, config_mtime_ns }

    init(from decoder: Decoder) throws {
      let fields = try decoder.container(keyedBy: Keys.self)
      time = try fields.decode(Double.self, forKey: .time)
      state = try fields.decode(String.self, forKey: .state)
      pending = fields.contains(.pending_count) ? try fields.decode(Int.self, forKey: .pending_count) : 0
      alerts = fields.contains(.alerts) ? try fields.decode([Alert].self, forKey: .alerts) : []
      configRevision = try fields.decodeIfPresent(Int64.self, forKey: .config_mtime_ns)
    }
  }

  private func modified(_ url: URL) -> Int64? {
    var info = stat()
    guard stat(url.path, &info) == 0 else { return nil }
    return Int64(info.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(info.st_mtimespec.tv_nsec)
  }

  private func pipelineHealth(now: Date) -> (state: String?, pending: Int, alerts: [PipelineHealth.Alert]) {
    let url = paths.runtimeDirectory.appendingPathComponent("pipeline-health.json")
    let unknown: (String?, Int, [PipelineHealth.Alert]) = (nil, 0, [])
    guard let modifiedAt = modified(url),
      let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize, size < 32_000,
      let data = try? Data(contentsOf: url), data.count < 32_000,
      let value = try? JSONDecoder().decode(PipelineHealth.self, from: data)
    else { return unknown }
    let config = modified(paths.configFile)
    // The producer already parsed this exact TOML revision. Do not run a CLI on every menu poll.
    if let revision = value.configRevision {
      guard revision == config else {
        return legacyInspectionEnabled() ? unknown : ("disabled", 0, [])
      }
      if value.state == "disabled" { return ("disabled", 0, []) }
    } else if !legacyInspectionEnabled() {
      return ("disabled", 0, [])
    }
    guard (config ?? 0) <= modifiedAt, (modified(paths.pidFile) ?? 0) <= modifiedAt,
      value.time > 0, (0..<180).contains(now.timeIntervalSince1970 - value.time),
      ["ready", "blocked"].contains(value.state), value.pending >= 0,
      value.alerts.allSatisfy(\.valid)
    else { return unknown }
    return (value.state, value.pending, value.alerts)
  }

  func allowsPrivacyNotification(timestamp: String, message: String, now: Date = Date()) -> Bool {
    guard let sent = ISO8601DateFormatter().date(from: timestamp),
      (0..<180).contains(now.timeIntervalSince(sent))
    else { return false }
    let current = pipelineHealth(now: now)
    return current.alerts.contains {
      $0.message == message && ($0.code != "privacy_unavailable" || current.state == "blocked")
    }
  }
}

struct BackendCommand: Equatable {
  let executableURL: URL
  let argumentsPrefix: [String]
  let displayPath: String
}

struct BackendLocator {
  var fileManager: FileManager = .default
  var environment: [String: String] = ProcessInfo.processInfo.environment
  var homeDirectory: URL = FileManager.default.homeDirectoryForCurrentUser
  var bundleResources: URL? = Bundle.main.resourceURL

  func locate() -> BackendCommand? {
    var candidates: [URL] = []
    if let override = environment["OPENCHRONICLE_BIN"], !override.isEmpty {
      candidates.append(
        URL(fileURLWithPath: NSString(string: override).expandingTildeInPath)
      )
    }
    if let bundleResources {
      candidates.append(
        bundleResources.appendingPathComponent("backend/bin/openchronicle")
      )
    }
    candidates.append(
      homeDirectory.appendingPathComponent(".local/bin/openchronicle")
    )
    candidates.append(
      homeDirectory.appendingPathComponent(".openchronicle/venv/bin/openchronicle")
    )

    guard
      let executable = candidates.first(where: {
        fileManager.isExecutableFile(atPath: $0.path)
      })
    else {
      return nil
    }
    return BackendCommand(
      executableURL: executable,
      argumentsPrefix: [],
      displayPath: executable.path
    )
  }
}
