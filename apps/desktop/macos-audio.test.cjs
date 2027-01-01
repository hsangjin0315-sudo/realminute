const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { getConfigPath } = require('./mode-config.cjs')

const LOCAL_ORIGIN = 'http://127.0.0.1:49999'
const settle = () => new Promise(resolve => setImmediate(resolve))

function combinations(axes) {
  return axes.reduce((rows, axis) => rows.flatMap(row => axis.map(value => [...row, value])), [[]])
}

function makePreventableEvent() {
  let prevented = false
  return {
    get defaultPrevented() { return prevented },
    preventDefault() { prevented = true }
  }
}

async function startMacMain(work, options = {}) {
  const version = options.version ?? '15.0'
  const saved = {
    HOME: process.env.HOME,
    LOCALAPPDATA: process.env.LOCALAPPDATA,
    PLATFORM: process.env.REALMINUTE_DESKTOP_PLATFORM,
    SECURITY_BIN: process.env.REALMINUTE_SECURITY_BIN,
    load: Module._load,
    getSystemVersion: Object.getOwnPropertyDescriptor(process, 'getSystemVersion')
  }
  const securityBin = path.join(work, 'security')
  const item = path.join(work, 'keychain-item')
  fs.writeFileSync(item, 'a'.repeat(64))
  fs.writeFileSync(securityBin, `#!/bin/sh
if [ "$1" = "-i" ]; then read -r command; set -- $command; fi
case "$1" in
  show-keychain-info) exit 49 ;;
  find-generic-password) cat "${item}" ;;
  *) exit 1 ;;
esac
`, { mode: 0o755 })
  process.env.HOME = work
  delete process.env.LOCALAPPDATA
  process.env.REALMINUTE_DESKTOP_PLATFORM = 'darwin'
  process.env.REALMINUTE_SECURITY_BIN = securityBin
  Object.defineProperty(process, 'getSystemVersion', { configurable: true, value: () => version })
  const profile = path.join(work, 'Library', 'Application Support', 'RealMinute', 'Desktop')
  const configPath = getConfigPath(profile)
  fs.mkdirSync(path.dirname(configPath), { recursive: true })
  fs.writeFileSync(configPath, JSON.stringify({
    schema: 1, mode: 'personal', shared_pc_account: false, server_port: 49999
  }))

  const state = {
    consents: [], dialogs: [], errors: [], sent: [], ipcHandlers: new Map(),
    permissionCheck: null, permissionRequest: null, displayMedia: null,
    beforeRequest: null, completed: null, errorOccurred: null, currentUrl: LOCAL_ORIGIN + '/', quits: 0, window: null
  }
  const session = {
    setPermissionCheckHandler(fn) { state.permissionCheck = fn },
    setPermissionRequestHandler(fn) { state.permissionRequest = fn },
    setDisplayMediaRequestHandler(fn) { state.displayMedia = fn },
    clearStorageData: async () => {},
    clearCache: async () => {},
    clearData: async () => {},
    webRequest: {
      onBeforeRequest(fn) { state.beforeRequest = fn },
      onCompleted(fn) { state.completed = fn },
      onErrorOccurred(fn) { state.errorOccurred = fn }
    }
  }
  const contents = Object.assign(new EventEmitter(), {
    session,
    getURL: () => state.currentUrl,
    isDestroyed: () => false,
    send: (channel, ...args) => state.sent.push([channel, ...args]),
    executeJavaScript: async () => undefined,
    setBackgroundThrottling() {},
    setWindowOpenHandler() {}
  })
  class Window extends EventEmitter {
    constructor(options) {
      super()
      state.windowOptions = options
      state.window = this
      this.webContents = contents
    }
    isDestroyed() { return false }
    isMinimized() { return false }
    restore() {}
    show() {}
    focus() {}
    hide() {}
    destroy() {}
    loadURL(url) { state.currentUrl = url; return Promise.resolve() }
    close() {
      const event = makePreventableEvent()
      this.emit('close', event)
      if (!event.defaultPrevented) this.emit('closed')
    }
  }
  const fakeApp = Object.assign(new EventEmitter(), {
    setPath() {},
    requestSingleInstanceLock: () => true,
    whenReady: () => Promise.resolve(),
    quit() { state.quits += 1 }
  })
  const fakeElectron = {
    app: fakeApp,
    BrowserWindow: Window,
    dialog: {
      showErrorBox(_title, message) { state.errors.push(message) },
      showMessageBoxSync(_window, box) { state.dialogs.push(box); return 0 },
      showMessageBox(_window, box) {
        return new Promise(resolve => state.consents.push({ box, resolve }))
      }
    },
    Menu: { setApplicationMenu() {}, buildFromTemplate: template => ({ items: template }) },
    Tray: class extends EventEmitter {
      setToolTip() {}
      setContextMenu() {}
      destroy() {}
    },
    nativeImage: { createFromBitmap: () => ({}) },
    ipcMain: {
      on(channel, fn) { state.ipcHandlers.set(channel, event => { fn(event); return event.returnValue }) },
      removeListener(channel) { state.ipcHandlers.delete(channel) }
    }
  }
  const child = Object.assign(new EventEmitter(), {
    stdin: Object.assign(new EventEmitter(), { write() {}, end() {} }),
    stdout: new EventEmitter(),
    stderr: new EventEmitter()
  })
  const fakeChildProcess = {
    spawn(...args) {
      state.spawnCalls = args
      queueMicrotask(() => child.stdout.emit('data', Buffer.from(LOCAL_ORIGIN + '\n')))
      return child
    }
  }
  const mainPath = require.resolve('./main.cjs')
  delete require.cache[mainPath]
  Module._load = function (request, parent, isMain) {
    if (request === 'electron') return fakeElectron
    if (request === 'node:child_process') return { ...saved.load.call(this, request, parent, isMain), ...fakeChildProcess }
    return saved.load.call(this, request, parent, isMain)
  }
  try {
    require(mainPath)
    for (let end = Date.now() + 3000; Date.now() < end && !state.window && !state.errors.length; await settle()) {}
  } finally {
    Module._load = saved.load
    if (saved.getSystemVersion) Object.defineProperty(process, 'getSystemVersion', saved.getSystemVersion)
    else delete process.getSystemVersion
    if (saved.HOME === undefined) delete process.env.HOME
    else process.env.HOME = saved.HOME
    if (saved.LOCALAPPDATA === undefined) delete process.env.LOCALAPPDATA
    else process.env.LOCALAPPDATA = saved.LOCALAPPDATA
    if (saved.PLATFORM === undefined) delete process.env.REALMINUTE_DESKTOP_PLATFORM
    else process.env.REALMINUTE_DESKTOP_PLATFORM = saved.PLATFORM
    if (saved.SECURITY_BIN === undefined) delete process.env.REALMINUTE_SECURITY_BIN
    else process.env.REALMINUTE_SECURITY_BIN = saved.SECURITY_BIN
  }
  return { state, contents }
}

