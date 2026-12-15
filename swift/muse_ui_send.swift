import AppKit
import ApplicationServices
import CoreGraphics
import Foundation

struct CheckOutput: Codable {
    let ok: Bool
    let screen_locked: Bool
    let accessibility: Bool
    let muse_running: Bool
    let window_x: Double?
    let window_y: Double?
    let window_w: Double?
    let window_h: Double?
    let muse_busy: Bool
    let in_main_chat: Bool
    let chat_height_px: Double?
    let composer_x: Double?
    let composer_y: Double?
    let composer_w: Double?
    let composer_h: Double?
    let user_idle_seconds: Double
    let error: String?
}

struct SendOutput: Codable {
    let ok: Bool
    let dry_run: Bool
    let screen_locked: Bool
    let sent_chars: Int
    let click_x: Double?
    let click_y: Double?
    let previous_app: String?
    let elapsed_ms: Int
    let created_new_chat: Bool
    let muse_busy: Bool
    let user_idle_seconds: Double?
    let error: String?
}

struct AXInspection {
    var museBusy: Bool = false
    var inMainChat: Bool = false
    var chatHeightPx: Double? = nil
    var composerRect: CGRect? = nil
}

func emitJSON<T: Encodable>(_ value: T) {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    if let data = try? encoder.encode(value), let str = String(data: data, encoding: .utf8) {
        print(str)
    }
}

func isScreenLocked() -> Bool {
    guard let dict = CGSessionCopyCurrentDictionary() as? [String: Any] else {
        return false
    }
    if let locked = dict["CGSSessionScreenIsLocked"] as? Bool {
        return locked
    }
    if let lockedNum = dict["CGSSessionScreenIsLocked"] as? NSNumber {
        return lockedNum.boolValue
    }
    return false
}

func userIdleSeconds() -> Double {
    let d1 = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .keyDown)
    let d2 = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .mouseMoved)
    let d3 = CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: .leftMouseDown)
    let raw = max(0.0, min(d1, min(d2, d3)))
    if !raw.isFinite {
        return 0.0
    }
    return (raw * 100.0).rounded() / 100.0
}

var targetBundleId = ProcessInfo.processInfo.environment["MUSE_BUNDLE_ID"] ?? "com.meta.endo"
var targetAppName = ProcessInfo.processInfo.environment["MUSE_APP_NAME"] ?? "Muse"
var mainChatTitle: String? = ProcessInfo.processInfo.environment["MUSE_MAIN_CHAT_TITLE"]

func findMuseApp() -> NSRunningApplication? {
    let apps = NSRunningApplication.runningApplications(withBundleIdentifier: targetBundleId)
    if let first = apps.first {
        return first
    }
    return NSWorkspace.shared.runningApplications.first { $0.localizedName == targetAppName }
}

func findMuseWindowBounds() -> CGRect? {
    let options: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let infoList = CGWindowListCopyWindowInfo(options, kCGNullWindowID) as? [[String: Any]] else {
        return nil
    }
    var bestRect: CGRect?
    var bestArea: Double = 0
    for info in infoList {
        let owner = info[kCGWindowOwnerName as String] as? String ?? ""
        let layer = info[kCGWindowLayer as String] as? Int ?? -1
        guard owner == targetAppName, layer == 0 else { continue }
        guard let boundsDict = info[kCGWindowBounds as String] as? [String: Any],
              let rect = CGRect(dictionaryRepresentation: boundsDict as CFDictionary)
        else { continue }
        if rect.width >= 300 && rect.height >= 300 {
            let area = Double(rect.width * rect.height)
            if area > bestArea {
                bestArea = area
                bestRect = rect
            }
        }
    }
    return bestRect
}

func axString(_ el: AXUIElement, _ attr: String) -> String? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, attr as CFString, &value) == .success,
          let str = value as? String,
          !str.isEmpty
    else {
        return nil
    }
    return str
}

