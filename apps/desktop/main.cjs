const { app, BrowserWindow, dialog, ipcMain, Menu, Tray, nativeImage, systemPreferences } = require('electron')
const { spawn } = require('node:child_process')
const { randomBytes } = require('node:crypto')
const os = require('node:os')
const path = require('node:path')
const fs = require('node:fs')
const {
  createMenuBarTray,
  deleteSecret,
  desktopPlatform,
  loadOrCreateSecret,
  resolveProfile,
  serverCommand,
  systemAudioSupported
} = require('./macos.cjs')
const {
  createServerLogger,
  ensureWritableMeetingsDir,
  getSessionPartition,
  isAllowedDownload,
  isAllowedEnterpriseNavigationUrl,
  isAllowedEnterpriseRequestHeaders,
  isAllowedEnterpriseRequestUrl,
  isAllowedNavigationUrl,
  isAllowedRequestUrl,
  isCheckedLogoutRequest,
  isLogoutUrl,
  loadModeConfig,
  planDataDirChange,
  resolveMeetingsDir,
  saveDataDir
} = require('./mode-config.cjs')

const root = __dirname
const platform = process.platform === 'darwin' && app.isPackaged ? 'darwin' : desktopPlatform(process.env)
const isMac = platform === 'darwin'
// Electron captures system audio with a CoreAudio tap on macOS 14.2+; loopback works on Windows.
const systemAudioEnabled = systemAudioSupported(platform, process.getSystemVersion?.())
const profile = resolveProfile(platform, process.env, os.homedir())
fs.mkdirSync(path.join(profile, 'window'), { recursive: true, mode: 0o700 })
app.setPath('userData', path.join(profile, 'window'))
if (!isMac) {
  // Windows names a notification after the Start menu shortcut with this ID.
  app.setAppUserModelId?.('RealMinute.Preview.Desktop')
  app.setToastActivatorCLSID?.('{DF0CFFF6-3ABF-47B5-8AA9-01CE75C7DCB5}')
}
let child, window, timer, tray, closeMacWindow
let askedToOpen = false
let deletingOnClose = false
let quitting = false
let failing = false

const DEFAULT_FAIL_MESSAGE = '회의 화면을 열 수 없습니다. 실행 중인 창을 닫고 다시 시작하세요. 문제가 계속되면 설치 파일을 다시 실행하세요.'
const ACCOUNTS_FAIL_MESSAGE = '로그인 계정 정보를 읽지 못해 시작하지 않았습니다. 회의 파일은 지우지 않았습니다. 백업에서 저장 폴더의 recordings 안 _auth, _access 폴더를 되돌리거나 운영자에게 알려 주세요.'
const ENTERPRISE_FAIL_MESSAGE = '기업 서버에 연결할 수 없습니다. 서버 주소와 네트워크 상태를 확인하고 다시 시작하세요.'
const KEYCHAIN_FAIL_MESSAGE = 'macOS 키체인에 앱 비밀키를 저장하지 못해 시작하지 않았습니다. 키체인 접근 권한을 확인하고 다시 시작하세요. 회의 파일은 지우지 않았습니다.'
const KEYCHAIN_DELETE_FAIL_MESSAGE = '공용 PC의 키체인에서 이전 시작 키를 지우지 못해 앱을 열지 않았습니다. 키체인 잠금을 풀고 다시 시작하세요. 계속되면 운영자에게 알려 주세요.'

// Opening a missing database by name alone would create it at version 1 without stores, and the web app would never add them.
const UNSENT_PROBE = `(async () => {
  if (!(await indexedDB.databases()).some(db => db.name === 'enp-minute-outbox')) return false
  return new Promise((resolve, reject) => {
    const open = indexedDB.open('enp-minute-outbox')
    open.onerror = () => reject(open.error)
    open.onsuccess = () => {
      const transaction = open.result.transaction(['jobs', 'chunks'], 'readonly')
      const jobs = transaction.objectStore('jobs').count()
      const chunks = transaction.objectStore('chunks').count()
      transaction.oncomplete = () => { open.result.close(); resolve(jobs.result + chunks.result > 0) }
      transaction.onabort = () => { open.result.close(); reject(transaction.error) }
    }
  })
})()`
const UNSENT_PROBE_TIMEOUT_MS = 3000

