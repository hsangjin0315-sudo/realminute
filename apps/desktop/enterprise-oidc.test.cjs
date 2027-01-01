const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const http = require('node:http')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const vm = require('node:vm')

const { getConfigPath } = require('./mode-config.cjs')

function makePreventableEvent() {
  let prevented = false
  return {
    get defaultPrevented() {
      return prevented
    },
    preventDefault() {
      prevented = true
    }
  }
}

function createFakeServer() {
  const sessions = new Map()
  const meetingsByUser = {
    alice: ['Alice Weekly Sync'],
    bob: ['Bob Design Review']
  }
  const csrfByUser = {
    alice: 'csrf-alice-synthetic',
    bob: 'csrf-bob-synthetic'
  }
  let logoutMode = 'redirect'
  let nextToken = 1

  function readCookies(req) {
    const raw = req.headers.cookie || ''
    const cookies = {}
    for (const part of raw.split(';')) {
      const idx = part.indexOf('=')
      if (idx === -1) continue
      cookies[part.slice(0, idx).trim()] = part.slice(idx + 1).trim()
    }
    return cookies
  }

  function readBody(req) {
    return new Promise(resolve => {
      const chunks = []
      req.on('data', chunk => chunks.push(chunk))
      req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    })
  }

  const server = http.createServer(async (req, res) => {
    const parsed = new URL(req.url, 'http://127.0.0.1')
    const cookies = readCookies(req)
    const user = sessions.get(cookies.rm_proxy) || null

    if (parsed.pathname === '/oauth2/callback') {
      const code = parsed.searchParams.get('code')
      const account = code === 'code-bob' ? 'bob' : code === 'code-alice' ? 'alice' : null
      if (!account) {
        res.writeHead(400)
        res.end('invalid code')
        return
      }
      const token = `tok-${nextToken++}-${account}`
      sessions.set(token, account)
      res.writeHead(302, {
        'Set-Cookie': `rm_proxy=${token}; Path=/; HttpOnly`,
        Location: '/'
      })
      res.end()
      return
    }

    if (parsed.pathname === '/logout' && req.method === 'POST') {
      if (!user) {
        res.writeHead(401)
        res.end('unauthorized')
        return
      }
      const body = await readBody(req)
      const params = new URLSearchParams(body)
      if (params.get('csrf') !== csrfByUser[user]) {
        res.writeHead(403)
        res.end('bad csrf')
        return
      }
      res.writeHead(303, { Location: '/oauth2/sign_out' })
      res.end()
      return
    }

    if (parsed.pathname === '/oauth2/sign_out') {
      if (cookies.rm_proxy) sessions.delete(cookies.rm_proxy)
      if (logoutMode === 'static-200') {
        res.writeHead(200, {
          'Set-Cookie': 'rm_proxy=; Path=/; Max-Age=0; HttpOnly',
          'Content-Type': 'text/html; charset=utf-8'
        })
        res.end('<h1>Signed out</h1>')
        return
      }
      res.writeHead(302, {
        'Set-Cookie': 'rm_proxy=; Path=/; Max-Age=0; HttpOnly',
        Location: '/'
      })
      res.end()
      return
    }

    if (parsed.pathname === '/') {
      if (!user) {
        res.writeHead(302, { Location: 'https://idp.example/authorize?client_id=realminute' })
        res.end()
        return
      }
      res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
      res.end(
        `<div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run" data-user-email="${user}@example.com" data-logout-csrf="${csrfByUser[user]}"></div>`
      )
      return
    }

    if (parsed.pathname === '/api/meetings/sessions') {
      if (!user) {
        res.writeHead(401)
        res.end(JSON.stringify({ ok: false }))
        return
      }
      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify({ ok: true, user, meetings: meetingsByUser[user] }))
      return
    }

    res.writeHead(404)
    res.end('not found')
  })

  return {
    server,
    sessions,
    setLogoutMode(mode) {
      logoutMode = mode
    },
    async listen() {
      await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
      return `http://127.0.0.1:${server.address().port}`
    },
    close() {
      return new Promise(resolve => server.close(resolve))
    }
  }
}