func axRect(_ el: AXUIElement) -> CGRect? {
    var posRef: CFTypeRef?
    var sizeRef: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posRef) == .success,
          AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &sizeRef) == .success,
          let pv = posRef,
          let sv = sizeRef,
          CFGetTypeID(pv) == AXValueGetTypeID(),
          CFGetTypeID(sv) == AXValueGetTypeID()
    else {
        return nil
    }
    var pt = CGPoint.zero
    var sz = CGSize.zero
    guard AXValueGetValue(pv as! AXValue, .cgPoint, &pt),
          AXValueGetValue(sv as! AXValue, .cgSize, &sz)
    else {
        return nil
    }
    return CGRect(origin: pt, size: sz)
}

func axChildren(_ el: AXUIElement) -> [AXUIElement] {
    var ref: CFTypeRef?
    guard AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &ref) == .success,
          let list = ref as? [AXUIElement]
    else {
        return []
    }
    return list
}

func findMuseAXWindow(for app: NSRunningApplication) -> AXUIElement? {
    let axApp = AXUIElementCreateApplication(app.processIdentifier)
    var winRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(axApp, kAXWindowsAttribute as CFString, &winRef) == .success,
       let windows = winRef as? [AXUIElement],
       !windows.isEmpty
    {
        var bestWin: AXUIElement?
        var bestArea: Double = 0
        for win in windows {
            if let r = axRect(win), r.width >= 300, r.height >= 300 {
                let area = Double(r.width * r.height)
                if area > bestArea {
                    bestArea = area
                    bestWin = win
                }
            }
        }
        return bestWin ?? windows.first
    }
    var focusedRef: CFTypeRef?
    if AXUIElementCopyAttributeValue(axApp, kAXFocusedWindowAttribute as CFString, &focusedRef) == .success,
       let fw = focusedRef
    {
        return (fw as! AXUIElement)
    }
    return nil
}

func inspectAXWindow(_ axWindow: AXUIElement, windowBounds: CGRect?) -> AXInspection {
    var result = AXInspection()
    let winRect = windowBounds ?? axRect(axWindow)
    let winY = winRect.map { Double($0.origin.y) } ?? 0.0
    let winH = winRect.map { Double($0.size.height) } ?? 1000.0
    let headerMaxY = winY + 140.0
    let composerMinY = winY + winH - 140.0

    var mainChatHeaderSeen = false
    var sideChatOverrideSeen = false

    func walk(_ el: AXUIElement, depth: Int) {
        if depth > 16 { return }
        let role = axString(el, kAXRoleAttribute) ?? ""
        let title = axString(el, kAXTitleAttribute) ?? ""
        let desc = axString(el, kAXDescriptionAttribute) ?? ""

        if role == "AXGroup" && (title == "Chat messages" || desc == "Chat messages") {
            if let r = axRect(el) {
                result.chatHeightPx = Double(r.size.height)
            }
        } else if role == "AXButton" {
            let hasMessage = title.contains("Message")
            let hasStop = title.contains("Stop")
            if hasMessage && hasStop {
                result.museBusy = true
            }
            if hasMessage {
                if let r = axRect(el) {
                    if let existing = result.composerRect {
                        if r.width > existing.width {
                            result.composerRect = r
                        }
                    } else {
                        result.composerRect = r
                    }
                }
            } else if title == "Stop" {
                if let r = axRect(el), Double(r.origin.y) > composerMinY {
                    result.museBusy = true
                }
            }

            let combined = "\(title) \(desc)"
            let looksLikeMain = combined.contains("Main chat")
                || (mainChatTitle.map { !$0.isEmpty && combined.contains($0) } ?? false)
            let looksLikeSideOverride = combined.localizedCaseInsensitiveContains("Back to main chat")
                || (combined.localizedCaseInsensitiveContains("Side chat")
                    && !combined.localizedCaseInsensitiveContains("Open chat and side chats"))
                || combined.localizedCaseInsensitiveContains("Close side chat")
            if looksLikeMain || looksLikeSideOverride {
                if let r = axRect(el), Double(r.origin.y) < headerMaxY {
                    if looksLikeMain {
                        mainChatHeaderSeen = true
                    }
                    if looksLikeSideOverride {
                        sideChatOverrideSeen = true
                    }
                }
            }
        }

        for child in axChildren(el) {
            walk(child, depth: depth + 1)
        }
    }

    walk(axWindow, depth: 0)
    result.inMainChat = mainChatHeaderSeen && !sideChatOverrideSeen
    return result
}