const SHARED_CLOSE_WARNINGS = {
  unsent: {
    message: '보내지 못한 녹음이 있습니다. 닫을까요?',
    detail: '녹음은 이 PC에 남습니다. 녹음한 계정으로 다시 열면 올립니다. 창을 닫으면 로그인 세션은 삭제되고, 보내지 못한 메모는 녹음에 적은 것까지 사라집니다.'
  },
  unknown: {
    message: '보내지 못한 녹음이 있는지 확인하지 못했습니다. 닫을까요?',
    detail: '저장된 녹음이 있으면 이 PC에 남습니다. 녹음한 계정으로 다시 열면 올립니다. 창을 닫으면 로그인 세션은 삭제되고, 보내지 못한 메모는 녹음에 적은 것까지 사라집니다.'
  }
}

const CLOSE_STATE_PROBE = 'window.realminuteCloseState?.()'
const BLOCKED_CLOSE_MESSAGES = {
  recording: {
    message: '녹음 중에는 닫을 수 없습니다.',
    detail: '녹음을 마친 뒤 다시 닫으세요.'
  },
  unstored: {
    message: '이 PC에 저장하지 못한 녹음이 있어 닫을 수 없습니다.',
    detail: '지금 닫으면 그 부분이 사라집니다. 저장 공간과 서버 연결을 확인하고, 저장하거나 보낸 뒤 다시 닫으세요.'
  },
  unknown: {
    message: '창을 닫지 못했습니다.',
    detail: '녹음을 마치고 저장이나 보내기가 끝난 뒤 다시 닫으세요.'
  }
}

const STORAGES_EXCEPT_UNSENT_RECORDINGS = ['cookies', 'filesystem', 'localstorage', 'shadercache', 'websql']
const STORAGES_EXCEPT_RECORDINGS_AND_PAGE_TEXT = STORAGES_EXCEPT_UNSENT_RECORDINGS.filter(kind => kind !== 'localstorage')
const KEEP_ACCOUNT_TEXT = 'window.realminuteKeepAccountText?.()'

const DELETE_TIMEOUT_MS = 10000
const LOGOUT_DELETE_FAIL_MESSAGE = '로그아웃했지만 이 PC의 로그인 세션과 임시 저장소를 지우지 못했습니다. 다른 사람이 쓰기 전에 RealMinute를 닫으세요.'
const CLOSE_DELETE_FAIL_MESSAGE = '공용 PC의 로그인 세션과 임시 저장소를 지우지 못했습니다. RealMinute를 다시 열어 로그인이 남아 있으면 로그아웃하고 관리자에게 알리세요.'

const sharedSignInMarker = path.join(profile, 'shared-sign-in-open')

const LOGIN_ARGS = ['--login-start']

function relaunch () {
  app.relaunch({ args: process.argv.slice(1).filter(arg => !LOGIN_ARGS.includes(arg)) })
  app.quit()
}

function syncAutoStart(on) {
  if (!on) app.setLoginItemSettings?.({ openAtLogin: false, args: LOGIN_ARGS })
  // Writing an existing entry again would turn back on one the user disabled in Task Manager.
  else if (!app.getLoginItemSettings?.({ args: LOGIN_ARGS }).openAtLogin) app.setLoginItemSettings?.({ openAtLogin: true, args: LOGIN_ARGS })
}

function reveal() {
  if (!window || window.isDestroyed()) return
  if (window.isMinimized()) window.restore()
  if (tray) window.show()
  window.focus()
}

function destroyTray() {
  if (!tray) return
  try { tray.destroy() } catch {}
  tray = null
}

function addTray(turnServerOff) {
  try {
    tray = isMac
      ? createMenuBarTray({ Tray, Menu, nativeImage }, {
        tooltip: 'RealMinute 서버 실행 중', onOpen: reveal, onServerOff: turnServerOff
      })
      : new Tray(path.join(path.dirname(process.execPath), 'realminute.ico'))
  } catch {
    return false
  }
  if (!isMac) {
    tray.setToolTip('RealMinute 서버 실행 중')
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: '열기', click: reveal },
      { label: '부팅 시 시작 (개발중)', enabled: false },
      { label: '서버 끄기', click: turnServerOff }
    ]))
    tray.on('click', reveal)
  }
  return true
}

