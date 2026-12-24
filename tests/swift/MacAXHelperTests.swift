// Run on macOS with no Accessibility grant or live windows required:
// cat resources/mac-ax-helper.swift tests/swift/MacAXHelperTests.swift | swift -D TESTING -

// Intercept AX reads in this test executable. Checking the JSON alone would
// miss a regression that visited every row and filtered the result afterwards.
private var attributes: [AXUIElement: [String: Any]] = [:]
private var reads: [AXUIElement: Set<String>] = [:]

@discardableResult
func AXUIElementCopyAttributeValue(
    _ element: AXUIElement, _ key: CFString, _ result: UnsafeMutablePointer<CFTypeRef?>
) -> AXError {
    reads[element, default: []].insert(key as String)
    guard let value = attributes[element]?[key as String] else { return .attributeUnsupported }
    result.pointee = value as CFTypeRef
    return .success
}

private func node(_ role: String, _ children: [AXUIElement] = [], _ attrs: [String: Any] = [:]) -> AXUIElement {
    let element = AXUIElementCreateApplication(pid_t(1_000_000 + attributes.count))
    attributes[element] = attrs
    attributes[element]?["AXRole"] = role
    attributes[element]?["AXChildren"] = children
    return element
}

private func pair(_ key: String) -> [AXUIElement] {
    [
        node("AXStaticText", [], ["AXIdentifier": key + "_Title", "AXValue": key]),
        node("AXCheckBox", [], ["AXIdentifier": key + "_Toggle", "AXTitle": key]),
    ]
}

private func setFrame(_ element: AXUIElement, _ y: CGFloat, _ height: CGFloat) {
    var rect = CGRect(x: 0, y: y, width: 100, height: height)
    attributes[element]?["AXFrame"] = AXValueCreate(.cgRect, &rect)
}

private func row(_ controls: [AXUIElement]) -> AXUIElement {
    let element = node("AXRow", [node("AXCell", controls)])
    setFrame(element, 110, 20)
    return element
}

private let privacy = row([node("AXStaticText", [], [
    "AXIdentifier": "com.apple.settings.PrivacySecurity.extension", "AXValue": "Section",
])])
private let sidebar = node("AXOutline", [row(pair("Sidebar")), privacy], ["AXVisibleRows": [privacy]])
private let sidebarScroll = node("AXScrollArea", [sidebar])
private let offscreen = row(pair("Outside"))
private let preloaded = row(pair("Preloaded"))
private let onscreen = row(pair("Inside"))
private let outline = node("AXOutline", [offscreen, preloaded, onscreen])
private let group = node("AXGroup", [node("AXScrollArea", [outline])])
private let scroll = node("AXScrollArea", [group])
private let divider = node("AXSplitter")
private let split = node("AXSplitGroup", [sidebarScroll, divider, scroll])
private let window = node("AXWindow", [split])

private func capture(_ bundle: String? = "com.apple.systempreferences", depth: Int = 100) -> String {
    reads.removeAll()
    let result = processWindow(window, bundleID: bundle, config: Config(maxDepth: depth))!
    return String(decoding: try! JSONSerialization.data(withJSONObject: result), as: UTF8.self)
}

setFrame(scroll, 100, 60)
setFrame(preloaded, 80, 20)
setFrame(onscreen, 150, 20)
attributes[privacy]?["AXSelected"] = true
attributes[outline]?["AXVisibleRows"] = [preloaded, onscreen]
let output = capture()
precondition(output.contains("Inside") && !output.contains("Outside") && output.contains("Sidebar"))
precondition(!output.contains("Preloaded") && reads[preloaded] == ["AXFrame"])
precondition(reads[offscreen] == nil && reads[outline]?.contains("AXChildren") == false)
precondition(reads[sidebar]?.contains("AXVisibleRows") == false)
_ = capture(depth: 7)
precondition(reads[onscreen]?.contains("AXChildren") == false && reads[offscreen] == nil)

for other in ["com.example.other", "com.apple.systempreferences.other", nil] {
    precondition(capture(other).contains("Outside"))
    precondition(reads[outline]?.contains("AXVisibleRows") == false)
}
attributes[privacy]?["AXSelected"] = false
precondition(capture().contains("Outside"))
attributes[privacy]?["AXSelected"] = true
attributes[split]?["AXChildren"] = [sidebarScroll, scroll]
precondition(capture().contains("Outside"))
attributes[split]?["AXChildren"] = [sidebarScroll, divider, scroll]
attributes[scroll]?["AXChildren"] = [outline]
precondition(capture().contains("Outside"))
attributes[scroll]?["AXChildren"] = [group]

for unavailable in [[], nil, "invalid", [row([])]] as [Any?] {
    attributes[outline]?["AXVisibleRows"] = unavailable
    precondition(capture().contains("Sidebar"))
    precondition(reads[onscreen] == nil && reads[offscreen] == nil)
    precondition(reads[outline]?.contains("AXChildren") == false)
}

private let expandable = row([node("AXHeading", [], ["AXTitle": "Expandable"]), node("AXDisclosureTriangle")])
attributes[outline]?["AXChildren"] = [offscreen, expandable]
attributes[outline]?["AXVisibleRows"] = [expandable]
precondition(capture().contains("Expandable") && reads[offscreen] == nil)
private let unrelated = row([node("AXButton", [], ["AXTitle": "Other"])])
attributes[outline]?["AXChildren"] = [offscreen, unrelated]
attributes[outline]?["AXVisibleRows"] = [unrelated]
precondition(capture().contains("Outside"))

private let above = pair("Above")
private let partial = pair("Partial")
private let descriptionNode = node("AXStaticText", [], ["AXValue": "Description"])
attributes[group]?["AXChildren"] = [descriptionNode] + above + partial
for control in above { setFrame(control, 40, 20) }
for control in partial { setFrame(control, 95, 20) }
let flat = capture()
precondition(flat.contains("Description") && flat.contains("Partial") && !flat.contains("Above"))
for control in above { precondition(reads[control] == ["AXRole", "AXFrame"]) }
attributes[partial[1]]?["AXIdentifier"] = "Unrelated"
precondition(capture().contains("Above"))
print("MacAXHelperTests passed")
