const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { getConfigPath } = require('./mode-config.cjs')

const origin = 'https://meetings.example'
const settle = () => new Promise(resolve => setImmediate(resolve))

async function startSharedPc(t, runInPage) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-shared-exit-'))
  const saved = { local: process.env.LOCALAPPDATA, load: Module._load }
  process.env.LOCALAPPDATA = work
  const config = getConfigPath(path.join(work, 'RealMinute', 'Desktop'))
  fs.mkdirSync(path.dirname(config), { recursive: true })
  fs.writeFileSync(config, JSON.stringify({
    schema: 1, mode: 'enterprise-connect', shared_pc_account: true, server_url: origin, login_origins: []
  }))

  const shared = { errors: [], exited: false, handlers: {}, clears: [], storages: [], loads: [], cleared: [] }
  const clear = () => new Promise((resolve, reject) => shared.clears.push({ resolve, reject }))
  const session = {
    on () {}, setPermissionCheckHandler () {}, setPermissionRequestHandler () {},
    clearStorageData: options => { shared.storages.push(options.storages); return clear() }, clearCache: clear,
    clearData: options => { shared.cleared.push(options); return clear() },
    webRequest: Object.fromEntries(['onBeforeRequest', 'onBeforeSendHeaders', 'onCompleted', 'onErrorOccurred']
      .map(name => [name, handler => { shared.handlers[name] = handler }]))
  }
  class Window extends EventEmitter {
    constructor () {
      super()
      let destroyed = false
      this.webContents = Object.assign(new EventEmitter(), {
        session,
        setWindowOpenHandler () {},
        mainFrame: { executeJavaScript: runInPage },
        isDestroyed: () => destroyed,
        getURL: () => {
          if (destroyed) throw new TypeError('Object has been destroyed')
          return origin + '/'
        }
      })
      this.destroy = () => { destroyed = true; this.emit('closed') }
      shared.window = this
    }

    isDestroyed () { return this.webContents.isDestroyed() }
    loadURL (url) { shared.loads.push(url); return Promise.resolve() }
  }
  const app = Object.assign(new EventEmitter(), {
    setPath () {}, requestSingleInstanceLock: () => true, whenReady: () => Promise.resolve(),
    quit () {
      let prevented = false
      app.emit('will-quit', { preventDefault () { prevented = true } })
      shared.exited ||= !prevented
    }
  })
  shared.app = app
  Module._load = (request, ...rest) => request === 'electron'
    ? { app, BrowserWindow: Window, Menu: { setApplicationMenu () {} }, dialog: { showErrorBox: (_title, message) => shared.errors.push(message) } }
    : saved.load(request, ...rest)
  t.after(() => {
    Module._load = saved.load
    delete require.cache[require.resolve('./main.cjs')]
    if (saved.local === undefined) delete process.env.LOCALAPPDATA
    else process.env.LOCALAPPDATA = saved.local
    fs.rmSync(work, { recursive: true, force: true })
  })
  require('./main.cjs')
  await settle()
  return shared
}

const request = { url: origin + '/api/meetings/chunk', method: 'POST', resourceType: 'xhr', webContentsId: 1, requestHeaders: {} }

test('a request that arrives after the window is destroyed is refused without throwing', async t => {
  const { window, handlers } = await startSharedPc(t)
  window.destroy()

  for (const name of ['onBeforeRequest', 'onBeforeSendHeaders']) {
    let answer
    handlers[name](request, value => { answer = value })
    assert.deepEqual(answer, { cancel: true }, name)
  }
})

test('the app stays until the temporary storage is deleted, also when something else asks it to quit', async t => {
  const shared = await startSharedPc(t)
  shared.window.destroy()

  shared.app.quit()
  assert.equal(shared.exited, false)
  shared.clears.forEach(clear => clear.resolve())
  await settle()

  assert.equal(shared.exited, true)
  assert.deepEqual(shared.errors, [])
})