async function deleteSessionData(session, failMessage, excludeOrigins) {
  const storages = excludeOrigins ? STORAGES_EXCEPT_RECORDINGS_AND_PAGE_TEXT : STORAGES_EXCEPT_UNSENT_RECORDINGS
  let timeout
  try {
    await Promise.race([
      Promise.all([
        session.clearStorageData({ storages }),
        session.clearCache(),
        excludeOrigins && session.clearData({ dataTypes: ['localStorage'], excludeOrigins })
      ]),
      new Promise((_resolve, reject) => { timeout = setTimeout(reject, DELETE_TIMEOUT_MS) })
    ])
    return true
  } catch {
    dialog.showErrorBox('RealMinute', failMessage)
  } finally {
    clearTimeout(timeout)
  }
}

function blockedRedirectMessage(url) {
  return `허용 목록에 없는 주소(${new URL(url).origin})로 이동할 수 없어 로그인 화면을 열지 못했습니다. 설치 파일을 다시 실행해 로그인 제공자 주소를 확인하세요.`
}

function portUnavailableMessage(port) {
  return `다른 프로그램이 RealMinute가 쓰는 연결 번호(포트 ${port})를 이미 쓰고 있어 열 수 없습니다. 그 프로그램을 닫거나 컴퓨터를 다시 시작한 뒤 RealMinute를 다시 여세요. 저장해 둔 내용은 지워지지 않았습니다.`
}

function fail(message = DEFAULT_FAIL_MESSAGE) {
  if (quitting) return
  destroyTray()
  dialog.showErrorBox('RealMinute', message)
  failing = true
  app.quit()
}

