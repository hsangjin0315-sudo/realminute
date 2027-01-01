const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { getConfigPath } = require('./mode-config.cjs')

const ON = 'http://127.0.0.1:18877 remote-access=on\n'
const OFF = 'http://127.0.0.1:18877 remote-access=off\n'
const SILENT = 'http://127.0.0.1:18877\n'

const STAND_IN_SERVER = `
process.stdin.on('data', () => {
  const [first, ...rest] = JSON.parse(process.env.RM_STAND_IN_LINES)
  process.stdout.write(first)
  if (rest.length) setTimeout(() => process.stdout.write(rest.join('')), 50)
  process.stdin.removeAllListeners('data')
  process.stdin.resume()
})
process.stdin.on('end', () => process.exit(0))
`

async function until(what, check) {
  for (const end = Date.now() + 10000; Date.now() < end; await new Promise(resolve => setTimeout(resolve, 5))) {
    if (check()) return
  }
  assert.fail(`timed out: ${what}`)
}

const alive = child => child.exitCode === null && child.signalCode === null

async function start(t, { lines, config, argv = [], answers = [], registry = {}, trayFails = false } = {}) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-server-mode-'))
  const saved = { local: process.env.LOCALAPPDATA, home: process.env.HOME, load: Module._load, spawn: childProcess.spawn, argv: process.argv }
  process.env.LOCALAPPDATA = work
  process.env.HOME = work
  process.argv = [...saved.argv, ...argv]
  if (config) {
    const file = getConfigPath(path.join(work, 'RealMinute', 'Desktop'))
    fs.mkdirSync(path.dirname(file), { recursive: true })
    fs.writeFileSync(file, JSON.stringify({ schema: 1, mode: 'personal', ...config }))
  }

  const run = { errors: [], asked: [], windows: [], trays: [], exited: false, registry, relaunched: null }
  const session = {
    on () {}, setPermissionCheckHandler () {}, setPermissionRequestHandler () {},
    clearStorageData: async () => {}, clearCache: async () => {},
    webRequest: { onBeforeRequest () {}, onBeforeSendHeaders () {}, onCompleted () {} }
  }
  const prevented = () => ({ defaultPrevented: false, preventDefault () { this.defaultPrevented = true } })
  class Window extends EventEmitter {
    constructor (options) {
      super()
      this.options = options
      this.visible = false
      this.destroyed = false
      this.pageBlocksUnload = false
      this.closeState = false
      this.throttled = true
      this.webContents = Object.assign(new EventEmitter(), {
        session,
        setWindowOpenHandler () {},
        setBackgroundThrottling: on => { this.throttled = on },
        isDestroyed: () => this.destroyed,
        getURL: () => 'http://127.0.0.1:18877/',
        executeJavaScript: async () => this.closeState
      })
      run.windows.push(this)
    }

    isDestroyed () { return this.destroyed }
    isMinimized () { return false }
    isVisible () { return this.visible }
    show () { this.visible = true }
    hide () { this.visible = false }
    focus () {}
    loadURL () { setImmediate(() => this.emit('ready-to-show')); return Promise.resolve() }
    destroy () {
      if (this.destroyed) return
      this.destroyed = true
      this.visible = false
      this.emit('closed')
    }

    close () {
      const closing = prevented()
      this.emit('close', closing)
      if (closing.defaultPrevented) return
      if (this.pageBlocksUnload) {
        const unload = prevented()
        this.webContents.emit('will-prevent-unload', unload)
        if (!unload.defaultPrevented) return
      }
      this.destroy()
    }
  }
  const app = Object.assign(new EventEmitter(), {
    setPath () {}, requestSingleInstanceLock: () => true, whenReady: () => Promise.resolve(),
    relaunch (options) { run.relaunched = options ?? {} },
    setLoginItemSettings ({ openAtLogin, args = [] }) {
      if (openAtLogin) Object.assign(registry, { command: args.join(' '), enabled: true })
      else for (const key of Object.keys(registry)) delete registry[key]
    },
    getLoginItemSettings: ({ args = [] } = {}) => ({ openAtLogin: registry.command === args.join(' ') }),
    quit () {
      const before = prevented()
      app.emit('before-quit', before)
      if (before.defaultPrevented) return
      for (const window of run.windows) if (!window.destroyed) window.close()
      const will = prevented()
      app.emit('will-quit', will)
      run.exited ||= !will.defaultPrevented
    }
  })
  class Tray extends EventEmitter {
    constructor (icon) {
      super()
      if (trayFails) throw new Error('Failed to load image from path')
      this.icon = icon
      run.trays.push(this)
    }

    setToolTip () {}
    setContextMenu (menu) { this.menu = menu }
  }
  const electron = {
    app, BrowserWindow: Window, Tray,
    Menu: { setApplicationMenu () {}, buildFromTemplate: template => template },
    dialog: {
      showErrorBox: (_title, message) => run.errors.push(message),
      showMessageBoxSync: (_window, options) => {
        run.asked.push(options)
        assert.ok(answers.length, `unexpected question: ${options.message}`)
        return answers.shift()
      }
    }
  }
  childProcess.spawn = () => {
    run.server = saved.spawn(process.execPath, ['-e', STAND_IN_SERVER], {
      env: { ...process.env, RM_STAND_IN_LINES: JSON.stringify([lines ?? SILENT].flat()) }, stdio: ['pipe', 'pipe', 'pipe']
    })
    return run.server
  }
  Module._load = (request, ...rest) => request === 'electron' ? electron : saved.load(request, ...rest)
  t.after(async () => {
    if (run.server && alive(run.server)) {
      const gone = new Promise(resolve => run.server.once('close', resolve))
      run.server.kill()
      await gone
    }
    Module._load = saved.load
    childProcess.spawn = saved.spawn
    process.argv = saved.argv
    delete require.cache[require.resolve('./main.cjs')]
    for (const [name, value] of [['LOCALAPPDATA', saved.local], ['HOME', saved.home]]) {
      if (value === undefined) delete process.env[name]
      else process.env[name] = value
    }
    fs.rmSync(work, { recursive: true, force: true })
  })
  require('./main.cjs')
  run.app = app
  run.menu = label => {
    const item = run.trays[0]?.menu.find(entry => entry.label === label)
    assert.ok(item, `no tray item ${label}`)
    return item
  }
  run.opened = async () => {
    await until('meeting window', () => run.windows.length === 1)
    await new Promise(resolve => setImmediate(resolve))
    return run.windows[0]
  }
  return run
}

