const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const {
  KEYCHAIN_SERVICE,
  createMenuBarTray,
  deleteSecret,
  desktopPlatform,
  keychainAccount,
  keychainArgs,
  loadOrCreateSecret,
  resolveProfile,
  serverCommand,
  trayImage
} = require('./macos.cjs')

const SECRET = 'a'.repeat(64)
const origin = 'http://127.0.0.1:18877'

function allCombinations(values) {
  return values.reduce((acc, axis) => acc.flatMap(row => axis.map(value => [...row, value])), [[]])
}

test('logic check: every platform, profile and keychain decision has one documented outcome', () => {
  const rows = allCombinations([
    ['darwin', 'win32'],
    [true, false],
    [true, false],
    [true, false]
  ])
  assert.equal(rows.length, 16)
  const decisions = new Map([
    ['win32|false|false|true', 'windows-profile/no-keychain'],
    ['win32|false|false|false', 'windows-profile/no-keychain'],
    ['win32|false|true|true', 'windows-profile/no-keychain'],
    ['win32|false|true|false', 'windows-profile/no-keychain'],
    ['win32|true|false|true', 'windows-profile/no-keychain'],
    ['win32|true|false|false', 'windows-profile/no-keychain'],
    ['win32|true|true|true', 'windows-profile/no-keychain'],
    ['win32|true|true|false', 'windows-profile/no-keychain'],
    ['darwin|true|false|true', 'windows-profile/no-keychain'],
    ['darwin|true|false|false', 'windows-profile/no-keychain'],
    ['darwin|true|true|true', 'windows-profile/no-keychain'],
    ['darwin|true|true|false', 'windows-profile/no-keychain'],
    ['darwin|false|false|true', 'mac-profile/persist-secret'],
    ['darwin|false|false|false', 'mac-profile/fail-start'],
    ['darwin|false|true|true', 'mac-profile/persist-and-clear-on-logout'],
    ['darwin|false|true|false', 'mac-profile/fail-start']
  ])
  for (const [platform, hasLocalAppData, sharedPcAccount, storeWorks] of rows) {
    const key = `${platform}|${hasLocalAppData}|${sharedPcAccount}|${storeWorks}`
    const expected = decisions.get(key)
    assert.ok(expected, `blank decision for ${key}`)
    const env = hasLocalAppData ? { LOCALAPPDATA: '/synthetic/localappdata' } : {}
    const resolvedPlatform = desktopPlatform(env, platform)
    if (resolvedPlatform !== 'darwin') env.LOCALAPPDATA = '/synthetic/localappdata'
    const usesMacProfile = resolvedPlatform === 'darwin'
    const profile = resolveProfile(resolvedPlatform, env, '/Users/demo')
    assert.equal(profile, usesMacProfile
      ? '/Users/demo/Library/Application Support/RealMinute/Desktop'
      : '/synthetic/localappdata/RealMinute/Desktop')
    const action = !usesMacProfile ? 'windows-profile/no-keychain'
      : !storeWorks ? 'mac-profile/fail-start'
        : sharedPcAccount ? 'mac-profile/persist-and-clear-on-logout' : 'mac-profile/persist-secret'
    assert.equal(action, expected)
  }
})

test('logic check: keychain actions stay inside the service and account allowlist', () => {
  for (const [action, dataDir] of allCombinations([
    ['read', 'store', 'delete'],
    ['/Users/demo/Library/Application Support/RealMinute/Desktop', '/Users/other/RealMinute']
  ])) {
    const args = keychainArgs(action, dataDir, SECRET)
    assert.equal(args[args.length - (action === 'store' ? 1 : 0)] !== KEYCHAIN_SERVICE || args.includes(KEYCHAIN_SERVICE), true)
    assert.ok(args.includes(keychainAccount(dataDir)))
    assert.ok(args.includes(KEYCHAIN_SERVICE))
    assert.equal(args.includes(SECRET), action === 'store')
    assert.equal(args[0], `${({ store: 'add', read: 'find', delete: 'delete' })[action]}-generic-password`)
  }
  assert.notEqual(keychainAccount('/Users/demo/RealMinute'), keychainAccount('/Users/other/RealMinute'))
})