func findAXButton(in root: AXUIElement, maxDepth: Int = 16, matching predicate: (String, String) -> Bool) -> AXUIElement? {
    var match: AXUIElement? = nil
    func walk(_ el: AXUIElement, depth: Int) {
        if match != nil || depth > maxDepth { return }
        let role = axString(el, kAXRoleAttribute) ?? ""
        if role == "AXButton" {
            let title = axString(el, kAXTitleAttribute) ?? ""
            let desc = axString(el, kAXDescriptionAttribute) ?? ""
            if predicate(title, desc) {
                match = el
                return
            }
        }
        for child in axChildren(el) {
            walk(child, depth: depth + 1)
            if match != nil { return }
        }
    }
    walk(root, depth: 0)
    return match
}

func openNewSideChat(in axWindow: AXUIElement) -> Bool {
    let findNewSideChatBtn: () -> AXUIElement? = {
        findAXButton(in: axWindow) { title, desc in
            title == "New side chat" || desc == "New side chat"
        }
    }
    let findChatsToggleBtn: () -> AXUIElement? = {
        findAXButton(in: axWindow) { title, _ in
            title.hasPrefix("Chats") || title.localizedCaseInsensitiveContains("Open chat and side chats")
        }
    }

    var newBtn = findNewSideChatBtn()
    if newBtn == nil {
        if let chatsBtn = findChatsToggleBtn() {
            AXUIElementPerformAction(chatsBtn, kAXPressAction as CFString)
            Thread.sleep(forTimeInterval: 0.40)
            newBtn = findNewSideChatBtn()
        }
    }

    guard let targetBtn = newBtn else {
        return false
    }

    let pressErr = AXUIElementPerformAction(targetBtn, kAXPressAction as CFString)
    if pressErr != .success {
        return false
    }
    Thread.sleep(forTimeInterval: 0.55)

    if findNewSideChatBtn() != nil, let chatsBtn = findChatsToggleBtn() {
        AXUIElementPerformAction(chatsBtn, kAXPressAction as CFString)
        Thread.sleep(forTimeInterval: 0.25)
    }
    return true
}

func activateApp(bundleId: String?, appName: String?) {
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/open")
    if let bid = bundleId, !bid.isEmpty {
        proc.arguments = ["-b", bid]
    } else if let name = appName, !name.isEmpty {
        proc.arguments = ["-a", name]
    } else {
        return
    }
    try? proc.run()
    proc.waitUntilExit()
}

func ensureMuseRunning(timeoutSeconds: Double = 20.0) -> NSRunningApplication? {
    if let app = findMuseApp() {
        return app
    }
    activateApp(bundleId: targetBundleId, appName: targetAppName)
    let deadline = Date().addingTimeInterval(timeoutSeconds)
    while Date() < deadline {
        if let app = findMuseApp(), findMuseAXWindow(for: app) != nil {
            return app
        }
        Thread.sleep(forTimeInterval: 0.25)
    }
    return findMuseApp()
}

func ensureMuseRunningAndVisible(timeoutSeconds: Double = 20.0) -> (NSRunningApplication?, CGRect?) {
    activateApp(bundleId: targetBundleId, appName: targetAppName)
    let deadline = Date().addingTimeInterval(timeoutSeconds)
    while Date() < deadline {
        if let app = findMuseApp() {
            if let bounds = findMuseWindowBounds() {
                return (app, bounds)
            }
            app.unhide()
            app.activate()
        }
        Thread.sleep(forTimeInterval: 0.25)
    }
    return (findMuseApp(), findMuseWindowBounds())
}

