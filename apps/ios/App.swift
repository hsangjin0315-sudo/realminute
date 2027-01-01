import AVFoundation
import CryptoKit
import UIKit
import WebKit

private let serverOriginDefaultsKey = "realminute.shell.serverOrigin"
private let bridgeHandlerName = "realminuteNative"
private let notificationHandlerName = "realminuteNotifications"

@main
final class App: UIResponder, UIApplicationDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions options: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        _ = LocalNotificationBridge.shared
        if #available(iOS 17.0, *) {
            LiveActivityController.shared.endAll()
        }
        return true
    }
}

final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?
    private var shell: ShellController?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession, options connectionOptions: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }
        let shell = ShellController()
        self.shell = shell
        if #available(iOS 17.0, *) {
            shell.bindQuickRecording()
            RecordingControlIntent.handle = { [weak shell] action, id in
                guard LiveActivityController.shared.isCurrent(id) else { return }
                shell?.handleRecordingIntent(action)
            }
        }
        if let response = connectionOptions.notificationResponse { LocalNotificationBridge.shared.receive(response) }
        let root = UIWindow(windowScene: windowScene)
        root.rootViewController = shell
        window = root
        root.makeKeyAndVisible()
        shell.handleSceneEvent(.appLaunch)
    }

    func sceneWillResignActive(_ scene: UIScene) {
        DiagLog.record("scene_will_resign_active", ["appState": DiagLog.appStateName()])
        window?.isHidden = true
    }

    func sceneDidBecomeActive(_ scene: UIScene) {
        DiagLog.record("scene_did_become_active", ["appState": DiagLog.appStateName()])
        window?.makeKeyAndVisible()
        shell?.resumeInterruptedRecording()
        shell?.handleSceneEvent(.appDidBecomeActive)
    }

    func sceneDidEnterBackground(_ scene: UIScene) {
        DiagLog.record("scene_did_enter_background", ["appState": DiagLog.appStateName()])
        shell?.handleSceneEvent(.appDidEnterBackground)
    }

    func sceneDidDisconnect(_ scene: UIScene) {
        shell?.teardown()
        shell = nil
        window = nil
    }
}