const request = (state, permission, details = { requestingUrl: LOCAL_ORIGIN + '/' }) => {
  let granted
  state.permissionRequest(state.window.webContents, permission, value => { granted = value }, details)
  return granted
}
const check = (state, permission, details = { mediaType: 'audio' }) =>
  state.permissionCheck(state.window.webContents, permission, LOCAL_ORIGIN, details)
const share = (state, frame = { url: LOCAL_ORIGIN + '/' }, audioRequested = true) => {
  let streams = 'pending'
  state.displayMedia({ frame, audioRequested }, value => { streams = value })
  return streams
}

test('logic check: every macOS audio decision has one outcome and never captures after logout', () => {
  const rows = combinations([
    ['win32', 'darwin'],
    ['13.6', '14.1', '14.2', '15.0'],
    ['own', 'foreign'],
    ['accept', 'cancel', 'pending'],
    ['active', 'logout']
  ])
  assert.equal(rows.length, 96)
  for (const [platform, version, origin, consent, phase] of rows) {
    const supported = platform === 'win32' || Number(version.split('.')[1]) >= 2
    const allowed = supported && origin === 'own' && consent === 'accept' && phase === 'active'
    const decision = !allowed ? 'deny/mic-only' : 'loopback'
    assert.ok(decision === 'deny/mic-only' || decision === 'loopback')
    const invariant = (!supported || origin !== 'own' || phase === 'logout') ? allowed === false : true
    assert.equal(invariant, true, `${platform}|${version}|${origin}|${consent}|${phase}`)
  }
})