for (const [failing, name] of [[0, 'storage'], [1, 'cache']]) {
  test(`a failed ${name} deletion on close is shown before the app exits`, async t => {
    const shared = await startSharedPc(t)
    shared.window.destroy()

    shared.clears.forEach((clear, index) => index === failing ? clear.reject(new Error('locked')) : clear.resolve())
    await settle()

    assert.equal(shared.errors.length, 1)
    assert.match(shared.errors[0], /지우지 못했습니다/)
    assert.equal(shared.exited, true)
  })
}

async function beginLogout(shared) {
  const details = { url: origin + '/logout', method: 'POST', resourceType: 'mainFrame' }
  const decision = await new Promise(resolve => shared.handlers.onBeforeRequest(details, resolve))
  assert.deepEqual(decision, { cancel: false })
}

test('a failed deletion on logout is shown', async t => {
  const shared = await startSharedPc(t)
  await logout(shared)
  await settle()

  shared.clears.forEach(clear => clear.reject(new Error('locked')))
  await settle()

  assert.equal(shared.errors.length, 1)
  assert.match(shared.errors[0], /지우지 못했습니다/)
})

test('a deletion that never finishes is shown and does not keep the app open', async t => {
  const shared = await startSharedPc(t)
  t.mock.timers.enable({ apis: ['setTimeout'] })
  shared.window.destroy()

  t.mock.timers.tick(10000)
  await settle()

  assert.equal(shared.errors.length, 1)
  assert.match(shared.errors[0], /지우지 못했습니다/)
  assert.equal(shared.exited, true)
})

const logout = async shared => {
  await beginLogout(shared)
  shared.handlers.onCompleted({ url: origin + '/logout', resourceType: 'mainFrame', statusCode: 200 })
}

const followedLogout = async shared => {
  await beginLogout(shared)
  shared.window.webContents.emit('will-redirect', { preventDefault () {} }, origin + '/signed-out', false, true)
}

for (const [name, leave, erased, kept] of [
  ['logout', logout, ['cookies'], ['localstorage']],
  ['redirected logout', followedLogout, ['cookies'], ['localstorage']],
  ['shared PC close', shared => shared.window.destroy(), ['cookies', 'localstorage'], []]
]) {
  test(`${name} deletes the sign-in but keeps unsent recordings and the offline screen`, async t => {
    const shared = await startSharedPc(t, async () => true)
    await leave(shared)
    await settle()

    assert.equal(shared.storages.length, 1)
    const [deleted] = shared.storages
    assert.deepEqual(erased.filter(kind => !deleted.includes(kind)), [])
    assert.deepEqual([...kept, 'indexdb', 'serviceworkers', 'cachestorage'].filter(kind => deleted.includes(kind)), [])
  })
}

const unreachable = (shared, url) => shared.window.webContents.emit('did-fail-load', {}, -102, 'ERR_CONNECTION_REFUSED', url, true)

for (const [name, fail] of [
  ['refuses the connection', shared => unreachable(shared, origin + '/logout')],
  ['answers 502', shared => shared.handlers.onCompleted({ url: origin + '/logout', resourceType: 'mainFrame', statusCode: 502 })],
  ['answers 502 after redirecting the sign-out', shared => {
    shared.handlers.onErrorOccurred({ url: origin + '/logout', resourceType: 'mainFrame', statusCode: 303, error: 'net::ERR_ABORTED' })
    shared.handlers.onCompleted({ url: origin + '/oauth2/sign_out', resourceType: 'mainFrame', statusCode: 502 })
  }]
]) {
  test(`a logout while the server ${name} drops the sign-in, keeps what was not sent and reopens the app`, async t => {
    const shared = await startSharedPc(t, async () => true)
    await beginLogout(shared)
    fail(shared)
    await settle()
    shared.clears.forEach(clear => clear.resolve())
    await settle()

    assert.deepEqual(shared.errors, [])
    assert.equal(shared.exited, false)
    assert.equal(shared.storages.length, 1)
    const [deleted] = shared.storages
    assert.ok(deleted.includes('cookies'))
    assert.deepEqual(['localstorage', 'indexdb', 'serviceworkers', 'cachestorage'].filter(kind => deleted.includes(kind)), [])
    assert.deepEqual(shared.cleared, [{ dataTypes: ['localStorage'], excludeOrigins: [origin] }])
    assert.deepEqual(shared.loads, [origin + '/', origin + '/'])
  })

  test(`a logout while the server ${name} clears unfiltered page storage`, async t => {
    const shared = await startSharedPc(t)
    await beginLogout(shared)
    fail(shared)
    await settle()

    assert.equal(shared.storages.length, 1)
    assert.equal(shared.storages[0].includes('localstorage'), false)
    assert.ok(shared.storages[0].includes('cookies'))
    assert.deepEqual(shared.cleared, [{ dataTypes: ['localStorage'], excludeOrigins: [] }])
    shared.clears.forEach(clear => clear.resolve())
    await settle()
    assert.deepEqual(shared.errors, [])
  })
}

