const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

test('the app and the installed shortcut share one notification identity', t => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-identity-'))
  const saved = { local: process.env.LOCALAPPDATA, load: Module._load }
  t.after(() => {
    Module._load = saved.load
    if (saved.local === undefined) delete process.env.LOCALAPPDATA
    else process.env.LOCALAPPDATA = saved.local
    fs.rmSync(profile, { recursive: true, force: true })
  })
  process.env.LOCALAPPDATA = profile
  const identity = {}
  const app = Object.assign(new EventEmitter(), {
    setPath () {}, requestSingleInstanceLock: () => true, whenReady: () => new Promise(() => {}), quit () {},
    setAppUserModelId (id) { identity.APP_ID = id },
    setToastActivatorCLSID (id) { identity.TOAST_CLSID = id }
  })
  Module._load = (request, ...rest) => request === 'electron' ? { app } : saved.load(request, ...rest)
  require('./main.cjs')

  const installer = fs.readFileSync(path.join(__dirname, 'setup.nsi'), 'utf8')
  for (const name of ['APP_ID', 'TOAST_CLSID']) {
    assert.ok(identity[name], `the app sets no ${name}`)
    assert.equal(installer.match(new RegExp(`^!define ${name} "(.+)"`, 'm'))?.[1], identity[name])
  }
  assert.doesNotMatch(identity.APP_ID, /^electron\.app\.|\s/)
})
