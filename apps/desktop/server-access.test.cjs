const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { getConfigPath, planDataDirChange } = require('./mode-config.cjs')

const origin = 'http://127.0.0.1:18877'
const settle = () => new Promise(resolve => setImmediate(resolve))

async function startPersonal(t, line) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-access-'))
  const saved = { local: process.env.LOCALAPPDATA, load: Module._load, spawn: childProcess.spawn }
  process.env.LOCALAPPDATA = work
  const config = getConfigPath(path.join(work, 'RealMinute', 'Desktop'))
  fs.mkdirSync(path.dirname(config), { recursive: true })
  fs.writeFileSync(config, JSON.stringify({ schema: 1, mode: 'personal' }))

  const run = { errors: [], loaded: [], relaunched: 0, quits: 0, ipc: {} }
  const stdout = new EventEmitter()
  childProcess.spawn = () => Object.assign(new EventEmitter(), {
    stdin: Object.assign(new EventEmitter(), { write () {}, end () {} }), stdout, stderr: new EventEmitter()
  })
  const session = {
    on () {}, setPermissionCheckHandler () {}, setPermissionRequestHandler () {},
    webRequest: { onBeforeRequest () {} }
  }
  class Window extends EventEmitter {
    constructor () {
      super()
      this.webContents = Object.assign(new EventEmitter(), {
        session,
        ipc: { handle: (name, handler) => { run.ipc[name] = handler } },
        setWindowOpenHandler () {},
        isDestroyed: () => false,
        getURL: () => origin + '/'
      })
    }

    isDestroyed () { return false }
    loadURL (url) { run.loaded.push(url); return Promise.resolve() }
    destroy () {}
  }
  const app = Object.assign(new EventEmitter(), {
    setPath () {}, requestSingleInstanceLock: () => true, whenReady: () => Promise.resolve(),
    quit () { run.quits += 1 }, relaunch (o) { run.relaunched += 1; run.args = o?.args ?? process.argv.slice(1) }
  })
  Module._load = (request, ...rest) => request === 'electron'
    ? { app, BrowserWindow: Window, Menu: { setApplicationMenu () {} }, dialog: { showErrorBox: (_title, message) => run.errors.push(message) } }
    : saved.load(request, ...rest)
  t.after(() => {
    Module._load = saved.load
    childProcess.spawn = saved.spawn
    delete require.cache[require.resolve('./main.cjs')]
    if (saved.local === undefined) delete process.env.LOCALAPPDATA
    else process.env.LOCALAPPDATA = saved.local
    fs.rmSync(work, { recursive: true, force: true })
  })
  require('./main.cjs')
  await settle()
  stdout.emit('data', Buffer.from(line))
  await settle()
  return run
}

for (const [name, line] of [['with access on', `${origin} remote-access=on\n`], ['as before', `${origin}\n`]]) {
  test(`the app opens the server's page from a start line ${name}`, async t => {
    const run = await startPersonal(t, line)

    assert.deepEqual(run.loaded, [`${origin}/launch`])
    assert.deepEqual(run.errors, [])
  })
}

test('unreadable accounts stop the app with their own message', async t => {
  const run = await startPersonal(t, 'accounts-unreadable\n')

  assert.deepEqual(run.loaded, [])
  assert.match(run.errors[0], /로그인 계정 정보를 읽지 못해/)
})

test('only the app\'s own page can restart the app', async t => {
  const run = await startPersonal(t, `${origin}\n`)
  const restart = url => run.ipc['realminute:restart']({ senderFrame: { url } })

  assert.deepEqual(await restart('https://evil.example/'), { ok: false })
  assert.equal(run.relaunched, 0)
  assert.deepEqual(await restart(`${origin}/meetings`), { ok: true })
  assert.deepEqual([run.relaunched, run.quits], [1, 1])
})

test('a restart after a login start opens the window', async t => {
  process.argv.push('--login-start')
  t.after(() => process.argv.pop())
  const run = await startPersonal(t, `${origin} remote-access=on\n`)

  await run.ipc['realminute:restart']({ senderFrame: { url: `${origin}/` } })

  assert.ok(!run.args.includes('--login-start'), run.args.join(' '))
})

test('the meeting folder can\'t be changed once there are accounts', t => {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-folder-'))
  t.after(() => fs.rmSync(work, { recursive: true, force: true }))
  const [profile, current, other] = ['profile', 'current', 'other'].map(name => path.join(work, name))
  for (const dir of [profile, current, other]) fs.mkdirSync(dir)
  const withAccounts = dir => {
    fs.mkdirSync(path.join(dir, 'recordings', '_auth'), { recursive: true })
    fs.writeFileSync(path.join(dir, 'recordings', '_auth', 'accounts.sqlite'), '')
  }

  withAccounts(current)
  assert.match(planDataDirChange(profile, current, other).error, /로그인 계정이 있어/)

  fs.rmSync(path.join(current, 'recordings'), { recursive: true })
  withAccounts(other)
  fs.writeFileSync(path.join(other, 'onboarding.json'), '{}')
  assert.equal(planDataDirChange(profile, current, other).ok, false)
})