test('a logout the server rejects keeps the sign-in', async t => {
  const shared = await startSharedPc(t)
  await beginLogout(shared)
  shared.handlers.onCompleted({ url: origin + '/logout', resourceType: 'mainFrame', statusCode: 403 })
  await settle()

  assert.deepEqual(shared.storages, [])
})

test('logout leaves the page storage to a page that kept only account text in it', async t => {
  const asked = []
  const shared = await startSharedPc(t, async code => { asked.push(code); return true })
  await logout(shared)
  await settle()

  assert.equal(asked.length, 1)
  assert.match(asked[0], /realminuteKeepAccountText/)
  assert.equal(shared.storages.length, 1)
  assert.ok(shared.storages[0].includes('cookies'))
  assert.equal(shared.storages[0].includes('localstorage'), false)
  assert.deepEqual(shared.cleared, [{ dataTypes: ['localStorage'], excludeOrigins: [origin] }])
})

test('a failed deletion of what other pages stored is shown', async t => {
  const shared = await startSharedPc(t, async () => true)
  await logout(shared)
  await settle()
  shared.clears.forEach((clear, index) => index === 2 ? clear.reject(new Error('locked')) : clear.resolve())
  await settle()

  assert.equal(shared.errors.length, 1)
  assert.match(shared.errors[0], /지우지 못했습니다/)
})

for (const [name, answer] of [
  ['has no such function', async () => undefined],
  ['could not finish', async () => false],
  ['fails', async () => { throw new Error('Synthetic page failure') }]
]) {
  test(`logout deletes the page storage when the page ${name}`, async t => {
    const shared = await startSharedPc(t, answer)
    await logout(shared)
    await settle()

    assert.equal(shared.storages.length, 1)
    assert.deepEqual(['cookies', 'localstorage'].filter(kind => !shared.storages[0].includes(kind)), [])
  })
}

test('closing a shared PC deletes the page storage without asking the page', async t => {
  const shared = await startSharedPc(t, async () => true)
  shared.window.destroy()

  assert.equal(shared.storages.length, 1)
  assert.ok(shared.storages[0].includes('localstorage'))
})

test('a failed logout navigation cannot exempt any page before account cleanup is confirmed', async t => {
  let reply
  const shared = await startSharedPc(t, () => new Promise(resolve => { reply = resolve }))
  shared.handlers.onBeforeRequest({ url: origin + '/logout', method: 'POST', resourceType: 'mainFrame' }, () => {})
  unreachable(shared, origin + '/logout')
  assert.deepEqual(shared.clears, [])
  reply(false)
  await settle()
  assert.deepEqual(shared.cleared, [{ dataTypes: ['localStorage'], excludeOrigins: [] }])
  assert.ok(shared.storages[0].includes('cookies'))
  assert.ok(!shared.storages[0].includes('indexdb'))
  shared.clears.forEach(clear => clear.resolve())
  await settle()
  assert.deepEqual(shared.loads, [origin + '/', origin + '/'])
})
