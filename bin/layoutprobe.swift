// layoutprobe PAGE.html WIDTH HEIGHT WAIT_S SCRIPT.js
// Loads a local page in an offscreen WKWebView (the engine Safari uses) of the
// given size, waits WAIT_S seconds, evaluates SCRIPT.js's text as an
// expression and prints its value as JSON. A real layout engine, for checks
// node's stand-in DOM cannot make: how wide things actually draw (the Needs
// you tab's sideways-scroll test, tests/test_needs_you_layout.py).
// Compiled on demand into ~/.cache/silkworm-layoutprobe/.
import AppKit
import WebKit

let args = CommandLine.arguments
guard args.count >= 6 else {
  FileHandle.standardError.write("usage: layoutprobe PAGE.html WIDTH HEIGHT WAIT_S SCRIPT.js\n".data(using: .utf8)!)
  exit(2)
}
let page = URL(fileURLWithPath: args[1])
let width = CGFloat(Double(args[2]) ?? 375)
let height = CGFloat(Double(args[3]) ?? 800)
let wait = Double(args[4]) ?? 2
guard let script = try? String(contentsOfFile: args[5], encoding: .utf8) else {
  FileHandle.standardError.write("layoutprobe: cannot read \(args[5])\n".data(using: .utf8)!)
  exit(2)
}

let app = NSApplication.shared
app.setActivationPolicy(.prohibited)
let view = WKWebView(frame: NSRect(x: 0, y: 0, width: width, height: height))
let window = NSWindow(contentRect: view.frame, styleMask: [.borderless], backing: .buffered, defer: false)
window.contentView = view
view.loadFileURL(page, allowingReadAccessTo: page.deletingLastPathComponent())
// A hung page must not hang the suite.
DispatchQueue.main.asyncAfter(deadline: .now() + wait + 30) {
  FileHandle.standardError.write("layoutprobe: no answer from the page\n".data(using: .utf8)!)
  exit(3)
}
DispatchQueue.main.asyncAfter(deadline: .now() + wait) {
  view.evaluateJavaScript("JSON.stringify((function(){ return (" + script + "); })())") { value, error in
    if let s = value as? String { print(s); exit(0) }
    FileHandle.standardError.write("layoutprobe: \(String(describing: error))\n".data(using: .utf8)!)
    exit(1)
  }
}
app.run()