func postClick(at point: CGPoint) {
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    let move = CGEvent(mouseEventSource: src, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left)
    let down = CGEvent(mouseEventSource: src, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left)
    let up = CGEvent(mouseEventSource: src, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left)
    move?.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.04)
    down?.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.04)
    up?.post(tap: .cghidEventTap)
}

func postKey(keyCode: CGKeyCode, flags: CGEventFlags = []) {
    guard let src = CGEventSource(stateID: .hidSystemState) else { return }
    let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true)
    let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false)
    down?.flags = flags
    up?.flags = flags
    down?.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.03)
    up?.post(tap: .cghidEventTap)
}

let args = Array(CommandLine.arguments.dropFirst())
var checkOnly = false
var dryRun = false
var newChat = false
var newChatOnly = false
var requireIdle = false
var requireUserIdle = false
var waitUserIdle: Double = 0.0
var maxIdleWait: Double = 10.0
var message: String? = nil
var sendFile: String? = nil
var xRatio: Double = 0.58
var yOffset: Double = 46.0

var i = 0
while i < args.count {
    switch args[i] {
    case "--check":
        checkOnly = true
    case "--dry-run":
        dryRun = true
    case "--new-chat":
        newChat = true
    case "--new-chat-only":
        newChatOnly = true
    case "--require-idle":
        requireIdle = true
    case "--require-user-idle":
        requireUserIdle = true
    case "--bundle-id":
        if i + 1 < args.count {
            targetBundleId = args[i + 1]
            i += 1
        }
    case "--app-name":
        if i + 1 < args.count {
            targetAppName = args[i + 1]
            i += 1
        }
    case "--main-chat-title":
        if i + 1 < args.count {
            mainChatTitle = args[i + 1]
            i += 1
        }
    case "--wait-user-idle":
        if i + 1 < args.count, let v = Double(args[i + 1]) {
            waitUserIdle = max(0.0, v)
            i += 1
        }
    case "--max-idle-wait":
        if i + 1 < args.count, let v = Double(args[i + 1]) {
            maxIdleWait = max(0.0, v)
            i += 1
        }
    case "--message":
        if i + 1 < args.count {
            message = args[i + 1]
            i += 1
        }
    case "--send-file":
        if i + 1 < args.count {
            sendFile = args[i + 1]
            i += 1
        }
    case "--x-ratio":
        if i + 1 < args.count, let v = Double(args[i + 1]) {
            xRatio = v
            i += 1
        }
    case "--y-offset":
        if i + 1 < args.count, let v = Double(args[i + 1]) {
            yOffset = v
            i += 1
        }
    default:
        break
    }
    i += 1
}

let locked = isScreenLocked()
let axTrusted = AXIsProcessTrusted()

if checkOnly {
    let app = findMuseApp()
    let running = app != nil
    let bounds = findMuseWindowBounds()
    var axInfo = AXInspection()
    if axTrusted, let app = app, let axWin = findMuseAXWindow(for: app) {
        axInfo = inspectAXWindow(axWin, windowBounds: bounds)
    }
    let comp = axInfo.composerRect
    emitJSON(
        CheckOutput(
            ok: !locked && axTrusted,
            screen_locked: locked,
            accessibility: axTrusted,
            muse_running: running,
            window_x: bounds.map { Double($0.origin.x) },
            window_y: bounds.map { Double($0.origin.y) },
            window_w: bounds.map { Double($0.size.width) },
            window_h: bounds.map { Double($0.size.height) },
            muse_busy: axInfo.museBusy,
            in_main_chat: axInfo.inMainChat,
            chat_height_px: axInfo.chatHeightPx,
            composer_x: comp.map { Double($0.origin.x) },
            composer_y: comp.map { Double($0.origin.y) },
            composer_w: comp.map { Double($0.size.width) },
            composer_h: comp.map { Double($0.size.height) },
            user_idle_seconds: userIdleSeconds(),
            error: locked ? "screen_locked" : (!axTrusted ? "accessibility_denied" : nil)
        )
    )
    if locked { exit(75) }
    if !axTrusted { exit(74) }
    exit(0)
}

