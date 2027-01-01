import Cocoa
import WebKit
import Darwin

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, WKScriptMessageHandler {
    private let targetURL = URL(string: Bundle.main.object(forInfoDictionaryKey: "MusicServerURL") as! String)!
    private var mainWindow: NSWindow!
    private var webView: WKWebView!
    private var miniController: MiniPlayerController!
    private var macAudioMonitor: MacAudioMonitor!
    private var controlSocketServer: ControlSocketServer?
    private var statusItem: NSStatusItem?

    private var bgActivity: NSObjectProtocol?
    private var didFinishInitialLoad = false
    private var isTerminating = false
    private var terminateReplySent = false
    private var isMiniMode = false

    // Latest state for Status Bar menu
    private var lastHasTrack = false
    private var lastTitle = "飞牛音乐"
    private var lastArtist = ""
    private var lastIsPlaying = false

    private var miniMenuItem: NSMenuItem?
    private var pinMenuItem: NSMenuItem?

    private var statusTrackItem: NSMenuItem?
    private var statusPlayItem: NSMenuItem?
    private var statusPrevItem: NSMenuItem?
    private var statusNextItem: NSMenuItem?
    private var statusModeItem: NSMenuItem?
    private var statusPinItem: NSMenuItem?

    func applicationDidFinishLaunching(_ notification: Notification) {
        setupMenuBar()
        setupStatusBar()
        setupMiniController()
        setupMainWindow()
        setupMacAudioMonitor()
        setupControlSocketServer()
        loadInitialPage()
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if isMiniMode {
            if miniController.isVisible {
                miniController.show()
            } else {
                exitMiniMode()
            }
        } else {
            showMainWindow()
        }
        return true
    }

    func applicationDidBecomeActive(_ notification: Notification) {
        if isMiniMode {
            if !miniController.isVisible {
                miniController.show()
            }
            return
        }
        if mainWindow != nil && !mainWindow.isVisible && !mainWindow.isMiniaturized {
            showMainWindow()
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if isTerminating {
            return terminateReplySent ? .terminateNow : .terminateLater
        }
        isTerminating = true
        terminateReplySent = false

        let finish: () -> Void = { [weak self] in
            DispatchQueue.main.async {
                guard let self = self, !self.terminateReplySent else { return }
                self.terminateReplySent = true
                if #available(macOS 12.0, *) {
                    self.webView?.pauseAllMediaPlayback(completionHandler: nil)
                }
                self.webView?.stopLoading()
                NSApp.reply(toApplicationShouldTerminate: true)
            }
        }

        // Never hang Quit if network or WebView is unresponsive
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) {
            finish()
        }

        guard let wv = webView else {
            terminateReplySent = true
            return .terminateNow
        }

        let js = "window.__fnosPrepareAppQuit ? Boolean(window.__fnosPrepareAppQuit()) : false"
        wv.evaluateJavaScript(js) { [weak self] result, _ in
            let airplayWasActive = (result as? Bool) ?? false
            guard airplayWasActive, let self = self else {
                finish()
                return
            }
            self.pauseAirPlayBeforeQuit(completion: finish)
        }
        return .terminateLater
    }

    private func pauseAirPlayBeforeQuit(completion: @escaping () -> Void) {
        guard let cmdURL = URL(string: "api/ext/airplay/cmd", relativeTo: targetURL)?.absoluteURL else {
            completion()
            return
        }
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { cookies in
            let host = cmdURL.host ?? ""
            let matching = cookies.filter { cookie in
                let dom = cookie.domain.hasPrefix(".") ? String(cookie.domain.dropFirst()) : cookie.domain
                return host == dom || host.hasSuffix("." + dom)
            }
            let cookieHeader = matching.map { "\($0.name)=\($0.value)" }.joined(separator: "; ")

            var req = URLRequest(url: cmdURL, timeoutInterval: 1.5)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if !cookieHeader.isEmpty {
                req.setValue(cookieHeader, forHTTPHeaderField: "Cookie")
            }
            req.httpBody = Data("{\"cmd\":\"pause\"}".utf8)

            let cfg = URLSessionConfiguration.ephemeral
            cfg.timeoutIntervalForRequest = 1.5
            cfg.timeoutIntervalForResource = 1.5
            let session = URLSession(configuration: cfg)
            session.dataTask(with: req) { _, _, _ in
                session.finishTasksAndInvalidate()
                completion()
            }.resume()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        controlSocketServer?.stop()
        controlSocketServer = nil
        if let act = bgActivity {
            ProcessInfo.processInfo.endActivity(act)
            bgActivity = nil
        }
    }

    // Intercept window close (red X or Cmd+W): hide to background without closing WebView or stopping music
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        hideMainWindowToBackground()
        return false
    }

    @objc private func hideMainWindowToBackground() {
        mainWindow.orderOut(nil)
        if !isMiniMode {
            NSApp.hide(nil)
        }
    }

    @objc private func showMainWindow() {
        isMiniMode = false
        miniController?.hide()
        if NSApp.isHidden {
            NSApp.unhide(nil)
        }
        if mainWindow.isMiniaturized {
            mainWindow.deminiaturize(nil)
        }
        mainWindow.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        syncModeMenuItems()
    }

    @objc private func enterMiniMode() {
        isMiniMode = true
        mainWindow.orderOut(nil)
        miniController.show()
        syncModeMenuItems()
    }

    @objc private func exitMiniMode() {
        showMainWindow()
    }

    @objc private func toggleMiniMode() {
        if isMiniMode {
            exitMiniMode()
        } else {
            enterMiniMode()
        }
    }

    @objc private func toggleMiniPin() {
        miniController.togglePin()
        syncModeMenuItems()
    }

    @objc private func statusTogglePlay() {
        sendMiniActionToMainWebView(cmd: "togglePlay", value: nil)
    }

    @objc private func statusPrevTrack() {
        sendMiniActionToMainWebView(cmd: "prev", value: nil)
    }

    @objc private func statusNextTrack() {
        sendMiniActionToMainWebView(cmd: "next", value: nil)
    }

    @objc private func reloadCurrentPage() {
        if recovery != nil { retryCount = 0; retryPage(); return }
        if webView.url != nil {
            webView.reload()
        } else {
            loadInitialPage()
        }
    }

    @objc private func goHome() {
        webView.load(URLRequest(url: targetURL))
    }

    private func loadInitialPage() {
        guard !didFinishInitialLoad else { return }
        webView.load(URLRequest(url: targetURL))
    }

    private func setupMiniController() {
        miniController = MiniPlayerController(baseURL: targetURL) { [weak self] cmd, value in
            guard let self = self else { return }
            switch cmd {
            case "expandMain":
                self.exitMiniMode()
            case "togglePin":
                self.toggleMiniPin()
            case "openAirPlay":
                self.exitMiniMode()
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.16) {
                    self.sendMiniActionToMainWebView(cmd: "openAirPlay", value: nil)
                }
            default:
                self.sendMiniActionToMainWebView(cmd: cmd, value: value)
            }
        }
        syncModeMenuItems()
    }

    private static func sanitizeJSONValue(_ value: Any) -> Any {
        switch value {
        case let num as NSNumber:
            let d = num.doubleValue
            if d.isNaN || d.isInfinite {
                return 0
            }
            return num
        case let dict as [String: Any]:
            var out: [String: Any] = [:]
            out.reserveCapacity(dict.count)
            for (k, v) in dict {
                out[k] = sanitizeJSONValue(v)
            }
            return out
        case let arr as [Any]:
            return arr.map { sanitizeJSONValue($0) }
        case is String, is Bool, is NSNull:
            return value
        default:
            return String(describing: value)
        }
    }

    private static func safeJSONString(from object: Any) -> String? {
        let sanitized = sanitizeJSONValue(object)
        guard JSONSerialization.isValidJSONObject(sanitized),
              let data = try? JSONSerialization.data(withJSONObject: sanitized),
              let str = String(data: data, encoding: .utf8) else {
            return nil
        }
        return str
    }

    private func sendMiniActionToMainWebView(cmd: String, value: Any?) {
        guard let webView = webView else { return }
        let wrapper: [String: Any] = [
            "cmd": cmd,
            "value": value ?? NSNull()
        ]
        guard let packetJSON = Self.safeJSONString(from: wrapper) else { return }
        let js = "(() => { const p = \(packetJSON); window.__fnosMiniAction && window.__fnosMiniAction(p.cmd, p.value); })();"
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    private func setupMainWindow() {
        let contentRect = NSRect(x: 0, y: 0, width: 1360, height: 860)
        let style: NSWindow.StyleMask = [.titled, .closable, .miniaturizable, .resizable]
        let win = NSWindow(contentRect: contentRect, styleMask: style, backing: .buffered, defer: false)
        win.title = "飞牛音乐"
        win.titleVisibility = .hidden
        win.titlebarAppearsTransparent = true
        win.appearance = NSAppearance(named: .darkAqua)
        win.backgroundColor = NSColor(calibratedRed: 0.09, green: 0.09, blue: 0.125, alpha: 1.0)
        win.minSize = NSSize(width: 900, height: 620)
        win.center()
        win.setFrameAutosaveName("FeiniuMusicMainWindow")
        win.isReleasedWhenClosed = false
        win.delegate = self

        let config = WKWebViewConfiguration()
        config.websiteDataStore = WKWebsiteDataStore.default()
        config.mediaTypesRequiringUserActionForPlayback = []
        config.preferences.isElementFullscreenEnabled = true
        config.preferences.inactiveSchedulingPolicy = .throttle
        config.applicationNameForUserAgent = "Version/18.0 Safari/605.1.15"
        config.userContentController.add(self, name: "fnosTheme")
        config.userContentController.add(self, name: "fnosMiniHost")
        config.userContentController.add(self, name: "fnosMacAudio")

        // WKWebView reports window.outerWidth/outerHeight as 0 on macOS unless backed by native frame metrics;
        // trim.music's NowPlaying exitFullscreen() compares (outerHeight - innerHeight) and stalls on pointerdown if 0.
        let initOw = Int(round(win.frame.width))
        let initOh = Int(round(win.frame.height))
        let outerScript = WKUserScript(
            source: """
            (() => {
              if (window.__fnosOuterPolyfilled) return;
              window.__fnosOuterPolyfilled = true;
              window.__fnosOuterWidth = \(initOw);
              window.__fnosOuterHeight = \(initOh);
              try {
                Object.defineProperty(window, 'outerWidth', {
                  configurable: true,
                  get: () => window.__fnosOuterWidth > 0 ? window.__fnosOuterWidth : window.innerWidth
                });
                Object.defineProperty(window, 'outerHeight', {
                  configurable: true,
                  get: () => window.__fnosOuterHeight > 0 ? window.__fnosOuterHeight : (window.innerHeight + (document.fullscreenElement ? 0 : 28))
                });
              } catch {}
            })();
            """,
            injectionTime: .atDocumentStart,
            forMainFrameOnly: true
        )
        config.userContentController.addUserScript(outerScript)

        let miniBridgeScript = WKUserScript(
            source: Self.miniBridgeJS,
            injectionTime: .atDocumentEnd,
            forMainFrameOnly: true
        )
        config.userContentController.addUserScript(miniBridgeScript)

        let wv = WKWebView(frame: win.contentView!.bounds, configuration: config)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.allowsBackForwardNavigationGestures = true
        wv.setValue(false, forKey: "drawsBackground")

        win.contentView?.addSubview(wv)
        win.makeKeyAndOrderFront(nil)

        self.mainWindow = win
        self.webView = wv
    }

    private func syncWindowOuterMetrics() {
        guard let win = mainWindow, let wv = webView else { return }
        let ow = Int(round(win.frame.width))
        let oh = Int(round(win.frame.height))
        wv.evaluateJavaScript("window.__fnosOuterWidth=\(ow);window.__fnosOuterHeight=\(oh);", completionHandler: nil)
    }

    func windowDidResize(_ notification: Notification) {
        syncWindowOuterMetrics()
    }

    func windowDidEnterFullScreen(_ notification: Notification) {
        syncWindowOuterMetrics()
    }

    func windowDidExitFullScreen(_ notification: Notification) {
        syncWindowOuterMetrics()
    }

    // MARK: - WKNavigationDelegate

    private func setupMacAudioMonitor() {
        let monitor = MacAudioMonitor()
        monitor.onChange = { [weak self] snap in
            self?.pushMacAudioSnapshot(snap)
        }
        self.macAudioMonitor = monitor
    }

    private func setupControlSocketServer() {
        let server = ControlSocketServer { [weak self] cmd in
            guard let self = self else { return false }
            return self.handleRemoteCommand(cmd)
        }
        server.start()
        self.controlSocketServer = server
    }

    private func handleRemoteCommand(_ rawCmd: String) -> Bool {
        let cmd = rawCmd.trimmingCharacters(in: .whitespacesAndNewlines)
        switch cmd {
        case "ping":
            return true
        case "prev", "togglePlay", "next", "stop", "volDown", "volUp":
            DispatchQueue.main.async { [weak self] in
                self?.sendMiniActionToMainWebView(cmd: cmd, value: nil)
            }
            return true
        case "toggleMute":
            DispatchQueue.main.async { [weak self] in
                self?.sendMiniActionToMainWebView(cmd: "remoteToggleMute", value: nil)
            }
            return true
        default:
            return false
        }
    }

    private func pushMacAudioSnapshot(_ snap: [String: Any]? = nil) {
        guard let wv = webView, let monitor = macAudioMonitor else { return }
        let payload = snap ?? monitor.snapshot()
        guard let json = Self.safeJSONString(from: payload) else { return }
        let js = """
        (() => {
          window.__fnosMacAudio = \(json);
          try {
            window.dispatchEvent(new CustomEvent('fnos-mac-audio-change', { detail: window.__fnosMacAudio }));
          } catch {}
        })();
        """
        wv.evaluateJavaScript(js, completionHandler: nil)
    }

    private func updateActivity(_ active: Bool) {
        if active, bgActivity == nil {
            bgActivity = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep,
                reason: "飞牛音乐播放与隔空同步")
            webView.configuration.preferences.inactiveSchedulingPolicy = .none
        } else if !active, let activity = bgActivity {
            ProcessInfo.processInfo.endActivity(activity)
            bgActivity = nil
            webView.configuration.preferences.inactiveSchedulingPolicy = .throttle
        }
    }

    private var recovery: NSView?
    private var retryWork: DispatchWorkItem?
    private var retryCount = 0
    private var checkWork: DispatchWorkItem?

    @objc private func retryPage() {
        retryWork?.cancel()
        guard !isTerminating else { return }
        webView.load(URLRequest(url: targetURL, timeoutInterval: 15))
    }

    private func failedPage(_ message: String) {
        guard !isTerminating else { return }
        checkWork?.cancel()
        retryWork?.cancel()
        updateActivity(false)
        lastIsPlaying = false
        syncStatusMenuLabels()
        if isMiniMode { exitMiniMode() }
        recovery?.removeFromSuperview()
        let view = NSView(frame: webView.bounds)
        view.autoresizingMask = [.width, .height]
        view.wantsLayer = true
        view.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
        let title = NSTextField(labelWithString: "暂时无法打开飞牛音乐")
        title.font = .systemFont(ofSize: 21, weight: .semibold)
        let delay = min(60, 2 << min(retryCount, 5))
        let detail = NSTextField(labelWithString: message + " · 请检查 NAS 连接和本地网络权限")
        let button = NSButton(title: "立即重试", target: self, action: #selector(retryPage))
        let hint = NSTextField(labelWithString: retryCount < 7 ? "将在 " + String(delay) + " 秒后重试" : "自动重试已暂停")
        let stack = NSStackView(views: [title, detail, hint, button])
        stack.orientation = .vertical
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        NSLayoutConstraint.activate([stack.centerXAnchor.constraint(equalTo: view.centerXAnchor),
                                     stack.centerYAnchor.constraint(equalTo: view.centerYAnchor)])
        mainWindow.contentView?.addSubview(view)
        recovery = view
        guard retryCount < 7 else { return }
        retryCount += 1
        let task = DispatchWorkItem { [weak self] in self?.retryPage() }
        retryWork = task
        DispatchQueue.main.asyncAfter(deadline: .now() + .seconds(delay), execute: task)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        retryWork?.cancel()
        checkWork?.cancel()
        let task = DispatchWorkItem { [weak self] in self?.failedPage("页面载入超时") }
        checkWork = task
        DispatchQueue.main.asyncAfter(deadline: .now() + 30, execute: task)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        didFinishInitialLoad = true
        syncWindowOuterMetrics()
        pushMacAudioSnapshot()
        checkWork?.cancel()
        recovery?.removeFromSuperview()
        recovery = nil
        let task = DispatchWorkItem { [weak self, weak webView] in
            guard let self, let webView, !webView.isLoading else { return }
            webView.evaluateJavaScript("!!(document.body?.innerText.trim() || document.querySelector('input,button,canvas,iframe,video'))") { [weak self] value, error in
                guard let self, !self.webView.isLoading else { return }
                if error != nil || (value as? Bool) == false { self.failedPage("页面未显示内容") }
                else { self.retryCount = 0 }
            }
        }
        checkWork = task
        DispatchQueue.main.asyncAfter(deadline: .now() + 8, execute: task)
    }

    private func navigationError(_ error: Error) {
        let e = error as NSError
        if e.code == NSURLErrorCancelled || (e.domain == "WebKitErrorDomain" && e.code == 102) {
            if !webView.isLoading { checkWork?.cancel() }
            return
        }
        failedPage("连接失败（" + String(e.code) + "）")
    }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        navigationError(error)
    }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        navigationError(error)
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        failedPage("网页进程已退出")
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        if navigationAction.targetFrame == nil {
            if url.host == targetURL.host {
                webView.load(navigationAction.request)
            } else {
                NSWorkspace.shared.open(url)
            }
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse, decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if navigationResponse.isForMainFrame, let http = navigationResponse.response as? HTTPURLResponse, http.statusCode >= 500 {
            decisionHandler(.cancel)
            failedPage("服务器错误 " + String(http.statusCode))
            return
        }
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    // MARK: - WKUIDelegate

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            if url.host == targetURL.host {
                webView.load(navigationAction.request)
            } else {
                NSWorkspace.shared.open(url)
            }
        }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        if let win = mainWindow, win.isVisible {
            panel.beginSheetModal(for: win) { resp in
                completionHandler(resp == .OK ? panel.urls : nil)
            }
        } else {
            panel.begin { resp in
                completionHandler(resp == .OK ? panel.urls : nil)
            }
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        if let win = mainWindow, win.isVisible {
            alert.beginSheetModal(for: win) { _ in completionHandler() }
        } else {
            alert.runModal()
            completionHandler()
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        if let win = mainWindow, win.isVisible {
            alert.beginSheetModal(for: win) { resp in
                completionHandler(resp == .alertFirstButtonReturn)
            }
        } else {
            let resp = alert.runModal()
            completionHandler(resp == .alertFirstButtonReturn)
        }
    }

    // MARK: - WKDownloadDelegate

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let dlDir = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSHomeDirectory()).appendingPathComponent("Downloads")
        let cleanName = suggestedFilename.isEmpty ? "track.flac" : suggestedFilename
        var dest = dlDir.appendingPathComponent(cleanName)
        let ext = dest.pathExtension
        let stem = dest.deletingPathExtension().lastPathComponent
        var idx = 1
        while FileManager.default.fileExists(atPath: dest.path) {
            let newName = ext.isEmpty ? "\(stem) (\(idx))" : "\(stem) (\(idx)).\(ext)"
            dest = dlDir.appendingPathComponent(newName)
            idx += 1
        }
        completionHandler(dest)
    }

    // MARK: - WKScriptMessageHandler

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        let origin = message.frameInfo.securityOrigin
        guard message.frameInfo.isMainFrame, origin.host == targetURL.host, origin.protocol == targetURL.scheme,
              (origin.port == 0 ? 443 : origin.port) == (targetURL.port ?? 443) else { return }
        if message.name == "fnosTheme", let mode = message.body as? String {
            DispatchQueue.main.async { [weak self] in
                guard let self = self, let win = self.mainWindow else { return }
                if mode == "light" {
                    win.appearance = NSAppearance(named: .aqua)
                    win.backgroundColor = NSColor(calibratedRed: 0.961, green: 0.957, blue: 0.976, alpha: 1.0)
                } else {
                    win.appearance = NSAppearance(named: .darkAqua)
                    win.backgroundColor = NSColor(calibratedRed: 0.09, green: 0.09, blue: 0.125, alpha: 1.0)
                }
                self.miniController?.setTheme(mode)
            }
            return
        }

        if message.name == "fnosMacAudio", let dict = message.body as? [String: Any],
           let cmd = dict["cmd"] as? String {
            DispatchQueue.main.async { [weak self] in
                guard let self = self, let monitor = self.macAudioMonitor else { return }
                switch cmd {
                case "get":
                    self.pushMacAudioSnapshot()
                case "setVolume":
                    if let v = dict["volume"] as? NSNumber, (0...100).contains(v.doubleValue),
                       !monitor.setDefaultOutputVolume(v.intValue, expectedUID: dict["uid"] as? String) {
                        self.pushMacAudioSnapshot()
                        self.webView.evaluateJavaScript("window.dispatchEvent(new CustomEvent('fnos-notice',{detail:'音量未更改，请检查输出设备'}))")
                    }
                case "setDefault":
                    if let uid = dict["uid"] as? String {
                        monitor.setDefaultOutputDevice(uid: uid)
                    }
                default:
                    break
                }
            }
            return
        }

        if message.name == "fnosMiniHost", let dict = message.body as? [String: Any],
           let type = dict["type"] as? String {
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                switch type {
                case "enterMini":
                    self.enterMiniMode()
                case "state":
                    if let payload = dict["payload"] as? [String: Any],
                       let json = Self.safeJSONString(from: payload) {
                        self.miniController?.updateStateJSON(json)
                        if let theme = payload["theme"] as? String {
                            self.miniController?.setTheme(theme)
                        }
                        self.lastHasTrack = (payload["hasTrack"] as? Bool) ?? false
                        self.lastTitle = (payload["title"] as? String) ?? "飞牛音乐"
                        self.lastArtist = (payload["artist"] as? String) ?? ""
                        self.lastIsPlaying = (payload["isPlaying"] as? Bool) ?? false
                        self.updateActivity(self.lastIsPlaying || (payload["isBuffering"] as? Bool == true))
                        self.syncStatusMenuLabels()
                    }
                default:
                    break
                }
            }
        }
    }

    // MARK: - Status Bar & Menu Bar

    private func setupStatusBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = item.button {
            if let img = NSImage(systemSymbolName: "music.note", accessibilityDescription: "飞牛音乐") {
                img.isTemplate = true
                button.image = img
            } else {
                button.title = "♪"
            }
            button.toolTip = "飞牛音乐"
        }

        let menu = NSMenu()
        let trackItem = NSMenuItem(title: "飞牛音乐 · 未在播放", action: nil, keyEquivalent: "")
        trackItem.isEnabled = false
        menu.addItem(trackItem)
        menu.addItem(NSMenuItem.separator())

        let playItem = NSMenuItem(title: "播放", action: #selector(statusTogglePlay), keyEquivalent: "")
        playItem.target = self
        menu.addItem(playItem)

        let prevItem = NSMenuItem(title: "上一首", action: #selector(statusPrevTrack), keyEquivalent: "")
        prevItem.target = self
        menu.addItem(prevItem)

        let nextItem = NSMenuItem(title: "下一首", action: #selector(statusNextTrack), keyEquivalent: "")
        nextItem.target = self
        menu.addItem(nextItem)

        menu.addItem(NSMenuItem.separator())

        let modeItem = NSMenuItem(title: "打开迷你播放器", action: #selector(toggleMiniMode), keyEquivalent: "")
        modeItem.target = self
        menu.addItem(modeItem)

        let pinItem = NSMenuItem(title: "迷你窗口置顶", action: #selector(toggleMiniPin), keyEquivalent: "")
        pinItem.target = self
        menu.addItem(pinItem)

        let showMain = NSMenuItem(title: "显示主窗口", action: #selector(showMainWindow), keyEquivalent: "")
        showMain.target = self
        menu.addItem(showMain)

        menu.addItem(NSMenuItem.separator())
        let quitItem = NSMenuItem(title: "退出飞牛音乐", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        menu.addItem(quitItem)

        item.menu = menu
        self.statusItem = item
        self.statusTrackItem = trackItem
        self.statusPlayItem = playItem
        self.statusPrevItem = prevItem
        self.statusNextItem = nextItem
        self.statusModeItem = modeItem
        self.statusPinItem = pinItem
        syncStatusMenuLabels()
    }

    private func syncStatusMenuLabels() {
        if lastHasTrack {
            let line = lastArtist.isEmpty ? lastTitle : "\(lastTitle) — \(lastArtist)"
            let trimmed = line.count > 34 ? String(line.prefix(33)) + "…" : line
            statusTrackItem?.title = (lastIsPlaying ? "▶ " : "⏸ ") + trimmed
            statusPlayItem?.title = lastIsPlaying ? "暂停" : "播放"
        } else {
            statusTrackItem?.title = "飞牛音乐 · 等待播放"
            statusPlayItem?.title = "播放"
        }
        statusPlayItem?.isEnabled = lastHasTrack
        statusPrevItem?.isEnabled = lastHasTrack
        statusNextItem?.isEnabled = lastHasTrack
    }

    private func syncModeMenuItems() {
        let miniTitle = isMiniMode ? "返回主窗口" : "迷你播放器"
        miniMenuItem?.title = miniTitle
        statusModeItem?.title = isMiniMode ? "返回主窗口" : "打开迷你播放器"
        let pinned = miniController?.isPinned ?? true
        pinMenuItem?.state = pinned ? .on : .off
        statusPinItem?.state = pinned ? .on : .off
    }

    private func setupMenuBar() {
        let mainMenu = NSMenu()

        // App Menu
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "关于飞牛音乐", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "隐藏飞牛音乐", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(withTitle: "隐藏其他", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(withTitle: "全部显示", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(NSMenuItem.separator())
        appMenu.addItem(withTitle: "退出飞牛音乐", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        // Edit Menu (enables Cmd+C/V/X/A in search inputs)
        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "编辑")
        editItem.submenu = editMenu
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

        // View Menu
        let viewItem = NSMenuItem()
        mainMenu.addItem(viewItem)
        let viewMenu = NSMenu(title: "显示")
        viewItem.submenu = viewMenu
        viewMenu.addItem(withTitle: "返回主页", action: #selector(goHome), keyEquivalent: "H")
        viewMenu.addItem(withTitle: "刷新页面", action: #selector(reloadCurrentPage), keyEquivalent: "r")

        // Window Menu
        let winItem = NSMenuItem()
        mainMenu.addItem(winItem)
        let winMenu = NSMenu(title: "窗口")
        winItem.submenu = winMenu

        let miniItem = NSMenuItem(title: "迷你播放器", action: #selector(toggleMiniMode), keyEquivalent: "M")
        miniItem.keyEquivalentModifierMask = [.command, .shift]
        winMenu.addItem(miniItem)
        self.miniMenuItem = miniItem

        let pinItem = NSMenuItem(title: "迷你窗口置顶", action: #selector(toggleMiniPin), keyEquivalent: "T")
        pinItem.keyEquivalentModifierMask = [.command, .shift]
        winMenu.addItem(pinItem)
        self.pinMenuItem = pinItem

        winMenu.addItem(NSMenuItem.separator())
        winMenu.addItem(withTitle: "收至后台", action: #selector(hideMainWindowToBackground), keyEquivalent: "w")
        winMenu.addItem(withTitle: "最小化", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "显示主窗口", action: #selector(showMainWindow), keyEquivalent: "")
        NSApp.windowsMenu = winMenu

        NSApp.mainMenu = mainMenu
    }
}

// MARK: - Injected Main WebView Bridge JS

private extension AppDelegate {
    static let miniBridgeJS: String = #"""
(() => {
  if (window.__fnosMiniBridgeInstalled) return;
  window.__fnosMiniBridgeInstalled = true;

  const lyricsCache = new Map();
  const lyricsInFlight = new Set();
  const retryLyrics = new Map();
  const favorites = new Map();
  let notice = null, queuePage = null, unsubscribe;
  function notify(text) { notice = {at:Date.now(),text}; pushState(true); }
  window.addEventListener("fnos-notice",e => notify(e.detail));
  function bridge() { return window.__fnosBridge?.version === 1 ? window.__fnosBridge : null; }
  const instanceOf = st => String(st?.currentTrack?.id || "") + "/" + (st?.playbackRequestToken ?? 0);
  function toggleFavorite(st) {
    const id = String(st?.currentTrack?.id || "");
    if (!id) return;
    // Local favorites must use the native mutation so its cache stays consistent.
    if (!/^fnos-(ch|preview)-/.test(id)) {
      const action = findPlayerCallback("onToggleFavorite");
      if (action) {
        Promise.resolve(action(id, !!st.currentTrack.isFavorite)).catch(() => notify("收藏未成功"));
        return;
      }
    }
    const op = {target: !(favorites.get(id)?.target ?? st.currentTrack.isFavorite)};
    favorites.set(id,op);
    pushState(true);
    const virtual = /^fnos-(ch|preview)-/.test(id);
    const endpoint = "/music/api/v1/favorite-track/" + (op.target ? "create" : "delete");
    fetch(endpoint,{method:"POST",headers:{"Content-Type":"application/json"},credentials:"include",
      body:JSON.stringify({trackGUID:id,...(virtual ? {waitForResult:true} : {})})})
      .then(async res => {
        const data = await res.json();
        if (favorites.get(id) !== op) return;
        if (!res.ok || data?.code !== 0) throw Error(data?.msg || "收藏未成功");
        findTrimStore()?.getState()?.updateTrackMetadata?.(id,{isFavorite:op.target});
      }).catch(error => {
        if (favorites.get(id) === op) notify(error.message || "同步失败，请重试");
      }).finally(() => {
        if (favorites.get(id) === op) {favorites.delete(id);pushState(true);}
      });
  }
  let cachedAirPlayOutputs = [];

  let boundStore = null;
  let lastTrackId = "", lastQueueIndex = -1;
  let lastPushAt = 0;
  let lastStaticSig = "";
  function safeNum(v, fallback = 0) {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function absUrl(u) {
    if (!u) return "";
    try {
      return new URL(String(u), window.location.origin).href;
    } catch {
      return String(u);
    }
  }

  function findTrimStore() {
    if (bridge()) return bridge().store();
    const el = document.querySelector(".music-player-glass") || document.querySelector(".music-player-volume-button");
    if (!el) return null;
    const key = Object.getOwnPropertyNames(el).find((n) => n.startsWith("__reactFiber$"));
    let node = key ? el[key] : null;
    while (node) {
      for (const props of [node.memoizedProps, node.pendingProps, node.alternate?.memoizedProps]) {
        const val = props?.value;
        if (typeof val?.getState === "function" && typeof val.getState()?.addAndPlayTrack === "function") {
          return val;
        }
      }
      node = node.return;
    }
    return null;
  }

  function findPlayerCallback(name) {
    const glass = document.querySelector(".music-player-glass");
    if (!glass) return null;
    const key = Object.getOwnPropertyNames(glass).find((n) => n.startsWith("__reactFiber$"));
    const root = key ? glass[key] : null;
    if (!root || !root.child) return null;
    const queue = [root.child];
    let head = 0;
    let guard = 0;
    while (head < queue.length && guard++ < 400) {
      const n = queue[head++];
      if (!n) continue;
      const props = n.memoizedProps || n.pendingProps;
      if (typeof props?.[name] === "function") return props[name];
      if (n.sibling) queue.push(n.sibling);
      if (n.child) queue.push(n.child);
    }
    return null;
  }

  function parseLrcText(raw) {
    if (!raw || typeof raw !== "string") return { kind: "none", lines: [], plainText: "" };
    const lines = [];
    const timeTagRe = /\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]/g;
    for (const rawLine of raw.split(/\r?\n/)) {
      const trimmed = rawLine.trim();
      if (!trimmed) continue;
      let match;
      const times = [];
      let lastEnd = 0;
      timeTagRe.lastIndex = 0;
      while ((match = timeTagRe.exec(trimmed)) !== null) {
        const min = parseInt(match[1], 10);
        const sec = parseInt(match[2], 10);
        const msStr = match[3] || "0";
        const frac = msStr.length === 3 ? parseInt(msStr, 10) / 1000 : msStr.length === 2 ? parseInt(msStr, 10) / 100 : parseInt(msStr, 10) / 10;
        times.push(min * 60 + sec + frac);
        lastEnd = timeTagRe.lastIndex;
      }
      if (times.length > 0) {
        const text = trimmed.slice(lastEnd).trim();
        if (text) {
          for (const t of times) lines.push({ time: t, text });
        }
      }
    }
    if (lines.length > 0) {
      lines.sort((a, b) => a.time - b.time);
      return { kind: "synced", lines, plainText: "" };
    }
    const plain = raw.replace(/^\[[a-zA-Z]+:.*\]\s*$/gm, "").trim();
    if (plain) return { kind: "plain", lines: [], plainText: plain };
    return { kind: "none", lines: [], plainText: "" };
  }

  function normalizeStoreLyrics(lyr) {
    if (!lyr) return null;
    if (lyr.type === "synced" && Array.isArray(lyr.lines) && lyr.lines.length > 0) {
      return {
        kind: "synced",
        lines: lyr.lines.map((x) => ({ time: safeNum(x.time, 0), text: String(x.text || "") })),
        plainText: ""
      };
    }
    if (lyr.type === "plain" && lyr.text) {
      return { kind: "plain", lines: [], plainText: String(lyr.text) };
    }
    if (typeof lyr.rawText === "string" && lyr.rawText.trim()) {
      return parseLrcText(lyr.rawText);
    }
    return null;
  }

  async function ensureLyricsForTrack(trackId) {
    if (!trackId || lyricsCache.has(trackId) || lyricsInFlight.has(trackId)) return;
    if (Date.now() < (retryLyrics.get(trackId) || 0)) return;
    lyricsInFlight.add(trackId);
    try {
      const res = await fetch(`/music/api/v1/lyric/list?trackGUID=${encodeURIComponent(trackId)}`, { credentials: "include" });
      if (!res.ok) throw Error("lyrics");
      const json = await res.json();
      if (json?.code != null && json.code !== 0) throw Error("lyrics");
      retryLyrics.delete(trackId);
      const data = json?.data || json || {};
      const list = Array.isArray(data.list) ? data.list : [];
      const prefGuid = typeof data.preferred === "string" ? data.preferred : (data.preferred?.guid || "");
      let picked = prefGuid ? list.find((x) => x?.guid === prefGuid) : null;
      if (!picked) {
        picked = list.find((x) => typeof x?.content === "string" && /\[\d{1,3}:\d{2}/.test(x.content)) || list[0] || null;
      }
      const raw = picked?.content || picked?.lyric || picked?.lrc || picked?.text || "";
      const parsed = raw ? parseLrcText(String(raw)) : { kind: "none", lines: [], plainText: "" };
      if (parsed.kind === "synced" && typeof picked?.offset === "number" && Number.isFinite(picked.offset)) {
        const offSec = picked.offset / 1000;
        parsed.lines = parsed.lines.map((l) => ({ time: Math.max(0, l.time + offSec), text: l.text }));
      }
      lyricsCache.set(trackId, parsed);
      pushState(true);
    } catch {
      retryLyrics.set(trackId,Date.now()+15000);
    } finally {
      lyricsInFlight.delete(trackId);
    }
  }

  window.addEventListener("online",()=> {retryLyrics.clear();pushState(true);});
  function readQuality() {
    const pill = document.getElementById("fnos-quality-pill");
    if (!pill || pill.style.display === "none" || !pill.textContent?.trim()) return null;
    const cls = pill.classList.contains("hires") ? "hires"
      : pill.classList.contains("lossless") ? "lossless" : "lossy";
    return { text: pill.textContent.trim(), cls };
  }

  function readAirPlay() {
    return {active:cachedAirPlayOutputs.some(o => o.selected)};
  }
  function syncOutputs() {
    const rows = bridge()?.outputs() || [];
    cachedAirPlayOutputs = rows.map(o => ({
      id:String(o.id), name:o.name, selected:!!o.selected, volume:o.volume,
      isMacBridge:!!o.is_mac_bridge, requiresAuth:!!(o.needs_auth_key ?? o.requires_auth)
    }));
  }
  function refreshAirPlayOutputs(force) {
    if (force) bridge()?.refresh()?.then(() => pushState(true));
  }
  window.addEventListener("fnos-air-state", () => {syncOutputs();pushState(true);});
  window.addEventListener("fnos-mac-audio-change", () => pushState(true));

  function triggerOverlayAirPlayAction(fn) {
    const volBtn = Array.from(document.querySelectorAll(".music-player-volume-button, button[data-fnos-volume-trigger]"))
      .find((b) => b.offsetParent !== null) || document.querySelector(".music-player-volume-button, button[data-fnos-volume-trigger]");
    if (!volBtn) return false;
    const wasOpen = Boolean(document.getElementById("fnos-airplay-pop"));
    if (!wasOpen) volBtn.click();
    const pop = document.getElementById("fnos-airplay-pop");
    if (!pop) return false;
    const prevVis = pop.style.visibility;
    if (!wasOpen) pop.style.visibility = "hidden";
    try {
      fn(pop);
    } finally {
      if (!wasOpen) {
        setTimeout(() => {
          const p = document.getElementById("fnos-airplay-pop");
          if (p && p.style.visibility === "hidden") {
            document.body.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
          }
        }, 0);
      } else {
        pop.style.visibility = prevVis;
      }
    }
    return true;
  }

  function buildStatePayload() {
    const store = findTrimStore();
    const st = store?.getState?.();
    const tr = st?.currentTrack || null;
    const trackId = tr?.id ? String(tr.id) : "";

    const curIdx = Number(st?.currentIndex ?? -1);
    if (trackId !== lastTrackId || curIdx !== lastQueueIndex) {
      lastQueueIndex = curIdx;
      lastTrackId = trackId; queuePage = null;
    }

    let lyrics = normalizeStoreLyrics(tr?.lyrics);
    if (lyrics && lyrics.kind !== "none") {
      lyricsCache.set(trackId, lyrics);
    } else if (trackId) {
      if (lyricsCache.has(trackId)) {
        lyrics = lyricsCache.get(trackId);
      } else {
        lyrics = { kind: "none", lines: [], plainText: "" };
        ensureLyricsForTrack(trackId);
      }
    } else {
      lyrics = { kind: "none", lines: [], plainText: "" };
    }

    const queueRaw = Array.isArray(st?.queue) ? st.queue : [];
    const pageSize = 120;
    const lastPage = Math.max(0, Math.floor((queueRaw.length - 1) / pageSize));
    const startIdx = Math.min(lastPage, Math.max(0, Math.floor((queuePage ?? curIdx) / pageSize))) * pageSize;
    const endIdx = Math.min(queueRaw.length, startIdx + pageSize);
    const queue = [];
    for (let i = startIdx; i < endIdx; i++) {
      const q = queueRaw[i];
      if (!q) continue;
      queue.push({
        index: i,
        id: String(q.id || ""),
        title: String(q.title || ""),
        artist: String(q.artist || ""),
        coverUrl: absUrl(q.coverUrl || ""),
        duration: safeNum(q.duration, 0),
        isCurrent: i === curIdx
      });
    }

    const theme = document.body?.getAttribute("theme-mode") || document.documentElement.getAttribute("data-theme") || "dark";
    const quality = readQuality();
    syncOutputs();
    const airplay = readAirPlay();

    const isMacPlatform = /Mac/i.test(navigator.platform || navigator.userAgent || "");
    const macAudioDef = isMacPlatform ? (window.__fnosMacAudio?.defaultOutput || null) : null;
    const macBridge = isMacPlatform ? cachedAirPlayOutputs.find((o) => o.isMacBridge) : null;
    const extOutputs = cachedAirPlayOutputs.filter((o) => !o.isMacBridge);
    const extSelected = cachedAirPlayOutputs.filter((o) => o.selected);
    const localSelected = extSelected.length === 0 || Boolean(macBridge?.selected);
    const localLocked = extSelected.length === 0;
    const localVol = macBridge?.selected ? macBridge.volume :
      (bridge()?.localVolume() ?? (st?.isMuted ? 0 : Math.round(100 * safeNum(st?.volume,.3))));
    const localName = isMacPlatform
      ? (macAudioDef?.name && !macAudioDef.isBuiltIn ? String(macAudioDef.name) : "本机 Mac")
      : "本机扬声器";

    const audioPanel = {
      local: {
        name: localName,
        selected: localSelected,
        locked: localLocked,
        canJoin: Boolean(macBridge && !macBridge.requiresAuth),
        bridgeSelected: Boolean(macBridge?.selected),
        macBridgeId: macBridge ? macBridge.id : "",
        volume: localVol
      },
      outputs: extOutputs.map((o) => ({
        id: o.id,
        name: o.name,
        selected: o.selected,
        locked: Boolean(o.requiresAuth && !o.selected),
        volume: o.volume
      }))
    };

    const airplayOutputs = airplay.active
      ? extSelected.map((o) => ({
          id: o.id,
          name: o.name,
          volume: o.volume
        }))
      : [];
    const vol = localVol;

    return {
      hasTrack: Boolean(tr && trackId),
      trackId,
      title: String(tr?.title || "飞牛音乐"),
      artist: String(tr?.artist || ""),
      album: String(tr?.album || ""),
      coverUrl: absUrl(tr?.coverUrl || ""),
      isPlaying: Boolean(st?.isPlaying),
      isBuffering: Boolean(st?.isPlaybackBuffering),
      currentTime: Math.max(0, safeNum(st?.currentTime, 0)),
      duration: Math.max(0, safeNum(st?.duration, safeNum(tr?.duration, 0))),
      volume: vol,
      isMuted: localVol === 0,
      isFavorite: favorites.get(trackId)?.target ?? Boolean(tr?.isFavorite),
      favoritePending: favorites.has(trackId), notice, instance:instanceOf(st),
      repeatMode: String(st?.repeatMode || "all"),
      isShuffled: Boolean(st?.isShuffled),
      isRoaming: Boolean(st?.isRoaming),
      quality,
      airplay,
      airplayOutputs,
      audioPanel,
      theme: theme === "light" ? "light" : "dark",
      lyrics,
      queue,
      queueTotal: queueRaw.length
    };
  }

  function pushState(force = false) {
    const now = Date.now();
    if (!force && now - lastPushAt < 110) return;
    const payload = buildStatePayload();
    const qSig = payload.queue.slice(0, 12).map((q) => q.id).join(",");
    const staticSig = JSON.stringify([
      payload.trackId, payload.isPlaying, payload.isBuffering, payload.isFavorite,
      payload.repeatMode, payload.isShuffled, payload.isRoaming, payload.volume, payload.isMuted,
      payload.quality?.text, payload.airplay?.active, payload.theme,
      payload.audioPanel?.local?.selected, payload.audioPanel?.local?.bridgeSelected, payload.audioPanel?.local?.volume, payload.audioPanel?.local?.locked,
      payload.audioPanel?.outputs?.map((o) => `${o.id}:${o.selected}:${o.volume}:${o.locked}`).join(","),
      payload.lyrics?.kind, payload.lyrics?.lines?.length, payload.queueTotal, qSig
    ]);
    const changed = staticSig !== lastStaticSig;
    if (!force && !changed && now - lastPushAt < 200) return;
    if (!force && !changed && !payload.isPlaying && now - lastPushAt < 1200) return;
    lastStaticSig = staticSig;
    lastPushAt = now;
    try {
      window.webkit?.messageHandlers?.fnosMiniHost?.postMessage({ type: "state", payload });
    } catch {}
  }

  function ensureStoreHook() {
    const store = findTrimStore();
    if (boundStore === store) return;
    unsubscribe?.(); boundStore = null; unsubscribe = null;
    if (store && typeof store.subscribe === "function") {
      boundStore = store;
      unsubscribe = store.subscribe((next, prev) => pushState(!prev || next.isPlaying !== prev.isPlaying ||
        (!next.isPlaying && next.currentTime !== prev.currentTime) || next.repeatMode !== prev.repeatMode ||
        next.currentTrack !== prev.currentTrack || next.queue !== prev.queue || next.isShuffled !== prev.isShuffled));
      pushState(true);
    }
  }

  function ensureMiniButtonStyle() {
    if (document.getElementById("fnos-mac-mini-style")) return;
    const st = document.createElement("style");
    st.id = "fnos-mac-mini-style";
    st.textContent = `
      @media (min-width: 700px) {
        .music-player-glass > div.h-10.shrink-0:has(#fnos-mac-mini-btn) {
          gap: 2px !important;
        }
        .music-player-glass > div.h-10.shrink-0:has(#fnos-mac-mini-btn) [data-volume-open] {
          gap: 2px !important;
        }
        .music-player-glass > div.h-10.shrink-0:has(#fnos-mac-mini-btn) [data-volume-open] > div {
          width: 38px !important;
          height: 38px !important;
        }
        .music-player-glass > div.h-10.shrink-0:has(#fnos-mac-mini-btn) [data-volume-open] button {
          width: 38px !important;
          height: 38px !important;
        }
        #fnos-mac-mini-btn {
          width: 38px;
          height: 38px;
          border: none;
          background-color: transparent;
          cursor: pointer;
          pointer-events: auto;
          flex-shrink: 0;
          transition: background-color 0.2s ease, color 0.2s ease, transform 0.15s ease;
        }
        #fnos-mac-mini-btn:hover {
          background-color: var(--semi-color-nav-hover, var(--semi-color-fill-2, rgba(255, 255, 255, 0.12)));
          color: var(--semi-color-text-0, #ffffff);
        }
        #fnos-mac-mini-btn:active {
          background-color: var(--semi-color-fill-2, rgba(255, 255, 255, 0.18));
          transform: scale(0.94);
        }
      }
      @media (max-width: 699px) {
        #fnos-mac-mini-btn {
          display: none !important;
        }
      }
    `;
    document.head.appendChild(st);
  }

  function ensureMiniButtonInPlayerBar() {
    ensureMiniButtonStyle();
    const glass = document.querySelector(".music-player-glass");
    if (!glass) return;
    // The nested volume wrapper shares h-10/shrink-0, but holds only one icon.
    const rightSlot = glass.querySelector(":scope > div.h-10.shrink-0");
    if (!rightSlot) return;

    let btn = document.getElementById("fnos-mac-mini-btn");
    if (btn && btn.parentElement === rightSlot) return;
    if (btn) btn.remove();

    btn = document.createElement("button");
    btn.id = "fnos-mac-mini-btn";
    btn.type = "button";
    btn.title = "迷你播放器 (⌘⇧M)";
    btn.setAttribute("aria-label", "迷你播放器");
    btn.className = "music-player-readable music-player-nav-hover-button flex h-9 w-9 shrink-0 items-center justify-center rounded-full transition-colors";
    btn.innerHTML = `<svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="3"></rect><rect x="11" y="11" width="8" height="6" rx="1.4" fill="currentColor" fill-opacity="0.22"></rect></svg>`;
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      try {
        window.webkit?.messageHandlers?.fnosMiniHost?.postMessage({ type: "enterMini" });
      } catch {}
    });

    rightSlot.appendChild(btn);
  }

  window.__fnosMiniAction = (cmd, value) => {
    const store = findTrimStore();
    const st = store?.getState?.();
    if (["togglePlay","next","prev","stop","playQueueItem","playQueueIndex"].includes(cmd)) bridge()?.cancelPreview();
    switch (cmd) {
      case "togglePlay":
        if (st?.currentTrack) {
          st.toggleCurrentTrackPlayback?.();
          if (st.isPlaying) bridge()?.pause();
        } else if (st?.queue?.length) st.playTrack?.(0);
        break;
      case "stop":
        if (st?.isPlaying) st.setIsPlaying?.(false);
        bridge()?.pause();
        break;
      case "prev": st?.prevTrack?.(); break;
      case "next": st?.nextTrack?.(false); break;
      case "toggleFavorite":
        if (!value || value === st?.currentTrack?.id) toggleFavorite(st);
        break;
      case "cycleMode": {
        if (st && typeof st.setRepeatMode === "function" && typeof st.setShuffled === "function") {
          if (st.isRoaming && (!Array.isArray(st.queue) || st.queue.length <= 1)) {
            st.setShuffled(false);
            st.setRepeatMode(st.repeatMode === "one" ? "all" : "one");
          } else {
            const cur = st.isShuffled ? "shuffle" : st.repeatMode === "all" ? "list-repeat" : st.repeatMode === "one" ? "single-repeat" : "sequential";
            const order = ["sequential", "list-repeat", "single-repeat", "shuffle"];
            const next = order[(order.indexOf(cur) + 1) % order.length];
            if (next === "sequential") { st.setShuffled(false); st.setRepeatMode("off"); }
            else if (next === "list-repeat") { st.setShuffled(false); st.setRepeatMode("all"); }
            else if (next === "single-repeat") { st.setShuffled(false); st.setRepeatMode("one"); }
            else { st.setShuffled(true); st.setRepeatMode("off"); }
          }
        } else {
          st?.toggleRepeat?.();
        }
        break;
      }
      case "seek": {
        const dur = safeNum(st?.duration, safeNum(st?.currentTrack?.duration, 0));
        if (value?.instance !== instanceOf(st) || !st?.currentTrack) return;
        const rawSec = Number(value.seconds);
        if (!Number.isFinite(rawSec)) return;
        const sec = dur > 0 ? Math.max(0, Math.min(dur, rawSec)) : Math.max(0, rawSec);
        let handled = false;
        const onSeek = findPlayerCallback("onSeek");
        if (onSeek && st?.timelineSeekability === "seekable") {
          try { onSeek(sec); handled = true; } catch {}
        }
        const audio = document.querySelector("audio");
        if (!handled && audio && audio.readyState >= 1 && st.timelineSeekability !== "unseekable") {
          try {
            let startOff = 0;
            try {
              const src = audio.currentSrc || audio.src || "";
              if (src && !src.startsWith("blob:")) {
                const s = parseFloat(new URL(src, window.location.origin).searchParams.get("start") || "0");
                if (Number.isFinite(s) && s > 0) startOff = s;
              }
            } catch {}
            if (sec < startOff) throw Error("outside stream");
            audio.currentTime = sec - startOff;
            handled = true;
          } catch {}
        }
        if (readAirPlay().active && (!handled || !audio || audio.paused || audio.readyState < 1)) {
          fetch("/music/api/ext/airplay/cmd", {
            method:"POST",headers:{"Content-Type":"application/json"},credentials:"include",
            body:JSON.stringify({cmd:"seek",value:Math.round(sec*1000),resume:!!st.isPlaying})
          }).then(async res => {
            if (!res.ok || !(await res.json()).ok) throw Error();
            if (instanceOf(store.getState()) === value.instance && st.isPlaying) st.setCurrentTime?.(sec);
          }).catch(()=>notify("跳转未成功"));
        } else if (handled) st.setCurrentTime?.(sec);
        else notify("此时无法跳转");
        break;
      }
      case "setVolume": case "setOutputVolume": case "setGroupVolumes":
      case "toggleMute": case "remoteToggleMute": case "volUp": case "volDown":
        if (!bridge()) notify("音频控制未就绪");
        else bridge().volume(cmd,value);
        break;
      case "toggleLocalOutput": {
        triggerOverlayAirPlayAction((pop) => {
          pop.querySelector("#ap-local-toggle")?.click();
        });
        break;
      }
      case "setLocalOnly": {
        triggerOverlayAirPlayAction((pop) => {
          const btn = pop.querySelector("#ap-local-only") || pop.querySelector("#ap-local-toggle");
          btn?.click();
        });
        break;
      }
      case "toggleExtOutput": {
        const oid = String(value || "");
        if (!oid) break;
        triggerOverlayAirPlayAction((pop) => {
          const btns = Array.from(pop.querySelectorAll(".ap-ext-toggle"));
          const target = btns.find((b) => b.dataset.id === oid);
          target?.click();
        });
        break;
      }
      case "refreshAirPlay": {
        void refreshAirPlayOutputs(true);
        break;
      }
      case "queuePage":
        queuePage = Math.max(0,Math.floor(Number(value)||0));
        pushState(true);
        break;
      case "playQueueItem": {
        if (value && typeof value === "object") {
          const qid = String(value.id || "");
          const qidx = Number(value.index);
          if (qid && Number.isInteger(qidx) && qidx >= 0 && String(st?.queue?.[qidx]?.id) === qid) {
            st.playTrack?.(qidx);
          } else notify("播放队列已更新，请重新选择");
        }
        break;
      }
      case "playQueueIndex": {
        const idx = Number(value);
        if (Number.isFinite(idx) && idx >= 0) st?.playTrack?.(idx);
        break;
      }
      case "openAirPlay": {
        const btns = Array.from(document.querySelectorAll(".music-player-volume-button, button[data-fnos-volume-trigger]"));
        const visible = btns.find((b) => b.offsetParent !== null) || btns[0];
        visible?.click();
        break;
      }
    }
    setTimeout(() => pushState(true), 60);
  };

  function tick() {
    ensureStoreHook();
    ensureMiniButtonInPlayerBar();
    pushState(false);
  }

  let obsScheduled = false;
  const obs = new MutationObserver((mutations) => {
    const attrChanged = mutations.some((m) => m.type === "attributes");
    if (!obsScheduled) {
      obsScheduled = true;
      requestAnimationFrame(() => {
        obsScheduled = false;
        ensureStoreHook();
        ensureMiniButtonInPlayerBar();
        if (attrChanged) pushState(true);
      });
    }
  });
  if (document.body) {
    obs.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["theme-mode", "data-fnos-ap-active"] });
  }
  function schedule() {
    try { tick(); } finally {
      setTimeout(schedule,boundStore?.getState?.()?.isPlaying ? 500 : document.hidden ? 5000 : 2000);
    }
  }
  setTimeout(schedule, 350);
})();
"""#
}

private final class ControlSocketServer {
    private let socketPath: String
    private let handler: (String) -> Bool
    private let queue = DispatchQueue(label: "org.fnosmusic.enhancer.control-socket", qos: .userInteractive)
    private var serverFD: Int32 = -1
    private var isRunning = false

    init(
        socketPath: String = (NSHomeDirectory() as NSString).appendingPathComponent("Library/Caches/org.fnosmusic.enhancer/control.sock"),
        handler: @escaping (String) -> Bool
    ) {
        self.socketPath = socketPath
        self.handler = handler
    }

    deinit {
        stop()
    }

    func start() {
        queue.async { [weak self] in
            self?.startLocked()
        }
    }

    func stop() {
        isRunning = false
        let fd = serverFD
        serverFD = -1
        if fd >= 0 {
            Darwin.shutdown(fd, SHUT_RDWR)
            Darwin.close(fd)
        }
        Darwin.unlink(socketPath)
    }

    private func startLocked() {
        guard !isRunning else { return }

        let dir = (socketPath as NSString).deletingLastPathComponent
        try? FileManager.default.createDirectory(atPath: dir, withIntermediateDirectories: true)
        Darwin.unlink(socketPath)

        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { return }

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = socketPath.utf8CString
        let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
        guard pathBytes.count <= maxLen else {
            Darwin.close(fd)
            return
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { rawBuf in
            rawBuf.initializeMemory(as: UInt8.self, repeating: 0)
            pathBytes.withUnsafeBytes { src in
                rawBuf.copyMemory(from: src)
            }
        }

        let bindOK = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                Darwin.bind(fd, sockPtr, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard bindOK == 0 else {
            Darwin.close(fd)
            return
        }

        Darwin.chmod(socketPath, 0o600)

        guard Darwin.listen(fd, 16) == 0 else {
            Darwin.close(fd)
            Darwin.unlink(socketPath)
            return
        }

        serverFD = fd
        isRunning = true

        while isRunning {
            let clientFD = Darwin.accept(fd, nil, nil)
            if clientFD < 0 {
                if !isRunning { break }
                if errno == EINTR { continue }
                break
            }
            handleClient(clientFD)
        }
    }

    private func handleClient(_ clientFD: Int32) {
        var tv = timeval(tv_sec: 1, tv_usec: 0)
        Darwin.setsockopt(clientFD, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))

        var buffer = [UInt8](repeating: 0, count: 256)
        let n = Darwin.read(clientFD, &buffer, buffer.count)
        let ok: Bool
        if n > 0 {
            let data = Data(buffer.prefix(n))
            let raw = String(data: data, encoding: .utf8) ?? ""
            let firstLine = raw.split(whereSeparator: { $0 == "\n" || $0 == "\r" }).first.map(String.init) ?? ""
            ok = handler(firstLine)
        } else {
            ok = false
        }

        let reply = ok ? "ok\n" : "err\n"
        reply.withCString { cstr in
            _ = Darwin.write(clientFD, cstr, strlen(cstr))
        }
        Darwin.close(clientFD)
    }
}

@main
enum FeiniuMusicLauncher {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        let delegate = AppDelegate()
        app.delegate = delegate
        app.run()
    }
}