final class ShellController: UIViewController, WKScriptMessageHandler, WKScriptMessageHandlerWithReply, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private var allowedOrigin: AllowedOrigin?
    private var webView: WKWebView?
    private var setupContainer: UIView?
    private var urlField: UITextField?
    private var statusLabel: UILabel?
    private var failureContainer: UIView?
    private var hasShownPage = false
    private var currentNavigation: WKNavigation?
    private var confirmButton: UIButton?
    private var serverCheck = 0
    private var checkedOrigin: AllowedOrigin?
    private var pcContainer: UIScrollView?
    private var pcStack: UIStackView?
    private var sendingClip = false
    private var pcMessage = ""
    private weak var sendRow: UIView?
    private weak var vaultButton: UIButton?
    private var scanSession: AVCaptureSession?
    private weak var scanOutput: AVCaptureMetadataOutput?
    private let cameraQueue = DispatchQueue(label: "realminute.shell.camera")
    private var boundScope: String? {
        didSet {
            if #available(iOS 17.0, *) { bindQuickRecording() }
        }
    }
    private var accountEpoch = 0
    private var notificationRoutes: NotificationRoutes { LocalNotificationBridge.shared.routes }
    private var syncFailureNotified = false
    private var recordingInFlight = false
    private var handoff = RecordingHandoff()
    private var recordingStartedAt = Date()
    private var recordingPreparedID: String?
    private var vault: Vault?
    private let pcService = PersonalPCServiceImpl()
    private var microphone: Microphone?
    private let systemAudio = SystemAudioCoordinator()
    private weak var systemAudioConsentAlert: UIAlertController?
    private var recordingState: RecordingState?
    private var micSilent = false
    private var autoSegmentUploadEnabled = true
    private var signInPrompt = SignInPrompt() {
        didSet {
            guard signInPrompt.loginExpired || oldValue.loginExpired else { return }
            loginGeneration += 1
            recordingInFlight = false
            if #available(iOS 17.0, *) { bindQuickRecording() }
        }
    }
    private var loginGeneration = 0
    private weak var signInAlert: UIAlertController?
    private var serverPermit: PCPermit?
    private var serverSegmentTransport: ServerSegmentTransport?
    private var segmentUploader: SegmentUploader?
    private var segmentStatusText = ""
    private var resumeUploaders = [String: SegmentUploader]()
    private var uploadBackgroundTask: UIBackgroundTaskIdentifier = .invalid
    private var previousIdleSetting: Bool?
    private var downloadTasks = [ObjectIdentifier: (download: WKDownload, url: URL, epoch: Int, origin: AllowedOrigin)]()
    private var activeShares = [ObjectIdentifier: URL]()
    private let maxDownloadBytes: Int64 = 90 * 1024 * 1024

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = .systemBackground
        LocalNotificationBridge.shared.onTap = { [weak self] in
            guard let self, let origin = self.allowedOrigin else { return }
            self.dispatchNativeEvent(event: "notificationOpened", payload: [:],
                                     expectedEpoch: self.accountEpoch, expectedOrigin: origin)
        }
        pcService.startMonitoring { _ in }
        pcService.onNetworkRestored = { [weak self] in
            self?.wakeSegmentUploaders()
        }
        systemAudio.onStateChange = { [weak self] state in
            guard let self, self.microphone != nil else { return }
            if state == .stoppedOnLock || state.canRestart {
                self.microphone?.setMixSamples(nil)
            }
            if self.pcContainer != nil {
                self.showPersonalPCHome(self.recordingBannerText())
            }
            self.systemAudioChanged(state)
            if state == .stoppedOnLock || state.canRestart {
                UIAccessibility.post(notification: .announcement, argument: state.userMessage)
            }
        }
        allowedOrigin = savedOrigin()
        if case .personalPC = pcService.explicitMode, pcService.independentTrust != nil {
            showPersonalPC()
        } else if let origin = allowedOrigin {
            showWebView(origin: origin)
        } else {
            showServerSetup(message: "사용할 RealMinute 서버의 HTTPS 주소를 입력하세요.")
        }
    }

    func handleSceneEvent(_ event: NativeReconnectLifecycleEvent) {
        DispatchQueue.global(qos: .userInitiated).async { [pcService] in
            _ = pcService.handle(event)
        }
    }

    @available(iOS 17.0, *)
    func handleRecordingIntent(_ action: RecordingIntentAction) {
        switch action {
        case .pause:
            microphone?.pauseForControl()
        case .resume:
            guard recordingState == .interrupted else { return }
            microphone?.resumeForControl()
        case .stop:
            let expectedEpoch = accountEpoch
            let origin = allowedOrigin
            let result = stopNativeRecording(interrupted: false, reachedLimit: false)
            if result["ok"] as? Bool == true {
                recordingEnded(result, expectedEpoch: expectedEpoch, origin: origin)
            }
        case .startQuickRecording:
            let decision = QuickRecordingDecision.evaluate(
                hasVault: vault != nil && boundScope != nil && !signInPrompt.loginExpired,
                isRecording: microphone != nil || recordingInFlight,
                isAppActive: UIApplication.shared.applicationState == .active
            )
            switch decision {
            case .accountScopeRequired:
                if signInPrompt.loginExpired && microphone == nil {
                    offerSignIn()
                } else {
                    presentNotice("로그인하거나 개인 PC에 연결한 뒤 다시 녹음을 시작하세요.")
                }
            case .appNotActive:
                presentNotice("앱을 연 상태에서 다시 녹음을 시작하세요.")
            case .alreadyRecording:
                presentNotice("이미 녹음 중이거나 녹음을 준비하고 있습니다.")
            case .start:
                let epoch = accountEpoch
                let page = handoff.pageGeneration
                startNativeRecording { [weak self, loginGeneration] result in
                    guard let self, self.accountEpoch == epoch, self.handoff.pageGeneration == page,
                          self.loginGeneration == loginGeneration else { return }
                    if result["ok"] as? Bool == true {
                        self.recordingStateChanged(.recording, expectedEpoch: epoch, origin: self.allowedOrigin)
                    } else {
                        self.presentNotice("녹음을 시작하지 못했습니다. 설정에서 마이크 권한과 남은 저장 공간을 확인하세요.")
                    }
                }
            }
        }
    }

    @available(iOS 17.0, *)
    func bindQuickRecording() {
        RecordingIntentActionBus.register { [weak self, accountEpoch, boundScope, loginGeneration] action in
            DispatchQueue.main.async {
                guard action == .startQuickRecording, let self,
                      self.accountEpoch == accountEpoch, self.boundScope == boundScope,
                      self.loginGeneration == loginGeneration else { return }
                self.handleRecordingIntent(action)
            }
        }
    }

    private func clearRootSubviews() {
        setupContainer?.removeFromSuperview()
        setupContainer = nil
        urlField = nil
        statusLabel = nil
        failureContainer?.removeFromSuperview()
        failureContainer = nil
        if let wv = webView {
            wv.navigationDelegate = nil
            wv.uiDelegate = nil
            wv.stopLoading()
            wv.configuration.userContentController.removeScriptMessageHandler(forName: bridgeHandlerName)
            wv.configuration.userContentController.removeScriptMessageHandler(forName: notificationHandlerName)
            wv.removeFromSuperview()
            webView = nil
        }
        currentNavigation = nil
        stopScanning()
        pcContainer?.removeFromSuperview()
        pcContainer = nil
        pcStack = nil
        confirmButton = nil
        checkedOrigin = nil
        serverCheck += 1
    }

    func teardown() {
        resetAccountState()
        RecordingIntentActionBus.register(nil)
        if #available(iOS 17.0, *) { RecordingControlIntent.handle = nil }
        systemAudio.teardown()
        pcService.stopMonitoring()
        clearRootSubviews()
        handleSceneEvent(.appDidDisconnect)
    }

    private func dismissSystemAudioConsentAlert() {
        guard let alert = systemAudioConsentAlert else { return }
        systemAudioConsentAlert = nil
        if presentedViewController === alert {
            alert.dismiss(animated: false)
        }
    }

    private func resetAccountState() {
        signInPrompt.signedIn()
        accountEpoch += 1
        syncFailureNotified = false
        recordingInFlight = false
        dismissSystemAudioConsentAlert()
        systemAudio.stop()
        cancelSegmentUploaders()
        serverPermit?.invalidate()
        serverPermit = nil
        serverSegmentTransport = nil
        interruptRecording()
        if #available(iOS 17.0, *) {
            LiveActivityController.shared.end()
        }
        handoff.forget()
        vault = nil
        boundScope = nil
        for (_, entry) in downloadTasks {
            entry.download.cancel { _ in }
            try? FileManager.default.removeItem(at: entry.url)
        }
        downloadTasks.removeAll()
        _ = pcService.handle(.accountSuspended)
    }

    private func showServerSetup(message: String) {
        resetAccountState()
        clearRootSubviews()
        let saved = savedOrigin()

        let container = UIView()
        container.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(container)
        setupContainer = container

        let stack = UIStackView()
        stack.axis = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        container.addSubview(stack)

        let title = UILabel()
        title.text = "RealMinute 서버 연결"
        title.font = .preferredFont(forTextStyle: .title2)
        title.adjustsFontForContentSizeCategory = true
        title.numberOfLines = 0
        stack.addArrangedSubview(title)

        let label = UILabel()
        label.text = message
        label.font = .preferredFont(forTextStyle: .body)
        label.adjustsFontForContentSizeCategory = true
        label.numberOfLines = 0
        stack.addArrangedSubview(label)
        statusLabel = label

        let field = UITextField()
        field.placeholder = "https://minutes.example"
        field.borderStyle = .roundedRect
        field.keyboardType = .URL
        field.autocapitalizationType = .none
        field.autocorrectionType = .no
        field.text = allowedOrigin?.urlString ?? ""
        field.heightAnchor.constraint(greaterThanOrEqualToConstant: 44).isActive = true
        stack.addArrangedSubview(field)
        urlField = field

        field.addAction(UIAction { [weak self] _ in
            self?.serverCheck += 1
            self?.confirmButton?.isHidden = true
        }, for: .editingChanged)

        stack.addArrangedSubview(makePrimaryButton(title: "서버 열기") { [weak self] in
            self?.submitServerOrigin()
        })

        let personal = UIButton(type: .system)
        personal.setTitle("개인 PC에 연결", for: .normal)
        personal.setTitleColor(.label, for: .normal)
        personal.heightAnchor.constraint(greaterThanOrEqualToConstant: 48).isActive = true
        personal.addAction(UIAction { [weak self] _ in
            self?.showPersonalPC()
        }, for: .touchUpInside)
        stack.addArrangedSubview(personal)

        if let saved {
            let confirm = makePrimaryButton(title: "이 주소로 변경") { [weak self] in
                self?.confirmServerOrigin()
            }
            confirm.isHidden = true
            stack.addArrangedSubview(confirm)
            confirmButton = confirm

            let cancel = UIButton(type: .system)
            cancel.setTitle("기존 서버로 돌아가기", for: .normal)
            cancel.setTitleColor(.label, for: .normal)
            cancel.heightAnchor.constraint(greaterThanOrEqualToConstant: 48).isActive = true
            cancel.addAction(UIAction { [weak self] _ in
                self?.openServer(saved)
            }, for: .touchUpInside)
            stack.addArrangedSubview(cancel)
        }

        let note = UILabel()
        note.text = "HTTPS 주소만 허용되며, 로그인과 회의 목록·작성·첨부·공유는 서버 화면을 그대로 사용합니다."
        note.font = .preferredFont(forTextStyle: .footnote)
        note.textColor = .secondaryLabel
        note.adjustsFontForContentSizeCategory = true
        note.numberOfLines = 0
        stack.addArrangedSubview(note)

        let safe = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            container.topAnchor.constraint(equalTo: safe.topAnchor),
            container.bottomAnchor.constraint(equalTo: safe.bottomAnchor),
            container.leadingAnchor.constraint(equalTo: safe.leadingAnchor),
            container.trailingAnchor.constraint(equalTo: safe.trailingAnchor),
            stack.leadingAnchor.constraint(equalTo: container.leadingAnchor, constant: 20),
            stack.trailingAnchor.constraint(equalTo: container.trailingAnchor, constant: -20),
            stack.topAnchor.constraint(equalTo: container.topAnchor, constant: 32)
        ])
    }

    private func makePrimaryButton(title: String, action: @escaping () -> Void) -> UIButton {
        let button = UIButton(type: .system)
        button.setTitle(title, for: .normal)
        button.backgroundColor = .label
        button.setTitleColor(.systemBackground, for: .normal)
        button.layer.cornerRadius = 8
        button.heightAnchor.constraint(greaterThanOrEqualToConstant: 48).isActive = true
        button.addAction(UIAction { _ in action() }, for: .touchUpInside)
        return button
    }

    private func showLoadFailure(_ failure: LoadFailure) {
        guard !hasShownPage, failureContainer == nil, let wv = webView else { return }
        wv.isHidden = true

        let stack = UIStackView()
        stack.axis = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(stack)
        failureContainer = stack

        let title = UILabel()
        title.text = "서버를 열지 못했습니다"
        title.font = .preferredFont(forTextStyle: .title2)
        title.adjustsFontForContentSizeCategory = true
        title.numberOfLines = 0
        title.accessibilityTraits = .header
        stack.addArrangedSubview(title)

        for (text, style) in [(failure.message, UIFont.TextStyle.body), (allowedOrigin?.urlString ?? "", .footnote)] {
            let label = UILabel()
            label.text = text
            label.font = .preferredFont(forTextStyle: style)
            label.adjustsFontForContentSizeCategory = true
            label.numberOfLines = 0
            stack.addArrangedSubview(label)
        }

        stack.addArrangedSubview(makePrimaryButton(title: "다시 시도") { [weak self] in
            self?.retryLoad()
        })

        let change = UIButton(type: .system)
        change.setTitle("서버 주소 변경", for: .normal)
        change.setTitleColor(.label, for: .normal)
        change.heightAnchor.constraint(greaterThanOrEqualToConstant: 48).isActive = true
        change.addAction(UIAction { [weak self] _ in
            self?.showServerSetup(message: "새 RealMinute 서버의 HTTPS 주소를 입력하세요.")
        }, for: .touchUpInside)
        stack.addArrangedSubview(change)

        let safe = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            stack.leadingAnchor.constraint(equalTo: safe.leadingAnchor, constant: 20),
            stack.trailingAnchor.constraint(equalTo: safe.trailingAnchor, constant: -20),
            stack.topAnchor.constraint(equalTo: safe.topAnchor, constant: 32)
        ])
        UIAccessibility.post(notification: .screenChanged, argument: title)
    }

    private func retryLoad() {
        guard let origin = allowedOrigin else { return }
        showWebView(origin: origin)
    }

    private func load(_ url: URL, in wv: WKWebView) {
        currentNavigation = wv.load(URLRequest(url: url, timeoutInterval: 20))
    }

    private func savedOrigin() -> AllowedOrigin? {
        UserDefaults.standard.string(forKey: serverOriginDefaultsKey).flatMap { AllowedOrigin.parse($0) }
    }

    private func submitServerOrigin() {
        let raw = urlField?.text ?? ""
        serverCheck += 1
        confirmButton?.isHidden = true
        guard let origin = AllowedOrigin.parse(raw) else {
            statusLabel?.text = "올바른 HTTPS 주소(경로·비밀번호·쿼리 제외)를 입력하세요."
            return
        }
        guard let saved = savedOrigin(), saved != origin else {
            openServer(origin)
            return
        }
        checkServer(origin, replacing: saved)
    }

    private func checkServer(_ origin: AllowedOrigin, replacing saved: AllowedOrigin) {
        guard let url = origin.url else { return }
        let check = serverCheck
        statusLabel?.text = "새 주소를 확인하는 중입니다. 기존 서버와 개인 PC 연결은 바꾸지 않았습니다."
        let config = URLSessionConfiguration.ephemeral
        config.httpShouldSetCookies = false
        config.httpCookieAcceptPolicy = .never
        config.httpCookieStorage = nil
        config.urlCredentialStorage = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        let session = URLSession(configuration: config, delegate: NoRedirectDelegate(), delegateQueue: nil)
        session.dataTask(with: URLRequest(url: url, timeoutInterval: 20)) { [weak self] _, response, error in
            session.finishTasksAndInvalidate()
            DispatchQueue.main.async {
                guard let self = self, self.serverCheck == check else { return }
                var failure = error.flatMap { LoadFailure.classify($0) }
                if let http = response as? HTTPURLResponse {
                    failure = LoadFailure.classify(status: http.statusCode, mimeType: http.mimeType)
                } else if failure == nil {
                    failure = .network
                }
                if let failure {
                    self.statusLabel?.text = "\(failure.message)\n기존 서버와 개인 PC 연결은 그대로입니다."
                } else {
                    self.offerServerChange(to: origin, from: saved)
                }
                UIAccessibility.post(notification: .layoutChanged, argument: self.statusLabel)
            }
        }.resume()
    }

    private func offerServerChange(to origin: AllowedOrigin, from saved: AllowedOrigin) {
        var text = "\(origin.urlString) 서버가 응답했습니다. 주소를 확인하고 변경하세요."
        if case .personalPC = pcService.explicitMode {
            text += " 변경하면 서버 모드로 바뀝니다. 개인 PC 연결 정보는 이 iPhone에 그대로 남습니다."
        }
        if origin.host == saved.host {
            text += " 기존 서버에는 다시 로그인해야 합니다."
        }
        statusLabel?.text = text
        checkedOrigin = origin
        confirmButton?.isHidden = false
    }

    private func confirmServerOrigin() {
        guard let saved = savedOrigin(), let origin = checkedOrigin else { return }
        serverCheck += 1
        let check = serverCheck
        setupContainer?.isUserInteractionEnabled = false
        revokeNotifications()
        let cookies = WKWebsiteDataStore.default().httpCookieStore
        cookies.getAllCookies { [weak self] all in
            let group = DispatchGroup()
            for cookie in all where CookieMatcher.matchesDomain(cookie.domain, originHost: saved.host)
                && CookieMatcher.matchesDomain(cookie.domain, originHost: origin.host) {
                group.enter()
                cookies.delete(cookie) { group.leave() }
            }
            group.notify(queue: .main) {
                guard let self = self, self.serverCheck == check else { return }
                self.openServer(origin)
            }
        }
    }

    private func openServer(_ origin: AllowedOrigin) {
        let saved = savedOrigin()
        if saved != origin { revokeNotifications() }
        UserDefaults.standard.set(origin.urlString, forKey: serverOriginDefaultsKey)
        allowedOrigin = origin
        if let saved, saved != origin {
            _ = pcService.handle(.serverBoundaryChanged)
        }
        var leavingPersonalPC = false
        if case .personalPC = pcService.explicitMode { leavingPersonalPC = pcService.independentTrust != nil }
        if saved != origin || pcService.explicitMode == nil || leavingPersonalPC {
            _ = pcService.handle(.userSelectedCompanyServer(origin: origin.urlString))
        }
        showWebView(origin: origin)
    }

    private func showWebView(origin: AllowedOrigin) {
        clearRootSubviews()
        handoff.pageReplaced()

        let controller = WKUserContentController()
        controller.add(self, name: bridgeHandlerName)
        controller.addScriptMessageHandler(self, contentWorld: .page, name: notificationHandlerName)

        let config = WKWebViewConfiguration()
        config.userContentController = controller
        config.websiteDataStore = .default()
        config.allowsInlineMediaPlayback = true

        let wv = WKWebView(frame: .zero, configuration: config)
        wv.navigationDelegate = self
        wv.uiDelegate = self
        wv.allowsBackForwardNavigationGestures = true
        wv.backgroundColor = .systemBackground
        let scroll = wv.scrollView
        scroll.bounces = false
        scroll.alwaysBounceVertical = false
        scroll.minimumZoomScale = 1
        scroll.maximumZoomScale = 1
        scroll.pinchGestureRecognizer?.isEnabled = false
        scroll.contentInsetAdjustmentBehavior = .never
        scroll.backgroundColor = .systemBackground
        wv.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(wv)
        webView = wv

        hasShownPage = false

        let safe = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            wv.topAnchor.constraint(equalTo: safe.topAnchor),
            wv.leadingAnchor.constraint(equalTo: safe.leadingAnchor),
            wv.trailingAnchor.constraint(equalTo: safe.trailingAnchor),
            wv.bottomAnchor.constraint(equalTo: safe.bottomAnchor)
        ])

        if let url = origin.url {
            load(url, in: wv)
        }
    }

    private func confirmServerChange() {
        let alert = UIAlertController(
            title: "서버 변경",
            message: "진행 중인 녹음을 멈추고 서버 주소 설정 화면으로 이동합니다.",
            preferredStyle: .alert
        )
        alert.addAction(UIAlertAction(title: "취소", style: .cancel))
        alert.addAction(UIAlertAction(title: "이동", style: .destructive) { [weak self] _ in
            self?.showServerSetup(message: "새 RealMinute 서버의 HTTPS 주소를 입력하세요.")
        })
        present(alert, animated: !UIAccessibility.isReduceMotionEnabled)
    }

    private func isBridgeAllowed(for message: WKScriptMessage) -> Bool {
        guard let origin = allowedOrigin,
              message.webView === webView, message.frameInfo.isMainFrame,
              origin.matches(url: webView?.url) else {
            return false
        }
        let sec = message.frameInfo.securityOrigin
        return origin.matches(scheme: sec.protocol, host: sec.host, port: sec.port)
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == bridgeHandlerName,
              isBridgeAllowed(for: message),
              let request = BridgeRequest.parse(message.body) else {
            return
        }
        let expectedEpoch = accountEpoch
        guard let expectedOrigin = allowedOrigin else { return }
        switch request.action {
        case .getCapabilities:
            var features = ["recording", "backgroundRecording", "serverSegmentUpload", "vault", "share", "logout", "serverConfig", "recordingState", "recordingDiscard", "webFinish", "localNotifications", "notificationRoutes"]
            if SystemAudioCoordinator.isAvailable {
                features.append("systemAudioRecording")
            }
            reply(id: request.id, payload: [
                "ok": true,
                "platform": "ios",
                "version": "0.2",
                "features": features,
                "serverOrigin": expectedOrigin.urlString
            ], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .syncAccount:
            syncAccountFromServer { payload, syncEpoch in
                self.reply(id: request.id, payload: payload, expectedEpoch: syncEpoch, expectedOrigin: expectedOrigin)
            }
        case .clearAccount:
            revokeNotifications()
            resetAccountState()
            reply(id: request.id, payload: ["ok": true, "scoped": false], expectedEpoch: accountEpoch, expectedOrigin: expectedOrigin)
        case .startRecording(let startFields, let withSystemAudio):
            startNativeRecording(withSystemAudio: withSystemAudio, startFields: startFields) { result in
                if result["ok"] as? Bool == true { self.handoff.shownOnCurrentPage() }
                self.reply(id: request.id, payload: result, expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            }
        case .stopRecording:
            reply(id: request.id, payload: stopNativeRecording(interrupted: false, reachedLimit: false), expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .discardRecording:
            reply(id: request.id, payload: stopNativeRecording(interrupted: false, discard: true), expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .getRecordingState:
            reply(id: request.id, payload: handoff.handOver(recording: recordingSnapshot()), expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .listRecordings:
            guard let vault = vault, let clips = try? vault.clips() else {
                reply(id: request.id, payload: ["ok": false, "error": "account_scope_required"], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
                return
            }
            let rows = clips.map { clip -> [String: Any] in
                let size = (try? clip.url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
                let status = clip.sent ? (clip.partial ? "recovered" : "sent") : (clip.partial ? "interrupted" : "ready")
                return [
                    "key": clip.key,
                    "date": clip.date,
                    "rate": clip.rate,
                    "bytes": size,
                    "partial": clip.partial,
                    "sent": clip.sent,
                    "status": status,
                    "gapSeconds": clip.gapSeconds
                ]
            }
            reply(id: request.id, payload: ["ok": true, "rows": rows], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .exportRecording(let key):
            exportClip(key: key, requestId: request.id, expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .claimRecording(let key):
            reply(id: request.id, payload: claimRecording(key), expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
        case .setSystemAudio(let on):
            let available = microphone != nil && SystemAudioCoordinator.isAvailable
            reply(id: request.id, payload: ["ok": available], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            guard available else { return }
            if on {
                requestSystemAudioConsent()
            } else {
                microphone?.setMixSamples(nil)
                systemAudio.stop()
            }
        case .logout:
            performLogout { logoutEpoch in
                self.reply(id: request.id, payload: ["ok": true], expectedEpoch: logoutEpoch, expectedOrigin: expectedOrigin)
            }
        case .openServerSettings:
            reply(id: request.id, payload: ["ok": true], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            if microphone != nil {
                confirmServerChange()
            } else {
                showServerSetup(message: "새 RealMinute 서버의 HTTPS 주소를 입력하세요.")
            }
        case .requestNotifications:
            LocalNotificationBridge.shared.requestPermissions { outcome in
                self.reply(id: request.id, payload: [
                    "ok": outcome != .failed,
                    "granted": outcome == .granted
                ], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            }
        case .showNotification(let title, let body, _, let sid, let principal):
            guard let scope = boundScope,
                  principal.map({ AccountScopeBinding.derive(origin: expectedOrigin, principal: $0) == scope }) ?? (sid == nil) else {
                reply(id: request.id, payload: ["ok": false], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
                return
            }
            LocalNotificationBridge.shared.show(title: title, body: body, sessionId: sid) { outcome in
                self.reply(id: request.id, payload: ["ok": outcome == .granted],
                           expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            }
        }
    }

    private func revokeNotifications(expired: Bool = false) {
        notificationRoutes.revoke(recovering: expired && microphone != nil ? boundScope : nil)
        if expired, signInPrompt.expired(isRecording: microphone != nil, askedByUser: false) {
            offerSignIn()
        }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage,
                               replyHandler: @escaping (Any?, String?) -> Void) {
        guard message.name == notificationHandlerName, isBridgeAllowed(for: message),
              let body = message.body as? [String: Any], let action = body["action"] as? String else {
            replyHandler(nil, "invalid_request")
            return
        }
        if action == "clear" || action == "clearPrevious" {
            if action == "clear" { revokeNotifications(expired: body["expired"] as? Bool == true) }
            else { notificationRoutes.clear() }
            replyHandler(true, nil)
            return
        }
        if action == "pending" {
            replyHandler(notificationRoutes.hasPendingTap, nil)
            return
        }
        guard let origin = allowedOrigin, let scope = boundScope,
              let principal = body["principal"] as? String,
              AccountScopeBinding.derive(origin: origin, principal: principal) == scope,
              let route = notificationRoutes.next(scope), let sid = route.sessionId else {
            replyHandler(NSNull(), nil)
            return
        }
        let matches = body["requestId"] as? String == route.id
        if action == "consume" {
            replyHandler(matches && notificationRoutes.consume(route.id, scope: scope), nil)
            return
        }
        guard action == "next" || (action == "confirm" && matches) else {
            replyHandler(false, nil)
            return
        }
        let page = handoff.pageGeneration
        let epoch = accountEpoch
        queryAccount(origin) { [weak self] verified, status, error in
            guard let self, self.handoff.pageGeneration == page, self.isBridgeAllowed(for: message),
                  NotificationTapDecision.allows(postedEpoch: epoch, currentEpoch: self.accountEpoch,
                      postedOrigin: origin, currentOrigin: self.allowedOrigin, webURL: self.webView?.url),
                  self.notificationRoutes.next(scope)?.id == route.id else {
                replyHandler(NSNull(), nil)
                return
            }
            guard verified == scope else {
                let expired = verified == nil && SyncAccountDecision.isLoginExpired(
                    httpStatus: status, loadFailure: error.flatMap(LoadFailure.classify))
                if verified != nil || status == 403 || status == 407 || expired {
                    self.revokeNotifications(expired: expired)
                }
                if expired {
                    replyHandler("login_expired", nil)
                    return
                }
                replyHandler(nil, "account_unverified")
                return
            }
            if action == "next" { replyHandler(["requestId": route.id, "sessionId": sid], nil) }
            else { replyHandler(true, nil) }
        }
    }

    private func reply(id: String, payload: [String: Any], expectedEpoch: Int, expectedOrigin: AllowedOrigin) {
        guard accountEpoch == expectedEpoch,
              allowedOrigin == expectedOrigin,
              expectedOrigin.matches(url: webView?.url),
              let data = try? JSONSerialization.data(withJSONObject: ["id": id, "payload": payload]),
              let json = String(data: data, encoding: .utf8) else {
            return
        }
        let script = "window.dispatchEvent(new CustomEvent('realminute-native-reply',{detail:\(json)}));"
        webView?.evaluateJavaScript(script, completionHandler: nil)
    }

    private func dispatchNativeEvent(event: String, payload: [String: Any], expectedEpoch: Int, expectedOrigin: AllowedOrigin) {
        guard accountEpoch == expectedEpoch,
              allowedOrigin == expectedOrigin,
              expectedOrigin.matches(url: webView?.url),
              let data = try? JSONSerialization.data(withJSONObject: ["event": event, "payload": payload]),
              let json = String(data: data, encoding: .utf8) else {
            return
        }
        let script = "window.dispatchEvent(new CustomEvent('realminute-native-reply',{detail:\(json)}));"
        webView?.evaluateJavaScript(script, completionHandler: nil)
    }

    private func claimRecording(_ key: String) -> [String: Any] {
        guard let vault, let scope = boundScope else { return ["ok": false, "error": "account_scope_required"] }
        if let uploader = segmentUploader, uploader.recordingKey == key {
            uploader.claimFinish()
            return ["ok": true, "state": "recording"]
        }
        guard let clip = (try? vault.clips())?.first(where: { UploadSidecar.recordingKey(from: $0.key) == key }),
              var sidecar = UploadSidecar.load(for: clip.url),
              sidecar.accountScope == scope else { return ["ok": true, "state": "missing"] }
        if let uploader = resumeUploaders[key] {
            uploader.claimFinish()
        } else if !sidecar.stopped {
            sidecar.webFinish = true
            guard (try? sidecar.save(for: clip.url)) != nil else { return ["ok": false, "error": "store_failed"] }
            resumePendingSegmentUploads(in: vault, scope: scope, expectedEpoch: accountEpoch)
        }
        let bytes = (try? clip.url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        var payload = RecordingClaim.state(sidecar, audioBytes: bytes)
        payload["waiting"] = resumeUploaders[key]?.isWaiting == true
        return payload
    }

    private func systemAudioChanged(_ state: SystemAudioState) {
        guard pcContainer == nil, let origin = allowedOrigin else { return }
        let name: String
        switch state {
        case .idle: name = "idle"
        case .picking: name = "picking"
        case .active: name = "active"
        case .cancelled, .stoppedOnLock, .stoppedBySystem, .failed: name = "stopped"
        }
        dispatchNativeEvent(event: "systemAudioState", payload: ["state": name, "message": state.userMessage],
                            expectedEpoch: accountEpoch, expectedOrigin: origin)
    }

    private func recordingSnapshot() -> [String: Any]? {
        guard microphone != nil else { return nil }
        var snapshot: [String: Any] = [
            "state": recordingState == .interrupted ? "interrupted" : "recording",
            "manual": microphone?.manuallyPaused == true,
            "startedAt": Int(recordingStartedAt.timeIntervalSince1970 * 1000),
            "micSilent": micSilent
        ]
        snapshot["recordingKey"] = segmentUploader?.recordingKey
        snapshot["preparedSessionId"] = recordingPreparedID
        return snapshot
    }

    private func openPersonalPCVault() {
        guard let vault = vault, let scope = boundScope else {
            presentNotice("로그인 및 계정 연결 후 녹음 보관함을 열 수 있습니다.")
            return
        }
        guard case .personalPC = pcService.explicitMode else {
            presentNotice("개인 PC 모드에서만 직접 PC 전송이 가능합니다. 회사 서버 오류로 자동 전환되지 않습니다.")
            return
        }
        vault.restoreClosedFileProtection(excluding: microphone?.activeClipURL)
        let clips: [Clip]
        do {
            clips = try vault.clips()
        } catch {
            presentNotice("녹음 보관함을 읽지 못했습니다. 저장 공간과 앱 권한을 확인하세요.")
            return
        }
        guard !clips.isEmpty else {
            presentNotice("보관된 녹음이 없습니다.")
            return
        }
        let display = Self.vaultDisplay(clips: clips)
        let expectedEpoch = accountEpoch
        let sheet = UIAlertController(title: "개인 PC 녹음 보관함", message: display.message, preferredStyle: .actionSheet)
        for clip in display.rows {
            let label = Self.vaultRowLabel(clip)
            sheet.addAction(UIAlertAction(title: label, style: .default) { [weak self] _ in
                self?.sendOrReconcileClip(clip, scope: scope, expectedEpoch: expectedEpoch)
            })
        }
        sheet.addAction(UIAlertAction(title: "취소", style: .cancel))
        present(sheet, animated: !UIAccessibility.isReduceMotionEnabled)
    }

    private func sendOrReconcileClip(_ clip: Clip, scope: String, expectedEpoch: Int) {
        if clip.sent {
            presentNotice("이미 개인 PC에 저장한 녹음이라 다시 보내지 않습니다.")
            return
        }
        if clip.hasUploadSidecar {
            guard accountEpoch == expectedEpoch, boundScope == scope,
                  case .personalPC = pcService.explicitMode,
                  let trust = pcService.independentTrust else {
                presentNotice("계정 또는 연결 모드가 변경되어 전송을 중단했습니다.")
                return
            }
            if let sidecar = UploadSidecar.load(for: clip.url) {
                if sidecar.pcID != trust.pcID || sidecar.accountScope != scope {
                    presentNotice("다른 PC 또는 계정에서 시작한 녹음이라 올리지 않습니다. 녹음은 이 iPhone에 남아 있습니다.")
                    return
                }
                if let reason = sidecar.blockedReason, reason != "legacy_pc" {
                    presentNotice(SegmentUploader.blockedMessage(for: reason))
                    return
                }
                if sidecar.blockedReason != "legacy_pc" {
                    startOrResumeSegmentUploader(for: clip, sidecar: sidecar, activeWriter: nil, finalized: true, scope: scope, expectedEpoch: expectedEpoch)
                    presentNotice("이전에 올리던 녹음을 이어서 PC에 올립니다.")
                    return
                }
            }
        }
        guard accountEpoch == expectedEpoch, boundScope == scope,
              case .personalPC = pcService.explicitMode,
              let permit = try? pcService.permit(for: scope) else {
            presentNotice("계정 또는 연결 모드가 변경되어 전송을 중단했습니다.")
            return
        }
        let data: Data
        do {
            data = try Data(contentsOf: clip.url)
        } catch {
            presentNotice("녹음 파일을 읽지 못했습니다. 저장 공간과 잠금 상태를 확인한 뒤 다시 시도하세요.")
            return
        }
        guard !sendingClip else {
            presentNotice("녹음을 보내는 중입니다. 결과를 확인한 뒤 다시 누르세요.")
            return
        }
        sendingClip = true
        showSendProgress()
        UIAccessibility.post(notification: .announcement, argument: "녹음을 PC로 보내고 있습니다.")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self = self else { return }
            func finish(_ notice: String?, saved: Bool = false) {
                DispatchQueue.main.async {
                    self.sendingClip = false
                    self.showSendProgress()
                    guard self.accountEpoch == expectedEpoch, self.boundScope == scope else { return }
                    guard saved else {
                        if let notice { self.presentNotice(notice) }
                        return
                    }
                    do {
                        try permit.whileValid { try clip.move(to: clip.partial ? "recovered" : "done") }
                        self.refreshPageText()
                        self.presentNotice("개인 PC에 음성을 저장했습니다. 녹취록은 아직 만들지 않았습니다.")
                    } catch PersonalPCError.accountMismatch {
                        return
                    } catch {
                        self.presentNotice("PC에 저장했지만 iPhone에 완료 표시를 남기지 못했습니다. 녹음을 다시 눌러 확인하세요.")
                    }
                }
            }
            let unconfirmed = "PC에 저장됐는지 확인하지 못했습니다. 같은 Wi-Fi에서 녹음을 다시 누르면 같은 녹음 번호로 확인합니다."
            let refused = "개인 PC가 연결을 허용하지 않았습니다. PC에서 새 QR 코드를 스캔해 다시 연결하세요."
            let changed = "계정 또는 연결 상태가 바뀌어 전송을 중단했습니다."
            do {
                let state = try self.pcService.reconcileUpload(accountScope: scope, uploadKey: clip.key, permit: permit)
                if case .completed = state { return finish(nil, saved: true) }
            } catch PersonalPCError.sessionExpired {
                return finish(refused)
            } catch PersonalPCError.accountMismatch {
                return finish(changed)
            } catch {
            }
            guard permit.isValid else { return finish(nil) }
            var wave = Data()
            func put<T: FixedWidthInteger>(_ value: T) {
                withUnsafeBytes(of: value.littleEndian) { wave.append(contentsOf: $0) }
            }
            let length = data.count & ~1
            wave.append(Data("RIFF".utf8))
            put(UInt32(length + 36))
            wave.append(Data("WAVEfmt ".utf8))
            put(UInt32(16)); put(UInt16(1)); put(UInt16(1))
            put(UInt32(clip.rate)); put(UInt32(clip.rate * 2)); put(UInt16(2)); put(UInt16(16))
            wave.append(Data("data".utf8)); put(UInt32(length))
            wave.append(data.prefix(length))
            do {
                _ = try self.pcService.uploadRecording(
                    accountScope: scope,
                    uploadKey: clip.key,
                    audio: wave,
                    format: "wav",
                    meetingDate: clip.date,
                    permit: permit
                )
                finish(nil, saved: true)
            } catch PersonalPCError.sessionExpired {
                finish(refused)
            } catch PersonalPCError.accountMismatch {
                finish(changed)
            } catch PersonalPCError.uploadRefused(let status) {
                finish(status == 409
                    ? "PC가 같은 녹음 번호의 저장을 확인해 주지 않았습니다. PC에서 해당 회의를 확인하세요. 녹음은 이 iPhone에 남아 있습니다."
                    : "PC가 이 녹음을 받지 않았습니다. PC에서 해당 회의를 확인하세요. 녹음은 이 iPhone에 남아 있습니다.")
            } catch {
                finish(unconfirmed)
            }
        }
    }

    private func startNativeRecording(withSystemAudio: Bool = false, startFields: [String: String] = [:], completion: @escaping ([String: Any]) -> Void) {
        let capturedOrigin = allowedOrigin
        guard let capturedVault = vault, boundScope != nil, !signInPrompt.loginExpired else {
            completion(["ok": false, "error": "account_scope_required"])
            return
        }
        guard microphone == nil, !recordingInFlight else {
            completion(["ok": false, "error": "already_recording"])
            return
        }
        let expectedEpoch = accountEpoch
        let requestingPage = handoff.pageGeneration
        recordingInFlight = true
        AVAudioSession.sharedInstance().requestRecordPermission { [weak self, loginGeneration] granted in
            DispatchQueue.main.async {
                guard let self = self else { return }
                guard self.accountEpoch == expectedEpoch, self.loginGeneration == loginGeneration else {
                    completion(["ok": false, "error": "permission_denied"])
                    return
                }
                self.recordingInFlight = false
                guard !self.signInPrompt.loginExpired, self.handoff.pageGeneration == requestingPage,
                      self.allowedOrigin == capturedOrigin,
                      let currentVault = self.vault,
                      currentVault.folder == capturedVault.folder,
                      self.microphone == nil,
                      granted,
                      UIApplication.shared.applicationState == .active else {
                    completion(["ok": false, "error": "permission_denied"])
                    return
                }
                let mic = Microphone()
                do {
                    try mic.start(in: currentVault) { [weak self, weak mic] in
                        guard let self = self, let current = mic, self.microphone === current else { return }
                        let result = self.stopNativeRecording(interrupted: true, reachedLimit: false)
                        self.recordingEnded(result, expectedEpoch: expectedEpoch, origin: capturedOrigin)
                    }
                    mic.progress = { [weak self, weak mic] remaining in
                        guard let self = self, let current = mic, self.microphone === current, remaining == 0 else { return }
                        let result = self.stopNativeRecording(interrupted: false, reachedLimit: true)
                        self.recordingEnded(result, expectedEpoch: expectedEpoch, origin: capturedOrigin)
                    }
                    mic.silence = { [weak self, weak mic] silent in
                        guard let self = self, let current = mic, self.microphone === current,
                              self.accountEpoch == expectedEpoch, self.recordingState != .interrupted else { return }
                        self.micSilenceChanged(silent, expectedEpoch: expectedEpoch, origin: capturedOrigin)
                    }
                    mic.stateChanged = { [weak self, weak mic] state in
                        guard let self = self, let current = mic, self.microphone === current,
                              self.accountEpoch == expectedEpoch else { return }
                        if state == .interrupted || state == .resumed {
                            self.systemAudio.mixBuffer.clearSamples()
                        }
                        self.recordingStateChanged(state, expectedEpoch: expectedEpoch, origin: capturedOrigin)
                    }
                    self.systemAudio.mixBuffer.reset()
                    self.microphone = mic
                    self.recordingStartedAt = Date()
                    self.recordingPreparedID = startFields["prepared_session_id"]
                    self.recordingState = .recording
                    self.micSilent = false
                    self.segmentStatusText = ""
                    self.previousIdleSetting = UIApplication.shared.isIdleTimerDisabled
                    UIApplication.shared.isIdleTimerDisabled = true
                    if self.autoSegmentUploadEnabled,
                       let scope = self.boundScope,
                       let writer = mic.activeWriter {
                        if case .personalPC = self.pcService.explicitMode,
                           let trust = self.pcService.independentTrust {
                            let formatter = ISO8601DateFormatter()
                            let sidecar = UploadSidecar(
                                pcID: trust.pcID,
                                accountScope: scope,
                                recordingKey: UploadSidecar.recordingKey(from: writer.clip.key),
                                sessionID: nil,
                                startedAt: formatter.string(from: Date()),
                                confirmedSeq: -1,
                                stopped: false,
                                blockedReason: nil
                            )
                            try? sidecar.save(for: writer.clip.url)
                            self.startOrResumeSegmentUploader(
                                for: writer.clip,
                                sidecar: sidecar,
                                activeWriter: writer,
                                finalized: false,
                                scope: scope,
                                expectedEpoch: expectedEpoch,
                                isServerMode: false
                            )
                        } else if self.pcContainer == nil,
                                  let origin = self.allowedOrigin,
                                  self.serverSegmentTransport != nil,
                                  self.serverPermit?.isValid == true {
                            let formatter = ISO8601DateFormatter()
                            let sidecar = UploadSidecar(
                                pcID: ServerSegmentTransport.pcID(for: origin),
                                accountScope: scope,
                                recordingKey: UploadSidecar.recordingKey(from: writer.clip.key),
                                sessionID: nil,
                                startedAt: formatter.string(from: Date()),
                                confirmedSeq: -1,
                                stopped: false,
                                blockedReason: nil,
                                startFields: startFields.isEmpty ? nil : startFields
                            )
                            try? sidecar.save(for: writer.clip.url)
                            self.startOrResumeSegmentUploader(
                                for: writer.clip,
                                sidecar: sidecar,
                                activeWriter: writer,
                                finalized: false,
                                scope: scope,
                                expectedEpoch: expectedEpoch,
                                isServerMode: true
                            )
                        }
                    }
                    var startedPayload: [String: Any] = ["ok": true, "backgroundSupported": true]
                    if let key = self.segmentUploader?.recordingKey {
                        startedPayload["recordingKey"] = key
                    }
                    completion(startedPayload)
                    if #available(iOS 17.0, *) {
                        LiveActivityController.shared.start(startedAt: self.recordingStartedAt)
                    }
                    if withSystemAudio && SystemAudioCoordinator.isAvailable {
                        self.requestSystemAudioConsent()
                    }
                } catch {
                    completion(["ok": false, "error": "start_failed"])
                }
            }
        }
    }

    static func vaultDisplay(clips: [Clip], limit: Int = 10) -> (rows: [Clip], message: String) {
        let interruptedUnsent = clips.filter { !$0.sent && $0.partial }
        let readyUnsent = clips.filter { !$0.sent && !$0.partial }
        let sent = clips.filter { $0.sent }
        let ordered = interruptedUnsent + readyUnsent + sent
        let rows = Array(ordered.prefix(limit))
        var parts = ["전송하거나 상태를 대조할 녹음을 선택하세요."]
        if clips.count > limit {
            parts.append("총 \(clips.count)건 중 \(rows.count)건만 표시합니다.")
        }
        if !interruptedUnsent.isEmpty {
            let shownInterrupted = rows.filter { !$0.sent && $0.partial }.count
            let hiddenInterrupted = interruptedUnsent.count - shownInterrupted
            if hiddenInterrupted > 0 {
                parts.append("끊긴 녹음 \(interruptedUnsent.count)건(표시되지 않은 \(hiddenInterrupted)건 포함)이 있습니다.")
            } else {
                parts.append("끊긴 녹음 \(interruptedUnsent.count)건이 있습니다.")
            }
        }
        return (rows, parts.joined(separator: " "))
    }

    static func vaultRowLabel(_ clip: Clip) -> String {
        let base = "\(clip.date) · \(String(clip.key.prefix(8)))"
        let gap = clip.gapSeconds > 0 ? " · 중간에 약 \(clip.gapSeconds)초 빠짐" : ""
        if clip.sent {
            return base + gap + (clip.partial ? " · 끊긴 녹음 · PC에 저장함" : " · PC에 저장함")
        }
        return base + gap + (clip.partial ? " · 끊긴 녹음 · 보내기" : " · 보내기")
    }

    private func recordingStateChanged(_ state: RecordingState, expectedEpoch: Int, origin: AllowedOrigin?) {
        recordingState = state
        micSilent = false
        if #available(iOS 17.0, *) {
            LiveActivityController.shared.update(phase: state == .interrupted ? .paused : .recording)
        }
        let text = recordingBannerText()
        if pcContainer != nil {
            if accountEpoch == expectedEpoch { showPersonalPCHome(text) }
        } else if let origin {
            dispatchNativeEvent(event: "recordingState",
                                payload: ["state": state.rawValue, "manual": microphone?.manuallyPaused == true],
                                expectedEpoch: expectedEpoch, expectedOrigin: origin)
        }
        UIAccessibility.post(notification: .announcement, argument: text)
    }

    private func micSilenceChanged(_ silent: Bool, expectedEpoch: Int, origin: AllowedOrigin?) {
        let changed = silent != micSilent
        micSilent = silent
        if pcContainer != nil {
            guard changed else { return }
            showPersonalPCHome(recordingBannerText())
            if silent { UIAccessibility.post(notification: .announcement, argument: MicSilence.warning) }
        } else if let origin {
            dispatchNativeEvent(event: "micSilence", payload: ["silent": silent], expectedEpoch: expectedEpoch, expectedOrigin: origin)
        }
    }

    private func recordingEnded(_ result: [String: Any], expectedEpoch: Int, origin: AllowedOrigin?) {
        if pcContainer != nil {
            if accountEpoch == expectedEpoch { showPersonalPCHome(recordingResult(result)) }
        } else if let origin {
            dispatchNativeEvent(event: "recordingFinished", payload: result, expectedEpoch: expectedEpoch, expectedOrigin: origin)
        }
    }

    private func recordingResult(_ result: [String: Any]) -> String {
        let gap = result["gapSeconds"] as? Int ?? 0
        let gapNote = gap > 0 ? " 중간에 약 \(gap)초 빠짐." : ""
        if result["saved"] as? Bool == true {
            return "녹음을 저장했습니다.\(gapNote) 녹음 보관함에서 확인하세요."
        }
        if result["partial"] as? Bool == true {
            return "녹음이 중간에 끊겼습니다.\(gapNote) 녹음된 부분은 보관함에 끊긴 녹음으로 남아 있습니다."
        }
        return "녹음이 끝까지 저장되지 않았습니다.\(gapNote) 녹음 보관함을 확인하세요."
    }

    private func stopNativeRecording(interrupted: Bool, reachedLimit: Bool = false, discard: Bool = false) -> [String: Any] {
        guard let mic = microphone else {
            systemAudio.stop()
            return ["ok": false, "error": "not_recording"]
        }
        microphone = nil
        mic.setMixSamples(nil)
        systemAudio.stop()
        recordingState = nil
        micSilent = false
        if #available(iOS 17.0, *) {
            LiveActivityController.shared.end()
        }
        if let previous = previousIdleSetting {
            UIApplication.shared.isIdleTimerDisabled = previous
        }
        previousIdleSetting = nil
        let clipURL = mic.activeClipURL
        let finalBytes = mic.activeWriter?.byteCount ?? 0
        if discard {
            segmentUploader?.requestDiscard()
        }
        segmentUploader?.detachWriter()
        let saved = mic.stop(interrupted: interrupted)
        let gapSeconds = mic.missedSeconds
        if gapSeconds > 0, let clipURL, let clip = Clip(clipURL) {
            clip.recordGapSeconds(gapSeconds)
        }
        if let uploader = segmentUploader {
            segmentUploader = nil
            if saved || mic.retainedPart, let clipURL {
                let targetURL = saved ? clipURL.deletingPathExtension().appendingPathExtension("ready") : clipURL
                if saved {
                    UploadSidecar.relocate(from: clipURL, to: targetURL)
                }
                beginUploadBackgroundTask()
                let total = (try? targetURL.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? finalBytes
                resumeUploaders[uploader.recordingKey] = uploader
                uploader.markFinalized(newClipURL: targetURL, totalBytes: total, isPartial: !saved)
            } else {
                uploader.cancel()
            }
        }
        let result: [String: Any] = [
            "ok": true,
            "saved": saved,
            "partial": mic.retainedPart,
            "reachedLimit": reachedLimit,
            "gapSeconds": gapSeconds
        ]
        handoff.ended(result)
        if signInPrompt.recordingStopped() {
            offerSignIn()
        }
        return result
    }

    func resumeInterruptedRecording() {
        microphone?.retryResumeIfNeeded()
    }

    func interruptRecording() {
        let expectedEpoch = accountEpoch
        let origin = allowedOrigin
        let result = stopNativeRecording(interrupted: true, reachedLimit: false)
        if result["ok"] as? Bool == true {
            recordingEnded(result, expectedEpoch: expectedEpoch, origin: origin)
        }
    }

    private func exportClip(key: String, requestId: String, expectedEpoch: Int, expectedOrigin: AllowedOrigin) {
        guard accountEpoch == expectedEpoch,
              allowedOrigin == expectedOrigin,
              let vault = vault,
              let clip = try? vault.clips().first(where: { $0.key == key }),
              let data = try? Data(contentsOf: clip.url),
              Int64(data.count) <= maxDownloadBytes else {
            reply(id: requestId, payload: ["ok": false, "error": "clip_not_found"], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            return
        }
        let tempURL = FileManager.default.temporaryDirectory.appendingPathComponent("realminute-\(UUID().uuidString)-\(key).wav")
        var wave = Data()
        func put<T: FixedWidthInteger>(_ value: T) {
            withUnsafeBytes(of: value.littleEndian) { wave.append(contentsOf: $0) }
        }
        let length = data.count & ~1
        wave.append(Data("RIFF".utf8))
        put(UInt32(length + 36))
        wave.append(Data("WAVEfmt ".utf8))
        put(UInt32(16)); put(UInt16(1)); put(UInt16(1))
        put(UInt32(clip.rate)); put(UInt32(clip.rate * 2)); put(UInt16(2)); put(UInt16(16))
        wave.append(Data("data".utf8)); put(UInt32(length))
        wave.append(data.prefix(length))
        do {
            try wave.write(to: tempURL, options: [.atomic, .completeFileProtection])
        } catch {
            reply(id: requestId, payload: ["ok": false, "error": "export_failed"], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
            return
        }
        presentShareSheet(for: tempURL)
        reply(id: requestId, payload: ["ok": true, "presented": true], expectedEpoch: expectedEpoch, expectedOrigin: expectedOrigin)
    }

    private func presentShareSheet(for url: URL) {
        let sheet = UIActivityViewController(activityItems: [url], applicationActivities: nil)
        let sheetID = ObjectIdentifier(sheet)
        activeShares[sheetID] = url
        sheet.completionWithItemsHandler = { [weak self] _, _, _, _ in
            if let removed = self?.activeShares.removeValue(forKey: sheetID) {
                try? FileManager.default.removeItem(at: removed)
            }
        }
        present(sheet, animated: !UIAccessibility.isReduceMotionEnabled)
    }

    private func performLogout(completion: @escaping (Int) -> Void) {
        revokeNotifications()
        resetAccountState()
        let expectedEpoch = accountEpoch
        let expectedOrigin = allowedOrigin
        let store = WKWebsiteDataStore.default()
        store.httpCookieStore.getAllCookies { cookies in
            let targets = cookies.filter { cookie in
                guard let origin = expectedOrigin else { return true }
                return CookieMatcher.matchesDomain(cookie.domain, originHost: origin.host)
            }
            let kept = targets.filter { CookieMatcher.survivesLogout(name: $0.name) }
            let group = DispatchGroup()
            for cookie in targets {
                group.enter()
                store.httpCookieStore.delete(cookie) { group.leave() }
            }
            group.notify(queue: .main) {
                store.fetchDataRecords(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes()) { records in
                    let matched = records.filter { record in
                        guard let host = expectedOrigin?.host else { return true }
                        return record.displayName.lowercased() == host || record.displayName.lowercased().hasSuffix("." + host)
                    }
                    var typesExceptUnsentRecordings = WKWebsiteDataStore.allWebsiteDataTypes()
                    typesExceptUnsentRecordings.remove(WKWebsiteDataTypeIndexedDBDatabases)
                    typesExceptUnsentRecordings.remove(WKWebsiteDataTypeLocalStorage)
                    store.removeData(ofTypes: typesExceptUnsentRecordings, for: matched) {
                        let restored = DispatchGroup()
                        for cookie in kept {
                            restored.enter()
                            store.httpCookieStore.setCookie(cookie) { restored.leave() }
                        }
                        restored.notify(queue: .main) {
                            if self.accountEpoch == expectedEpoch, self.allowedOrigin == expectedOrigin, let url = expectedOrigin?.url {
                                self.webView?.load(URLRequest(url: url))
                            }
                            completion(expectedEpoch)
                        }
                    }
                }
            }
        }
    }

    private final class NoRedirectDelegate: NSObject, URLSessionTaskDelegate {
        func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
            completionHandler(nil)
        }
    }

    private func queryAccount(_ origin: AllowedOrigin, completion: @escaping (String?, Int?, Error?) -> Void) {
        guard let endpoint = URL(string: origin.urlString + "/api/meetings/device-profile") else {
            completion(nil, nil, nil)
            return
        }
        let existingEpoch = accountEpoch
        let page = handoff.pageGeneration
        let store = WKWebsiteDataStore.default()
        store.httpCookieStore.getAllCookies { [weak self] cookies in
            guard let self, self.accountEpoch == existingEpoch, self.allowedOrigin == origin,
                  self.handoff.pageGeneration == page else { completion(nil, nil, nil); return }
            let matched = cookies.filter { cookie in
                CookieMatcher.matches(domain: cookie.domain, path: cookie.path, origin: origin, requestPath: "/api/meetings/device-profile")
            }
            let config = URLSessionConfiguration.ephemeral
            config.httpShouldSetCookies = false
            config.httpCookieAcceptPolicy = .never
            config.requestCachePolicy = .reloadIgnoringLocalCacheData
            let session = URLSession(configuration: config, delegate: NoRedirectDelegate(), delegateQueue: nil)
            var request = URLRequest(url: endpoint)
            request.httpMethod = "GET"
            request.setValue("application/json", forHTTPHeaderField: "Accept")
            request.setValue("XMLHttpRequest", forHTTPHeaderField: "X-Requested-With")
            request.setValue(origin.urlString, forHTTPHeaderField: "Origin")
            let cookieHeader = HTTPCookie.requestHeaderFields(with: matched)
            for (k, v) in cookieHeader { request.setValue(v, forHTTPHeaderField: k) }
            session.dataTask(with: request) { [weak self] data, response, error in
                session.finishTasksAndInvalidate()
                DispatchQueue.main.async {
                    guard let self, self.accountEpoch == existingEpoch, self.allowedOrigin == origin,
                          self.handoff.pageGeneration == page else { completion(nil, nil, nil); return }
                    let http = response as? HTTPURLResponse
                    let status = http?.statusCode
                    var derivedScope: String?
                    if error == nil,
                       let http,
                       http.statusCode == 200,
                       origin.matches(url: http.url),
                       let data,
                       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       let principal = obj["principal"] as? String {
                        derivedScope = AccountScopeBinding.derive(origin: origin, principal: principal)
                    }
                    completion(derivedScope, status, error)
                }
            }.resume()
        }
    }

    private func syncAccountFromServer(completion: @escaping ([String: Any], Int) -> Void) {
        guard let origin = allowedOrigin else {
            resetAccountState()
            completion(["ok": false, "error": "origin_missing"], accountEpoch)
            return
        }
        let existingEpoch = accountEpoch
        let existingScope = boundScope
        let page = handoff.pageGeneration
        let notificationGeneration = notificationRoutes.generation
        queryAccount(origin) { [weak self, loginGeneration] derivedScope, status, error in
            guard let self, self.accountEpoch == existingEpoch, self.allowedOrigin == origin,
                  self.handoff.pageGeneration == page else { return }
            guard self.loginGeneration == loginGeneration else {
                completion(["ok": false, "error": "cancelled", "preserved": true], existingEpoch)
                return
            }
            if let nsError = error as NSError?,
               nsError.domain == NSURLErrorDomain,
               nsError.code == NSURLErrorCancelled,
               self.microphone != nil,
               existingScope != nil {
                completion(["ok": false, "error": "cancelled", "preserved": true], existingEpoch)
                return
            }
            let loadFailure = error.flatMap { LoadFailure.classify($0) }
            if derivedScope != nil { self.signInPrompt.signedIn() }
            self.notificationRoutes.sync(generation: notificationGeneration, verified: derivedScope,
                recordingScope: self.microphone == nil ? nil : existingScope, status: status, failure: loadFailure)
            let decision = SyncAccountDecision.classify(
                currentScope: existingScope,
                isRecording: self.microphone != nil,
                httpStatus: status,
                loadFailure: loadFailure,
                derivedScope: derivedScope
            )
            switch decision {
            case .keepActive:
                if derivedScope != nil {
                    self.syncFailureNotified = false
                    self.vault?.restoreClosedFileProtection(excluding: self.microphone?.activeClipURL)
                    self.wakeSegmentUploaders()
                    if case .personalPC = self.pcService.explicitMode {
                        DispatchQueue.global(qos: .userInitiated).async { [pcService = self.pcService] in
                            _ = pcService.handle(.accountVerified)
                        }
                    }
                    completion(["ok": true, "scoped": true, "preserved": true], existingEpoch)
                } else {
                    if !self.syncFailureNotified {
                        self.syncFailureNotified = true
                        self.presentNotice("서버 연결을 확인하지 못했습니다. 녹음은 이 기기에 계속 저장됩니다.")
                    }
                    completion(["ok": false, "error": "transient_network_error", "preserved": true], existingEpoch)
                }
            case .keepActiveCertificateError:
                _ = self.pcService.handle(.accountSuspended)
                if !self.syncFailureNotified {
                    self.syncFailureNotified = true
                    self.presentNotice("서버의 보안 인증서를 확인하지 못해 서버 전송을 막았습니다. 녹음은 이 기기에 계속 저장됩니다.")
                }
                completion(["ok": false, "error": "certificate_error", "preserved": true], existingEpoch)
            case .keepRecordingLoginExpired:
                _ = self.pcService.handle(.accountSuspended)
                if !self.syncFailureNotified {
                    self.syncFailureNotified = true
                    self.presentNotice("로그인이 만료됐습니다. 녹음은 이 iPhone에 계속 저장됩니다. 녹음을 마치면 ‘다시 로그인’ 버튼이 나옵니다.")
                }
                _ = self.signInPrompt.expired(isRecording: true, askedByUser: true)
                completion(["ok": false, "error": "login_expired", "preserved": true], existingEpoch)
            case .resetAndStop:
                self.resetAccountState()
                if SyncAccountDecision.isLoginExpired(httpStatus: status, loadFailure: loadFailure),
                   self.signInPrompt.expired(isRecording: false, askedByUser: true) {
                    self.offerSignIn()
                }
                completion(["ok": false, "error": "account_unverified"], self.accountEpoch)
            case .bindNew:
                guard let scope = derivedScope else {
                    self.resetAccountState()
                    completion(["ok": false, "error": "account_unverified"], self.accountEpoch)
                    return
                }
                self.resetAccountState()
                let newEpoch = self.accountEpoch
                do {
                    let newVault = try Vault(scope: scope)
                    newVault.restoreClosedFileProtection()
                    self.vault = newVault
                    self.boundScope = scope
                    _ = self.pcService.handle(.accountScopeChanged(scope))
                    if case .personalPC = self.pcService.explicitMode {
                        DispatchQueue.global(qos: .userInitiated).async { [pcService = self.pcService] in
                            _ = pcService.handle(.accountVerified)
                        }
                    } else if self.pcContainer == nil {
                        self.serverPermit?.invalidate()
                        self.serverPermit = PCPermit(accountScope: scope)
                        self.serverSegmentTransport = ServerSegmentTransport(origin: origin, cookieProvider: Self.webViewCookies)
                        self.resumePendingSegmentUploads(in: newVault, scope: scope, expectedEpoch: newEpoch)
                    }
                    completion(["ok": true, "scoped": true], newEpoch)
                } catch {
                    self.resetAccountState()
                    completion(["ok": false, "error": "vault_unavailable"], self.accountEpoch)
                }
            }
        }
    }

    private func offerSignIn() {
        guard signInAlert == nil else { return }
        let alert = UIAlertController(
            title: "다시 로그인하세요",
            message: "로그인이 만료됐습니다. 녹음은 이 iPhone에 남아 있고, 로그인하면 이어서 올립니다.",
            preferredStyle: .alert
        )
        alert.addAction(UIAlertAction(title: "나중에", style: .cancel))
        alert.addAction(UIAlertAction(title: "다시 로그인", style: .default) { [weak self] _ in
            guard let self, self.microphone == nil, let wv = self.webView, let url = self.allowedOrigin?.url else { return }
            self.load(url, in: wv)
        })
        signInAlert = alert
        var top: UIViewController = self
        while let next = top.presentedViewController, !next.isBeingDismissed {
            top = next
        }
        top.present(alert, animated: !UIAccessibility.isReduceMotionEnabled)
    }

    private func presentNotice(_ text: String) {
        let alert = UIAlertController(title: nil, message: text, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "확인", style: .default))
        present(alert, animated: !UIAccessibility.isReduceMotionEnabled)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        guard webView === self.webView else { return }
        currentNavigation = navigation
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        guard webView === self.webView, navigation === currentNavigation else { return }
        hasShownPage = true
        handoff.pageReplaced()
        notificationRoutes.pageReplaced()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard webView === self.webView else { return }
        handoff.pageReplaced()
        hasShownPage = false
        webView.reload()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard webView === self.webView, navigation === currentNavigation,
              let failure = LoadFailure.classify(error) else { return }
        showLoadFailure(failure)
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction, decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard webView === self.webView, let origin = allowedOrigin else {
            decisionHandler(.cancel)
            return
        }
        if NavigationPolicy.isWebLogout(
            target: navigationAction.request.url,
            method: navigationAction.request.httpMethod,
            allowed: origin,
            isMainFrame: navigationAction.targetFrame?.isMainFrame ?? true
        ) {
            revokeNotifications()
            resetAccountState()
        }
        let decision = NavigationPolicy.decide(
            target: navigationAction.request.url,
            allowed: origin,
            isMainFrame: navigationAction.targetFrame?.isMainFrame ?? true
        )
        if navigationAction.shouldPerformDownload {
            if decision == .allowWithBridge {
                decisionHandler(.download)
            } else {
                decisionHandler(.cancel)
            }
            return
        }
        switch decision {
        case .allowWithBridge, .allowWithoutBridge:
            decisionHandler(.allow)
        case .openExternalHTTPS:
            if let url = navigationAction.request.url {
                UIApplication.shared.open(url)
            }
            decisionHandler(.cancel)
        case .cancel:
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor navigationResponse: WKNavigationResponse, decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard webView === self.webView else {
            decisionHandler(.cancel)
            return
        }
        guard let origin = allowedOrigin,
              origin.matches(url: navigationResponse.response.url) else {
            decisionHandler(navigationResponse.canShowMIMEType ? .allow : .cancel)
            return
        }
        if !hasShownPage, navigationResponse.isForMainFrame,
           let http = navigationResponse.response as? HTTPURLResponse,
           let failure = LoadFailure.classify(status: http.statusCode, mimeType: http.mimeType) {
            decisionHandler(.cancel)
            showLoadFailure(failure)
            return
        }
        if navigationResponse.canShowMIMEType {
            decisionHandler(.allow)
            return
        }
        let expectedLen = navigationResponse.response.expectedContentLength
        if expectedLen > maxDownloadBytes {
            decisionHandler(.cancel)
            presentNotice("파일 크기가 허용 한도(90 MiB)를 초과합니다.")
            return
        }
        decisionHandler(.download)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        guard let origin = allowedOrigin,
              origin.matches(url: response.url),
              response.expectedContentLength <= maxDownloadBytes else {
            completionHandler(nil)
            return
        }
        let safeName = URL(fileURLWithPath: suggestedFilename).lastPathComponent
        let dest = FileManager.default.temporaryDirectory.appendingPathComponent("dl-\(UUID().uuidString)-\(safeName)")
        downloadTasks[ObjectIdentifier(download)] = (download, dest, accountEpoch, origin)
        completionHandler(dest)
    }

    func downloadDidFinish(_ download: WKDownload) {
        let key = ObjectIdentifier(download)
        guard let entry = downloadTasks.removeValue(forKey: key) else { return }
        guard entry.epoch == accountEpoch, entry.origin == allowedOrigin else {
            try? FileManager.default.removeItem(at: entry.url)
            return
        }
        let size = (try? entry.url.resourceValues(forKeys: [.fileSizeKey]).fileSize) ?? 0
        guard Int64(size) <= maxDownloadBytes else {
            try? FileManager.default.removeItem(at: entry.url)
            presentNotice("파일 크기가 허용 한도(90 MiB)를 초과합니다.")
            return
        }
        try? FileManager.default.setAttributes([.protectionKey: FileProtectionType.complete], ofItemAtPath: entry.url.path)
        presentShareSheet(for: entry.url)
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        let key = ObjectIdentifier(download)
        if let entry = downloadTasks.removeValue(forKey: key) {
            try? FileManager.default.removeItem(at: entry.url)
        }
        presentNotice("파일을 내려받지 못했습니다.")
    }
}

extension ShellController: AVCaptureMetadataOutputObjectsDelegate {
    private func showPersonalPC() {
        revokeNotifications()
        resetAccountState()
        clearRootSubviews()

        let scroll = UIScrollView()
        scroll.translatesAutoresizingMaskIntoConstraints = false
        view.addSubview(scroll)
        pcContainer = scroll
        let stack = UIStackView()
        stack.axis = .vertical
        stack.spacing = 16
        stack.translatesAutoresizingMaskIntoConstraints = false
        scroll.addSubview(stack)
        pcStack = stack
        let safe = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: safe.topAnchor),
            scroll.bottomAnchor.constraint(equalTo: safe.bottomAnchor),
            scroll.leadingAnchor.constraint(equalTo: safe.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: safe.trailingAnchor),
            stack.widthAnchor.constraint(equalTo: scroll.frameLayoutGuide.widthAnchor, constant: -40),
            stack.topAnchor.constraint(equalTo: scroll.contentLayoutGuide.topAnchor, constant: 32),
            stack.bottomAnchor.constraint(equalTo: scroll.contentLayoutGuide.bottomAnchor, constant: -20),
            stack.leadingAnchor.constraint(equalTo: scroll.contentLayoutGuide.leadingAnchor, constant: 20),
            stack.trailingAnchor.constraint(equalTo: scroll.contentLayoutGuide.trailingAnchor, constant: -20)
        ])
        connectPersonalPC()
    }

    private func pcPage(_ message: String) {
        guard let stack = pcStack else { return }
        stack.arrangedSubviews.forEach { $0.removeFromSuperview() }
        for (text, style) in [("개인 PC", UIFont.TextStyle.title2), (message, .body)] {
            let label = UILabel()
            label.text = text
            label.font = .preferredFont(forTextStyle: style)
            label.adjustsFontForContentSizeCategory = true
            label.numberOfLines = 0
            stack.addArrangedSubview(label)
            statusLabel = label
        }
        pcMessage = message
        refreshPageText()
        showSendProgress()
        UIAccessibility.post(notification: .screenChanged, argument: statusLabel)
    }

    private func refreshPageText() {
        guard pcContainer != nil else { return }
        let segNote = segmentStatusText.isEmpty ? "" : "\n\(segmentStatusText)"
        statusLabel?.text = pcMessage + segNote + interruptedNote()
    }

    private func interruptedNote() -> String {
        guard microphone == nil else { return "" }
        do {
            let opened = try vault ?? pcService.independentTrust.map { try Vault(scope: Self.pcVaultScope($0.accountScope)) }
            let count = try opened?.clips().filter { !$0.sent && $0.partial }.count ?? 0
            if count == 0 { return "" }
            return "\n끊긴 녹음 \(count)건이 " + (vault == nil ? "이 iPhone에 남아 있습니다. PC에 연결하면 보낼 수 있습니다." : "보관함에 있습니다.")
        } catch {
            return "\n녹음 보관함을 읽지 못했습니다."
        }
    }

    private static func pcVaultScope(_ accountScope: String) -> String {
        SHA256.hash(data: Data("personal-pc:\(accountScope)".utf8)).map { String(format: "%02x", $0) }.joined()
    }

    private func showSendProgress() {
        vaultButton?.isEnabled = !sendingClip
        vaultButton?.alpha = sendingClip ? 0.4 : 1
        guard sendingClip, vault != nil, let stack = pcStack else {
            sendRow?.removeFromSuperview()
            return
        }
        guard sendRow?.superview == nil else { return }
        let spinner = UIActivityIndicatorView(style: .medium)
        spinner.startAnimating()
        let label = UILabel()
        label.text = "녹음을 PC로 보내고 있습니다. 녹음이 길면 결과가 나오기까지 몇 분 걸릴 수 있습니다."
        label.font = .preferredFont(forTextStyle: .body)
        label.adjustsFontForContentSizeCategory = true
        label.numberOfLines = 0
        let row = UIStackView(arrangedSubviews: [spinner, label])
        row.spacing = 8
        spinner.setContentHuggingPriority(.required, for: .horizontal)
        stack.insertArrangedSubview(row, at: min(2, stack.arrangedSubviews.count))
        sendRow = row
    }

    @discardableResult
    private func pcButton(_ title: String, _ action: @escaping (ShellController) -> Void) -> UIButton {
        let button = makePrimaryButton(title: title) { [weak self] in
            guard let self else { return }
            action(self)
        }
        pcStack?.addArrangedSubview(button)
        return button
    }

    private func leaveButton() {
        pcButton("서버 모드로 돌아가기") { shell in
            shell.resetAccountState()
            if let origin = shell.savedOrigin() {
                shell.openServer(origin)
            } else {
                shell.showServerSetup(message: "사용할 RealMinute 서버의 HTTPS 주소를 입력하세요.")
            }
        }
    }

    private func showPersonalPCStart(_ message: String, paired: Bool) {
        pcPage(message)
        if paired {
            pcButton("다시 확인") { $0.showPersonalPC() }
        }
        pcButton("PC의 QR 코드 스캔") { $0.requestScan() }
        if paired {
            pcButton("연결 해제") { $0.disconnectPersonalPC() }
        }
        if message == PersonalPCGuide.localNetworkDenied {
            pcButton("설정 열기") { $0.openSystemSettings() }
        }
        leaveButton()
    }

    private func connectPersonalPC() {
        pcPage("개인 PC를 확인하고 있습니다.")
        leaveButton()
        let epoch = accountEpoch
        DispatchQueue.global(qos: .userInitiated).async { [weak self, pcService] in
            let state = pcService.openPersonalPC()
            DispatchQueue.main.async {
                guard let self, self.accountEpoch == epoch, self.pcContainer != nil else { return }
                self.showPersonalPCState(state)
            }
        }
    }

    private func showPersonalPCState(_ state: ReconnectState) {
        let paired = pcService.independentTrust.map { !$0.revoked } ?? false
        switch state {
        case .connected(_, let scope):
            do {
                let openedVault = try Vault(scope: Self.pcVaultScope(scope))
                openedVault.restoreClosedFileProtection(excluding: microphone?.activeClipURL)
                vault = openedVault
                boundScope = scope
                showPersonalPCHome("개인 PC에 연결했습니다. 녹음은 이 iPhone에 보관하며 녹음 중 PC로 미리 올립니다.")
                resumePendingSegmentUploads(in: openedVault, scope: scope, expectedEpoch: accountEpoch)
            } catch {
                showPersonalPCStart("녹음 보관함을 열지 못했습니다. 저장 공간을 확인하고 다시 시도하세요.", paired: paired)
            }
        case .setupRequired(let message), .sessionExpired(_, let message), .revoked(_, let message),
             .deviceReplaced(_, let message), .accountSwitched(_, _, let message), .identityMismatch(_, let message),
             .pcSleeping(_, let message), .serverOutagePreserved(_, let message):
            showPersonalPCStart(message, paired: paired)
        case .idle, .connecting:
            showPersonalPCStart("PC를 확인하지 못했습니다. 다시 확인하세요.", paired: paired)
        }
    }

    private func recordingBannerText() -> String {
        let sys = systemAudio.state.userMessage
        if microphone?.manuallyPaused == true {
            return "녹음을 일시정지했습니다. 잠금 화면에서 ‘재개’를 누르면 이어서 녹음합니다."
        }
        if recordingState == .interrupted {
            let interrupted = "통화나 Siri 등으로 녹음이 잠시 멈췄습니다. 끝나거나 앱으로 돌아오면 이어서 녹음합니다."
            return sys.isEmpty ? interrupted : "\(interrupted)\n\(sys)"
        }
        let base = segmentUploader != nil
            ? "이 iPhone에 녹음하고 있습니다. PC에 바로 올리며, 다른 앱으로 전환하거나 화면이 잠겨도 계속됩니다."
            : "이 iPhone에 녹음하고 있습니다. 다른 앱으로 전환하거나 화면이 잠겨도 계속됩니다."
        let text = sys.isEmpty ? base : sys
        return micSilent ? "\(MicSilence.warning)\n\(text)" : text
    }

    private func requestSystemAudioConsent() {
        guard presentedViewController == nil else { return }
        let expectedEpoch = accountEpoch
        let alert = UIAlertController(
            title: "다른 앱 소리 함께 녹음",
            message: "다음 화면에서 「전체 화면 공유」를 누르면 다른 앱 소리도 마이크와 함께 녹음합니다. 화면 영상은 저장하지 않습니다. 화면을 잠그면 다른 앱 소리만 멈추고 마이크 녹음은 계속됩니다.",
            preferredStyle: .alert
        )
        alert.addAction(UIAlertAction(title: "취소", style: .cancel) { [weak self] _ in
            guard let self else { return }
            self.systemAudioConsentAlert = nil
            guard self.accountEpoch == expectedEpoch, self.microphone != nil else { return }
            self.microphone?.setMixSamples(nil)
            if self.pcContainer != nil {
                self.showPersonalPCHome("다른 앱 소리 공유를 취소했습니다. 마이크 녹음은 계속되고 있습니다.")
            } else {
                self.systemAudioChanged(.cancelled)
            }
        })
        alert.addAction(UIAlertAction(title: "계속", style: .default) { [weak self] _ in
            guard let self else { return }
            self.systemAudioConsentAlert = nil
            guard self.accountEpoch == expectedEpoch, let mic = self.microphone else { return }
            mic.setMixSamples { [weak systemAudio = self.systemAudio] buffer in
                systemAudio?.mixBuffer.mix(into: buffer)
            }
            self.systemAudio.startPicker()
        })
        systemAudioConsentAlert = alert
        present(alert, animated: !UIAccessibility.isReduceMotionEnabled)
    }

    private func showPersonalPCHome(_ message: String) {
        pcPage(message)
        if microphone != nil {
            pcButton("녹음 마치고 저장") { shell in
                let result = shell.stopNativeRecording(interrupted: false)
                shell.showPersonalPCHome(shell.recordingResult(result))
            }
            if SystemAudioCoordinator.isAvailable {
                switch systemAudio.state {
                case .active:
                    pcButton("다른 앱 소리 끄기") { shell in
                        shell.microphone?.setMixSamples(nil)
                        shell.systemAudio.stop()
                        shell.showPersonalPCHome(shell.recordingBannerText())
                    }
                case .idle:
                    pcButton("다른 앱 소리 함께 녹음") { $0.requestSystemAudioConsent() }
                case .picking:
                    break
                case .cancelled, .stoppedOnLock, .stoppedBySystem, .failed:
                    pcButton("다른 앱 소리 다시 켜기") { $0.requestSystemAudioConsent() }
                }
            }
        } else {
            pcButton("녹음 시작") { shell in
                shell.startNativeRecording { [weak shell] result in
                    guard let shell, shell.pcContainer != nil else { return }
                    shell.showPersonalPCHome(result["ok"] as? Bool == true
                        ? "이 iPhone에 녹음하고 있습니다. PC에 바로 올리며, 다른 앱으로 전환하거나 화면이 잠겨도 계속됩니다."
                        : "녹음을 시작하지 못했습니다. 설정에서 마이크 권한을 확인하고 저장 공간을 확인하세요.")
                }
            }
            if SystemAudioCoordinator.isAvailable {
                pcButton("마이크 + 다른 앱 소리 녹음") { shell in
                    shell.startNativeRecording(withSystemAudio: true) { [weak shell] result in
                        guard let shell, shell.pcContainer != nil else { return }
                        shell.showPersonalPCHome(result["ok"] as? Bool == true
                            ? shell.recordingBannerText()
                            : "녹음을 시작하지 못했습니다. 설정에서 마이크 권한을 확인하고 저장 공간을 확인하세요.")
                    }
                }
            }
            vaultButton = pcButton("녹음 보관함") { $0.openPersonalPCVault() }
            showSendProgress()
        }
        pcButton("연결 해제") { $0.disconnectPersonalPC() }
        leaveButton()
    }

    private func disconnectPersonalPC() {
        cancelSegmentUploaders()
        serverPermit?.invalidate()
        serverPermit = nil
        serverSegmentTransport = nil
        interruptRecording()
        pcService.disconnectPersonalPC()
        resetAccountState()
        showPersonalPCStart("개인 PC 연결을 해제했습니다. 다시 연결하려면 PC에서 새 QR 코드를 만들어 스캔하세요. 녹음은 이 iPhone에 남아 있습니다.", paired: false)
    }

    private func wakeSegmentUploaders() {
        segmentUploader?.wake()
        for uploader in resumeUploaders.values {
            uploader.wake()
        }
    }

    private func cancelSegmentUploaders() {
        segmentUploader?.cancel()
        segmentUploader = nil
        for uploader in resumeUploaders.values {
            uploader.cancel()
        }
        resumeUploaders.removeAll()
        segmentStatusText = ""
        endUploadBackgroundTask()
    }

    private func beginUploadBackgroundTask() {
        guard uploadBackgroundTask == .invalid else { return }
        uploadBackgroundTask = UIApplication.shared.beginBackgroundTask(withName: "realminute.segment.finish") { [weak self] in
            self?.endUploadBackgroundTask()
        }
    }

    private func endUploadBackgroundTask() {
        guard uploadBackgroundTask != .invalid else { return }
        UIApplication.shared.endBackgroundTask(uploadBackgroundTask)
        uploadBackgroundTask = .invalid
    }

    private static func formatDuration(_ seconds: Int) -> String {
        let clamped = max(0, seconds)
        return String(format: "%d:%02d", clamped / 60, clamped % 60)
    }

    private static func webViewCookies(origin: AllowedOrigin, path: String) -> [HTTPCookie] {
        var collected = [HTTPCookie]()
        let semaphore = DispatchSemaphore(value: 0)
        DispatchQueue.main.async {
            WKWebsiteDataStore.default().httpCookieStore.getAllCookies { cookies in
                collected = cookies.filter {
                    CookieMatcher.matches(domain: $0.domain, path: $0.path, origin: origin, requestPath: path)
                }
                semaphore.signal()
            }
        }
        _ = semaphore.wait(timeout: .now() + 3)
        return collected
    }

    private func startOrResumeSegmentUploader(
        for clip: Clip,
        sidecar: UploadSidecar,
        activeWriter: PCMWriter?,
        finalized: Bool,
        scope: String,
        expectedEpoch: Int,
        isServerMode: Bool = false
    ) {
        let recKey = sidecar.recordingKey
        if let existing = resumeUploaders[recKey] {
            existing.wake()
            return
        }
        let targetOrigin = isServerMode ? allowedOrigin : nil
        let targetTransport: SegmentUploadTransport
        let targetPermitProvider: () -> PCPermit?
        if isServerMode {
            guard let serverTransport = serverSegmentTransport, let origin = targetOrigin else { return }
            targetTransport = serverTransport
            targetPermitProvider = { [weak self] in
                guard let self,
                      self.accountEpoch == expectedEpoch,
                      self.boundScope == scope,
                      self.pcContainer == nil,
                      self.allowedOrigin == origin else { return nil }
                return self.serverPermit
            }
        } else {
            targetTransport = pcService
            targetPermitProvider = { [weak self] in
                guard let self, self.accountEpoch == expectedEpoch, self.boundScope == scope else { return nil }
                return try? self.pcService.permit(for: scope)
            }
        }
        let targetName = isServerMode ? "서버" : "PC"
        let uploader = SegmentUploader(
            clipURL: clip.url,
            meetingDate: clip.date,
            sampleRate: clip.rate,
            sidecar: sidecar,
            transport: targetTransport,
            permitProvider: targetPermitProvider,
            activeWriter: activeWriter,
            finalized: finalized,
            isPartial: clip.partial,
            onStatus: { [weak self] status in
                DispatchQueue.main.async {
                    guard let self, self.accountEpoch == expectedEpoch else { return }
                    let message: String
                    let stateName: String
                    switch status {
                    case .idle:
                        message = ""
                        stateName = "idle"
                    case .uploading(let seconds):
                        message = "\(targetName)에 올리는 중 · \(Self.formatDuration(seconds))까지 \(targetName)에 있습니다."
                        stateName = "uploading"
                    case .retrying(_, let raw):
                        message = isServerMode ? "서버에 닿지 않아 iPhone에 모으고 있습니다. 녹음은 계속됩니다." : raw
                        stateName = "retrying"
                    case .loginRequired:
                        if isServerMode,
                           self.signInPrompt.expired(isRecording: self.microphone != nil, askedByUser: false) {
                            self.offerSignIn()
                        }
                        message = isServerMode
                            ? (self.microphone != nil
                                ? "로그인이 만료돼 올리기를 잠시 멈췄습니다. 녹음은 계속됩니다. 녹음을 마치면 다시 로그인할 수 있습니다."
                                : "로그인이 만료돼 올리기를 잠시 멈췄습니다. 다시 로그인하면 이어서 올립니다.")
                            : "PC에 닿지 않아 iPhone에 모으고 있습니다. 녹음은 계속됩니다."
                        stateName = isServerMode ? "login" : "retrying"
                    case .finishing(let remaining):
                        message = "남은 \(Self.formatDuration(remaining))을 \(targetName)에 올리고 있습니다."
                        stateName = "finishing"
                    case .completed:
                        message = "\(targetName)에 저장함 (녹취록은 아직 만들지 않음)"
                        stateName = "completed"
                        self.resumeUploaders.removeValue(forKey: recKey)
                        if self.resumeUploaders.isEmpty {
                            self.endUploadBackgroundTask()
                        }
                    case .blocked(_, let raw):
                        message = isServerMode ? "서버로 올리지 못했습니다. 녹음은 이 iPhone에 남아 있습니다." : raw
                        stateName = "blocked"
                        self.resumeUploaders.removeValue(forKey: recKey)
                        if self.resumeUploaders.isEmpty {
                            self.endUploadBackgroundTask()
                        }
                    case .discarded:
                        message = "취소한 녹음을 휴지통으로 옮겼습니다. 30일 안에 복원할 수 있습니다."
                        stateName = "completed"
                        self.resumeUploaders.removeValue(forKey: recKey)
                        if self.resumeUploaders.isEmpty {
                            self.endUploadBackgroundTask()
                        }
                    case .discardRefused:
                        message = "녹음을 취소할 권한이 없어 마치고 저장했습니다. 회의록은 만들지 않았습니다."
                        stateName = "completed"
                        self.resumeUploaders.removeValue(forKey: recKey)
                        if self.resumeUploaders.isEmpty {
                            self.endUploadBackgroundTask()
                        }
                    case .handedOver:
                        message = ""
                        stateName = "completed"
                        self.resumeUploaders.removeValue(forKey: recKey)
                        if self.resumeUploaders.isEmpty {
                            self.endUploadBackgroundTask()
                        }
                    case .legacyPC:
                        message = isServerMode
                            ? "이 서버는 녹음 중 올리기를 지원하지 않아 이 iPhone에 저장합니다."
                            : "이 PC는 녹음 중 올리기를 지원하지 않아 마친 뒤 보관함에서 올립니다."
                        stateName = "legacy"
                        self.resumeUploaders.removeValue(forKey: recKey)
                        if self.resumeUploaders.isEmpty {
                            self.endUploadBackgroundTask()
                        }
                    }
                    if activeWriter != nil || self.segmentUploader == nil {
                        self.segmentStatusText = message
                    }
                    if isServerMode, let origin = targetOrigin {
                        self.dispatchNativeEvent(
                            event: "segmentUploadState",
                            payload: ["state": stateName, "message": message, "recordingKey": recKey],
                            expectedEpoch: expectedEpoch,
                            expectedOrigin: origin
                        )
                    } else {
                        self.refreshPageText()
                    }
                }
            },
            onComplete: { [weak self] completedURL, partial in
                DispatchQueue.main.async {
                    guard let self, self.accountEpoch == expectedEpoch, self.boundScope == scope else { return }
                    guard let finishedClip = Clip(completedURL), !finishedClip.sent else { return }
                    let targetExt = partial ? "recovered" : "done"
                    let targetURL = completedURL.deletingPathExtension().appendingPathExtension(targetExt)
                    UploadSidecar.relocate(from: completedURL, to: targetURL)
                    try? finishedClip.move(to: targetExt)
                    self.refreshPageText()
                }
            }
        )
        if activeWriter != nil {
            segmentUploader = uploader
        } else {
            resumeUploaders[recKey] = uploader
        }
        uploader.start()
    }

    private func resumePendingSegmentUploads(in vault: Vault, scope: String, expectedEpoch: Int) {
        guard autoSegmentUploadEnabled, let clips = try? vault.clips() else { return }
        let expectedPCID: String
        let isServerMode: Bool
        if case .personalPC = pcService.explicitMode, let trust = pcService.independentTrust {
            expectedPCID = trust.pcID
            isServerMode = false
        } else if pcContainer == nil,
                  let origin = allowedOrigin,
                  serverSegmentTransport != nil,
                  serverPermit?.isValid == true {
            expectedPCID = ServerSegmentTransport.pcID(for: origin)
            isServerMode = true
        } else {
            return
        }
        let activeKey = microphone?.activeClipURL?.resolvingSymlinksInPath().standardizedFileURL
        for clip in clips where !clip.sent {
            guard clip.url.resolvingSymlinksInPath().standardizedFileURL != activeKey else { continue }
            guard let sidecar = UploadSidecar.load(for: clip.url),
                  !sidecar.stopped,
                  sidecar.blockedReason == nil,
                  sidecar.pcID == expectedPCID,
                  sidecar.accountScope == scope else { continue }
            startOrResumeSegmentUploader(
                for: clip,
                sidecar: sidecar,
                activeWriter: nil,
                finalized: true,
                scope: scope,
                expectedEpoch: expectedEpoch,
                isServerMode: isServerMode
            )
        }
    }

    private func openSystemSettings() {
        guard let url = URL(string: UIApplication.openSettingsURLString) else { return }
        UIApplication.shared.open(url)
    }

    private func requestScan() {
        resetAccountState()
        let epoch = accountEpoch
        pcPage("카메라 권한을 확인하고 있습니다.")
        leaveButton()
        AVCaptureDevice.requestAccess(for: .video) { [weak self] allowed in
            DispatchQueue.main.async {
                guard let self, self.accountEpoch == epoch, self.pcContainer != nil else { return }
                guard allowed else {
                    self.pcPage("카메라 권한이 꺼져 있어 QR 코드를 읽지 못합니다. 설정에서 카메라를 켠 뒤 다시 시도하세요.")
                    self.pcButton("설정 열기") { $0.openSystemSettings() }
                    self.pcButton("PC의 QR 코드 스캔") { $0.requestScan() }
                    self.leaveButton()
                    return
                }
                self.openScanner()
            }
        }
    }

    private func openScanner() {
        let session = AVCaptureSession()
        let output = AVCaptureMetadataOutput()
        guard let camera = AVCaptureDevice.default(for: .video), let input = try? AVCaptureDeviceInput(device: camera),
              session.canAddInput(input), session.canAddOutput(output) else {
            showPersonalPCStart("카메라를 열 수 없습니다.", paired: false)
            return
        }
        session.addInput(input)
        session.addOutput(output)
        guard output.availableMetadataObjectTypes.contains(.qr) else {
            showPersonalPCStart("QR 코드를 읽을 수 없습니다.", paired: false)
            return
        }
        output.setMetadataObjectsDelegate(self, queue: .main)
        output.metadataObjectTypes = [.qr]
        scanSession = session
        scanOutput = output
        pcPage("본인 PC의 QR 코드를 화면 가운데에 맞추세요.")
        let preview = ScanPreviewView(session: session)
        preview.heightAnchor.constraint(equalTo: preview.widthAnchor).isActive = true
        pcStack?.addArrangedSubview(preview)
        pcButton("취소") { $0.showPersonalPC() }
        cameraQueue.async { session.startRunning() }
    }

    private func stopScanning() {
        scanOutput = nil
        if let session = scanSession { cameraQueue.async { session.stopRunning() } }
        scanSession = nil
    }

    func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput objects: [AVMetadataObject], from connection: AVCaptureConnection) {
        guard output === scanOutput,
              let raw = (objects.first as? AVMetadataMachineReadableCodeObject)?.stringValue else { return }
        stopScanning()
        pair(with: raw)
    }

    private func pair(with code: String) {
        resetAccountState()
        let epoch = accountEpoch
        pcPage("PC를 확인하고 있습니다.")
        leaveButton()
        DispatchQueue.global(qos: .userInitiated).async { [weak self, pcService] in
            let result = Result { try pcService.pairPersonalPC(code) }
            DispatchQueue.main.async {
                guard let self, self.accountEpoch == epoch, self.pcContainer != nil else { return }
                switch result {
                case .success:
                    self.connectPersonalPC()
                case .failure(let error):
                    self.showPersonalPCStart(PersonalPCGuide.pairingFailure(error), paired: false)
                }
            }
        }
    }
}

private final class ScanPreviewView: UIView {
    private let preview: AVCaptureVideoPreviewLayer

    init(session: AVCaptureSession) {
        preview = AVCaptureVideoPreviewLayer(session: session)
        preview.videoGravity = .resizeAspectFill
        super.init(frame: .zero)
        clipsToBounds = true
        layer.addSublayer(preview)
    }

    required init?(coder: NSCoder) { fatalError() }

    override func layoutSubviews() {
        super.layoutSubviews()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        preview.frame = bounds
        CATransaction.commit()
    }
}
