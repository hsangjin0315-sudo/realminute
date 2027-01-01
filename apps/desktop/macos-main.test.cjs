const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { getConfigPath } = require('./mode-config.cjs')

const origin = 'http://127.0.0.1:18877'
const settle = () => new Promise(resolve => setImmediate(resolve))
async function until(check) {
  for (const end = Date.now() + 3000; Date.now() < end; await new Promise(resolve => setTimeout(resolve, 5))) {
    if (check()) return
  }
  assert.fail('timed out waiting for the macOS app to start')
}

async function startMac(t, { sharedPcAccount = false, deleteFails = false, portBusy = false, invalidKeychain = false } = {}) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-main-'))
  const saved = {
    LOCALAPPDATA: process.env.LOCALAPPDATA,
    HOME: process.env.HOME,
    REALMINUTE_DESKTOP_PLATFORM: process.env.REALMINUTE_DESKTOP_PLATFORM,
    REALMINUTE_SECURITY_BIN: process.env.REALMINUTE_SECURITY_BIN,
    REALMINUTE_KEYCHAIN: process.env.REALMINUTE_KEYCHAIN,
    load: Module._load,
    spawn: childProcess.spawn
  }
  const securityLog = path.join(work, 'security.log')
  const securityBin = path.join(work, 'security')
  const item = path.join(work, 'keychain-item')
  if (deleteFails) fs.writeFileSync(item, 'a'.repeat(64))
  fs.writeFileSync(securityBin, `#!/bin/sh
if [ "$1" = "-i" ]; then read -r command; set -- $command; fi
printf '%s\\n' "$1" >> "${securityLog}"
case "$1" in
  show-keychain-info) exit 49 ;;
  add-generic-password) echo stored > "${item}" ;;
  find-generic-password) test -f "${item}" || exit 44; cat "${item}" ;;
  delete-generic-password) ${deleteFails ? 'exit 1' : `rm -f "${item}"`} ;;
  *) exit 1 ;;
esac
`, { mode: 0o755 })
  process.env.HOME = work
  process.env.REALMINUTE_DESKTOP_PLATFORM = 'darwin'
  process.env.REALMINUTE_SECURITY_BIN = securityBin
  delete process.env.LOCALAPPDATA
  delete process.env.REALMINUTE_KEYCHAIN

  const profile = path.join(work, 'Library', 'Application Support', 'RealMinute', 'Desktop')
  if (invalidKeychain) {
    process.env.REALMINUTE_KEYCHAIN = path.join(work, 'invalid.keychain-db')
    fs.writeFileSync(process.env.REALMINUTE_KEYCHAIN, 'invalid')
    fs.writeFileSync(item, 'a'.repeat(64))
    fs.mkdirSync(path.join(profile, 'meetings'), { recursive: true })
    fs.writeFileSync(path.join(profile, 'meetings', 'previous'), 'keep')
  }
  const config = getConfigPath(profile)
  fs.mkdirSync(path.dirname(config), { recursive: true })
  fs.writeFileSync(config, JSON.stringify({ schema: 1, mode: 'personal', shared_pc_account: sharedPcAccount, server_port: 18877 }))

  const run = {
    errors: [], paths: [], spawns: [], tray: null, trayCount: 0, menuItems: [],
    stdinEnds: 0, quits: 0, clears: [], app: null, child: null, home: work
  }
  const stdout = new EventEmitter()
  const stderr = new EventEmitter()
  childProcess.spawn = (command, args, options) => {
    run.spawns.push({ command, args, options })
    const child = Object.assign(new EventEmitter(), {
      stdin: Object.assign(new EventEmitter(), { write () {}, end () { run.stdinEnds += 1 } }),
      stdout, stderr
    })
    run.child = child
    return child
  }
  const session = {
    on () {}, setPermissionCheckHandler () {}, setPermissionRequestHandler () {},
    clearStorageData: options => { run.clears.push(options.storages); return Promise.resolve() },
    clearCache: () => Promise.resolve(),
    clearData: () => Promise.resolve(),
    webRequest: { onBeforeRequest () {} }
  }
  class Window extends EventEmitter {
    constructor () {
      super()
      run.window = this
      this.webContents = Object.assign(new EventEmitter(), {
        session,
        setWindowOpenHandler () {},
        setBackgroundThrottling () {},
        isDestroyed: () => false,
        getURL: () => origin + '/'
      })
    }

    isDestroyed () { return false }
    isMinimized () { return false }
    restore () {}
    show () {}
    focus () {}
    hide () {}
    loadURL (url) { run.loaded = url; return Promise.resolve() }
    destroy () {}
  }
  class Tray extends EventEmitter {
    constructor (image) { super(); run.trayCount += 1; run.tray = this; run.trayImage = image }
    setToolTip (text) { run.tooltip = text }
    setContextMenu (menu) { run.menuItems = menu.items }
    destroy () { run.trayDestroyed = true }
  }
  const app = Object.assign(new EventEmitter(), {
    setPath (name, value) { run.paths.push([name, value]) },
    requestSingleInstanceLock: () => true,
    whenReady: () => Promise.resolve(),
    setLoginItemSettings (options) { run.login = options.openAtLogin },
    getLoginItemSettings: () => ({ openAtLogin: false }),
    quit () { run.quits += 1 }
  })
  run.app = app
  Module._load = (request, ...rest) => request === 'electron'
    ? {
        app,
        BrowserWindow: Window,
        Menu: { setApplicationMenu () {}, buildFromTemplate: items => ({ items }) },
        Tray,
        nativeImage: { createFromBitmap: (buffer, options) => ({ buffer, options }) },
        dialog: { showErrorBox: (_title, message) => run.errors.push(message), showMessageBoxSync: () => 1 }
      }
    : saved.load(request, ...rest)
  t.after(() => {
    Module._load = saved.load
    childProcess.spawn = saved.spawn
    delete require.cache[require.resolve('./main.cjs')]
    for (const [name, value] of Object.entries(saved)) {
      if (name === 'load' || name === 'spawn') continue
      if (value === undefined) delete process.env[name]
      else process.env[name] = value
    }
    fs.rmSync(work, { recursive: true, force: true })
  })
  require('./main.cjs')
  run.item = item
  run.securityLog = securityLog
  await until(() => run.spawns.length > 0 || run.errors.length > 0)
  if (run.errors.length) return run
  if (portBusy) {
    stdout.emit('data', Buffer.from('port-unavailable\n'))
    run.app.emit('before-quit', { preventDefault () {} })
    run.child.emit('close', 1)
    await settle()
    return run
  }
  stdout.emit('data', Buffer.from(`${origin}\n`))
  await until(() => run.loaded)
  return run
}

