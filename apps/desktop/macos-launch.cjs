const assert = require('node:assert/strict')
const { execFileSync, spawn } = require('node:child_process')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const http = require('node:http')
const net = require('node:net')
const os = require('node:os')
const path = require('node:path')
const {
  createMenuBarTray,
  deleteSecret,
  loadOrCreateSecret,
  resolveProfile,
  serverCommand
} = require('./macos.cjs')

const SECURITY = '/usr/bin/security'
const KEYCHAIN_PASSWORD = 'synthetic-keychain-pass'
const RESOURCES = path.resolve(__dirname, '..', '..')
const RESULT_PATH = process.env.REALMINUTE_MAC_VERIFY_RESULT || null

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address()
      server.close(() => resolve(port))
    })
  })
}

function request(origin, urlPath, headers = {}) {
  return new Promise((resolve, reject) => {
    const request = http.get(origin + urlPath, { headers }, response => {
      let body = ''
      response.setEncoding('utf8')
      response.on('data', chunk => { body += chunk })
      response.on('end', () => resolve({ status: response.statusCode, body, location: response.headers.location }))
    })
    request.once('error', reject)
  })
}

function createKeychain(work) {
  const keychain = path.join(work, 'verify.keychain')
  execFileSync(SECURITY, ['create-keychain', '-p', KEYCHAIN_PASSWORD, keychain], { stdio: 'pipe' })
  return keychain
}

function removeKeychain(keychain) {
  execFileSync(SECURITY, ['delete-keychain', keychain], { stdio: 'pipe' })
}

function checkMenuBarTray() {
  const items = []
  let destroyed = false
  const tray = createMenuBarTray({
    Tray: class extends EventEmitter {
      setToolTip () {}
      setContextMenu (menu) { items.push(...menu.items) }
      destroy () { destroyed = true }
    },
    Menu: { buildFromTemplate: template => ({ items: template }) },
    nativeImage: { createFromBitmap: (buffer, options) => ({ buffer, options }) }
  }, { tooltip: 'RealMinute 서버 실행 중', onOpen () {}, onServerOff () {} })
  assert.deepEqual(items.map(item => item.label), ['열기', '부팅 시 시작 (개발중)', '서버 끄기'])
  assert.equal(items[2].enabled, undefined)
  assert.equal(items[1].enabled, false)
  tray.destroy()
  assert.equal(destroyed, true)
  return items.map(item => item.label)
}

async function waitForLine(child) {
  return new Promise((resolve, reject) => {
    let text = ''
    const timer = setTimeout(() => reject(new Error('server start timed out')), 20000)
    child.stdout.on('data', chunk => {
      text += chunk.toString('ascii')
      if (!text.includes('\n')) return
      clearTimeout(timer)
      child.stdout.removeAllListeners('data')
      resolve(text.trim())
    })
    child.once('error', error => { clearTimeout(timer); reject(error) })
    child.once('close', code => { clearTimeout(timer); reject(new Error(`server closed early (${code})`)) })
  })
}

async function waitForClose(child) {
  if (child.exitCode === null && child.signalCode === null) await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('server did not stop after stdin closed')), 10000)
    child.once('close', () => { clearTimeout(timer); resolve() })
  })
  assert.equal(child.exitCode, 0)
}

async function verify() {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mac-verify-'))
  let keychain = null
  let child = null
  const result = { bundle: false, profile: null, keychain: false, accountIsolation: false, menuBar: [], launch: null, health: null, shutdown: false }
  try {
    keychain = createKeychain(work)
    execFileSync(SECURITY, ['unlock-keychain', '-p', KEYCHAIN_PASSWORD, keychain], { stdio: 'pipe' })
    const data = path.join(work, 'data')
    const other = path.join(work, 'other')
    result.profile = resolveProfile('darwin', { ...process.env, HOME: work }, work)
    assert.equal(result.profile, path.join(work, 'Library', 'Application Support', 'RealMinute', 'Desktop'))
    result.bundle = process.argv.includes('--verify')

    const first = await loadOrCreateSecret(data, { keychainPath: keychain })
    const again = await loadOrCreateSecret(data, { keychainPath: keychain })
    const separate = await loadOrCreateSecret(other, { keychainPath: keychain })
    assert.ok(/^[0-9a-f]{64}$/.test(first.secret))
    assert.ok(again.secret === first.secret)
    assert.equal(again.created, false)
    assert.notEqual(separate.account, first.account)
    assert.ok(separate.secret !== first.secret)
    result.keychain = true
    result.accountIsolation = true
    result.menuBar = checkMenuBarTray()

    const port = await freePort()
    const launched = serverCommand('darwin', {
      appDir: path.join(RESOURCES, 'apps', 'desktop'),
      resourcesDir: RESOURCES,
      dataDir: data,
      port
    })
    const origin = `http://127.0.0.1:${port}`
    child = spawn(launched.command, launched.args, launched.options)
    child.stderr.resume()
    child.stdin.on('error', () => {})
    child.stdin.write(first.secret + '\n')
    const line = await waitForLine(child)
    assert.equal(line, origin)
    result.launch = origin
    const auth = await request(origin, '/launch', { 'X-App-Start': first.secret })
    assert.ok([200, 302, 303].includes(auth.status), `launch status ${auth.status}`)
    const home = await request(origin, '/')
    assert.equal(home.status, 200)
    assert.match(home.body, /로그아웃했습니다/)
    result.health = { launchStatus: auth.status, homeStatus: home.status }

    child.stdin.end()
    await waitForClose(child)
    child = null
    assert.equal(await deleteSecret(data, { keychainPath: keychain }), true)
    assert.equal(await deleteSecret(other, { keychainPath: keychain }), true)
    result.shutdown = true
  } finally {
    if (child && !child.killed) {
      try { child.kill('SIGTERM') } catch {}
    }
    if (keychain) removeKeychain(keychain)
    fs.rmSync(work, { recursive: true, force: true })
  }
  if (RESULT_PATH) fs.writeFileSync(RESULT_PATH, JSON.stringify(result, null, 2) + '\n')
  console.log(JSON.stringify(result))
}

verify().catch(() => {
  console.error('macOS local verification failed')
  process.exit(1)
})
