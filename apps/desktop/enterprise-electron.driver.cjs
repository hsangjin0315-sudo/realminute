const { app, BrowserWindow, dialog } = require('electron')
const fs = require('node:fs')
const path = require('node:path')
const https = require('node:https')

const work = process.env.RM_DRIVER_DIR
const appDir = process.env.RM_APP_DIR || __dirname
const emptyAllowList = process.env.RM_SCENARIO === 'no-login-origins'
const serverOff = process.env.RM_SCENARIO === 'server-off'
const leavesApp = process.env.RM_SCENARIO === 'refused-redirect'
const leavesSignIn = process.env.RM_SCENARIO === 'refused-sign-in'
const deletesAndQuits = process.env.RM_SCENARIO === 'delete-and-quit'
const offline = process.env.RM_SCENARIO === 'offline'
const keepsAccountText = process.env.RM_SCENARIO === 'account-text'
const prepares = /^prepare-(reopen|logout|shared-close)$/.exec(process.env.RM_SCENARIO)?.[1]
const providerDown = process.env.RM_SCENARIO === 'logout-provider-down'
const saved = path.join(work, 'servers.json')
const realQuit = serverOff || leavesApp || leavesSignIn || deletesAndQuits
process.env.LOCALAPPDATA = path.join(work, 'localappdata')
app.commandLine.appendSwitch('ignore-certificate-errors')

const result = { errors: [], downloads: {} }
// With a listener of its own Electron opens no error window on this machine.
process.on('uncaughtException', error => { (result.uncaught ||= []).push(error.message) })
let finished = false
const finish = code => {
  finished = true
  fs.writeFileSync(path.join(work, 'result.json'), JSON.stringify(result))
  app.exit(code)
}
dialog.showErrorBox = (_title, message) => result.errors.push(message)
dialog.showMessageBoxSync = (_window, box) => {
  if (!realQuit) return 1
  result.closeMessage = box.message
  result.closeQuestions = (result.closeQuestions || 0) + 1
  if (deletesAndQuits) {
    result.serverStopped = true
    return 1
  }
  setTimeout(() => {
    result.pageAfterQuestion = window.webContents.getURL() === origin + '/'
    result.urlAfterQuestion = window.webContents.getURL().replace(idp, 'idp')
    finish(0)
  }, 200)
  return 0
}
app.dock?.hide()
app.setLoginItemSettings = () => {}
BrowserWindow.prototype.show = function () {}
if (realQuit) app.on('quit', () => { if (finished) return; result.quit = true; finish(0) })
else app.quit = () => setTimeout(() => finish(0), 200)

let origin, idp, window, account = 'alice'
const tls = { key: fs.readFileSync(path.join(work, 'key.pem')), cert: fs.readFileSync(path.join(work, 'cert.pem')) }
const redirect = (res, location, headers = {}) => { res.writeHead(302, { location, ...headers }); res.end() }
const page = (res, body) => { res.writeHead(200, { 'content-type': 'text/html', 'cache-control': 'no-store' }); res.end(body) }
const userOf = req => (/rm=(\w+)/.exec(req.headers.cookie || '') || [])[1]

const KEEP_ACCOUNT_TEXT = `<script>window.realminuteKeepAccountText = () => { localStorage.removeItem('unowned'); return true }</script>`

function serve(req, res) {
  const url = new URL(req.url, origin)
  if (result.serverStopped) return req.socket.destroy()
  if (url.pathname === '/oauth2/callback') {
    return redirect(res, '/', { 'set-cookie': `rm=${url.searchParams.get('account')}; Path=/; HttpOnly` })
  }
  if (url.pathname === '/logout') { res.writeHead(303, { location: '/oauth2/sign_out' }); return res.end() }
  if (url.pathname === '/oauth2/sign_out' && providerDown) { res.writeHead(502); return res.end('bad gateway') }
  if (url.pathname === '/oauth2/sign_out') return redirect(res, `${idp}/signed-out`, { 'set-cookie': 'rm=; Path=/; Max-Age=0' })
  if (url.pathname === '/leave') return redirect(res, 'https://unlisted.example/')
  if (url.pathname === '/expire') return redirect(res, `${idp}/authorize`)
  if (url.pathname === '/api/meetings/offline-worker.js') {
    res.writeHead(200, { 'content-type': 'text/javascript', 'service-worker-allowed': '/' })
    return res.end(fs.readFileSync(path.join(__dirname, '../../server/src/realminute/offline-worker.js')))
  }
  if (url.pathname === '/meetings-app.js') {
    res.writeHead(200, { 'content-type': 'text/javascript' })
    return res.end(`if (document.getElementById('app')?.dataset.deviceOffline) document.body.innerHTML += '<div id="who">offline</div>'`)
  }
  if (url.pathname === '/meetings-app.css') {
    res.writeHead(200, { 'content-type': 'text/css' })
    return res.end('body {}')
  }
  if (url.pathname === '/file') {
    res.writeHead(200, { 'content-type': 'text/plain', 'content-disposition': 'attachment; filename=minutes.txt' })
    return res.end('synthetic')
  }
  const user = userOf(req)
  if (!user) return redirect(res, `${idp}/authorize`)
  page(res, `<div id="who">${user}</div>${keepsAccountText || process.env.RM_SCENARIO === 'accounts' ? KEEP_ACCOUNT_TEXT : ''}`)
}