async function runMainWithFakeElectron(profileDir, options = {}) {
  const previousLocalAppData = process.env.LOCALAPPDATA
  process.env.LOCALAPPDATA = path.join(profileDir, 'localappdata')
  const desktopProfile = path.join(process.env.LOCALAPPDATA, 'RealMinute', 'Desktop')
  fs.mkdirSync(desktopProfile, { recursive: true })
  if (options.config) {
    const cfgPath = getConfigPath(desktopProfile)
    fs.mkdirSync(path.dirname(cfgPath), { recursive: true })
    fs.writeFileSync(cfgPath, JSON.stringify(options.config), 'utf8')
  }

  const state = {
    cookies: new Map(),
    localStorage: new Map(),
    clearStorageCalls: 0,
    clearedStorages: [],
    clearCacheCalls: 0,
    windowOptions: null,
    windowOpenHandler: null,
    permissionCheckHandler: null,
    permissionRequestHandler: null,
    beforeRequestHandler: null,
    completedHandler: null,
    errorOccurredHandler: null,
    currentUrl: '',
    lastLoadCall: null,
    lastHtml: '',
    lastStatus: 0,
    errors: [],
    dialogs: [],
    consents: [],
    probeCount: 0,
    closedCount: 0,
    quitCount: 0,
    spawnCalls: []
  }

  const waitForLoad = () => new Promise(resolve => {
    state._resolveLoad = resolve
  })
  const initialLoad = options.waitForInitialLoad ? waitForLoad() : null

  function emitWillNavigate(url) {
    const event = makePreventableEvent()
    contents.emit('will-navigate', event, url)
    return !event.defaultPrevented
  }

  function emitWillRedirect(url) {
    const event = makePreventableEvent()
    contents.emit('will-redirect', event, url)
    return !event.defaultPrevented
  }

  function checkBeforeRequest(details) {
    let result = { cancel: false }
    if (state.beforeRequestHandler) {
      state.beforeRequestHandler(details, res => {
        if (res) result = res
      })
    }
    return !result.cancel
  }

  function cookieHeaderFor(urlStr) {
    const host = new URL(urlStr).origin
    const jar = state.cookies.get(host)
    if (!jar || jar.size === 0) return ''
    return [...jar.entries()].map(([k, v]) => `${k}=${v}`).join('; ')
  }

  function storeSetCookie(urlStr, setCookieHeader) {
    if (!setCookieHeader) return
    const list = Array.isArray(setCookieHeader) ? setCookieHeader : [setCookieHeader]
    if (list.length === 0) return
    const host = new URL(urlStr).origin
    if (!state.cookies.has(host)) state.cookies.set(host, new Map())
    const jar = state.cookies.get(host)
    for (const line of list) {
      const [pair, ...attrs] = line.split(';')
      const idx = pair.indexOf('=')
      if (idx === -1) continue
      const key = pair.slice(0, idx).trim()
      const value = pair.slice(idx + 1).trim()
      if (attrs.some(a => /max-age=0/i.test(a.trim())) || value === '') jar.delete(key)
      else jar.set(key, value)
    }
    if (jar.size === 0) state.cookies.delete(host)
  }

  async function navigate(url, opts = {}) {
    const method = opts.method || 'GET'
    const isRedirect = Boolean(opts.isRedirect)
    if (!checkBeforeRequest({ url, method, resourceType: 'mainFrame' })) {
      return { blocked: true, stage: 'beforeRequest' }
    }
    if (isRedirect ? !emitWillRedirect(url) : !emitWillNavigate(url)) {
      return { blocked: true, stage: isRedirect ? 'willRedirect' : 'willNavigate' }
    }
    const parsed = new URL(url)
    if (parsed.protocol === 'https:') {
      state.currentUrl = url
      state.lastStatus = 200
      state.lastHtml = '<form id="idp-login">Login</form>'
      const resolveLoad = state._resolveLoad
      state._resolveLoad = null
      resolveLoad?.()
      return { blocked: false, url, status: 200 }
    }

    const headers = {}
    const cookie = cookieHeaderFor(url)
    if (cookie) headers.Cookie = cookie
    if (opts.body) headers['Content-Type'] = 'application/x-www-form-urlencoded'
    if (opts.extraHeaders) {
      for (const line of opts.extraHeaders.split('\r\n')) {
        const idx = line.indexOf(':')
        if (idx > 0) headers[line.slice(0, idx).trim()] = line.slice(idx + 1).trim()
      }
    }

    const resp = await fetch(url, {
      method,
      headers,
      body: opts.body,
      redirect: 'manual'
    })
    storeSetCookie(url, resp.headers.getSetCookie?.() ?? resp.headers.get('set-cookie'))
    if (resp.status >= 300 && resp.status < 400) {
      const location = resp.headers.get('location')
      const nextUrl = new URL(location, url).toString()
      return navigate(nextUrl, { isRedirect: true })
    }
    const text = await resp.text()
    state.currentUrl = url
    state.lastStatus = resp.status
    state.lastHtml = text
    state.completedHandler?.({ url, resourceType: 'mainFrame', statusCode: resp.status })
    const resolveLoad = state._resolveLoad
    state._resolveLoad = null
    resolveLoad?.()
    return { blocked: false, url, status: resp.status, body: text }
  }

  const session = new EventEmitter()
  session.webRequest = {
    onBeforeRequest(fn) { state.beforeRequestHandler = fn },
    onBeforeSendHeaders(fn) { state.beforeSendHeadersHandler = fn },
    onCompleted(fn) { state.completedHandler = fn },
    onErrorOccurred(fn) { state.errorOccurredHandler = fn }
  }
  session.setPermissionCheckHandler = fn => { state.permissionCheckHandler = fn }
  session.setPermissionRequestHandler = fn => { state.permissionRequestHandler = fn }
  session.setDisplayMediaRequestHandler = fn => { state.displayMediaHandler = fn }
  session.clearStorageData = async options => {
    state.clearedStorages.push(options?.storages)
    state.clearStorageCalls++
    state.cookies.clear()
    state.localStorage.clear()
  }
  session.clearCache = async () => {
    state.clearCacheCalls++
  }

  const contents = new EventEmitter()
  contents.session = session
  contents.getURL = () => state.currentUrl
  contents.isDestroyed = () => false
  contents.setWindowOpenHandler = fn => { state.windowOpenHandler = fn }
  contents.executeJavaScript = async code => {
    state.probeCount++
    return options.probe(code)
  }

  class FakeBrowserWindow extends EventEmitter {
    constructor(opts) {
      super()
      state.windowOptions = opts
      this.webContents = contents
      state.window = this
    }
    close() {
      const event = makePreventableEvent()
      this.emit('close', event)
      if (event.defaultPrevented) return
      const unload = makePreventableEvent()
      if (options.pageBlocksUnload) {
        contents.emit('will-prevent-unload', unload)
        if (!unload.defaultPrevented) return
      }
      state.closedCount++
      this.emit('closed')
    }
    loadURL(url, opts) {
      state.lastLoadCall = { url, opts }
      if (options.loadRejectCode) {
        return Promise.reject(Object.assign(new Error('load'), { code: options.loadRejectCode }))
      }
      return navigate(url, opts)
    }
    isMinimized() { return false }
    isDestroyed() { return false }
    restore() {}
    focus() {}
    show() {}
  }

  const fakeApp = new EventEmitter()
  fakeApp.setPath = () => {}
  fakeApp.requestSingleInstanceLock = () => true
  fakeApp.quit = () => {
    state.quitCount++
    if (!options.quitClosesWindow || state.closedCount) return
    const event = makePreventableEvent()
    fakeApp.emit('before-quit', event)
    if (!event.defaultPrevented) state.window?.close()
  }
  fakeApp.whenReady = () => Promise.resolve()

  const fakeElectron = {
    app: fakeApp,
    BrowserWindow: FakeBrowserWindow,
    dialog: {
      showErrorBox(_title, message) { state.errors.push(message) },
      showMessageBoxSync(_window, box) {
        state.dialogs.push(box)
        return options.dialogAnswer ?? 1
      },
      showMessageBox(_window, box) {
        return new Promise((resolve, reject) => state.consents.push({ box, resolve, reject }))
      }
    },
    Menu: { setApplicationMenu() {} }
  }

  const fakeChild = new EventEmitter()
  fakeChild.stdin = new EventEmitter()
  fakeChild.stdin.write = () => {}
  fakeChild.stdin.end = () => {}
  fakeChild.stdout = new EventEmitter()
  fakeChild.stderr = new EventEmitter()

  const fakeChildProcess = {
    spawn(...args) {
      state.spawnCalls.push(args)
      queueMicrotask(() => fakeChild.stdout.emit('data', Buffer.from('http://127.0.0.1:49999\n')))
      return fakeChild
    }
  }

  const origLoad = Module._load
  const mainPath = require.resolve('./main.cjs')
  delete require.cache[mainPath]
  Module._load = function (request, parent, isMain) {
    if (request === 'electron') return fakeElectron
    if (request === 'node:child_process' && options.fakeSpawn) return fakeChildProcess
    return origLoad.call(this, request, parent, isMain)
  }

  try {
    require(mainPath)
    await new Promise(resolve => setImmediate(resolve))
    await new Promise(resolve => setImmediate(resolve))
    if (initialLoad) await initialLoad
  } finally {
    Module._load = origLoad
    if (previousLocalAppData === undefined) delete process.env.LOCALAPPDATA
    else process.env.LOCALAPPDATA = previousLocalAppData
  }

  return {
    state,
    contents,
    session,
    navigate,
    checkBeforeRequest,
    cookieHeaderFor,
    waitForLoad,
    emitWillNavigate,
    emitWillRedirect
  }
}