let startTime = Date()

if newChatOnly {
    if locked {
        emitJSON(
            SendOutput(
                ok: false, dry_run: dryRun, screen_locked: true, sent_chars: 0,
                click_x: nil, click_y: nil, previous_app: nil,
                elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(), error: "screen_locked"
            )
        )
        exit(75)
    }
    if !axTrusted {
        emitJSON(
            SendOutput(
                ok: false, dry_run: dryRun, screen_locked: false, sent_chars: 0,
                click_x: nil, click_y: nil, previous_app: nil,
                elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(), error: "accessibility_denied"
            )
        )
        exit(74)
    }
    guard let museApp = ensureMuseRunning(timeoutSeconds: 20.0),
          let axWin = findMuseAXWindow(for: museApp)
    else {
        emitJSON(
            SendOutput(
                ok: false, dry_run: dryRun, screen_locked: false, sent_chars: 0,
                click_x: nil, click_y: nil, previous_app: nil,
                elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(), error: "muse_ax_window_missing"
            )
        )
        exit(1)
    }
    let bounds = findMuseWindowBounds()
    if dryRun {
        let axInfo = inspectAXWindow(axWin, windowBounds: bounds)
        emitJSON(
            SendOutput(
                ok: true, dry_run: true, screen_locked: false, sent_chars: 0,
                click_x: nil, click_y: nil, previous_app: nil,
                elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                created_new_chat: false, muse_busy: axInfo.museBusy, user_idle_seconds: userIdleSeconds(), error: nil
            )
        )
        exit(0)
    }
    let created = openNewSideChat(in: axWin)
    let axInfo = inspectAXWindow(axWin, windowBounds: bounds)
    emitJSON(
        SendOutput(
            ok: created, dry_run: false, screen_locked: false, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: nil,
            elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
            created_new_chat: created, muse_busy: axInfo.museBusy, user_idle_seconds: userIdleSeconds(),
            error: created ? nil : "new_side_chat_failed"
        )
    )
    exit(created ? 0 : 1)
}

if let path = sendFile {
    do {
        message = try String(contentsOfFile: path, encoding: .utf8)
    } catch {
        emitJSON(
            SendOutput(
                ok: false, dry_run: dryRun, screen_locked: locked, sent_chars: 0,
                click_x: nil, click_y: nil, previous_app: nil, elapsed_ms: 0,
                created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(),
                error: "cannot_read_send_file:\(error.localizedDescription)"
            )
        )
        exit(2)
    }
}

guard let payload = message?.trimmingCharacters(in: .whitespacesAndNewlines), !payload.isEmpty else {
    emitJSON(
        SendOutput(
            ok: false, dry_run: dryRun, screen_locked: locked, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: nil, elapsed_ms: 0,
            created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(),
            error: "empty_message"
        )
    )
    exit(2)
}

if locked {
    emitJSON(
        SendOutput(
            ok: false, dry_run: dryRun, screen_locked: true, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: nil, elapsed_ms: 0,
            created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(),
            error: "screen_locked"
        )
    )
    exit(75)
}

if !axTrusted {
    emitJSON(
        SendOutput(
            ok: false, dry_run: dryRun, screen_locked: false, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: nil, elapsed_ms: 0,
            created_new_chat: false, muse_busy: false, user_idle_seconds: userIdleSeconds(),
            error: "accessibility_denied"
        )
    )
    exit(74)
}

let prevApp = NSWorkspace.shared.frontmostApplication
let prevMouse = CGEvent(source: nil)?.location

