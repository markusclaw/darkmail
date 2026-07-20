// DarkMail native shell — AppKit window that owns the NSWindow + WKWebView and
// hosts the existing DarkMail web UI served by the bundled Python/FastAPI app.
//
// Flow: launch server_main.py -> read "DARKMAIL_PORT=" from its stdout ->
// poll /health -> build a hidden-title-bar window whose contentView IS the
// WKWebView (so content fills under the traffic lights) -> load the UI.
//
// Build: see build-native.sh (uses swiftc + assembles DarkMail.app).

import Cocoa
import WebKit
import UserNotifications

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var py: Process?
    var port: Int?
    var loaded = false
    var statusItem: NSStatusItem?
    var notifTimer: Timer?
    var prefsWindow: NSWindow?
    var prefsWeb: WKWebView?

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMainMenu()
        launchServer()
        setupStatusBar()
        requestNotifications()
    }

    // Where the Python server lives: DARKMAIL_SERVER env override, else the
    // app bundle's Resources/server, else a dev fallback next to the binary.
    func serverDir() -> String {
        if let p = ProcessInfo.processInfo.environment["DARKMAIL_SERVER"] { return p }
        if let res = Bundle.main.resourcePath {
            let bundled = res + "/server"
            if FileManager.default.fileExists(atPath: bundled + "/server_main.py") {
                return bundled
            }
        }
        // dev fallback: ../ relative to the executable
        return (Bundle.main.bundlePath as NSString).deletingLastPathComponent
    }

    func pythonPath() -> String {
        // prefer python3 on PATH
        return "/usr/bin/env"
    }

    func launchServer() {
        let dir = serverDir()
        let script = dir + "/server_main.py"
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath())
        proc.arguments = ["python3", script]
        var env = ProcessInfo.processInfo.environment
        env["DARKMAIL_SERVER"] = dir
        proc.environment = env

        let out = Pipe()
        proc.standardOutput = out
        proc.standardError = out
        out.fileHandleForReading.readabilityHandler = { [weak self] handle in
            let data = handle.availableData
            if data.isEmpty { return }
            if let text = String(data: data, encoding: .utf8) {
                for raw in text.split(separator: "\n") {
                    let line = String(raw)
                    if line.hasPrefix("DARKMAIL_PORT=") {
                        let val = line.dropFirst("DARKMAIL_PORT=".count)
                            .trimmingCharacters(in: .whitespacesAndNewlines)
                        if let p = Int(val) {
                            DispatchQueue.main.async { self?.onPort(p) }
                        }
                    }
                }
                FileHandle.standardError.write(data)  // forward server logs
            }
        }
        do {
            try proc.run()
            py = proc
            NSLog("[shell] server launched: \(script)")
        } catch {
            NSLog("[shell] failed to launch server: \(error)")
            showFatal("Could not start the DarkMail server.\n\(error.localizedDescription)")
        }
    }

    func onPort(_ p: Int) {
        guard port == nil else { return }
        port = p
        NSLog("[shell] server port = \(p)")
        pollHealth(attempt: 0)
    }

    func pollHealth(attempt: Int) {
        guard let p = port else { return }
        guard let url = URL(string: "http://127.0.0.1:\(p)/health") else { return }
        let task = URLSession.shared.dataTask(with: url) { [weak self] _, resp, _ in
            if let http = resp as? HTTPURLResponse, http.statusCode == 200 {
                DispatchQueue.main.async { self?.buildWindowAndLoad() }
            } else if attempt < 80 {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.25) {
                    self?.pollHealth(attempt: attempt + 1)
                }
            } else {
                DispatchQueue.main.async {
                    self?.showFatal("The DarkMail server did not become ready in time.")
                }
            }
        }
        task.resume()
    }

    func buildWindowAndLoad() {
        guard !loaded, let p = port else { return }
        loaded = true

        let config = WKWebViewConfiguration()
        // Mark the page as running inside the native shell BEFORE it renders,
        // so the CSS that hides the in-window Settings item applies with no flash.
        let shellFlag = WKUserScript(
            source: "document.documentElement.classList.add('shell')",
            injectionTime: .atDocumentStart, forMainFrameOnly: true)
        config.userContentController.addUserScript(shellFlag)
        webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 840),
                            configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self

        let mask: NSWindow.StyleMask = [.titled, .closable, .miniaturizable,
                                        .resizable, .fullSizeContentView]
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 840),
                          styleMask: mask, backing: .buffered, defer: false)
        window.title = ""
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        if #available(macOS 11.0, *) {
            window.titlebarSeparatorStyle = .none
        }
        window.isMovableByWindowBackground = true
        window.backgroundColor = NSColor(srgbRed: 0xF4/255.0, green: 0xF4/255.0,
                                         blue: 0xF1/255.0, alpha: 1.0)
        window.minSize = NSSize(width: 940, height: 620)
        window.isReleasedWhenClosed = false

        // The WKWebView IS the content view → fills the whole window, including
        // the title-bar region, because of .fullSizeContentView.
        window.contentView = webView

        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        if let url = URL(string: "http://127.0.0.1:\(p)/") {
            webView.load(URLRequest(url: url))
        }
        NSLog("[shell] window shown, loading UI on port \(p)")
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        // target=_blank (attachments, external email links) open in the system browser
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        webView.evaluateJavaScript("document.documentElement.classList.add('shell')",
                                   completionHandler: nil)
    }

    func showFatal(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "DarkMail"
        alert.informativeText = message
        alert.alertStyle = .critical
        alert.runModal()
    }

    func applicationWillTerminate(_ notification: Notification) {
        py?.terminate()
    }

    // Closing the window HIDES it; the app + Python backend keep running so
    // mail sync and notifications continue (reopen from the menu bar).
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    // --- Native main menu + web bridge ---

    func runJS(_ js: String) {
        webView?.evaluateJavaScript(js, completionHandler: nil)
    }

    func loadPath(_ path: String) {
        guard let p = port, let url = URL(string: "http://127.0.0.1:\(p)\(path)") else { return }
        openMainWindow()
        webView?.load(URLRequest(url: url))
    }

    private func mi(_ title: String, _ sel: Selector?, _ key: String,
                   _ mods: NSEvent.ModifierFlags = .command,
                   target: AnyObject? = nil) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: sel, keyEquivalent: key)
        item.keyEquivalentModifierMask = mods
        if let t = target { item.target = t }
        return item
    }

    func buildMainMenu() {
        let main = NSMenu()

        // App (DarkMail) menu
        let appMenu = NSMenu()
        appMenu.addItem(mi("About DarkMail", #selector(showAbout), "", [], target: self))
        appMenu.addItem(.separator())
        appMenu.addItem(mi("Settings…", #selector(openPreferences), ",", .command, target: self))
        appMenu.addItem(.separator())
        appMenu.addItem(mi("Hide DarkMail", #selector(NSApplication.hide(_:)), "h"))
        appMenu.addItem(mi("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]))
        appMenu.addItem(mi("Show All", #selector(NSApplication.unhideAllApplications(_:)), ""))
        appMenu.addItem(.separator())
        appMenu.addItem(mi("Quit DarkMail", #selector(quitApp), "q", .command, target: self))
        let appItem = NSMenuItem(); appItem.submenu = appMenu; main.addItem(appItem)

        // File
        let fileMenu = NSMenu(title: "File")
        fileMenu.addItem(mi("New Message", #selector(newMessage), "n", .command, target: self))
        fileMenu.addItem(mi("New Folder", #selector(newFolder), "n", [.command, .shift], target: self))
        fileMenu.addItem(.separator())
        fileMenu.addItem(mi("Close Window", #selector(NSWindow.performClose(_:)), "w"))
        let fileItem = NSMenuItem(title: "File", action: nil, keyEquivalent: "")
        fileItem.submenu = fileMenu; main.addItem(fileItem)

        // Edit (standard responder-chain selectors so text editing works in the webview)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(mi("Undo", Selector(("undo:")), "z"))
        editMenu.addItem(mi("Redo", Selector(("redo:")), "z", [.command, .shift]))
        editMenu.addItem(.separator())
        editMenu.addItem(mi("Cut", #selector(NSText.cut(_:)), "x"))
        editMenu.addItem(mi("Copy", #selector(NSText.copy(_:)), "c"))
        editMenu.addItem(mi("Paste", #selector(NSText.paste(_:)), "v"))
        editMenu.addItem(mi("Select All", #selector(NSText.selectAll(_:)), "a"))
        let editItem = NSMenuItem(title: "Edit", action: nil, keyEquivalent: "")
        editItem.submenu = editMenu; main.addItem(editItem)

        // Message
        let msgMenu = NSMenu(title: "Message")
        msgMenu.addItem(mi("Reply", #selector(replyMsg), "r", .command, target: self))
        msgMenu.addItem(mi("Forward", #selector(forwardMsg), "f", [.command, .shift], target: self))
        msgMenu.addItem(.separator())
        msgMenu.addItem(mi("Archive", #selector(archiveMsg), "a", [.command, .control], target: self))
        msgMenu.addItem(mi("Delete", #selector(deleteMsg), String(UnicodeScalar(NSDeleteCharacter)!), .command, target: self))
        msgMenu.addItem(mi("Mark as Unread", #selector(markUnread), "u", [.command, .shift], target: self))
        let msgItem = NSMenuItem(title: "Message", action: nil, keyEquivalent: "")
        msgItem.submenu = msgMenu; main.addItem(msgItem)

        // View
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(mi("Triage", #selector(gotoTriage), "1", .command, target: self))
        viewMenu.addItem(mi("Messages", #selector(gotoMessages), "2", .command, target: self))
        viewMenu.addItem(mi("Inbox", #selector(gotoInbox), "3", .command, target: self))
        viewMenu.addItem(.separator())
        viewMenu.addItem(mi("Sync Now", #selector(syncNow), "r", [.command, .shift], target: self))
        let viewItem = NSMenuItem(title: "View", action: nil, keyEquivalent: "")
        viewItem.submenu = viewMenu; main.addItem(viewItem)

        // Window
        let winMenu = NSMenu(title: "Window")
        winMenu.addItem(mi("Minimize", #selector(NSWindow.performMiniaturize(_:)), "m"))
        winMenu.addItem(mi("Zoom", #selector(NSWindow.performZoom(_:)), ""))
        NSApp.windowsMenu = winMenu
        let winItem = NSMenuItem(title: "Window", action: nil, keyEquivalent: "")
        winItem.submenu = winMenu; main.addItem(winItem)

        NSApp.mainMenu = main
    }

    @objc func showAbout() { NSApp.orderFrontStandardAboutPanel(nil) }
    @objc func openPreferences() {
        guard let p = port else { return }
        if prefsWindow == nil {
            let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 620, height: 560))
            let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 620, height: 560),
                               styleMask: [.titled, .closable, .miniaturizable],
                               backing: .buffered, defer: false)
            win.title = "DarkMail Settings"
            win.isReleasedWhenClosed = false
            win.center()
            win.contentView = web
            if let url = URL(string: "http://127.0.0.1:\(p)/preferences") {
                web.load(URLRequest(url: url))
            }
            prefsWindow = win
            prefsWeb = web
        }
        prefsWindow?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
    @objc func newMessage() { runJS("if(typeof composeNew==='function'){composeNew()}else{location.href='/?compose=1'}") }
    @objc func newFolder() { runJS("if(typeof createFolder==='function')createFolder()") }
    @objc func replyMsg() { runJS("if(typeof composeReply==='function')composeReply()") }
    @objc func forwardMsg() { runJS("if(typeof composeForward==='function')composeForward()") }
    @objc func archiveMsg() { runJS("if(typeof archiveCurrent==='function')archiveCurrent()") }
    @objc func deleteMsg() { runJS("if(typeof deleteCurrent==='function')deleteCurrent()") }
    @objc func markUnread() { runJS("if(typeof unreadCurrent==='function')unreadCurrent()") }
    @objc func gotoTriage() { loadPath("/") }
    @objc func gotoMessages() { loadPath("/messages") }
    @objc func gotoInbox() { loadPath("/folder?name=INBOX") }

    // --- Menu-bar background agent ---

    func setupStatusBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = item.button {
            if #available(macOS 11.0, *) {
                button.image = NSImage(systemSymbolName: "envelope.fill",
                                       accessibilityDescription: "DarkMail")
            } else {
                button.title = "✉"
            }
        }
        let menu = NSMenu()
        menu.addItem(NSMenuItem(title: "Open DarkMail",
                                action: #selector(openMainWindow), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "Sync Now",
                                action: #selector(syncNow), keyEquivalent: ""))
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit DarkMail",
                                action: #selector(quitApp), keyEquivalent: "q"))
        item.menu = menu
        statusItem = item
    }

    @objc func openMainWindow() {
        if let w = window {
            w.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        }
    }

    @objc func syncNow() {
        guard let p = port, let url = URL(string: "http://127.0.0.1:\(p)/api/sync") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        URLSession.shared.dataTask(with: req).resume()
    }

    @objc func quitApp() {
        py?.terminate()
        NSApp.terminate(nil)
    }

    // --- Notifications (drained from the Python queue) ---

    func requestNotifications() {
        UNUserNotificationCenter.current().requestAuthorization(
            options: [.alert, .sound]) { _, _ in }
        notifTimer = Timer.scheduledTimer(withTimeInterval: 4.0, repeats: true) {
            [weak self] _ in self?.drainNotifications()
        }
    }

    func drainNotifications() {
        guard let p = port,
              let url = URL(string: "http://127.0.0.1:\(p)/api/notifications/drain")
        else { return }
        URLSession.shared.dataTask(with: url) { data, _, _ in
            guard let data = data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let items = obj["items"] as? [[String: Any]] else { return }
            for it in items {
                let content = UNMutableNotificationContent()
                content.title = (it["title"] as? String) ?? "DarkMail"
                if let sub = it["subtitle"] as? String, !sub.isEmpty { content.subtitle = sub }
                content.body = (it["message"] as? String) ?? ""
                if (it["sound"] as? Bool) ?? true { content.sound = .default }
                let req = UNNotificationRequest(identifier: UUID().uuidString,
                                                content: content, trigger: nil)
                UNUserNotificationCenter.current().add(req)
            }
        }.resume()
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