function withTempDir(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-oidc-'))
  return Promise.resolve(fn(dir)).finally(() => fs.rmSync(dir, { recursive: true, force: true }))
}

test('enterprise-connect allows OIDC login, isolates permissions/preload/downloads, handles single logout and re-login', async () => {
  const fakeServer = createFakeServer()
  const origin = await fakeServer.listen()
  try {
    await withTempDir(async dir => {
      const harness = await runMainWithFakeElectron(dir, {
        waitForInitialLoad: true,
        config: {
          schema: 1,
          mode: 'enterprise-connect',
          shared_pc_account: false,
          external_access: false,
          server_url: origin,
          login_origins: ['https://idp.example']
        }
      })
      const { state, contents, session, navigate, checkBeforeRequest, cookieHeaderFor, waitForLoad } = harness

      assert.equal(state.windowOptions.webPreferences.sandbox, true)
      assert.equal(state.windowOptions.webPreferences.contextIsolation, true)
      assert.equal(state.windowOptions.webPreferences.nodeIntegration, false)
      assert.equal(state.windowOptions.webPreferences.devTools, false)
      assert.equal('preload' in state.windowOptions.webPreferences, false)
      assert.equal(state.windowOptions.webPreferences.partition, 'persist:realminute-enterprise')

      assert.equal(state.currentUrl, 'https://idp.example/authorize?client_id=realminute')
      assert.equal(state.errors.length, 0)

      assert.equal(checkBeforeRequest({ url: 'https://idp.example/login.css', resourceType: 'stylesheet' }), true)
      assert.equal(checkBeforeRequest({ url: 'https://idp.example/login.js', resourceType: 'script' }), true)
      assert.equal(checkBeforeRequest({ url: 'data:image/png;base64,aa', resourceType: 'image' }), true)
      assert.equal(checkBeforeRequest({ url: 'http://idp.example/insecure.js', resourceType: 'script' }), false)
      assert.equal(checkBeforeRequest({ url: 'wss://idp.example/socket', resourceType: 'webSocket' }), false)
      assert.equal(checkBeforeRequest({ url: 'data:text/html,<script>1</script>', resourceType: 'subFrame' }), false)
      assert.equal(checkBeforeRequest({ url: 'javascript:alert(1)', resourceType: 'mainFrame' }), false)
      assert.equal(checkBeforeRequest({ url: 'file:///etc/passwd', resourceType: 'mainFrame' }), false)
      assert.equal(checkBeforeRequest({ url: 'http://evil.example/login', resourceType: 'mainFrame' }), false)

      assert.equal(
        state.permissionCheckHandler(contents, 'media', 'https://idp.example', { mediaType: 'audio' }),
        false
      )
      assert.equal(
        state.permissionCheckHandler(contents, 'media', origin, { mediaType: 'audio' }),
        false
      )
      let granted = null
      state.permissionRequestHandler(contents, 'media', value => { granted = value }, {
        requestingUrl: 'https://idp.example/authorize',
        mediaTypes: ['audio']
      })
      assert.equal(granted, false)

      assert.deepEqual(state.windowOpenHandler({ url: 'https://idp.example/popup' }), { action: 'deny' })
      const downloadBlocked = urlChain => {
        const event = makePreventableEvent()
        session.emit('will-download', event, { getURLChain: () => urlChain })
        return event.defaultPrevented
      }
      assert.equal(downloadBlocked(['https://idp.example/file']), true)
      const webviewEvent = makePreventableEvent()
      contents.emit('will-attach-webview', webviewEvent)
      assert.equal(webviewEvent.defaultPrevented, true)

      state.cookies.set('https://idp.example', new Map([['idp_session', 'alice-sso']]))
      const aliceLogin = await navigate(`${origin}/oauth2/callback?code=code-alice`, { isRedirect: true })
      assert.equal(aliceLogin.blocked, false)
      assert.equal(state.currentUrl, `${origin}/`)
      assert.match(state.lastHtml, /alice@example\.com/)

      assert.equal(
        state.permissionCheckHandler(contents, 'media', origin, { mediaType: 'audio' }),
        true
      )
      assert.equal(
        state.permissionCheckHandler(contents, 'geolocation', origin, {}),
        false
      )
      state.permissionRequestHandler(contents, 'media', value => { granted = value }, {
        requestingUrl: `${origin}/`,
        mediaTypes: ['audio']
      })
      assert.equal(granted, true)
      assert.equal(checkBeforeRequest({ url: 'https://idp.example/tracker.js', resourceType: 'script' }), false)
      assert.equal(checkBeforeRequest({ url: 'https://other.example/beacon', resourceType: 'xhr' }), false)
      assert.equal(downloadBlocked([`${origin}/api/meetings/minutes/export`]), false)
      assert.equal(downloadBlocked([`blob:${origin}/3f1c`]), false)
      assert.equal(downloadBlocked([`${origin}/file`, 'https://other.example/file']), true)

      const badLogout = await navigate(`${origin}/logout`, { method: 'POST', body: 'csrf=wrong' })
      assert.equal(badLogout.status, 403)
      assert.equal(state.clearStorageCalls, 0)
      assert.equal(state.cookies.get('https://idp.example')?.get('idp_session'), 'alice-sso')

      const reloaded = waitForLoad()
      const logoutRes = await navigate(`${origin}/logout`, { method: 'POST', body: 'csrf=csrf-alice-synthetic' })
      assert.equal(logoutRes.blocked, true)
      assert.equal(logoutRes.stage, 'willRedirect')
      await reloaded

      assert.equal(state.clearStorageCalls, 1)
      assert.equal(state.clearCacheCalls, 1)
      assert.equal(state.cookies.size, 0)
      assert.equal(fakeServer.sessions.size, 0)
      assert.equal(state.currentUrl, 'https://idp.example/authorize?client_id=realminute')

      const bobLogin = await navigate(`${origin}/oauth2/callback?code=code-bob`, { isRedirect: true })
      assert.equal(bobLogin.blocked, false)
      assert.equal(state.currentUrl, `${origin}/`)
      assert.match(state.lastHtml, /bob@example\.com/)
      fakeServer.setLogoutMode('static-200')
      const staticReloaded = new Promise(resolve => {
        const check = () => {
          if (state.currentUrl === 'https://idp.example/authorize?client_id=realminute') resolve()
          else state._resolveLoad = check
        }
        state._resolveLoad = check
      })
      await navigate(`${origin}/logout`, { method: 'POST', body: 'csrf=csrf-bob-synthetic' })
      await staticReloaded

      assert.equal(state.clearStorageCalls, 2)
      assert.equal(state.clearCacheCalls, 2)
      assert.equal(state.cookies.size, 0)
      assert.equal(state.currentUrl, 'https://idp.example/authorize?client_id=realminute')
    })
  } finally {
    await fakeServer.close()
  }
})