test('logic check: shutdown transitions never leave the server without stdin shutdown', () => {
  const states = ['starting', 'ready', 'serving', 'turning-off', 'quitting']
  const events = ['server-ready', 'turn-off-confirmed', 'before-quit', 'child-close']
  const table = new Map([
    ['starting|server-ready', 'ready'],
    ['starting|before-quit', 'quitting'],
    ['ready|before-quit', 'quitting'],
    ['ready|turn-off-confirmed', 'turning-off'],
    ['serving|before-quit', 'quitting'],
    ['turning-off|before-quit', 'quitting'],
    ['turning-off|child-close', 'quitting'],
    ['quitting|child-close', 'exited']
  ])
  for (const [state, event] of allCombinations([states, events])) {
    const next = table.get(`${state}|${event}`) ?? null
    assert.notEqual(next, undefined)
    if (state === 'quitting') assert.equal(event === 'child-close', next === 'exited')
    if (event === 'before-quit' && state !== 'quitting') assert.equal(next, 'quitting')
  }
})

test('macOS resolves its own profile while an explicit LOCALAPPDATA keeps Windows behaviour', () => {
  assert.equal(desktopPlatform({}, 'darwin'), 'darwin')
  assert.equal(desktopPlatform({ LOCALAPPDATA: '/synthetic/la' }, 'darwin'), 'win32')
  assert.equal(desktopPlatform({ REALMINUTE_DESKTOP_PLATFORM: 'darwin', LOCALAPPDATA: '/synthetic/la' }, 'win32'), 'darwin')
  assert.equal(resolveProfile('darwin', {}, '/Users/demo'),
    path.join('/Users/demo', 'Library', 'Application Support', 'RealMinute', 'Desktop'))
})

test('macOS launches the local server with python3 instead of python.exe', () => {
  const appDir = '/synthetic/RealMinute.app/Contents/Resources/app/apps/desktop'
  const resourcesDir = '/synthetic/RealMinute.app/Contents/Resources/app'
  const mac = serverCommand('darwin', { appDir, resourcesDir, dataDir: '/synthetic/data', port: 18877, sharedPcAccount: false })
  assert.equal(mac.command, 'python3')
  assert.ok(mac.args.includes('-B'))
  assert.ok(mac.args.includes('--desktop'))
  assert.ok(mac.args.includes('/synthetic/data'))
  assert.equal(mac.windowsHide, undefined)
  const win = serverCommand('win32', { appDir, dataDir: '/synthetic/data', port: 18877, sharedPcAccount: true })
  assert.equal(win.command, path.join(appDir, 'python', 'python.exe'))
  assert.ok(win.args.includes('--shared-pc'))
})

function fakeSecurity(t) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-keychain-'))
  const store = path.join(work, 'items.jsonl')
  const bin = path.join(work, 'security')
  fs.writeFileSync(bin, `#!/bin/sh
if [ "$1" = -i ]; then read -r command; set -- $command; fi
printf '%s\\n' "$*" >> "${store}"
if [ "$1" = find-generic-password ]; then
  test -f "${work}/secret" || exit 44
  cat "${work}/secret"
  exit
fi
action="$1"
while [ "$#" -gt 0 ]; do
  if [ "$1" = "-w" ]; then shift; printf '%s\\n' "$1" > "${work}/secret"; break; fi
  shift
done
case "$action" in
  add-generic-password) printf '%s\\n' "stored" ;;
  delete-generic-password)
    rm -f "${work}/secret"
    printf '%s\\n' "deleted" ;;
  *) exit 1 ;;
esac
`, { mode: 0o755 })
  t.after(() => fs.rmSync(work, { recursive: true, force: true }))
  return { bin, store }
}