if dryRun {
    let bounds = findMuseWindowBounds()
    var axInfo = AXInspection()
    if let app = findMuseApp(), let axWin = findMuseAXWindow(for: app) {
        axInfo = inspectAXWindow(axWin, windowBounds: bounds)
    }
    var cx = bounds.map { Double($0.origin.x) + Double($0.size.width) * xRatio }
    var cy = bounds.map { Double($0.origin.y) + Double($0.size.height) - yOffset }
    if let comp = axInfo.composerRect, comp.size.width >= 200 {
        cx = Double(comp.origin.x) + min(180.0, Double(comp.size.width) * 0.35)
        cy = Double(comp.origin.y) + Double(comp.size.height) * 0.5
    }
    emitJSON(
        SendOutput(
            ok: bounds != nil,
            dry_run: true,
            screen_locked: false,
            sent_chars: payload.count,
            click_x: cx,
            click_y: cy,
            previous_app: prevApp?.localizedName,
            elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
            created_new_chat: false,
            muse_busy: axInfo.museBusy,
            user_idle_seconds: userIdleSeconds(),
            error: bounds == nil ? "muse_window_not_visible" : nil
        )
    )
    exit(bounds != nil ? 0 : 1)
}

if requireIdle && !newChat {
    if let app = findMuseApp(), let axWin = findMuseAXWindow(for: app) {
        let axInfo = inspectAXWindow(axWin, windowBounds: findMuseWindowBounds())
        if axInfo.museBusy {
            emitJSON(
                SendOutput(
                    ok: false,
                    dry_run: false,
                    screen_locked: false,
                    sent_chars: 0,
                    click_x: nil,
                    click_y: nil,
                    previous_app: prevApp?.localizedName,
                    elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                    created_new_chat: false,
                    muse_busy: true,
                    user_idle_seconds: userIdleSeconds(),
                    error: "muse_ui_busy"
                )
            )
            exit(76)
        }
    }
}

// Wait for user idle before launching or activating the desktop app so background jobs never steal focus.
if waitUserIdle > 0 {
    let idleDeadline = Date().addingTimeInterval(maxIdleWait)
    while userIdleSeconds() < waitUserIdle && Date() < idleDeadline {
        Thread.sleep(forTimeInterval: 0.25)
    }
    let currentIdle = userIdleSeconds()
    if requireUserIdle && currentIdle < waitUserIdle {
        emitJSON(
            SendOutput(
                ok: false,
                dry_run: false,
                screen_locked: false,
                sent_chars: 0,
                click_x: nil,
                click_y: nil,
                previous_app: prevApp?.localizedName,
                elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                created_new_chat: false,
                muse_busy: false,
                user_idle_seconds: currentIdle,
                error: "user_active"
            )
        )
        exit(77)
    }
}

var createdNewChat = false
if newChat {
    if let app = ensureMuseRunning(timeoutSeconds: 20.0), let axWin = findMuseAXWindow(for: app) {
        createdNewChat = openNewSideChat(in: axWin)
        Thread.sleep(forTimeInterval: 0.40)
        if requireIdle {
            let axInfo = inspectAXWindow(axWin, windowBounds: findMuseWindowBounds())
            if axInfo.museBusy {
                emitJSON(
                    SendOutput(
                        ok: false,
                        dry_run: false,
                        screen_locked: false,
                        sent_chars: 0,
                        click_x: nil,
                        click_y: nil,
                        previous_app: prevApp?.localizedName,
                        elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
                        created_new_chat: createdNewChat,
                        muse_busy: true,
                        user_idle_seconds: userIdleSeconds(),
                        error: "muse_ui_busy"
                    )
                )
                exit(76)
            }
        }
    }
}

let (museAppOpt, _) = ensureMuseRunningAndVisible(timeoutSeconds: 20.0)
guard let museApp = museAppOpt else {
    emitJSON(
        SendOutput(
            ok: false, dry_run: false, screen_locked: false, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: prevApp?.localizedName,
            elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
            created_new_chat: createdNewChat, muse_busy: false, user_idle_seconds: userIdleSeconds(),
            error: "muse_launch_failed"
        )
    )
    exit(1)
}