function serveLogin(req, res) {
  const url = new URL(req.url, idp)
  if (url.pathname === '/leave') return redirect(res, 'https://unlisted.example/')
  if (url.pathname === '/authorize') return page(res, `<a id="go" href="${origin}/oauth2/callback?account=${account}">go</a>`)
  page(res, 'signed out<script>window.realminuteKeepAccountText = () => true</script>')
}

const listen = handler => new Promise(resolve => {
  const server = https.createServer(tls, handler)
  server.listen(0, '127.0.0.1', () => resolve(server.address().port))
})
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const run = code => window.webContents.executeJavaScript(code, true)
async function until(what, check) {
  for (const end = Date.now() + 8000; Date.now() < end; await sleep(100)) {
    if (await Promise.resolve().then(check).catch(() => false)) return
  }
  throw new Error(`timed out: ${what} at ${window.webContents.getURL()}`)
}
const signedInAs = async name => {
  await until(`login page for ${name}`, () => run('!!document.getElementById("go")'))
  await run('document.getElementById("go").click()')
  await until(`app page for ${name}`, async () => await run('document.getElementById("who")?.textContent') === name)
}
const leaveData = () => run(`(async () => {
  localStorage.setItem('draft', 'private')
  await new Promise((resolve, reject) => {
    const open = indexedDB.open('recordings', 1)
    open.onupgradeneeded = () => open.result.createObjectStore('unsent')
    open.onerror = () => reject(open.error)
    open.onsuccess = () => {
      const write = open.result.transaction('unsent', 'readwrite')
      write.objectStore('unsent').put('audio', 'chunk')
      write.oncomplete = () => { open.result.close(); resolve() }
    }
  })
})()`)
const stored = () => run(`(async () => ({
  draft: localStorage.getItem('draft'),
  databases: (await indexedDB.databases()).map(db => db.name)
}))()`)

async function download(name, code) {
  let outcome = 'none'
  window.webContents.session.once('will-download', (event, item) => {
    outcome = event.defaultPrevented ? 'blocked' : 'allowed'
    if (outcome === 'allowed') item.setSavePath(path.join(work, name))
  })
  await run(code)
  await until(`download ${name}`, () => outcome !== 'none').catch(() => {})
  result.downloads[name] = outcome
}

const prepareOfflineScreen = () => run(`(async () => {
  await navigator.serviceWorker.register('/api/meetings/offline-worker.js', { scope: '/' })
  const worker = (await navigator.serviceWorker.ready).active
  worker.postMessage({ type: 'prepare-recording', script: '/meetings-app.js', style: '/meetings-app.css' })
  while (!await caches.match('/api/meetings/offline-shell')) await new Promise(resolve => setTimeout(resolve, 100))
})()`)

