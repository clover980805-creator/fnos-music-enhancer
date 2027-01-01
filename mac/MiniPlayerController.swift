import Cocoa
import WebKit

private final class FloatingMiniPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

final class MiniPlayerController: NSObject, NSWindowDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    private let baseURL: URL
    private let onCommand: (String, Any?) -> Void
    private let panelWidth: CGFloat = 436
    private let defaultHeight: CGFloat = 106

    private var panel: FloatingMiniPanel!
    private var visualEffect: NSVisualEffectView!
    private var webView: WKWebView!
    private var isPageLoaded = false
    private var pendingStateJSON: String?
    private var currentTheme = "dark"

    // Safe native window drag tracking (avoids async performDrag crashes)
    private var eventMonitor: Any?
    private var lastMouseDownLocation: NSPoint?
    private var dragStartMouseLocation: NSPoint?
    private var dragStartPanelOrigin: NSPoint?
    private var isDraggingPanel = false

    // Stable top-edge anchor during animated drawer transitions
    private var isAnimatingResize = false
    private var targetTopY: CGFloat?

    private let posDefaultsKey = "FeiniuMusicMiniOrigin"
    private let pinDefaultsKey = "FeiniuMusicMiniPinned"

    private(set) var isPinned: Bool = true {
        didSet {
            UserDefaults.standard.set(isPinned, forKey: pinDefaultsKey)
            panel?.level = isPinned ? .floating : .normal
            syncPinUI()
        }
    }

    var isVisible: Bool {
        panel?.isVisible ?? false
    }

    init(baseURL: URL, onCommand: @escaping (String, Any?) -> Void) {
        self.baseURL = baseURL
        self.onCommand = onCommand
        if UserDefaults.standard.object(forKey: pinDefaultsKey) != nil {
            self.isPinned = UserDefaults.standard.bool(forKey: pinDefaultsKey)
        }
        super.init()
        setupPanel()
        setupDragMonitor()
        NotificationCenter.default.addObserver(self, selector: #selector(clampOriginToVisibleScreens),
            name: NSApplication.didChangeScreenParametersNotification, object: nil)
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(cancelActiveDrag),
            name: NSApplication.didResignActiveNotification,
            object: nil
        )
    }

    deinit {
        NotificationCenter.default.removeObserver(self)
        if let monitor = eventMonitor {
            NSEvent.removeMonitor(monitor)
        }
    }

    @objc private func cancelActiveDrag() {
        if isDraggingPanel {
            isDraggingPanel = false
            dragStartMouseLocation = nil
            dragStartPanelOrigin = nil
            saveOrigin()
        }
        lastMouseDownLocation = nil
    }

    private func setupPanel() {
        let initialOrigin = savedOrigin() ?? defaultOrigin()
        let rect = NSRect(origin: initialOrigin, size: NSSize(width: panelWidth, height: defaultHeight))

        let p = FloatingMiniPanel(
            contentRect: rect,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        p.becomesKeyOnlyIfNeeded = false
        p.hidesOnDeactivate = false
        p.isOpaque = false
        p.backgroundColor = .clear
        p.hasShadow = true
        p.isMovableByWindowBackground = false
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        p.level = isPinned ? .floating : .normal
        p.appearance = NSAppearance(named: .darkAqua)
        p.delegate = self

        let fx = NSVisualEffectView(frame: NSRect(origin: .zero, size: rect.size))
        fx.autoresizingMask = [.width, .height]
        fx.material = .hudWindow
        fx.blendingMode = .behindWindow
        fx.state = .active
        fx.maskImage = Self.roundedMaskImage(cornerRadius: 16)
        fx.wantsLayer = true
        fx.layer?.cornerRadius = 16
        fx.layer?.masksToBounds = true

        let config = WKWebViewConfiguration()
        config.websiteDataStore = WKWebsiteDataStore.default()
        config.userContentController.add(self, name: "fnosMini")

        let wv = WKWebView(frame: fx.bounds, configuration: config)
        wv.autoresizingMask = [.width, .height]
        wv.navigationDelegate = self
        wv.setValue(false, forKey: "drawsBackground")
        wv.wantsLayer = true
        wv.layer?.cornerRadius = 16
        wv.layer?.masksToBounds = true

        fx.addSubview(wv)
        p.contentView = fx

        self.panel = p
        self.visualEffect = fx
        self.webView = wv

        loadMiniHTML()
    }

    private func setupDragMonitor() {
        eventMonitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .leftMouseDragged, .leftMouseUp]) { [weak self] event in
            guard let self = self, let panel = self.panel, panel.isVisible else { return event }
            switch event.type {
            case .leftMouseDown:
                if event.window === panel {
                    self.lastMouseDownLocation = NSEvent.mouseLocation
                } else {
                    self.lastMouseDownLocation = nil
                    self.isDraggingPanel = false
                }
            case .leftMouseDragged:
                if self.isDraggingPanel {
                    if (NSEvent.pressedMouseButtons & 1) == 0 {
                        self.cancelActiveDrag()
                        return event
                    }
                    if let startMouse = self.dragStartMouseLocation, let startOrigin = self.dragStartPanelOrigin {
                        let cur = NSEvent.mouseLocation
                        let nextOrigin = NSPoint(
                            x: startOrigin.x + (cur.x - startMouse.x),
                            y: startOrigin.y + (cur.y - startMouse.y)
                        )
                        panel.setFrameOrigin(nextOrigin)
                        self.targetTopY = panel.frame.maxY
                        return nil
                    }
                }
            case .leftMouseUp:
                if self.isDraggingPanel {
                    self.isDraggingPanel = false
                    self.dragStartMouseLocation = nil
                    self.dragStartPanelOrigin = nil
                    self.saveOrigin()
                }
                self.lastMouseDownLocation = nil
            default:
                break
            }
            return event
        }
    }

    private static func roundedMaskImage(cornerRadius: CGFloat) -> NSImage {
        let edge = cornerRadius * 2 + 4
        let size = NSSize(width: edge, height: edge)
        let img = NSImage(size: size, flipped: false) { rect in
            NSColor.clear.setFill()
            rect.fill()
            NSColor.black.setFill()
            NSBezierPath(roundedRect: rect, xRadius: cornerRadius, yRadius: cornerRadius).fill()
            return true
        }
        img.capInsets = NSEdgeInsets(top: cornerRadius + 1, left: cornerRadius + 1, bottom: cornerRadius + 1, right: cornerRadius + 1)
        img.resizingMode = .stretch
        return img
    }
    private func loadMiniHTML() {
        if let url = Bundle.main.url(forResource: "mini", withExtension: "html"),
           let html = try? String(contentsOf: url, encoding: .utf8) {
            webView.loadHTMLString(html, baseURL: baseURL)
            return
        }
        let fallbackPath = URL(fileURLWithPath: CommandLine.arguments[0])
            .deletingLastPathComponent()
            .appendingPathComponent("mini.html")
        if let html = try? String(contentsOf: fallbackPath, encoding: .utf8) {
            webView.loadHTMLString(html, baseURL: baseURL)
        }
    }

    func show() {
        clampOriginToVisibleScreens()
        targetTopY = panel.frame.maxY
        panel.orderFrontRegardless()
        panel.makeKey()
        panel.invalidateShadow()
        NSApp.activate(ignoringOtherApps: true)
        syncPinUI()
    }

    func hide() {
        isDraggingPanel = false
        saveOrigin()
        panel.orderOut(nil)
    }

    func togglePin() {
        isPinned.toggle()
    }

    func setTheme(_ mode: String) {
        let normalized = (mode == "light") ? "light" : "dark"
        guard normalized != currentTheme else { return }
        currentTheme = normalized
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            if normalized == "light" {
                self.panel.appearance = NSAppearance(named: .aqua)
                self.visualEffect.material = .popover
            } else {
                self.panel.appearance = NSAppearance(named: .darkAqua)
                self.visualEffect.material = .hudWindow
            }
        }
    }

    func updateStateJSON(_ json: String) {
        pendingStateJSON = json
        guard isPageLoaded else { return }
        let js = "window.__fnosMiniApplyState && window.__fnosMiniApplyState(\(json));"
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    private func syncPinUI() {
        guard isPageLoaded else { return }
        webView.evaluateJavaScript("window.__fnosMiniUpdatePin && window.__fnosMiniUpdatePin(\(isPinned ? "true" : "false"));", completionHandler: nil)
    }

    private func resizeHeight(_ targetHeight: CGFloat) {
        let clamped = max(defaultHeight, min(460, targetHeight))
        var frame = panel.frame
        let topY = targetTopY ?? frame.maxY
        targetTopY = topY

        guard abs(clamped - frame.size.height) > 0.5 else { return }
        frame.size.height = clamped
        frame.origin.y = topY - clamped

        if let vf = (panel.screen ?? NSScreen.main)?.visibleFrame, frame.origin.y < vf.minY + 8 {
            frame.origin.y = vf.minY + 8
        }

        isAnimatingResize = true
        NSAnimationContext.runAnimationGroup { ctx in
            ctx.duration = 0.2
            ctx.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            panel.animator().setFrame(frame, display: true)
        } completionHandler: { [weak self] in
            guard let self = self else { return }
            self.isAnimatingResize = false
            self.panel.invalidateShadow()
            self.saveOrigin()
        }
    }

    // MARK: - Frame Persistence

    private func defaultOrigin() -> NSPoint {
        let screenFrame = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        return NSPoint(
            x: screenFrame.maxX - panelWidth - 28,
            y: screenFrame.maxY - defaultHeight - 28
        )
    }

    private func savedOrigin() -> NSPoint? {
        guard let str = UserDefaults.standard.string(forKey: posDefaultsKey) else { return nil }
        let pt = NSPointFromString(str)
        return pt == .zero ? nil : pt
    }

    private func saveOrigin() {
        guard let panel = panel else { return }
        let topY = targetTopY ?? panel.frame.maxY
        let collapsedOrigin = NSPoint(x: panel.frame.minX, y: topY - defaultHeight)
        UserDefaults.standard.set(NSStringFromPoint(collapsedOrigin), forKey: posDefaultsKey)
    }

    @objc private func clampOriginToVisibleScreens() {
        let screens = NSScreen.screens
        guard !screens.isEmpty else { return }
        var frame = panel.frame
        let isOnAnyScreen = screens.contains { $0.visibleFrame.contains(frame) }
        if !isOnAnyScreen {
            let origin = defaultOrigin()
            frame.origin.x = origin.x
            frame.origin.y = origin.y - (frame.height - defaultHeight)
            panel.setFrame(frame, display: false)
            targetTopY = panel.frame.maxY
        }
    }

    func windowDidMove(_ notification: Notification) {
        if !isAnimatingResize {
            targetTopY = panel.frame.maxY
        }
        saveOrigin()
    }

    func windowDidResignKey(_ notification: Notification) {
        cancelActiveDrag()
    }

    // MARK: - WKNavigationDelegate

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        isPageLoaded = false
        loadMiniHTML()
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        isPageLoaded = true
        syncPinUI()
        if let json = pendingStateJSON {
            updateStateJSON(json)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if navigationAction.navigationType == .other {
            decisionHandler(.allow)
            return
        }
        decisionHandler(.cancel)
    }

    // MARK: - WKScriptMessageHandler

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "fnosMini", let dict = message.body as? [String: Any],
              let type = dict["type"] as? String else { return }

        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            switch type {
            case "drag":
                // Only engage drag if left mouse button is actively pressed inside panel
                if (NSEvent.pressedMouseButtons & 1) != 0, let downLoc = self.lastMouseDownLocation {
                    self.dragStartMouseLocation = downLoc
                    self.dragStartPanelOrigin = self.panel.frame.origin
                    self.isDraggingPanel = true
                }
            case "resize":
                if let h = dict["height"] as? Double {
                    self.resizeHeight(CGFloat(h))
                } else if let h = dict["height"] as? Int {
                    self.resizeHeight(CGFloat(h))
                }
            case "command":
                if let cmd = dict["cmd"] as? String {
                    self.onCommand(cmd, dict["value"])
                }
            default:
                break
            }
        }
    }
}