function open(origin, options) {
  const { mode, partition, secret = null, sharedPcAccount = false, loginOrigins = [], dataDir, remoteAccess = false } = options
  const isEnterprise = mode === 'enterprise-connect'
  const clearSharedOnExit = sharedPcAccount
  window = new BrowserWindow({
    width: 1240, height: 840, minWidth: 820, minHeight: 600, show: false,
    webPreferences: {
      sandbox: true, contextIsolation: true, nodeIntegration: false, devTools: false, partition,
      ...(isEnterprise ? {} : { preload: path.join(root, 'preload.cjs') })
    }
  })
  Menu.setApplicationMenu(null)
  const contents = window.webContents
  const session = contents.session
  const local = url => isAllowedNavigationUrl(url, origin)
  const allowedNav = url => isEnterprise ? isAllowedEnterpriseNavigationUrl(url, origin, loginOrigins) : local(url)
  let captureGeneration = 0
  let captureHidden = false
  const releaseCapture = () => {
    captureGeneration++
    if (contents.isDestroyed?.()) return
    if (isMac && isEnterprise) void probePage('window.realminuteReleaseCapture?.()', contents.mainFrame)
    else contents.send?.('realminute:release-capture')
  }
  let logoutInFlight = false
  let accountTextProbe
  let clearingForLogout = false
  let failed = false
  let checkingClose = false
  let closeApproved = false
  let unsentCloseApproved = false
  let closeConfirmed = false
  let closeGeneration = 0
  function invalidateCloseCheck() {
    if (!isMac || !clearSharedOnExit) return
    closeGeneration++
    closeApproved = false
    unsentCloseApproved = false
    closeConfirmed = false
  }
  let meetingPageSeen = false
  let rendererGone = false
  let turningOff = false
  let systemAudioStatus = null
  const failEnterprise = message => {
    if (failed) return
    failed = true
    fail(message)
  }
  const loadEnterpriseHome = () => window.loadURL(origin + '/').catch(error => {
    // A page that leaves by itself cancels this load, sometimes reported by number only.
    if (error?.code !== 'ERR_ABORTED' && error?.errno !== -3) failEnterprise(ENTERPRISE_FAIL_MESSAGE)
  })

  async function finishEnterpriseLogout(navigationFailed = false) {
    if (clearingForLogout) return
    clearingForLogout = true
    logoutInFlight = false
    releaseCapture()
    const pending = accountTextProbe
    accountTextProbe = null
    const excludeOrigins = await pending === true ? [origin] : navigationFailed ? [] : null
    deleteSessionData(session, LOGOUT_DELETE_FAIL_MESSAGE, excludeOrigins).finally(() => {
      clearingForLogout = false
      if (quitting || !window || window.isDestroyed?.()) return
      loadEnterpriseHome()
    })
  }

  contents.on('did-navigate', (_event, url) => { meetingPageSeen ||= local(url) })
  contents.on('did-navigate', invalidateCloseCheck)
  contents.on('render-process-gone', () => { rendererGone = true })
  contents.setWindowOpenHandler(() => ({ action: 'deny' }))
  contents.on('will-navigate', (event, url) => {
    if (!allowedNav(url)) event.preventDefault()
  })
  contents.on('will-redirect', (event, url, _isInPlace, isMainFrame) => {
    if (isEnterprise && logoutInFlight && !isLogoutUrl(url, origin)) {
      event.preventDefault()
      finishEnterpriseLogout()
      return
    }
    if (allowedNav(url)) return
    event.preventDefault()
    if (isEnterprise && isMainFrame !== false) failEnterprise(blockedRedirectMessage(url))
  })
  contents.on('will-prevent-unload', event => {
    if (unsentCloseApproved || !local(contents.getURL())) {
      invalidateCloseCheck()
      return event.preventDefault()
    }
    if (!closeConfirmed) return
    closeConfirmed = false
    closeBlockedWindow().catch(() => {})
  })
  if (isEnterprise) {
    contents.on('will-attach-webview', event => event.preventDefault())
    session.on('will-download', (event, item) => {
      if (!isAllowedDownload(item.getURLChain(), origin, contents.getURL())) event.preventDefault()
    })
    session.webRequest.onBeforeRequest(async (details, done) => {
      if (contents.isDestroyed()) return done({ cancel: true })
      if (isCheckedLogoutRequest(details, origin, contents.getURL())) {
        invalidateCloseCheck()
        logoutInFlight = true
        accountTextProbe = probePage(KEEP_ACCOUNT_TEXT, contents.mainFrame)
        await accountTextProbe
        if (contents.isDestroyed()) return done({ cancel: true })
      }
      done({ cancel: !isAllowedEnterpriseRequestUrl(details, origin, contents.getURL(), loginOrigins) })
    })
    session.webRequest.onBeforeSendHeaders((details, done) => {
      if (contents.isDestroyed()) return done({ cancel: true })
      done({ cancel: !isAllowedEnterpriseRequestHeaders(details, origin, contents.getURL()) })
    })
    session.webRequest.onCompleted(details => {
      if (details.resourceType !== 'mainFrame' || !logoutInFlight) return
      if (!isLogoutUrl(details.url, origin)) return
      if (details.statusCode >= 500) return finishEnterpriseLogout(true)
      if (details.statusCode >= 400) {
        logoutInFlight = false
        accountTextProbe = null
        return
      }
      if (details.statusCode >= 200 && details.statusCode < 300) {
        finishEnterpriseLogout()
      }
    })
    session.webRequest.onErrorOccurred?.(details => {
      // With a service worker, a followed sign-out redirect is reported as aborted while the next hop still loads.
      if (details.statusCode >= 300 && details.statusCode < 400) return
      if (details.resourceType === 'mainFrame' && isLogoutUrl(details.url, origin) && !clearingForLogout) {
        logoutInFlight = false
      }
    })
  } else {
    if (isMac) contents.on('did-navigate', (_event, url, status) => {
      if (url === origin + '/login' && status === 200) logoutInFlight = false
    })
    session.webRequest.onBeforeRequest((details, done) => {
      if (details.resourceType === 'mainFrame' && isLogoutUrl(details.url, origin)) {
        invalidateCloseCheck()
        logoutInFlight = true
        releaseCapture()
      }
      done({ cancel: !isAllowedRequestUrl(details.url, origin) })
    })
    session.webRequest.onCompleted?.(details => {
      if (details.resourceType === 'mainFrame' && isLogoutUrl(details.url, origin) && details.statusCode >= 400) {
        logoutInFlight = false
      }
    })
    session.webRequest.onErrorOccurred?.(details => {
      if (details.resourceType === 'mainFrame' && isLogoutUrl(details.url, origin)) logoutInFlight = false
    })
    systemAudioStatus = event => {
      event.returnValue = event.senderFrame && local(event.senderFrame.url)
        ? { supported: systemAudioEnabled, mac: isMac }
        : { supported: false, mac: false }
    }
    ipcMain?.on('realminute:system-audio-status', systemAudioStatus)
    contents.ipc?.handle('realminute:choose-data-dir', event => local(event.senderFrame.url)
      ? chooseDataDir(dataDir)
      : { ok: false, error: '이 화면에서는 저장 위치를 바꿀 수 없습니다.' })
    contents.ipc?.handle('realminute:restart', event => {
      if (!local(event.senderFrame.url)) return { ok: false }
      relaunch()
      return { ok: true }
    })
    contents.ipc?.handle('realminute:choose-wiki-dir', async event => {
      if (!local(event.senderFrame.url)) return { ok: false, error: '이 화면에서는 위키 폴더를 고를 수 없습니다.' }
      const picked = await dialog.showOpenDialog(window, { title: '위키 폴더', properties: ['openDirectory', 'createDirectory'] })
      return { ok: true, dir: picked.canceled ? '' : picked.filePaths[0] || '' }
    })
    contents.ipc?.handle('realminute:choose-source-dir', async event => {
      if (!local(event.senderFrame.url)) return { ok: false, error: '이 화면에서는 자료 폴더를 고를 수 없습니다.' }
      const picked = await dialog.showOpenDialog(window, { title: '자료 폴더', properties: ['openDirectory'] })
      return { ok: true, dir: picked.canceled ? '' : picked.filePaths[0] || '' }
    })
    contents.ipc?.handle('realminute:choose-model-file', async event => {
      if (!local(event.senderFrame.url)) return { ok: false, error: '이 화면에서는 모델 파일을 고를 수 없습니다.' }
      const picked = await dialog.showOpenDialog(window, {
        title: '뜻 검색 모델 파일', properties: ['openFile'], filters: [{ name: 'GGUF 모델', extensions: ['gguf'] }]
      })
      return { ok: true, file: picked.canceled ? '' : picked.filePaths[0] || '' }
    })
  }
  let askingToShare = false
  const canShare = () => systemAudioEnabled && !logoutInFlight && !clearingForLogout && !quitting &&
    (!isMac || (!turningOff && !app.isHidden?.() && (window.isVisible?.() ?? !captureHidden)))
  async function askToShare() {
    const generation = captureGeneration
    askingToShare = true
    try {
      const { response } = await dialog.showMessageBox(window, {
        type: 'warning', buttons: ['취소', isMac ? '시스템 소리 공유' : '화면과 소리 공유'], defaultId: 0, cancelId: 0,
        message: isMac ? '이 Mac의 시스템 소리를 녹음할까요?' : '이 PC의 화면과 소리를 공유할까요?',
        detail: isMac
          ? `요청한 곳: ${origin}\n녹음에는 이 Mac에서 나는 모든 소리를 씁니다. 화면 영상은 저장하지 않습니다. 직접 녹음을 시작한 것이 아니면 취소하세요.`
          : `요청한 곳: ${origin}\n녹음에는 이 PC에서 나는 모든 소리를 씁니다. 공유하면 이 페이지가 다른 창을 포함한 전체 화면 내용도 받을 수 있습니다. 직접 녹음을 시작한 것이 아니면 취소하세요.`
      })
      return response === 1 && (!isMac || (generation === captureGeneration && canShare())) &&
        !contents.isDestroyed?.() && local(contents.getURL())
    } catch {
      return false
    } finally {
      askingToShare = false
    }
  }
  // The app's own frame stands in for the video the API requires; only the sound is wanted.
  session.setDisplayMediaRequestHandler?.(({ frame, audioRequested }, done) => {
    done(canShare() &&
      frame && local(frame.url) && audioRequested ? { video: frame, audio: 'loopback' } : null)
  })
  session.setPermissionCheckHandler((wc, permission, requestingOrigin, details) => {
    if (wc !== contents || (isEnterprise && !local(wc.getURL()))) return false
    if (requestingOrigin !== origin && requestingOrigin !== origin + '/') return false
    return ['notifications', 'clipboard-sanitized-write'].includes(permission) ||
      (permission === 'media' && details.mediaType === 'audio')
  })
  session.setPermissionRequestHandler((wc, permission, done, details) => {
    const own = wc === contents && local(wc.getURL()) && local(details?.requestingUrl)
    if (own && (permission === 'display-capture' || permission === 'media')) invalidateCloseCheck()
    // Legacy getUserMedia desktop capture skips the display media handler, so consent has to be asked here.
    if (permission === 'display-capture') {
      if (!own || askingToShare || !canShare()) return done(false)
      askToShare().then(done)
      return
    }
    const microphone = permission === 'media' &&
      details.mediaTypes?.length === 1 && details.mediaTypes[0] === 'audio'
    done(own && (['notifications', 'clipboard-sanitized-write'].includes(permission) || microphone))
  })
  contents.on('render-process-gone', () => isEnterprise ? failEnterprise(ENTERPRISE_FAIL_MESSAGE) : fail())
  if (isEnterprise) {
    contents.on('did-fail-load', (_event, errorCode, _errorDescription, validatedURL, isMainFrame) => {
      if (!isMainFrame || errorCode === -3) return
      if (isLogoutUrl(validatedURL, origin)) return finishEnterpriseLogout(true)
      failEnterprise(ENTERPRISE_FAIL_MESSAGE)
    })
  }
  // contents.executeJavaScript waits for a loading page, so it can land in the next one. A frame runs it now.
  async function probePage(code, target = contents) {
    if (!local(contents.getURL())) return
    let timeout
    try {
      return await Promise.race([
        target.executeJavaScript(code),
        new Promise(resolve => { timeout = setTimeout(resolve, UNSENT_PROBE_TIMEOUT_MS) })
      ])
    } catch {
    } finally {
      clearTimeout(timeout)
    }
  }
  async function findUnsent() {
    const found = await probePage(UNSENT_PROBE)
    if (found === false) return 'none'
    return found === true ? 'unsent' : 'unknown'
  }
  async function closeBlockedWindow() {
    const generation = closeGeneration
    const state = await probePage(CLOSE_STATE_PROBE)
    if (window.isDestroyed() || generation !== closeGeneration) return
    if (state === 'free') {
      closeApproved = true
      unsentCloseApproved = true
      window.close()
      return
    }
    const warning = isMac && state === 'recording'
      ? { message: '녹음을 마치는 중입니다.', detail: '저장이 끝나면 다시 닫으세요.' }
      : BLOCKED_CLOSE_MESSAGES[state] ?? BLOCKED_CLOSE_MESSAGES.unknown
    dialog.showMessageBoxSync(window, { type: 'warning', buttons: ['계속 사용'], ...warning })
  }
  function confirmClose({ type = 'question', confirm = '종료', message, detail }) {
    return dialog.showMessageBoxSync(window, {
      type, buttons: ['계속 사용', confirm], defaultId: 0, cancelId: 0, message, detail
    }) === 1
  }
  async function closeSharedWindow() {
    invalidateCloseCheck()
    const generation = closeGeneration
    const unsent = await findUnsent()
    if (window.isDestroyed() || generation !== closeGeneration) return
    const warning = SHARED_CLOSE_WARNINGS[unsent]
    const confirmed = confirmClose(warning
      ? { type: 'warning', ...warning }
      : { message: '회의 녹음과 저장이 끝났나요?', detail: '공용 PC에서는 창을 닫으면 로그인 세션과 임시 저장소가 삭제됩니다. 보내지 못한 메모도 사라집니다.' })
    if (!confirmed) return
    closeApproved = true
    closeConfirmed = isMac
    unsentCloseApproved = !isMac && Boolean(warning)
    window.close()
  }
  function turnServerOff() {
    if (!window || window.isDestroyed()) return
    reveal()
    const confirmed = confirmClose({
      confirm: '서버 끄기', message: '서버를 끌까요?',
      detail: `다른 기기의 접속과 녹음도 끊깁니다. 자동 시작 설정은 그대로라 다음 ${isMac ? 'Mac' : 'Windows'} 로그인 때 다시 켜질 수 있습니다.`
    })
    if (!confirmed) return
    if (isMac) releaseCapture()
    turningOff = true
    window.close()
  }
  const keepRunning = (remoteAccess || isMac) && !clearSharedOnExit && addTray(turnServerOff)
  if (!isMac) syncAutoStart(keepRunning)
  if (keepRunning) {
    contents.setBackgroundThrottling(false)
  }
  function hideCapture() {
    captureHidden = true
    releaseCapture()
  }
  if (isMac) {
    const hideId = systemPreferences?.subscribeLocalNotification('NSApplicationWillHideNotification', releaseCapture)
    window.once('closed', () => systemPreferences?.unsubscribeLocalNotification(hideId))
    window.on('hide', hideCapture)
    window.on('show', () => { captureHidden = false })
    closeMacWindow = () => {
      invalidateCloseCheck()
      releaseCapture()
      if (!meetingPageSeen || rendererGone) return false
      if (!turningOff) {
        turningOff = true
        setImmediate(() => { if (!window.isDestroyed()) window.close() })
      }
      return true
    }
  }
  window.on('close', event => {
    const failedWithNothingToKeep = failing && (!meetingPageSeen || rendererGone)
    if (quitting || failedWithNothingToKeep) return
    if (turningOff) {
      turningOff = false
      closeConfirmed = true
      return
    }
    if (closeApproved) {
      if (isMac) releaseCapture()
      closeApproved = false
      return
    }
    if (keepRunning && !failing) {
      event.preventDefault()
      const generation = captureGeneration
      window.hide()
      if (isMac && generation === captureGeneration) hideCapture()
      return
    }
    if (!clearSharedOnExit) {
      closeConfirmed = confirmClose({
        message: '회의 녹음과 저장이 끝났나요?',
        detail: isEnterprise
          ? '아직 보내지 않은 녹음은 이 PC에 남고, 녹음한 계정으로 다시 열면 올립니다. 저장하지 못한 메모와 편집 내용은 사라질 수 있습니다.'
          : '아직 보내지 않은 녹음은 이 PC에 남고, 다시 열면 이어서 올립니다. 저장하지 못한 메모와 편집 내용은 사라질 수 있습니다.'
      })
      if (!closeConfirmed) event.preventDefault()
      else if (isMac) releaseCapture()
      return
    }
    event.preventDefault()
    if (checkingClose) return
    checkingClose = true
    closeSharedWindow().catch(() => {}).finally(() => { checkingClose = false })
  })
  window.on('closed', () => {
    releaseCapture()
    if (systemAudioStatus) ipcMain?.removeListener?.('realminute:system-audio-status', systemAudioStatus)
    destroyTray()
    if (!clearSharedOnExit) {
      app.quit()
      return
    }
    deletingOnClose = true
    deleteSessionData(session, CLOSE_DELETE_FAIL_MESSAGE).then(cleared => {
      if (cleared) fs.rmSync(sharedSignInMarker, { force: true })
    }).finally(() => {
      deletingOnClose = false
      app.quit()
    })
  })
  window.once('ready-to-show', () => {
    if (!keepRunning || askedToOpen || !process.argv.includes(LOGIN_ARGS[0])) window.show()
  })
  if (isEnterprise) {
    if (clearSharedOnExit) {
      const leftOver = fs.existsSync(sharedSignInMarker)
      fs.writeFileSync(sharedSignInMarker, '')
      if (leftOver) deleteSessionData(session, CLOSE_DELETE_FAIL_MESSAGE).then(loadEnterpriseHome)
      else loadEnterpriseHome()
    } else loadEnterpriseHome()
    return
  }
  const loadLocalHome = () => window.loadURL(origin + '/launch', { extraHeaders: 'X-App-Start: ' + secret + '\r\n' }).catch(() => fail())
  if (clearSharedOnExit) deleteSessionData(session, CLOSE_DELETE_FAIL_MESSAGE).then(loadLocalHome)
  else loadLocalHome()
}