test('personal mode remains unchanged and blocks external https navigation', async () => {
  await withTempDir(async dir => {
    const harness = await runMainWithFakeElectron(dir, { fakeSpawn: true })
    const { state, checkBeforeRequest, emitWillNavigate, emitWillRedirect } = harness

    assert.equal(state.spawnCalls.length, 1)
    assert.equal(state.windowOptions.webPreferences.partition, 'persist:realminute')
    assert.match(state.lastLoadCall.url, /^http:\/\/127\.0\.0\.1:49999\/launch$/)
    assert.match(state.lastLoadCall.opts.extraHeaders, /^X-App-Start: [0-9a-f]{64}\r\n$/)

    assert.equal(emitWillNavigate('https://idp.example/authorize'), false)
    assert.equal(emitWillRedirect('https://idp.example/authorize'), false)
    assert.equal(checkBeforeRequest({ url: 'https://idp.example/authorize', resourceType: 'mainFrame' }), false)
    assert.equal(checkBeforeRequest({ url: 'http://127.0.0.1:49999/api/health', resourceType: 'xhr' }), true)
  })
})

test('personal mode passes the configured data_dir to the local server', async () => {
  await withTempDir(async dir => {
    const dataDir = path.join(dir, 'records')
    const { state } = await runMainWithFakeElectron(dir, {
      fakeSpawn: true,
      config: { schema: 1, mode: 'personal', data_dir: dataDir }
    })
    const args = state.spawnCalls[0][1]
    assert.equal(args[args.indexOf('--data') + 1], dataDir)
    assert.equal(fs.statSync(dataDir).isDirectory(), true)
  })
})

const enterpriseConfig = {
  schema: 1,
  mode: 'enterprise-connect',
  shared_pc_account: false,
  external_access: false,
  server_url: 'https://minutes.example',
  login_origins: ['https://idp.example']
}

test('enterprise-connect keeps running when a sign-in page interrupts the load with its own redirect', async () => {
  for (const [loadRejectCode, errors] of [['ERR_ABORTED', 0], ['ERR_CONNECTION_REFUSED', 1]]) {
    await withTempDir(async dir => {
      const { state } = await runMainWithFakeElectron(dir, { config: enterpriseConfig, loadRejectCode })
      assert.equal(state.errors.length, errors, loadRejectCode)
    })
  }
})