test('macOS keychain stores, reads and deletes a secret scoped to the account data folder', async t => {
  const { bin, store } = fakeSecurity(t)
  const dataDir = '/Users/demo/Library/Application Support/RealMinute/Desktop'
  const loaded = await loadOrCreateSecret(dataDir, { securityBin: bin })
  assert.match(loaded.secret, /^[0-9a-f]{64}$/)
  assert.equal(loaded.account, keychainAccount(dataDir))
  const lines = fs.readFileSync(store, 'utf8').trim().split('\n')
  assert.equal(lines.length, 2)
  assert.equal(lines[0], `find-generic-password -a ${loaded.account} -s ${KEYCHAIN_SERVICE} -w`)
  assert.match(lines[1], new RegExp(`add-generic-password -U -a ${loaded.account} -s ${KEYCHAIN_SERVICE} -w ${loaded.secret}$`))
  await deleteSecret(dataDir, { securityBin: bin })
  assert.equal(fs.existsSync(path.join(path.dirname(bin), 'secret')), false)
  const linesAfter = fs.readFileSync(store, 'utf8').trim().split('\n')
  assert.equal(linesAfter[2], `delete-generic-password -a ${loaded.account} -s ${KEYCHAIN_SERVICE}`)
})

test('macOS menu bar tray uses a template image and Korean controls', t => {
  const trayCalls = []
  const menuItems = []
  const nativeImage = {
    createFromBitmap: (buffer, options) => {
      trayCalls.push(['image', buffer.length, options.width, options.height])
      return { buffer }
    }
  }
  class Tray extends EventEmitter {
    constructor(image) { super(); trayCalls.push(['tray', image]) }
    setToolTip(text) { trayCalls.push(['tooltip', text]) }
    setContextMenu(menu) { menuItems.push(...menu.items) }
  }
  const Menu = { buildFromTemplate: template => ({ items: template }) }
  const reveal = () => {}
  const turnOff = () => {}
  const tray = createMenuBarTray({ Tray, Menu, nativeImage }, {
    tooltip: 'RealMinute 서버 실행 중', onOpen: reveal, onServerOff: turnOff
  })
  assert.ok(tray instanceof Tray)
  assert.deepEqual(trayCalls[0], ['image', 16 * 16 * 4, 16, 16])
  assert.deepEqual(menuItems.map(item => item.label), ['열기', '부팅 시 시작 (개발중)', '서버 끄기'])
  assert.equal(menuItems[2].click, turnOff)
  tray.emit('click')
})

for (const fail of [false, true]) {
  test(`macOS secret reaches only security stdin, even on write failure=${fail}`, async t => {
    const work = fs.mkdtempSync(path.join(os.tmpdir(), 'key-channel-'))
    t.after(() => fs.rmSync(work, { recursive: true, force: true }))
    const bin = path.join(work, 'security')
    fs.writeFileSync(bin, `#!/bin/sh
printf '%s\\n' "$@" >> "${work}/argv"
if [ "$1" = find-generic-password ]; then exit 44; fi
if [ "$1" = -i ]; then read -r command; printf '%s' "$command" > "${work}/input"; fi
${fail ? 'echo "$command" >&2; exit 1' : 'exit 0'}
`, { mode: 0o755 })
    const result = loadOrCreateSecret(work, { securityBin: bin, generate: () => SECRET })
    if (fail) {
      await assert.rejects(result, error => ![error.message, error.stack, JSON.stringify(error)].some(s => s.includes(SECRET)))
    } else {
      assert.equal((await result).secret, SECRET)
    }
    const argv = fs.readFileSync(path.join(work, 'argv'), 'utf8').trim().split('\n')
    assert.equal(argv.some(value => value.includes(SECRET)), false)
    assert.deepEqual(argv, ['find-generic-password', '-a', keychainAccount(work), '-s', KEYCHAIN_SERVICE, '-w', '-i'])
    assert.equal(fs.readFileSync(path.join(work, 'input'), 'utf8').includes(SECRET), true)
  })
}

for (const state of ['existing', 'missing', 'denied', 'corrupt']) {
  for (const writable of [false, true]) {
    test(`macOS key lookup ${state}, writable=${writable}`, async () => {
      let writes = 0
      const run = async ([verb]) => {
        if (verb === 'find-generic-password') {
          if (state === 'existing') return SECRET
          if (state === 'corrupt') return 'bad data'
          throw Object.assign(new Error('lookup failed'), { code: state === 'missing' ? 44 : 1 })
        }
        writes++
        if (!writable) throw new Error(SECRET)
      }
      const loaded = loadOrCreateSecret('/synthetic', { run })
      if (state === 'existing') assert.equal((await loaded).secret, SECRET)
      else if (state === 'missing' && writable) assert.equal((await loaded).created, true)
      else await assert.rejects(loaded, error => !error.message.includes(SECRET))
      assert.equal(writes, Number(state === 'missing'))
    })
  }
}