async function chooseDataDir(currentDataDir) {
  const picked = await dialog.showOpenDialog(window, {
    title: '회의를 저장할 폴더', properties: ['openDirectory', 'createDirectory']
  })
  if (picked.canceled || !picked.filePaths[0]) return { ok: true, changed: false }
  const plan = planDataDirChange(profile, currentDataDir, picked.filePaths[0], { appDir: root })
  if (!plan.ok || !plan.changed) return plan
  const confirmed = dialog.showMessageBoxSync(window, {
    type: 'question', buttons: ['취소', '바꾸고 다시 시작'], defaultId: 0, cancelId: 0,
    message: '저장 위치를 바꾸고 RealMinute를 다시 시작할까요?',
    detail: `새 위치: ${plan.dir}\n지금 폴더의 파일은 그대로 두고 옮기지 않습니다. 설정은 지금 것을 이어 쓰고, 새 위치에 있던 설정 파일은 백업으로 남깁니다.`
  }) === 1
  if (!confirmed) return { ok: true, changed: false }
  try {
    saveDataDir(profile, plan.from, plan.dir)
  } catch {
    return { ok: false, error: '저장 위치 설정을 저장하지 못했습니다. 폴더 권한과 남은 용량을 확인하세요.' }
  }
  relaunch()
  return { ok: true, changed: true }
}