test('enterprise-connect does not let an external page veto closing the window', async () => {
  await withTempDir(async dir => {
    const { state, contents } = await runMainWithFakeElectron(dir, { config: enterpriseConfig, loadRejectCode: 'ERR_ABORTED' })
    const unload = url => {
      state.currentUrl = url
      const event = makePreventableEvent()
      contents.emit('will-prevent-unload', event)
      return event.defaultPrevented
    }
    assert.equal(unload('https://idp.example/trap'), true)
    assert.equal(unload('https://minutes.example/meetings'), false)
  })
})

test('enterprise-connect cancels an external worker request to the server', async () => {
  await withTempDir(async dir => {
    const { state } = await runMainWithFakeElectron(dir, { config: enterpriseConfig, loadRejectCode: 'ERR_ABORTED' })
    state.currentUrl = 'https://idp.example/authorize'
    const cancelled = mode => {
      let result
      state.beforeSendHeadersHandler(
        { url: 'https://minutes.example/meetings', requestHeaders: { 'Sec-Fetch-Mode': mode } },
        value => { result = value })
      return result.cancel
    }
    assert.equal(cancelled('no-cors'), true)
    assert.equal(cancelled('navigate'), false)
  })
})

async function closeSharedWindow(dir, options) {
  const harness = await runMainWithFakeElectron(dir, {
    ...options,
    fakeSpawn: true,
    config: {
      schema: 1,
      mode: 'enterprise-connect',
      shared_pc_account: true,
      server_url: 'https://minutes.example',
      login_origins: ['https://idp.example']
    }
  })
  const { state } = harness
  state.currentUrl = options.currentUrl ?? 'https://minutes.example/'
  state.window.close()
  state.window.close()
  while (!state.dialogs.length) await new Promise(resolve => setImmediate(resolve))
  return harness
}

function fakeIndexedDB() {
  const databases = new Map()
  const later = fn => setImmediate(fn)
  const request = (target, result) => Object.assign(target, { result })
  const connect = stores => ({
    createObjectStore(name, { keyPath }) { stores.set(name, { keyPath, rows: new Map() }) },
    transaction() {
      const transaction = {
        objectStore(name) {
          const { keyPath, rows } = stores.get(name)
          const key = row => JSON.stringify([keyPath].flat().map(part => row[part]))
          return {
            put: row => request({}, rows.set(key(row), row)),
            delete: id => request({}, rows.delete(JSON.stringify([id]))),
            count: () => request({}, rows.size)
          }
        }
      }
      later(() => transaction.oncomplete())
      return transaction
    },
    close() {}
  })
  return {
    databases: async () => [...databases.keys()].map(name => ({ name })),
    open(name) {
      const created = !databases.has(name)
      if (created) databases.set(name, new Map())
      const opening = request({}, connect(databases.get(name)))
      later(() => {
        if (created) opening.onupgradeneeded?.()
        opening.onsuccess()
      })
      return opening
    }
  }
}

test('shared PC: the close warning sees what the web app really stores on the device', () => withTempDir(async dir => {
  const indexedDB = fakeIndexedDB()
  const previous = globalThis.indexedDB
  globalThis.indexedDB = indexedDB
  try {
    const { outbox } = await import('../web/src/lib/outbox.ts')
    const probe = code => vm.runInNewContext(code, { indexedDB })
    const asked = async name => (await closeSharedWindow(path.join(dir, name), { probe, dialogAnswer: 0 })).state.dialogs[0].message

    assert.match(await asked('nothing'), /녹음과 저장이 끝났나요/)
    await outbox.putJob({ key: 'job-1' })
    assert.match(await asked('queued'), /보내지 못한 녹음이 있습니다/)
    await outbox.delJob('job-1')
    await outbox.putChunk({ sid: 's1', seq: 0 })
    assert.match(await asked('chunk'), /보내지 못한 녹음이 있습니다/)
  } finally {
    globalThis.indexedDB = previous
  }
}))

test('shared PC: closing with unsent recordings warns and can be cancelled', () => withTempDir(async dir => {
  const { state } = await closeSharedWindow(dir, { probe: () => true, dialogAnswer: 0 })

  assert.equal(state.dialogs.length, 1)
  assert.match(state.dialogs[0].message, /보내지 못한 녹음이 있습니다/)
  assert.match(state.dialogs[0].detail, /이 PC에 남습니다/)
  assert.deepEqual(state.dialogs[0].buttons, ['계속 사용', '종료'])
  assert.equal(state.dialogs[0].cancelId, 0)
  assert.equal(state.closedCount, 0)
  assert.equal(state.clearStorageCalls, 0)
}))

test('closing on a PC that is not shared names unsaved memos', () => withTempDir(async dir => {
  const { state } = await runMainWithFakeElectron(dir, { fakeSpawn: true, config: enterpriseConfig, probe: () => false, dialogAnswer: 0 })
  state.currentUrl = 'https://minutes.example/'
  state.window.close()

  assert.match(state.dialogs[0].detail, /저장하지 못한 메모/)
  assert.equal(state.closedCount, 0)
}))

test('shared PC: every close warning says unsent memos are deleted', () => withTempDir(async dir => {
  const found = { nothing: () => false, unsent: () => true, unchecked: () => { throw new Error('Synthetic probe failure') } }
  for (const [name, probe] of Object.entries(found)) {
    const { state } = await closeSharedWindow(path.join(dir, name), { probe, dialogAnswer: 0 })
    assert.match(state.dialogs[0].detail, /보내지 못한 메모[^.]*사라/, name)
  }
}))

test('shared PC: closing clears the sign-in but never the kept recordings', () => withTempDir(async dir => {
  const { state } = await closeSharedWindow(dir, { probe: () => true, dialogAnswer: 1 })

  assert.ok(state.clearedStorages.length > 0)
  for (const storages of state.clearedStorages) {
    assert.ok(storages?.includes('cookies'))
    assert.equal(storages.includes('indexdb'), false)
  }
}))