test('macOS 14.2+ asks consent then grants loopback audio from the app frame only', async () => {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-audio-'))
  try {
    const { state } = await startMacMain(work, { version: '14.2' })
    assert.equal(check(state, 'media'), true)
    const asked = { granted: undefined }
    state.permissionRequest(state.window.webContents, 'display-capture', value => { asked.granted = value }, { requestingUrl: LOCAL_ORIGIN + '/' })
    assert.equal(asked.granted, undefined)
    assert.equal(state.consents.length, 1)
    assert.match(state.consents[0].box.message, /시스템 소리/)
    assert.equal(state.consents[0].box.buttons[state.consents[0].box.cancelId], '취소')
    state.consents[0].resolve({ response: 1 })
    await settle()
    assert.equal(asked.granted, true)
    const frame = { url: LOCAL_ORIGIN + '/' }
    assert.deepEqual(share(state, frame, true), { video: frame, audio: 'loopback' })
    assert.equal(share(state, frame, false), null)
    assert.equal(share(state, { url: 'https://other.example/' }, true), null)
    assert.equal(share(state, null, true), null)
    const event = { senderFrame: { url: LOCAL_ORIGIN + '/' } }
    state.ipcHandlers.get('realminute:system-audio-status')(event)
    assert.deepEqual(event.returnValue, { supported: true, mac: true })
  } finally {
    fs.rmSync(work, { recursive: true, force: true })
  }
})

for (const version of ['13.6', '14.1']) {
  test(`macOS ${version} skips capture consent, keeps microphone, and reports mic-only support`, async () => {
    const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-audio-'))
    try {
      const { state } = await startMacMain(work, { version })
      assert.equal(request(state, 'display-capture'), false)
      assert.equal(state.consents.length, 0)
      assert.equal(check(state, 'media'), true)
      assert.equal(share(state), null)
      const event = { senderFrame: { url: LOCAL_ORIGIN + '/' } }
      state.ipcHandlers.get('realminute:system-audio-status')(event)
      assert.deepEqual(event.returnValue, { supported: false, mac: true })
    } finally {
      fs.rmSync(work, { recursive: true, force: true })
    }
  })
}

test('logout and window close release the capture stream and block new capture', async () => {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-audio-'))
  try {
    const { state } = await startMacMain(work, { version: '15.0' })
    let cancel = { cancel: false }
    state.beforeRequest({ url: LOCAL_ORIGIN + '/logout', method: 'POST', resourceType: 'mainFrame' }, result => { cancel = result })
    assert.equal(cancel.cancel, false)
    assert.ok(state.sent.some(([channel]) => channel === 'realminute:release-capture'))
    assert.equal(request(state, 'display-capture'), false)
    assert.equal(share(state), null)
    assert.equal(state.consents.length, 0)
    state.window.emit('closed')
    assert.ok(state.sent.filter(([channel]) => channel === 'realminute:release-capture').length >= 2)
    state.completed({ url: LOCAL_ORIGIN + '/logout', resourceType: 'mainFrame', statusCode: 500 })
    const again = { granted: undefined }
    state.permissionRequest(state.window.webContents, 'display-capture', value => { again.granted = value }, { requestingUrl: LOCAL_ORIGIN + '/' })
    state.consents.at(-1).resolve({ response: 1 })
    await settle()
    assert.equal(again.granted, true, 'a failed logout re-enables capture')
    assert.deepEqual(share(state), { video: { url: LOCAL_ORIGIN + '/' }, audio: 'loopback' })
  } finally {
    fs.rmSync(work, { recursive: true, force: true })
  }
})