test('with remote access on, closing the window keeps the server and 「열기」 brings the same window back', async t => {
  const run = await start(t, { lines: ON })
  const window = await run.opened()
  assert.equal(window.visible, true)

  window.close()

  assert.deepEqual([window.destroyed, window.visible, run.exited], [false, false, false])
  assert.equal(alive(run.server), true)
  assert.deepEqual(run.asked, [])
  assert.equal(window.throttled, false)
  assert.equal(path.basename(run.trays[0].icon), 'realminute.ico')

  run.menu('열기').click()
  assert.equal(window.visible, true)
  window.close()
  run.trays[0].emit('click')
  assert.equal(window.visible, true)
  window.close()
  run.app.emit('second-instance')
  assert.equal(window.visible, true)
  assert.equal(run.windows.length, 1)
})

test('with remote access on, the app registers itself to start at Windows login, once', async t => {
  const run = await start(t, { lines: ON })
  await run.opened()

  assert.deepEqual(run.registry, { command: '--login-start', enabled: true })
})

test('a login entry the user disabled in Task Manager stays disabled', async t => {
  const run = await start(t, { lines: ON, registry: { command: '--login-start', enabled: false } })
  await run.opened()

  assert.equal(run.registry.enabled, false)
})

test('a login start stays in the tray until 「열기」', async t => {
  const run = await start(t, { lines: ON, argv: ['--login-start'] })
  const window = await run.opened()

  assert.equal(window.visible, false)
  run.menu('열기').click()
  assert.equal(window.visible, true)
})

test('opening the app while a login start is still loading shows the window', async t => {
  const run = await start(t, { lines: ON, argv: ['--login-start'] })
  run.app.emit('second-instance')
  const window = await run.opened()

  assert.equal(window.visible, true)
})

test('starting at boot is shown as not built yet', async t => {
  const run = await start(t, { lines: ON })
  await run.opened()

  assert.equal(run.menu('부팅 시 시작 (개발중)').enabled, false)
})