test('shared PC: confirming the unsent warning closes and wipes even if the server page blocks unload', () => withTempDir(async dir => {
  const { state } = await closeSharedWindow(dir, { probe: () => true, dialogAnswer: 1, pageBlocksUnload: true })

  assert.equal(state.closedCount, 1)
  assert.equal(state.clearStorageCalls, 1)
}))

test('shared PC: without unsent recordings the server page can still hold the window', () => withTempDir(async dir => {
  const { state } = await closeSharedWindow(dir, { probe: () => false, dialogAnswer: 1, pageBlocksUnload: true })

  assert.doesNotMatch(state.dialogs[0].message, /보내지 못한/)
  assert.equal(state.closedCount, 0)
}))

test('shared PC: an unreadable device store warns instead of claiming nothing is left', () => withTempDir(async dir => {
  const { state } = await closeSharedWindow(dir, { probe: () => { throw new Error('closed') }, dialogAnswer: 0 })

  assert.match(state.dialogs[0].message, /확인하지 못했습니다/)
  assert.equal(state.closedCount, 0)
}))

test('shared PC: an external page is never asked about recordings and cannot block the close', () => withTempDir(async dir => {
  const { state } = await closeSharedWindow(dir, {
    probe: () => false, dialogAnswer: 1, pageBlocksUnload: true, currentUrl: 'https://idp.example/login'
  })

  assert.equal(state.probeCount, 0)
  assert.match(state.dialogs[0].message, /확인하지 못했습니다/)
  assert.equal(state.closedCount, 1)
}))

for (const sharedPcAccount of [false, true]) {
  test(`enterprise-connect with the server off quits after the message without a close question (shared PC: ${sharedPcAccount})`, async () => {
    await withTempDir(async dir => {
      const { state } = await runMainWithFakeElectron(dir, {
        quitClosesWindow: true,
        loadRejectCode: 'ERR_CONNECTION_REFUSED',
        dialogAnswer: 0,
        probe: async () => false,
        config: {
          schema: 1,
          mode: 'enterprise-connect',
          shared_pc_account: sharedPcAccount,
          external_access: false,
          server_url: 'http://127.0.0.1:9',
          login_origins: []
        }
      })
      while (!state.closedCount && !state.dialogs.length) await new Promise(resolve => setImmediate(resolve))

      assert.equal(state.errors.length, 1)
      assert.deepEqual(state.dialogs, [])
      assert.equal(state.closedCount, 1)
    })
  })
}

test('enterprise-connect still asks before closing when a failure leaves the meeting page open', async () => {
  const fakeServer = createFakeServer()
  const origin = await fakeServer.listen()
  try {
    await withTempDir(async dir => {
      const { state, contents } = await runMainWithFakeElectron(dir, {
        waitForInitialLoad: true,
        quitClosesWindow: true,
        dialogAnswer: 0,
        config: {
          schema: 1,
          mode: 'enterprise-connect',
          shared_pc_account: false,
          external_access: false,
          server_url: origin,
          login_origins: ['https://idp.example']
        }
      })
      state.currentUrl = `${origin}/`
      contents.emit('did-navigate', {}, state.currentUrl)
      contents.emit('will-redirect', makePreventableEvent(), 'https://unlisted.example/login', false, true)

      assert.equal(state.errors.length, 1)
      assert.equal(state.dialogs.length, 1)
      assert.equal(state.closedCount, 0)
    })
  } finally {
    await fakeServer.close()
  }
})

async function openMeetingPage(run, options = {}) {
  const fakeServer = createFakeServer()
  const origin = await fakeServer.listen()
  try {
    await withTempDir(async dir => {
      const harness = await runMainWithFakeElectron(dir, {
        waitForInitialLoad: true,
        quitClosesWindow: true,
        dialogAnswer: 0,
        probe: async () => false,
        ...options,
        config: {
          schema: 1,
          mode: 'enterprise-connect',
          shared_pc_account: true,
          external_access: false,
          server_url: origin,
          login_origins: ['https://idp.example']
        }
      })
      harness.state.currentUrl = `${origin}/`
      harness.contents.emit('did-navigate', {}, harness.state.currentUrl)
      await run({ ...harness, origin })
    })
  } finally {
    await fakeServer.close()
  }
}
const settle = () => new Promise(resolve => setImmediate(resolve))

test('shared PC: a refused address on the sign-in page still warns about unsent recordings', async () => {
  await openMeetingPage(async ({ state, contents }) => {
    state.currentUrl = 'https://idp.example/authorize'
    contents.emit('did-navigate', {}, state.currentUrl)
    contents.emit('will-redirect', makePreventableEvent(), 'https://unlisted.example/login', false, true)
    await settle()
    state.window.close()
    await settle()

    assert.equal(state.errors.length, 1)
    assert.equal(state.dialogs.length, 2)
    for (const box of state.dialogs) assert.match(box.message, /보내지 못한 녹음이 있는지 확인하지 못했습니다/)
    assert.equal(state.closedCount, 0)
    assert.equal(state.clearStorageCalls, 0)
  })
})

test('shared PC: an opened meeting page that fails to load still warns before closing', async () => {
  await openMeetingPage(async ({ state, contents, origin }) => {
    contents.emit('did-fail-load', {}, -102, 'ERR_CONNECTION_REFUSED', `${origin}/`, true)
    await settle()

    assert.equal(state.errors.length, 1)
    assert.equal(state.dialogs.length, 1)
    assert.equal(state.closedCount, 0)
    assert.equal(state.clearStorageCalls, 0)
  })
})