for (const sharedPcAccount of [false, true]) {
  test(`invalid explicit keychain blocks startup and preserves data, shared=${sharedPcAccount}`, async t => {
    const run = await startMac(t, { sharedPcAccount, invalidKeychain: true })
    assert.equal(fs.readFileSync(run.securityLog, 'utf8').trim(), 'show-keychain-info')
    assert.equal(run.spawns.length, 0)
    assert.equal(run.window, undefined)
    assert.match(run.errors.join(' '), sharedPcAccount ? /잠금을 풀고 다시 시작/ : /접근 권한을 확인하고 다시 시작/)
    assert.equal(fs.readFileSync(run.item, 'utf8'), 'a'.repeat(64))
    assert.equal(fs.readFileSync(path.join(run.home, 'Library/Application Support/RealMinute/Desktop/meetings/previous'), 'utf8'), 'keep')
  })
}

test('macOS app uses the macOS profile, keychain secret, menu bar tray and clean shutdown', async t => {
  const run = await startMac(t)
  assert.equal(run.paths[0][0], 'userData')
  assert.equal(run.paths[0][1], path.join(run.home, 'Library', 'Application Support', 'RealMinute', 'Desktop', 'window'))
  assert.equal(run.spawns.length, 1)
  assert.equal(run.spawns[0].command, 'python3')
  assert.equal(run.trayCount, 1)
  assert.deepEqual(run.menuItems.map(item => item.label), ['열기', '부팅 시 시작 (개발중)', '서버 끄기'])
  assert.equal(run.errors.length, 0)
  const security = fs.readFileSync(run.securityLog, 'utf8')
  assert.match(security, /add-generic-password/)
  assert.match(security, /find-generic-password/)

  let prevented = false
  run.app.emit('before-quit', { preventDefault () { prevented = true } })
  assert.equal(prevented, true)
  assert.equal(run.stdinEnds, 1)
  assert.equal(run.quits, 0)
  run.child.emit('close', 0)
  await settle()
  assert.equal(run.trayDestroyed, true)
  assert.equal(run.quits, 1)
})