for (const [state, lines] of [['off', OFF], ['not reported', SILENT]]) {
  test(`with remote access ${state}, closing asks as before and ends the server, and nothing starts at login`, async t => {
    const run = await start(t, { lines, answers: [0, 1], registry: { command: '--login-start', enabled: true }, argv: ['--login-start'] })
    const window = await run.opened()
    assert.equal(window.visible, true)
    assert.equal(window.throttled, true)
    assert.equal(run.trays.length, 0)
    assert.deepEqual(run.registry, {})

    window.close()
    assert.equal(window.destroyed, false)
    window.close()
    await until('app exit', () => run.exited)

    assert.equal(run.asked.length, 2)
    assert.equal(run.asked[0].message, '회의 녹음과 저장이 끝났나요?')
    assert.equal(alive(run.server), false)
  })
}

test('the startup line is read whole when it arrives in two parts', async t => {
  const run = await start(t, { lines: ['http://127.0.0.1:18877 remote-', 'access=on\n'] })
  await run.opened()

  assert.equal(run.trays.length, 1)
  assert.deepEqual(run.errors, [])
})

test('a startup line with an unknown ending is refused and leaves the login entry alone', async t => {
  const run = await start(t, { lines: 'http://127.0.0.1:18877 remote-access=maybe\n', registry: { command: '--login-start' } })
  await until('error', () => run.errors.length === 1)

  assert.equal(run.windows.length, 0)
  assert.deepEqual(run.registry, { command: '--login-start' })
})

test('「서버 끄기」 can be cancelled, and confirming ends the server', async t => {
  const run = await start(t, { lines: ON, answers: [0, 1] })
  const window = await run.opened()
  window.close()

  run.menu('서버 끄기').click()
  assert.deepEqual([window.destroyed, window.visible], [false, true])
  assert.equal(alive(run.server), true)
  assert.match(run.asked[0].detail, /다른 기기.*자동 시작 설정은 그대로/s)

  run.menu('서버 끄기').click()
  await until('app exit', () => run.exited)
  assert.equal(run.asked.length, 2)
  assert.equal(alive(run.server), false)
  assert.equal(run.registry.command, '--login-start')
})

test('「서버 끄기」 while recording is refused, and ends the server once the recording is over', async t => {
  const run = await start(t, { lines: ON, answers: [1, 0, 1] })
  const window = await run.opened()
  Object.assign(window, { pageBlocksUnload: true, closeState: 'recording' })
  window.close()

  run.menu('서버 끄기').click()
  await until('refusal', () => run.asked.length === 2)
  assert.equal(run.asked[1].message, '녹음 중에는 닫을 수 없습니다.')
  assert.equal(window.destroyed, false)
  assert.equal(alive(run.server), true)

  window.close()
  assert.deepEqual([window.destroyed, window.visible], [false, false])

  window.closeState = 'free'
  run.menu('서버 끄기').click()
  await until('app exit', () => run.exited)
  assert.equal(run.asked.length, 3)
  assert.equal(alive(run.server), false)
})

test('a server that dies while the window is hidden is reported and the app ends', async t => {
  const run = await start(t, { lines: ON })
  const window = await run.opened()
  window.close()

  run.server.kill()
  await until('app exit', () => run.exited)

  assert.equal(window.destroyed, true)
  assert.equal(run.errors.length, 1)
  run.menu('열기').click()
  run.menu('서버 끄기').click()
  assert.deepEqual(run.asked, [])
})

test('without a tray the window closes as before and nothing starts at login', async t => {
  const run = await start(t, { lines: ON, answers: [1], trayFails: true })
  const window = await run.opened()

  window.close()
  await until('app exit', () => run.exited)

  assert.equal(alive(run.server), false)
  assert.deepEqual(run.registry, {})
})

test('a shared PC deletes the sign-in data on close even with remote access on', async t => {
  const run = await start(t, { lines: ON, config: { shared_pc_account: true }, answers: [1], registry: { command: '--login-start' } })
  const window = await run.opened()

  window.close()
  await until('app exit', () => run.exited)

  assert.equal(run.trays.length, 0)
  assert.equal(alive(run.server), false)
  assert.deepEqual(run.registry, {})
})

test('an install that now connects to another server removes its old login entry', async t => {
  const run = await start(t, {
    config: { mode: 'enterprise-connect', server_url: 'https://meetings.example' }, registry: { command: '--login-start' }
  })
  await run.opened()

  assert.deepEqual(run.registry, {})
  assert.equal(run.trays.length, 0)
})