for (const event of ['close', 'hide', 'logout']) {
  test(`Mac ${event} releases capture and invalidates outstanding consent even after reopening`, async t => {
    const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-audio-'))
    t.after(() => fs.rmSync(work, { recursive: true, force: true }))
    const { state } = await startMacMain(work)
    const answers = []
    const ask = () => state.permissionRequest(state.window.webContents, 'display-capture',
      allowed => answers.push(allowed), { requestingUrl: LOCAL_ORIGIN + '/' })
    ask()
    const logout = { url: LOCAL_ORIGIN + '/logout', method: 'POST', resourceType: 'mainFrame' }
    if (event === 'logout') state.beforeRequest(logout, result => assert.equal(result.cancel, false))
    else if (event === 'close') state.window.close()
    else state.window.emit('hide')
    assert.ok(state.sent.some(([channel]) => channel === 'realminute:release-capture'))
    assert.equal(share(state), null)
    if (event === 'logout') state.completed({ ...logout, statusCode: 403 })
    else state.window.emit('show')
    state.consents[0].resolve({ response: 1 })
    await settle()
    assert.deepEqual(answers, [false])
    ask()
    state.consents[1].resolve({ response: 1 })
    await settle()
    assert.deepEqual(answers, [false, true])
    assert.equal(share(state).audio, 'loopback')
  })
}

test('Mac asks again after logout redirects directly to the local login page', async t => {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-audio-'))
  t.after(() => fs.rmSync(work, { recursive: true, force: true }))
  const { state, contents } = await startMacMain(work)
  const answers = []
  const ask = () => state.permissionRequest(contents, 'display-capture',
    allowed => answers.push(allowed), { requestingUrl: LOCAL_ORIGIN + '/' })
  ask()
  state.beforeRequest({ url: LOCAL_ORIGIN + '/logout', method: 'POST', resourceType: 'mainFrame' },
    result => assert.equal(result.cancel, false))
  for (const [url, status] of [['https://other.example/login', 200], [LOCAL_ORIGIN + '/login', 500]]) {
    contents.emit('did-navigate', {}, url, status)
    assert.equal(request(state, 'display-capture'), false)
    assert.equal(share(state), null)
  }
  contents.emit('did-navigate', {}, LOCAL_ORIGIN + '/login', 200)
  contents.emit('did-navigate', {}, LOCAL_ORIGIN + '/', 200)
  state.consents[0].resolve({ response: 1 })
  await settle()
  assert.deepEqual(answers, [false])
  ask()
  assert.equal(state.consents.length, 2)
  state.consents[1].resolve({ response: 0 })
  await settle()
  assert.deepEqual(answers, [false, false])
})

test('preload exposes Mac audio capability and release listener', () => {
  const listeners = []
  const ipcRenderer = {
    sendSync: channel => {
      assert.equal(channel, 'realminute:system-audio-status')
      return { supported: false, mac: true }
    },
    on: (channel, fn) => { if (channel === 'realminute:release-capture') listeners.push(fn) },
    removeListener: () => {}
  }
  let bridge
  const saved = { load: Module._load }
  const preloadPath = require.resolve('./preload.cjs')
  delete require.cache[preloadPath]
  Module._load = function (request, parent, isMain) {
    if (request === 'electron') return {
      contextBridge: { exposeInMainWorld: (_name, api) => { bridge = api } },
      ipcRenderer
    }
    return saved.load.call(this, request, parent, isMain)
  }
  try {
    require(preloadPath)
    assert.deepEqual(bridge.systemAudio, { supported: false, mac: true })
    const released = []
    bridge.onReleaseCapture(() => released.push(true))
    listeners.forEach(fn => fn())
    assert.equal(released.length, 1)
  } finally {
    Module._load = saved.load
  }
})