async function scenario() {
  if (emptyAllowList) return
  if (offline) {
    await until('offline screen', async () => await run('document.getElementById("who")?.textContent') === 'offline')
    result.screen = 'offline'
    return
  }
  if (keepsAccountText) {
    await until('login page', () => run('!!document.getElementById("go")'))
    await run(`localStorage.setItem('provider', 'alice')`)
  }
  await signedInAs('alice')
  if (providerDown) {
    await prepareOfflineScreen()
    await run(`const form = Object.assign(document.createElement('form'), { method: 'post', action: '/logout' }); document.body.append(form); form.submit()`)
    await until('sign-in dropped', async () => !(await window.webContents.session.cookies.get({ name: 'rm' })).length).catch(() => {})
    result.cookiesAfterLogout = (await window.webContents.session.cookies.get({ name: 'rm' })).length
    return
  }
  if (keepsAccountText) {
    await run(`localStorage.setItem('draft', 'private'); localStorage.setItem('unowned', 'private')`)
    account = 'bob'
    await run(`const form = Object.assign(document.createElement('form'), { method: 'post', action: '/logout' }); document.body.append(form); form.submit()`)
    await until('login after logout', () => window.webContents.getURL() === `${idp}/authorize`)
    result.cookiesAfterLogout = (await window.webContents.session.cookies.get({ name: 'rm' })).length
    result.leftAtProvider = await run('({ ...localStorage })')
    await signedInAs('bob')
    result.left = await run('({ ...localStorage })')
    return
  }
  if (prepares) {
    await prepareOfflineScreen()
    if (prepares === 'logout') {
      await run(`const form = Object.assign(document.createElement('form'), { method: 'post', action: '/logout' }); document.body.append(form); form.submit()`)
      await until('login after logout', () => window.webContents.getURL() === `${idp}/authorize`)
      result.cookiesAfterLogout = (await window.webContents.session.cookies.get({ name: 'rm' })).length
    }
    if (prepares === 'shared-close') {
      window.close()
      return new Promise(() => {})
    }
    return
  }
  if (leavesApp) {
    await run(`location.href = '/leave'`)
    return new Promise(() => {})
  }
  await leaveData()
  if (deletesAndQuits) {
    await run(`new Promise(resolve => {
      const open = indexedDB.open('enp-minute-outbox', 1)
      open.onupgradeneeded = () => { open.result.createObjectStore('jobs'); open.result.createObjectStore('chunks') }
      open.onsuccess = () => {
        const write = open.result.transaction('chunks', 'readwrite')
        write.objectStore('chunks').put('audio', 'unsent')
        write.oncomplete = () => { open.result.close(); resolve() }
      }
    })`)
    await run(`const send = () => fetch('/api/meetings/chunk', { method: 'POST', body: 'audio', keepalive: true }).catch(() => {})
      setInterval(() => { for (let i = 0; i < 5; i++) send() }, 1)
      addEventListener('pagehide', () => { for (let i = 0; i < 20; i++) send() })`)
    window.close()
    return new Promise(() => {})
  }
  if (leavesSignIn) {
    await run(`location.href = '/expire'`)
    await until('sign-in page', () => window.webContents.getURL() === `${idp}/authorize`)
    await run(`location.href = '/leave'`)
    return new Promise(() => {})
  }

  await download('link', 'location.href = "/file"')
  await download('attribute', `Object.assign(document.createElement('a'), { href: '/file', download: 'a.txt' }).click()`)
  await download('blob', `Object.assign(document.createElement('a'), { href: URL.createObjectURL(new Blob(['x'])), download: 'b.txt' }).click()`)

  await run(`location.href = 'https://unlisted.example/'`)
  await sleep(500)
  result.afterUnlisted = window.webContents.getURL() === origin + '/'

  await run(`location.href = '/oauth2/sign_out'`)
  await until('signed-out page', () => window.webContents.getURL() === `${idp}/signed-out`)
  await window.loadURL(`${origin}/oauth2/callback?account=alice`).catch(() => {})
  await until('alice again', async () => await run('document.getElementById("who")?.textContent') === 'alice')
  result.afterUncheckedLogout = await stored()

  account = 'bob'
  await run(`const form = Object.assign(document.createElement('form'), { method: 'post', action: '/logout' }); document.body.append(form); form.submit()`)
  await until('login after logout', () => window.webContents.getURL() === `${idp}/authorize`)
  result.cookiesAfterLogout = (await window.webContents.session.cookies.get({ name: 'rm' })).length
  await signedInAs('bob')
  result.afterCheckedLogout = await stored()
}

if (!deletesAndQuits) app.on('window-all-closed', () => {})
app.on('browser-window-created', (_event, created) => {
  window = created
  if (serverOff) return
  scenario().then(() => emptyAllowList ? undefined : finish(0), error => { result.failure = error.message; finish(1) })
})
setTimeout(() => { result.failure = result.failure || 'driver timeout'; finish(1) }, 45000)

;(async () => {
  let sharedPc = prepares === 'shared-close'
  if (offline) ({ idp, origin, sharedPc } = JSON.parse(fs.readFileSync(saved, 'utf8')))
  else {
    idp = `https://localhost:${await listen(serveLogin)}`
    origin = `https://127.0.0.1:${await listen(serve)}`
  }
  if (serverOff) origin = 'https://127.0.0.1:9'
  const profile = path.join(process.env.LOCALAPPDATA, 'RealMinute', 'Desktop')
  const { getConfigPath } = require(path.join(appDir, 'mode-config.cjs'))
  fs.mkdirSync(path.dirname(getConfigPath(profile)), { recursive: true })
  if (prepares) fs.writeFileSync(saved, JSON.stringify({ idp, origin, sharedPc }))
  fs.writeFileSync(getConfigPath(profile), JSON.stringify({
    schema: 1, mode: 'enterprise-connect', shared_pc_account: leavesSignIn || deletesAndQuits || sharedPc, server_url: origin, login_origins: emptyAllowList ? [] : [idp]
  }))
  require(path.join(appDir, 'main.cjs'))
})()
