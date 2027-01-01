const assert = require('node:assert/strict')
const childProcess = require('node:child_process')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

test('the installed server runs without writing bytecode into the install folder', async t => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-launch-'))
  const saved = { local: process.env.LOCALAPPDATA, spawn: childProcess.spawn, load: Module._load }
  t.after(() => {
    childProcess.spawn = saved.spawn
    Module._load = saved.load
    if (saved.local === undefined) delete process.env.LOCALAPPDATA
    else process.env.LOCALAPPDATA = saved.local
    fs.rmSync(profile, { recursive: true, force: true })
  })
  process.env.LOCALAPPDATA = profile
  const spawned = new Promise(resolve => {
    childProcess.spawn = (command, args) => {
      setImmediate(resolve, args)
      const stdin = Object.assign(new EventEmitter(), { write () {}, end () {} })
      return Object.assign(new EventEmitter(), { stdin, stdout: new EventEmitter(), stderr: new EventEmitter() })
    }
  })
  const app = Object.assign(new EventEmitter(), {
    setPath () {}, requestSingleInstanceLock: () => true, whenReady: () => Promise.resolve(), quit () {}
  })
  Module._load = (request, ...rest) => request === 'electron' ? { app, dialog: { showErrorBox () {} } } : saved.load(request, ...rest)
  const realSetTimeout = global.setTimeout
  const timers = []
  global.setTimeout = (...args) => { const timer = realSetTimeout(...args); timers.push(timer); return timer }
  try {
    require('./main.cjs')
    const args = await spawned
    assert.ok(args.includes('-B'))
    assert.ok(args.indexOf('-B') < args.findIndex(arg => arg.endsWith('local_server.py')))
  } finally {
    global.setTimeout = realSetTimeout
    timers.forEach(clearTimeout)
  }
})