async function launchPersonal(config) {
  const resolved = resolveMeetingsDir(profile, config.dataDir, { appDir: root })
  if (!resolved.ok) return fail(resolved.error)
  const writable = ensureWritableMeetingsDir(resolved.dir, { isCustom: resolved.isCustom })
  if (!writable.ok) return fail(writable.error)
  if (isMac && config.sharedPcAccount && !await deleteSecret(resolved.dir)) {
    return fail(KEYCHAIN_DELETE_FAIL_MESSAGE)
  }
  const secret = isMac && !config.sharedPcAccount
    ? await loadOrCreateSecret(resolved.dir).then(result => result.secret).catch(() => null)
    : randomBytes(32).toString('hex')
  if (!secret) return fail(KEYCHAIN_FAIL_MESSAGE)
  const serverLog = createServerLogger(profile, { secrets: [secret] })
  if (resolved.notice) serverLog.write(Buffer.from('custom data_dir active; existing default meetings left untouched\n'))
  // Browser storage belongs to the origin, so data kept across restarts needs the same port every time.
  const port = config.serverPort
  const launched = serverCommand(platform, {
    appDir: root,
    resourcesDir: isMac ? path.resolve(root, '..', '..') : root,
    dataDir: resolved.dir, port, sharedPcAccount: config.sharedPcAccount
  })
  child = spawn(launched.command, launched.args, launched.options)
  child.stderr.on('data', chunk => serverLog.write(chunk))
  child.once('error', () => fail())
  child.stdin.on('error', () => fail())
  child.once('close', () => {
    serverLog.flush()
    clearTimeout(timer)
    child = null
    destroyTray()
    if (quitting) return app.quit()
    // Another process can take the freed port, so the page must be gone before the error dialog blocks.
    if (window && !window.isDestroyed()) window.destroy()
    fail()
  })
  timer = setTimeout(() => fail(), 30000)
  let address = ''
  child.stdout.on('data', chunk => {
    address += chunk.toString('ascii')
    if (!address.includes('\n') && address.length < 64) return
    child.stdout.removeAllListeners('data')
    clearTimeout(timer)
    if (address.trim() === 'port-unavailable') return fail(portUnavailableMessage(port))
    if (address.trim() === 'accounts-unreadable') return fail(ACCOUNTS_FAIL_MESSAGE)
    const started = /^(http:\/\/127\.0\.0\.1:\d{1,5})(?: remote-access=(on|off))?\r?\n$/.exec(address)
    if (!started) return fail()
    open(started[1], {
      remoteAccess: started[2] === 'on',
      mode: 'personal',
      partition: getSessionPartition(config),
      secret,
      sharedPcAccount: config.sharedPcAccount,
      dataDir: resolved.dir
    })
  })
  child.stdin.write(secret + '\n')
}

function launch() {
  const loaded = loadModeConfig(profile)
  if (!loaded.ok) return fail(loaded.error)
  const { config } = loaded
  if (config.mode === 'enterprise-connect') {
    open(config.serverOrigin, {
      mode: 'enterprise-connect',
      partition: getSessionPartition(config),
      sharedPcAccount: config.sharedPcAccount,
      loginOrigins: config.loginOrigins
    })
    return
  }
  return launchPersonal(config)
}

if (!app.requestSingleInstanceLock()) app.quit()
else {
  app.on('second-instance', () => {
    askedToOpen = true
    reveal()
  })
  // Electron quits by itself once the last window is gone, which would cut the deletion short.
  app.on('will-quit', event => {
    if (deletingOnClose) event.preventDefault()
  })
  app.on('before-quit', event => {
    if (!child) return
    event.preventDefault()
    if (quitting) return
    if (isMac && window && !window.isDestroyed() && closeMacWindow()) return
    quitting = true
    clearTimeout(timer)
    child.stdin.end()
  })
  app.whenReady().then(launch).catch(() => fail())
}