test('macOS quit releases capture before the server stops', async t => {
  const run = await startMac(t)
  const sent = []
  run.window.webContents.send = channel => sent.push([channel, run.stdinEnds])
  run.app.emit('before-quit', { preventDefault () {} })
  assert.deepEqual(sent, [['realminute:release-capture', 0]])
})

test('macOS shared PC close removes the keychain secret', async t => {
  const run = await startMac(t, { sharedPcAccount: true })
  run.window.emit('closed')
  await until(() => fs.readFileSync(run.securityLog, 'utf8').includes('delete-generic-password'))
  const security = fs.readFileSync(run.securityLog, 'utf8')
  assert.match(security, /delete-generic-password/)
  assert.ok(run.clears[0].includes('cookies'))
})

async function sharedMacWindow(t, closeState) {
  const run = await startMac(t, { sharedPcAccount: true })
  const contents = run.window.webContents
  const events = []
  contents.send = channel => events.push(channel)
  contents.executeJavaScript = async code => {
    if (code.includes('indexedDB')) return true
    events.push('check storage')
    return closeState()
  }
  run.window.close = () => {
    const close = new Event('close', { cancelable: true })
    run.window.emit('close', close)
    if (close.defaultPrevented) return
    const veto = new Event('will-prevent-unload', { cancelable: true })
    contents.emit('will-prevent-unload', veto)
    if (veto.defaultPrevented) run.window.emit('closed')
  }
  run.window.on('closed', () => events.push('closed'))
  return { run, events }
}

for (const [reason, state] of [['a pending read', 'recording'], ['a failed first write', 'unstored']]) {
  test(`Mac shared PC keeps the last chunk alive during ${reason} until storage succeeds`, async t => {
    let storage = state
    const { run, events } = await sharedMacWindow(t, () => storage)
    const initialClears = run.clears.length
    run.window.close()
    run.window.close()
    await settle()
    assert.deepEqual(events, ['realminute:release-capture', 'check storage'])
    assert.equal(run.clears.length, initialClears)
    assert.equal(run.quits, 0)

    storage = 'free'
    run.window.close()
    await until(() => run.quits)
    assert.equal(events.filter(event => event === 'closed').length, 1)
    assert.equal(run.clears.length, initialClears + 1)
    assert.ok(!run.clears.at(-1).includes('indexdb'))
  })
}

test('Mac shared PC ignores a late close approval from a previous page', async t => {
  const pending = Promise.withResolvers()
  const { run, events } = await sharedMacWindow(t, () => pending.promise)
  run.window.close()
  await settle()
  run.window.webContents.emit('did-navigate', {}, origin + '/')
  pending.resolve('free')
  await settle()
  assert.equal(events.includes('closed'), false)
})

test('macOS shared startup failure leaves no stored key before any window opens', async t => {
  const run = await startMac(t, { sharedPcAccount: true, portBusy: true })
  assert.equal(run.window, undefined)
  assert.match(run.errors[0], /포트/)
  assert.equal(run.stdinEnds, 1)
  assert.equal(fs.existsSync(run.item), false)
})

test('macOS shared sessions never persist their start key, including before a crash', async t => {
  const run = await startMac(t, { sharedPcAccount: true })
  const retained = fs.existsSync(run.item)
  run.window.emit('closed')
  await until(() => run.quits)
  run.app.emit('before-quit', { preventDefault () {} })
  run.child.emit('close', 0)
  assert.equal(retained, false)
  assert.equal(fs.existsSync(run.item), false)
  assert.ok(run.clears.every(kinds => !kinds.includes('indexdb')))
})

test('macOS shared startup blocks and explains how to clear a locked key', async t => {
  const run = await startMac(t, { sharedPcAccount: true, deleteFails: true })
  if (run.window) {
    run.window.emit('closed')
    await until(() => run.quits)
    run.app.emit('before-quit', { preventDefault () {} })
    run.child.emit('close', 0)
  }
  assert.match(run.errors.join(' '), /키체인.*(다시|운영자)/)
  assert.equal(run.spawns.length, 0)
  assert.equal(fs.existsSync(run.item), true)
})

test('showing a Mac tray does not opt the user into login startup', async t => {
  const run = await startMac(t)
  run.app.emit('before-quit', { preventDefault () {} })
  run.child.emit('close', 0)
  assert.notEqual(run.login, true)
})
