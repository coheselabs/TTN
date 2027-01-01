import Cocoa
import WebKit

/// The "AAVSO Sign-in" window (issue #385). The owner signs in to AAVSO here
/// themselves, including any challenge AAVSO shows: this program never fills a
/// field or presses a button on their behalf. Once AAVSO serves the upload page,
/// the session cookies for apps.aavso.org go to the local node agent, which
/// keeps them encrypted. Nothing is uploaded or submitted.
///
/// Arguments: <agent callback URL on 127.0.0.1> <one-time token>

let aavsoHost = "apps.aavso.org"
let uploadPath = "/v2/data/submit/photometry/"
let uploadURL = URL(string: "https://\(aavsoHost)\(uploadPath)")!

// Only ever hand cookies to the agent on this computer.
func readArguments() -> (URL, String) {
    let args = CommandLine.arguments
    guard args.count == 3, let url = URL(string: args[1]),
          url.scheme == "http", url.host == "127.0.0.1" else { exit(1) }
    return (url, args[2])
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private let (callbackURL, token) = readArguments()
    private var sending = false
    private var returns = 0

    func applicationDidFinishLaunching(_ notification: Notification) {
        let config = WKWebViewConfiguration()
        // Nothing from this sign-in is left behind in the window's own storage.
        config.websiteDataStore = .nonPersistent()
        webView = WKWebView(frame: .zero, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self

        installEditMenu()
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 760),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "Sign in to AAVSO"
        window.contentView = webView
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        webView.load(URLRequest(url: uploadURL))
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    // Without an Edit menu, Cmd-V does nothing and a password manager's
    // copy cannot be pasted.
    private func installEditMenu() {
        let main = NSMenu()
        let item = NSMenuItem()
        main.addItem(item)
        let edit = NSMenu(title: "Edit")
        edit.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        item.submenu = edit
        NSApp.mainMenu = main
    }

    // Links that ask for a new window open in this one.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if navigationAction.request.url?.scheme == "https" { webView.load(navigationAction.request) }
        return nil
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        // Show where the owner is about to type.
        window.title = "Sign in to AAVSO — \(webView.url?.host ?? "")"
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard let url = webView.url, url.scheme == "https", url.host == aavsoHost else { return }
        // WKWebView's url.path drops the trailing slash.
        if url.path + "/" == uploadPath || url.path == uploadPath {
            // Only the real upload page has a file field: a challenge or a
            // sign-in page served at this address does not.
            webView.evaluateJavaScript("!!document.querySelector('input[type=file]')") { found, _ in
                if found as? Bool == true { self.handOver() }
            }
        } else if !url.path.contains("/accounts/") && returns < 2 {
            // Signed in but landed elsewhere on the site.
            returns += 1
            webView.load(URLRequest(url: uploadURL))
        }
    }

    private func handOver() {
        if sending { return }
        sending = true
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { cookies in
            let list = cookies.filter { $0.domain.hasSuffix("aavso.org") }.map {
                ["name": $0.name, "value": $0.value, "domain": $0.domain]
            }
            var request = URLRequest(url: self.callbackURL)
            request.httpMethod = "POST"
            request.timeoutInterval = 150
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try? JSONSerialization.data(
                withJSONObject: ["token": self.token, "cookies": list])
            URLSession.shared.dataTask(with: request) { data, _, _ in
                let reply = data.flatMap {
                    try? JSONSerialization.jsonObject(with: $0) as? [String: Any]
                }
                DispatchQueue.main.async {
                    self.report(reply?["ok"] as? Bool == true,
                                reply?["message"] as? String
                                    ?? "The telescope software did not answer.")
                }
            }.resume()
        }
    }

    private func report(_ ok: Bool, _ message: String) {
        let alert = NSAlert()
        alert.messageText = ok ? "Signed in to AAVSO" : "The sign-in was not saved"
        alert.informativeText = message
        alert.runModal()
        if ok { NSApp.terminate(nil) }
        // Left open after a failure; reloading the page tries again.
        sending = false
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.setActivationPolicy(.regular)
app.delegate = delegate
app.run()