test('shared PC: a crashed meeting page quits without a close question', async () => {
  await openMeetingPage(async ({ state, contents }) => {
    contents.emit('render-process-gone', {}, { reason: 'crashed' })
    await settle()

    assert.equal(state.errors.length, 1)
    assert.deepEqual(state.dialogs, [])
    assert.equal(state.closedCount, 1)
  })
})

for (const mode of ['personal', 'enterprise-connect']) {
  test(`${mode}: only the app's own origin may show notifications`, () => withTempDir(async dir => {
    const fakeServer = createFakeServer()
    const listening = await fakeServer.listen()
    try {
      const enterprise = mode === 'enterprise-connect'
      const { state, contents } = await runMainWithFakeElectron(dir, enterprise ? {
        waitForInitialLoad: true,
        config: {
          schema: 1, mode, shared_pc_account: false, external_access: false,
          server_url: listening, login_origins: ['https://idp.example']
        }
      } : { fakeSpawn: true })
      const origin = enterprise ? listening : 'http://127.0.0.1:49999'
      const check = (wc, permission, from) => state.permissionCheckHandler(wc, permission, from, {})
      const request = (wc, permission, requestingUrl) => {
        let granted
        state.permissionRequestHandler(wc, permission, value => { granted = value }, { requestingUrl })
        return granted
      }
      const other = 'https://other.example'
      state.currentUrl = `${origin}/`
      assert.equal(check(null, 'notifications', `${origin}/`), false)
      assert.equal(check(contents, 'notifications', origin), true)
      assert.equal(request(contents, 'notifications', `${origin}/`), true)

      assert.equal(check(null, 'notifications', `${other}/`), false)
      assert.equal(check(contents, 'notifications', other), false)
      assert.equal(check({}, 'notifications', origin), false)
      assert.equal(request(contents, 'notifications', `${other}/frame`), false)
      assert.equal(request({}, 'notifications', `${origin}/`), false)
      for (const permission of ['geolocation', 'clipboard-read', 'openExternal']) {
        assert.equal(check(contents, permission, origin), false)
        assert.equal(check(null, permission, origin), false)
        assert.equal(request(contents, permission, `${origin}/`), false)
      }
      assert.equal(state.permissionCheckHandler(null, 'media', origin, { mediaType: 'audio' }), false)

      if (enterprise) {
        state.currentUrl = 'https://idp.example/authorize'
        assert.equal(check(contents, 'notifications', origin), false)
        assert.equal(request(contents, 'notifications', `${origin}/`), false)
      }
    } finally {
      await fakeServer.close()
    }
  }))
}

for (const mode of ['personal', 'enterprise-connect']) {
  test(`${mode}: the app's own screen may copy, and shares screen and sound only with consent`, () => withTempDir(async dir => {
    const fakeServer = createFakeServer()
    const listening = await fakeServer.listen()
    try {
      const enterprise = mode === 'enterprise-connect'
      const { state, contents } = await runMainWithFakeElectron(dir, enterprise ? {
        waitForInitialLoad: true,
        config: {
          schema: 1, mode, shared_pc_account: false, external_access: false,
          server_url: listening, login_origins: ['https://idp.example']
        }
      } : { fakeSpawn: true })
      const origin = enterprise ? listening : 'http://127.0.0.1:49999'
      state.currentUrl = `${origin}/`
      const request = (wc, permission, requestingUrl) => {
        let granted
        state.permissionRequestHandler(wc, permission, value => { granted = value }, { requestingUrl })
        return granted
      }
      const check = (permission, from) => state.permissionCheckHandler(contents, permission, from, {})
      assert.equal(request(contents, 'clipboard-sanitized-write', `${origin}/`), true)
      assert.equal(check('clipboard-sanitized-write', origin), true)
      assert.equal(request({}, 'clipboard-sanitized-write', `${origin}/`), false)
      assert.equal(request(contents, 'clipboard-read', `${origin}/`), false)
      for (const url of [`${origin}0/`, origin.replace('http:', 'https:') + '/', 'https://idp.example/authorize']) {
        assert.equal(request(contents, 'clipboard-sanitized-write', url), false, url)
      }
      assert.equal(check('clipboard-sanitized-write', 'https://idp.example'), false)

      const capture = (wc = contents, requestingUrl = `${origin}/`, mediaTypes = ['audio', 'video']) => {
        const asked = { granted: undefined }
        state.permissionRequestHandler(wc, 'display-capture', value => { asked.granted = value }, { requestingUrl, mediaTypes })
        return asked
      }
      const answer = async response => {
        state.consents.at(-1).resolve({ response })
        await settle()
      }

      assert.equal(check('display-capture', origin), false)
      for (const url of [`${origin}0/`, origin.replace('http:', 'https:') + '/', 'https://idp.example/authorize']) {
        assert.equal(capture(contents, url).granted, false, url)
      }
      assert.equal(capture({}).granted, false)
      assert.equal(state.consents.length, 0)

      const first = capture()
      assert.equal(first.granted, undefined)
      const { box } = state.consents[0]
      assert.match(box.message, /화면과 소리/)
      assert.equal(box.buttons[box.defaultId], '취소')
      assert.equal(box.buttons[box.cancelId], '취소')
      assert.equal(capture().granted, false, 'a second request while the question is open')
      assert.equal(state.consents.length, 1)
      await answer(0)
      assert.equal(first.granted, false)

      const second = capture()
      await answer(1)
      assert.equal(second.granted, true)

      const third = capture()
      assert.equal(state.consents.length, 3, 'consent is not remembered')
      state.currentUrl = 'https://idp.example/authorize'
      await answer(1)
      assert.equal(third.granted, false, 'the page changed while the question was open')
      state.currentUrl = `${origin}/`

      const failed = capture()
      state.consents.at(-1).reject(new Error('no dialog'))
      await settle()
      assert.equal(failed.granted, false)
      capture()
      assert.equal(state.consents.length, 5)
      await answer(0)

      const share = request => {
        let streams
        state.displayMediaHandler(request, value => { streams = value })
        return streams
      }
      const frame = { url: `${origin}/` }
      assert.deepEqual(share({ frame, audioRequested: true }), { video: frame, audio: 'loopback' })
      assert.equal(share({ frame: { url: `${origin}0/` }, audioRequested: true }), null)
      assert.equal(share({ frame: null, audioRequested: true }), null)
      assert.equal(share({ frame, audioRequested: false }), null)

      if (enterprise) {
        state.currentUrl = 'https://idp.example/authorize'
        assert.equal(request(contents, 'clipboard-sanitized-write', `${origin}/`), false)
        assert.equal(check('clipboard-sanitized-write', origin), false)
      }
    } finally {
      await fakeServer.close()
    }
  }))
}