// Save clipboard contents (plain text + raw items) before touching pasteboard.
let pb = NSPasteboard.general
var savedItems: [[NSPasteboard.PasteboardType: Data]] = []
if let items = pb.pasteboardItems {
    for item in items {
        var entry: [NSPasteboard.PasteboardType: Data] = [:]
        for t in item.types {
            if let d = item.data(forType: t) {
                entry[t] = d
            }
        }
        if !entry.isEmpty {
            savedItems.append(entry)
        }
    }
}

museApp.unhide()
activateApp(bundleId: targetBundleId, appName: targetAppName)
museApp.activate()
Thread.sleep(forTimeInterval: 0.30)

func restoreCaller() {
    if let pm = prevMouse {
        CGWarpMouseCursorPosition(pm)
    }
    if let prev = prevApp, prev.processIdentifier != museApp.processIdentifier {
        activateApp(bundleId: prev.bundleIdentifier, appName: prev.localizedName)
        prev.activate()
    }
}

if isScreenLocked() {
    restoreCaller()
    emitJSON(
        SendOutput(
            ok: false, dry_run: false, screen_locked: true, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: prevApp?.localizedName,
            elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
            created_new_chat: createdNewChat, muse_busy: false, user_idle_seconds: userIdleSeconds(),
            error: "screen_locked"
        )
    )
    exit(75)
}

guard let bounds = findMuseWindowBounds() else {
    restoreCaller()
    emitJSON(
        SendOutput(
            ok: false, dry_run: false, screen_locked: false, sent_chars: 0,
            click_x: nil, click_y: nil, previous_app: prevApp?.localizedName,
            elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
            created_new_chat: createdNewChat, muse_busy: false, user_idle_seconds: userIdleSeconds(),
            error: "muse_window_missing_after_activate"
        )
    )
    exit(1)
}

var clickX = Double(bounds.origin.x) + Double(bounds.size.width) * xRatio
var clickY = Double(bounds.origin.y) + Double(bounds.size.height) - yOffset
if let axWin = findMuseAXWindow(for: museApp) {
    let axInfo = inspectAXWindow(axWin, windowBounds: bounds)
    if let comp = axInfo.composerRect, comp.size.width >= 200 {
        clickX = Double(comp.origin.x) + min(180.0, Double(comp.size.width) * 0.35)
        clickY = Double(comp.origin.y) + Double(comp.size.height) * 0.5
    }
}
let targetPoint = CGPoint(x: clickX, y: clickY)

postClick(at: targetPoint)
Thread.sleep(forTimeInterval: 0.12)

pb.clearContents()
pb.setString(payload, forType: .string)
Thread.sleep(forTimeInterval: 0.05)

postKey(keyCode: 0, flags: .maskCommand)  // Cmd+A
Thread.sleep(forTimeInterval: 0.04)
postKey(keyCode: 9, flags: .maskCommand)  // Cmd+V
Thread.sleep(forTimeInterval: 0.18)
postKey(keyCode: 36, flags: [])           // Return
Thread.sleep(forTimeInterval: 0.14)

pb.clearContents()
if !savedItems.isEmpty {
    var restored: [NSPasteboardItem] = []
    for entry in savedItems {
        let item = NSPasteboardItem()
        for (t, d) in entry {
            item.setData(d, forType: t)
        }
        restored.append(item)
    }
    pb.writeObjects(restored)
}

restoreCaller()

emitJSON(
    SendOutput(
        ok: true,
        dry_run: false,
        screen_locked: false,
        sent_chars: payload.count,
        click_x: clickX,
        click_y: clickY,
        previous_app: prevApp?.localizedName,
        elapsed_ms: Int(Date().timeIntervalSince(startTime) * 1000),
        created_new_chat: createdNewChat,
        muse_busy: false,
        user_idle_seconds: userIdleSeconds(),
        error: nil
    )
)
exit(0)
