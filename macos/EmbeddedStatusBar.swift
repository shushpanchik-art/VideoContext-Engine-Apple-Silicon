import AppKit
import Darwin
import Foundation
import WebKit

// VCE_MANAGED_ENGINE_PROCESS_LIFECYCLE_V1

/// Standalone VideoContext Engine window plus a persistent menu-bar companion.
/// The Python/FastAPI server runs without Terminal, with stdout/stderr appended to a log file.
final class VideoContextStatusBar: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem?
    private var statusTextItem: NSMenuItem?
    private var window: NSWindow?
    private var webView: WKWebView?
    private var refreshTimer: Timer?
    private var startupTimer: Timer?
    private var startupAttempts = 0
    private var isStartingServer = false
    private var serverProcess: Process?
    private var expectedEngine: String?
    private var expectedRevision: String?
    private var serverLogHandle: FileHandle?
    private let verificationHome: URL?
    private let port: Int
    private var terminationSignals: [DispatchSourceSignal] = []

    init(verificationHome: URL?) {
        self.verificationHome = verificationHome
        port = verificationHome == nil ? 7555 : 48973
        super.init()
    }

    private var origin: String { "http://127.0.0.1:\(port)" }

    private var logDirectory: URL {
        (verificationHome ?? FileManager.default.homeDirectoryForCurrentUser)
            .appendingPathComponent("Library/Logs/VideoContext Engine", isDirectory: true)
    }

    private var serverEnvironment: [String: String] {
        guard let home = verificationHome else {
            var environment = ProcessInfo.processInfo.environment
            environment.removeValue(forKey: "VCE_VERIFY_INSTALL")
            return environment
        }
        return [
            "HOME": home.path,
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "VCE_VERIFY_INSTALL": "1",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
        ]
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Do not signal any pre-existing process. A busy port remains busy,
        // and startup must fail closed until its owner is dealt with separately.
        if verificationHome != nil {
            // A handled signal is reset on exec, so the engine retains its normal handlers.
            for signalNumber in [SIGHUP, SIGTERM, SIGINT] {
                signal(signalNumber, { _ in })
                let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
                source.setEventHandler { NSApplication.shared.terminate(nil) }
                source.resume()
                terminationSignals.append(source)
            }
        }

        // This must be a regular app so it has a real window and Dock presence.
        NSApp.setActivationPolicy(.regular)
        createMainWindow()
        installStatusItem()
        refreshServerStatus()

        refreshTimer = Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { [weak self] _ in
            self?.refreshServerStatus()
        }

        if serverAvailable() {
            showMainWindow()
        } else {
            startServerAndOpenUI()
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        refreshTimer?.invalidate()
        startupTimer?.invalidate()

        // Process is the handle retained from our own successful Process.run.
        // It also covers an owned child that has not started listening yet.
        if let process = serverProcess,
           VCESignalGate.permits(ownedPID: process.processIdentifier,
                                 candidatePID: process.processIdentifier,
                                 running: process.isRunning) {
            process.terminate()
        }
        try? serverLogHandle?.close()
        serverLogHandle = nil
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if serverAvailable() {
            showMainWindow()
        } else {
            startServerAndOpenUI()
        }
        return true
    }

    // Closing the main window means closing the app and its local engine.
    // Reopening checks port ownership before startup.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    private func configuredProjectDirectory() -> String? {
        // Resolve with the same script and precedence used for launch. This
        // keeps the identity check bound to the selected engine path.
        guard let script = Bundle.main.resourceURL?.appendingPathComponent("start_server.command") else { return nil }
        let resolver = Process()
        resolver.executableURL = URL(fileURLWithPath: "/bin/bash")
        resolver.arguments = [script.path, "--embedded", "--resolve-project"]
        resolver.environment = serverEnvironment
        let pipe = Pipe()
        resolver.standardOutput = pipe
        resolver.standardError = FileHandle.nullDevice
        do {
            try resolver.run()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            resolver.waitUntilExit()
            guard resolver.terminationStatus == 0,
                  let path = String(data: data, encoding: .utf8)?.trimmingCharacters(in: .newlines),
                  !path.isEmpty,
                  !path.contains("\n") else { return nil }
            guard let directory = canonicalFilePath(path),
                  FileManager.default.fileExists(atPath: directory + "/VideoContextEngine_v3.19.py") else { return nil }
            return directory
        } catch {
            NSLog("[VCE lifecycle] Unable to resolve engine path: %@", error.localizedDescription)
            return nil
        }
    }

    private func createMainWindow() {
        let frame = NSRect(x: 0, y: 0, width: 1180, height: 800)
        let window = NSWindow(
            contentRect: frame,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "VideoContext Engine"
        window.minSize = NSSize(width: 760, height: 540)
        window.center()

        let configuration = WKWebViewConfiguration()
        if verificationHome != nil {
            configuration.websiteDataStore = .nonPersistent()
        }
        let webView = WKWebView(frame: frame, configuration: configuration)
        webView.autoresizingMask = [.width, .height]
        window.contentView = webView

        self.window = window
        self.webView = webView
    }

    private func showMainWindow(forceReload: Bool = false) {
        guard let window = window,
              let webView = webView,
              let targetURL = URL(string: "\(origin)/ui") else { return }
        NSApp.setActivationPolicy(.regular)

        // Construct the URL on demand instead of retaining URL objects as
        // long-lived delegate properties or passing them through timer callbacks.
        let currentURL = webView.url
        let alreadyShowingRequestedPage =
            currentURL?.scheme == targetURL.scheme &&
            currentURL?.host == targetURL.host &&
            currentURL?.port == targetURL.port &&
            currentURL?.path == targetURL.path

        if forceReload || !alreadyShowingRequestedPage {
            webView.load(URLRequest(url: targetURL))
        }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func installStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        item.button?.toolTip = "VideoContext Engine"

        if let iconURL = Bundle.main.resourceURL?.appendingPathComponent("VideoContextEngine.icns"),
           let image = NSImage(contentsOf: iconURL) {
            image.size = NSSize(width: 18, height: 18)
            image.isTemplate = false
            item.button?.image = image
        } else if let image = NSImage(systemSymbolName: "film", accessibilityDescription: "VideoContext Engine") {
            image.isTemplate = true
            item.button?.image = image
        } else {
            item.button?.title = "VCE"
        }

        let menu = NSMenu()

        let status = NSMenuItem(title: "Сервер: проверка…", action: nil, keyEquivalent: "")
        status.isEnabled = false
        menu.addItem(status)
        statusTextItem = status
        menu.addItem(NSMenuItem.separator())

        let openUI = NSMenuItem(title: "Открыть VideoContext Engine", action: #selector(openInterface(_:)), keyEquivalent: "")
        openUI.target = self
        menu.addItem(openUI)

        let reloadUI = NSMenuItem(title: "Перезагрузить интерфейс", action: #selector(reloadInterface(_:)), keyEquivalent: "")
        reloadUI.target = self
        menu.addItem(reloadUI)

        let start = NSMenuItem(title: "Запустить / проверить сервер", action: #selector(startServerAndOpenUI(_:)), keyEquivalent: "")
        start.target = self
        menu.addItem(start)

        menu.addItem(NSMenuItem.separator())
        let quitIcon = NSMenuItem(title: "Закрыть приложение и остановить сервер", action: #selector(quitStatusBar(_:)), keyEquivalent: "")
        quitIcon.target = self
        menu.addItem(quitIcon)

        item.menu = menu
        statusItem = item
    }

    @objc private func openInterface(_ sender: Any? = nil) {
        if serverAvailable() {
            setStatus("Сервер работает")
            showMainWindow()
        } else {
            startServerAndOpenUI()
        }
    }

    @objc private func reloadInterface(_ sender: Any? = nil) {
        if serverAvailable() {
            setStatus("Сервер работает")
            // This action is intentionally explicit: reloading can reset the
            // in-memory file queue and progress held by the page.
            showMainWindow(forceReload: true)
        } else {
            startServerAndOpenUI()
        }
    }

    @objc private func startServerAndOpenUI(_ sender: Any? = nil) {
        if serverAvailable() {
            setStatus("Сервер работает")
            showMainWindow()
            return
        }
        guard !isStartingServer, serverProcess?.isRunning != true else {
            setStatus("Запуск сервера…")
            return
        }

        // A foreign listener must not trigger a competing child, even when it
        // happens to run the same engine path or has no VCE HTTP endpoint.
        guard VCESignalGate.mayStart(port: portState()) else {
            setStatus("Порт занят или не удалось проверить владельца")
            showAlert("Порт \(port) занят либо его состояние не удалось проверить. Новый сервер не запущен.")
            return
        }

        guard let startScript = Bundle.main.resourceURL?.appendingPathComponent("start_server.command"),
              FileManager.default.fileExists(atPath: startScript.path) else {
            showAlert("Не найден start_server.command внутри приложения.")
            setStatus("Не найден скрипт запуска")
            return
        }

        do {
            try launchServerInBackground(scriptPath: startScript.path)
            isStartingServer = true
            startupAttempts = 0
            setStatus("Запуск сервера…")
            startupTimer?.invalidate()
            startupTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] timer in
                guard let self = self else {
                    timer.invalidate()
                    return
                }
                self.startupAttempts += 1
                if self.serverAvailable() {
                    timer.invalidate()
                    self.startupTimer = nil
                    self.isStartingServer = false
                    self.setStatus("Сервер работает")
                    // We just started the server; force navigation in case the
                    // WKWebView was left on an error page from an earlier run.
                    self.showMainWindow(forceReload: true)
                } else if self.serverProcess == nil && self.startupAttempts >= 3 {
                    timer.invalidate()
                    self.startupTimer = nil
                    self.isStartingServer = false
                    self.setStatus("Процесс сервера завершился")
                    self.showAlert("Сервер завершился до запуска интерфейса. Журнал: \(self.logDirectory.path)/server.log")
                } else if self.startupAttempts >= 120 {
                    timer.invalidate()
                    self.startupTimer = nil
                    self.isStartingServer = false
                    self.setStatus("Сервер не ответил")
                    self.showAlert("Сервер не ответил за 120 секунд. Журнал: \(self.logDirectory.path)/server.log")
                }
            }
        } catch {
            isStartingServer = false
            setStatus("Не удалось запустить сервер")
            showAlert("Не удалось запустить локальный сервер: \(error.localizedDescription)")
        }
    }

    @objc private func quitStatusBar(_ sender: Any? = nil) {
        NSApp.terminate(nil)
    }

    /// Launch the local engine directly from the app, without opening Terminal.
    /// start_server.command execs Python so this Process owns the actual server PID.
    private func launchServerInBackground(scriptPath: String) throws {
        try FileManager.default.createDirectory(
            at: logDirectory,
            withIntermediateDirectories: true
        )
        let logURL = logDirectory.appendingPathComponent("server.log")
        if !FileManager.default.fileExists(atPath: logURL.path) {
            guard FileManager.default.createFile(atPath: logURL.path, contents: Data()) else {
                throw NSError(
                    domain: "VideoContextStatusBar",
                    code: 10,
                    userInfo: [NSLocalizedDescriptionKey: "Не удалось создать журнал: \(logURL.path)"]
                )
            }
        }
        guard let logHandle = FileHandle(forWritingAtPath: logURL.path) else {
            throw NSError(
                domain: "VideoContextStatusBar",
                code: 11,
                userInfo: [NSLocalizedDescriptionKey: "Не удалось открыть журнал: \(logURL.path)"]
            )
        }
        try logHandle.seekToEnd()

        guard let directory = configuredProjectDirectory(),
              let pinned = Bundle.main.object(forInfoDictionaryKey: "VCEEngineSHA256") as? String,
              pinned.range(of: "^[0-9a-f]{64}$", options: .regularExpression) != nil else {
            throw NSError(domain: "VCEIdentity", code: 1)
        }
        guard let engine = canonicalFilePath(directory + "/VideoContextEngine_v3.19.py"),
              fileSHA256(engine) == pinned else { throw NSError(domain: "VCEIdentity", code: 2) }
        expectedEngine = engine
        expectedRevision = pinned
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/bin/bash")
        process.arguments = [scriptPath, "--embedded"]
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = logHandle
        process.standardError = logHandle
        process.environment = serverEnvironment.merging([
            "PYTHONUNBUFFERED": "1"
        ]) { _, new in new }

        process.terminationHandler = { [weak self] child in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if self.serverProcess === child {
                    self.serverProcess = nil
                    self.expectedEngine = nil
                    self.expectedRevision = nil
                    try? self.serverLogHandle?.close()
                    self.serverLogHandle = nil
                    self.isStartingServer = false
                    self.refreshServerStatus()
                    if child.terminationStatus != 0 {
                        self.setStatus("сервер завершился с кодом \(child.terminationStatus)")
                    }
                }
            }
        }

        try process.run()
        self.serverProcess = process
        self.serverLogHandle = logHandle
    }

    private func captured(_ executable: String, _ arguments: [String]) -> String? {
        let child = Process()
        child.executableURL = URL(fileURLWithPath: executable)
        child.arguments = arguments
        child.environment = serverEnvironment
        let pipe = Pipe()
        child.standardOutput = pipe
        child.standardError = FileHandle.nullDevice
        do {
            try child.run()
            let data = pipe.fileHandleForReading.readDataToEndOfFile()
            child.waitUntilExit()
            guard child.terminationStatus == 0 else { return nil }
            return String(data: data, encoding: .utf8)
        } catch { return nil }
    }

    private func fileSHA256(_ path: String) -> String? {
        guard let output = captured("/usr/bin/shasum", ["-a", "256", path]) else { return nil }
        return output.split(separator: " ").first.map(String.init)
    }

    private func portState() -> VCEPortState {
        let probe = Process()
        probe.executableURL = URL(fileURLWithPath: "/usr/sbin/lsof")
        probe.arguments = ["-nP", "-t", "-iTCP:\(port)", "-sTCP:LISTEN"]
        probe.environment = serverEnvironment
        let output = Pipe(), errors = Pipe()
        probe.standardOutput = output
        probe.standardError = errors
        do {
            try probe.run()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            let errorData = errors.fileHandleForReading.readDataToEndOfFile()
            probe.waitUntilExit()
            guard errorData.isEmpty else { return .unknown }
            if probe.terminationStatus == 0 && !data.isEmpty { return .busy }
            if probe.terminationStatus == 1 && data.isEmpty { return .free }
            return .unknown
        } catch { return .unknown }
    }

    private func listenerIsOwned(_ pid: Int32) -> Bool {
        guard let output = captured("/usr/sbin/lsof", ["-nP", "-t", "-iTCP:\(port)", "-sTCP:LISTEN"]) else { return false }
        let ids = output.split(whereSeparator: { $0.isNewline }).compactMap { Int32($0) }
        return ids.count == 1 && ids[0] == pid
    }

    private func serverAvailable() -> Bool {
        guard let child = serverProcess, child.isRunning,
              let engine = expectedEngine, let revision = expectedRevision,
              listenerIsOwned(child.processIdentifier),
              fileSHA256(engine) == revision,
              let body = captured("/usr/bin/curl", ["-q", "--noproxy", "*", "--silent", "--fail", "--max-time", "1", "\(origin)/api/v1/local-instance-identity"]),
              let data = body.data(using: .utf8),
              let identity = try? JSONDecoder().decode(VCEInstanceIdentity.self, from: data),
              identity.matches(pid: child.processIdentifier, engine: engine, revision: revision),
              captured("/usr/bin/curl", ["-q", "--noproxy", "*", "--silent", "--fail", "--max-time", "1", "\(origin)/ui"]) != nil,
              child.isRunning, listenerIsOwned(child.processIdentifier) else { return false }
        return true
    }

    private func refreshServerStatus() {
        if serverAvailable() {
            setStatus("Сервер работает")
        } else if serverProcess?.isRunning == true {
            setStatus("Сервер ещё не готов")
        } else if portState() != .free {
            setStatus("Порт занят или его владелец неизвестен")
        } else {
            setStatus("Сервер не запущен")
        }
    }

    private func setStatus(_ text: String) {
        statusTextItem?.title = "Сервер: \(text)"
        statusItem?.button?.toolTip = "VideoContext Engine — \(text)"
    }

    private func showAlert(_ message: String) {
        if verificationHome != nil {
            FileHandle.standardError.write(Data("\(message)\n".utf8))
            NSApp.terminate(nil)
            return
        }
        let alert = NSAlert()
        alert.messageText = "VideoContext Engine"
        alert.informativeText = message
        alert.alertStyle = .warning
        alert.addButton(withTitle: "OK")
        alert.runModal()
    }
}

// Match Python Path.resolve() rather than Foundation's preferred /tmp spelling.
func canonicalFilePath(_ path: String) -> String? {
    guard let resolved = realpath(path, nil) else { return nil }
    defer { free(resolved) }
    return String(cString: resolved)
}

func privateVerificationHome(_ path: String) -> URL? {
    let url = URL(fileURLWithPath: path, isDirectory: true)
    var attributes = stat()
    guard path == "/private/tmp/" + url.lastPathComponent,
          url.lastPathComponent.hasPrefix("vce-verify-home."),
          canonicalFilePath(path) == path,
          lstat(path, &attributes) == 0,
          attributes.st_uid == geteuid(),
          attributes.st_mode & 0o177777 == 0o040700,
          let contents = try? FileManager.default.contentsOfDirectory(atPath: path),
          contents.isEmpty else { return nil }
    return url
}

let verificationHome: URL?
if CommandLine.arguments.contains("--verify-install") {
    guard let privateHome = ProcessInfo.processInfo.environment["HOME"].flatMap(privateVerificationHome) else {
        FileHandle.standardError.write(Data("Use a new mode-0700 /private/tmp/vce-verify-home.* directory as HOME.\n".utf8))
        exit(78)
    }
    verificationHome = privateHome
} else {
    verificationHome = nil
}
let application = NSApplication.shared
let delegate = VideoContextStatusBar(verificationHome: verificationHome)
application.delegate = delegate
application.run()

// Kept small and independently exercisable with synthetic responses.
struct VCEInstanceIdentity: Decodable {
    let pid: Int32
    let engine: String
    let sha256: String
    func matches(pid: Int32, engine: String, revision: String) -> Bool {
        self.pid == pid && self.engine == engine && sha256 == revision
    }
}

enum VCEPortState { case free, busy, unknown }

struct VCESignalGate {
    static func mayStart(port: VCEPortState) -> Bool { port == .free }
    static func permits(ownedPID: Int32?, candidatePID: Int32, running: Bool) -> Bool {
        guard let ownedPID = ownedPID, ownedPID > 0 else { return false }
        return candidatePID == ownedPID && running
    }
}