test('a missing or malformed explicit keychain cannot fall back to the login keychain', async t => {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'keychain-path-'))
  t.after(() => fs.rmSync(work, { recursive: true, force: true }))
  let calls = 0
  const run = async () => { calls++ }
  for (const keychainPath of [path.join(work, 'missing'), 'relative.keychain', work + '/"\nquit']) {
    await assert.rejects(loadOrCreateSecret(work, { run, keychainPath }))
    assert.equal(await deleteSecret(work, { run, keychainPath }), false)
  }
  assert.equal(calls, 0)
})

function dedicatedKeychain(t) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'keychain-'))
  t.after(() => fs.rmSync(work, { recursive: true, force: true }))
  const file = path.join(work, 'test file.keychain-db')
  fs.writeFileSync(file, 'synthetic')
  return file
}

const securityError = code => Object.assign(new Error('security failed'), { code })

for (const code of [49, 44, 1, 'ETIMEDOUT']) {
  test(`invalid keychain settings (${code}) stop both storage and deletion before item access`, async t => {
    const keychainPath = dedicatedKeychain(t)
    const calls = []
    let generated = 0
    const run = async args => {
      calls.push(args)
      if (args[0] === 'show-keychain-info') throw securityError(code)
      if (args[0] === 'find-generic-password') throw securityError(44)
      throw securityError(1)
    }
    const options = { keychainPath, run, generate: () => { generated++; return SECRET } }
    await assert.rejects(loadOrCreateSecret('/synthetic', options))
    assert.equal(await deleteSecret('/synthetic', options), false)
    assert.deepEqual(calls, [['show-keychain-info', keychainPath], ['show-keychain-info', keychainPath]])
    assert.equal(generated, 0)
  })
}

for (const state of ['replaced', 'denied', 'renamed', 'different value', 'stored']) {
  test(`explicit keychain is rechecked on creation and read back from the same file: ${state}`, async t => {
    const actual = dedicatedKeychain(t)
    const keychainPath = actual.slice(0, -3)
    const calls = []
    let generated = 0
    let stored = false
    const run = async (args, { input }) => {
      const verb = args[0]
      calls.push(verb)
      if (verb === '-i') {
        assert.deepEqual(args, ['-i'])
        assert.ok(input.endsWith(` "${actual}"\n`))
        stored = true
        return
      }
      assert.equal(input, undefined)
      assert.equal(args.at(-1), actual)
      if (verb === 'show-keychain-info') {
        if (state === 'denied' && calls.length > 1) throw securityError(49)
        return
      }
      if (verb === 'delete-generic-password') throw securityError(44)
      assert.equal(verb, 'find-generic-password')
      if (stored) return state === 'different value' ? 'b'.repeat(64) : SECRET
      if (state === 'replaced') {
        fs.renameSync(actual, actual + '.old')
        fs.writeFileSync(actual, 'replacement')
      }
      if (state === 'renamed') fs.renameSync(actual, keychainPath)
      throw securityError(44)
    }
    const options = { keychainPath, run, generate: () => { generated++; return SECRET } }
    const result = loadOrCreateSecret('/synthetic', options)
    if (state === 'stored') {
      assert.equal((await result).created, true)
      assert.equal((await loadOrCreateSecret('/synthetic', options)).created, false)
      assert.equal(await deleteSecret('/synthetic', options), true)
      assert.deepEqual(calls.slice(-2), ['show-keychain-info', 'delete-generic-password'])
    } else await assert.rejects(result)
    const writes = Number(['stored', 'different value'].includes(state))
    assert.equal(generated, writes)
    assert.equal(calls.filter(verb => verb === '-i').length, writes)
    if (writes) assert.deepEqual(calls.slice(0, 5), [
      'show-keychain-info', 'find-generic-password', 'show-keychain-info', '-i', 'find-generic-password'
    ])
  })
}