test('shared PC: a run that never cleaned up is cleared before the next person sees the page', () => withTempDir(async dir => {
  const config = {
    schema: 1, mode: 'enterprise-connect', shared_pc_account: true,
    server_url: 'https://minutes.example', login_origins: ['https://idp.example']
  }
  const first = await runMainWithFakeElectron(dir, { fakeSpawn: true, config })
  assert.equal(first.state.clearStorageCalls, 0)
  const second = await runMainWithFakeElectron(dir, { fakeSpawn: true, config })
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(second.state.clearStorageCalls, 1)
  assert.equal(second.state.clearedStorages[0].includes('indexdb'), false)
}))

const realFetch = globalThis.fetch
test('personal shared PC: a restart finds the unsent recordings and no sign-in from the last run', () => withTempDir(async dir => {
  const config = { schema: 1, mode: 'personal', shared_pc_account: true, server_port: 19123 }
  globalThis.fetch = async () => new Response('')
  const launch = async () => {
    const { state } = await runMainWithFakeElectron(dir, { fakeSpawn: true, config, probe: () => true, dialogAnswer: 1 })
    await new Promise(resolve => setImmediate(resolve))
    const args = state.spawnCalls[0][1]
    return { state, partition: state.windowOptions.webPreferences.partition, port: args[args.indexOf('--port') + 1] }
  }

  const first = await launch()
  assert.equal(first.state.clearStorageCalls, 1, 'cleared before the page loads')
  first.state.currentUrl = 'http://127.0.0.1:49999/'
  first.state.window.close()
  while (first.state.clearStorageCalls < 2) await new Promise(resolve => setImmediate(resolve))
  assert.match(first.state.dialogs[0].message, /보내지 못한 녹음이 있습니다/)
  const second = await launch()

  assert.match(first.partition, /^persist:/)
  assert.equal(second.partition, first.partition)
  assert.deepEqual([first.port, second.port], ['19123', '19123'])
  for (const storages of [...first.state.clearedStorages, ...second.state.clearedStorages]) {
    assert.ok(storages.includes('cookies') && storages.includes('localstorage'))
    assert.equal(storages.includes('indexdb'), false)
  }
}).finally(() => { globalThis.fetch = realFetch }))

async function closeKeptWindow(dir, pageState, { config = enterpriseConfig, dialogAnswer = 1 } = {}) {
  const harness = await runMainWithFakeElectron(dir, {
    config, fakeSpawn: true, loadRejectCode: 'ERR_ABORTED', dialogAnswer, pageBlocksUnload: true,
    probe: async () => {
      if (pageState instanceof Error) throw pageState
      return pageState
    }
  })
  harness.state.currentUrl = config.mode === 'personal' ? 'http://127.0.0.1:49999/' : 'https://minutes.example/'
  while (!harness.state.window) await new Promise(resolve => setImmediate(resolve))
  harness.contents.emit('did-navigate', {}, harness.state.currentUrl)
  harness.state.window.close()
  for (let i = 0; i < 20; i++) await new Promise(resolve => setImmediate(resolve))
  return harness
}

for (const config of [enterpriseConfig, { schema: 1, mode: 'personal' }]) {
  test(`${config.mode}: a confirmed close leaves although the page holds kept recordings`, () => withTempDir(async dir => {
    const { state } = await closeKeptWindow(dir, 'free', { config })

    assert.equal(state.closedCount, 1)
    assert.equal(state.dialogs.length, 1)
    assert.match(state.dialogs[0].detail, /이 PC에 남/)
    assert.doesNotMatch(state.dialogs[0].detail, /음성.*사라/)
    assert.deepEqual(state.dialogs[0].buttons, ['계속 사용', '종료'])
  }))

  for (const [pageState, message] of [['recording', /녹음 중/], ['unstored', /저장하지 못한 녹음/], [undefined, /닫지 못했습니다/], [new Error('gone'), /닫지 못했습니다/]]) {
    test(`${config.mode}: the window stays and says why when the page reports ${pageState?.message ?? pageState}`, () => withTempDir(async dir => {
      const { state } = await closeKeptWindow(dir, pageState, { config })

      assert.equal(state.closedCount, 0)
      assert.equal(state.dialogs.length, 2)
      assert.match(state.dialogs[1].message, message)
      assert.deepEqual(state.dialogs[1].buttons, ['계속 사용'])
    }))
  }
}

test('a page that refuses to reload is not closed or asked about', () => withTempDir(async dir => {
  const { state, contents } = await runMainWithFakeElectron(dir, { config: enterpriseConfig, loadRejectCode: 'ERR_ABORTED', probe: async () => 'free' })
  state.currentUrl = 'https://minutes.example/'
  const event = makePreventableEvent()
  contents.emit('will-prevent-unload', event)
  await new Promise(resolve => setImmediate(resolve))

  assert.equal(event.defaultPrevented, false)
  assert.equal(state.dialogs.length, 0)
  assert.equal(state.closedCount, 0)
}))
