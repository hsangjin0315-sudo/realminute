const assert = require('node:assert/strict')
const { execFileSync, spawnSync } = require('node:child_process')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const electron = process.env.REALMINUTE_ELECTRON
const skip = electron ? false : 'set REALMINUTE_ELECTRON to an Electron executable'

function drive(...scenarios) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-electron-test-'))
  try {
    execFileSync('openssl', ['req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=localhost',
      '-keyout', path.join(work, 'key.pem'), '-out', path.join(work, 'cert.pem')], { stdio: 'ignore' })
    let result
    for (const scenario of scenarios) {
      const run = spawnSync(electron, [path.join(__dirname, 'enterprise-electron.driver.cjs')], {
        env: { ...process.env, RM_DRIVER_DIR: work, RM_SCENARIO: scenario }, timeout: 60000, encoding: 'utf8'
      })
      result = JSON.parse(fs.readFileSync(path.join(work, 'result.json'), 'utf8'))
      fs.rmSync(path.join(work, 'result.json'))
      assert.equal(run.status, 0, result.failure)
    }
    result.partitionOnDisk = fs.existsSync(path.join(work, 'localappdata', 'RealMinute', 'Desktop', 'window', 'Partitions'))
    return result
  } finally {
    fs.rmSync(work, { recursive: true, force: true })
  }
}

test('real Electron: accounts stay separate, unchecked logouts keep recordings, own downloads work', { skip }, () => {
  const result = drive('accounts')

  assert.deepEqual(result.downloads, { link: 'allowed', attribute: 'allowed', blob: 'allowed' })
  assert.equal(result.afterUnlisted, true)
  assert.deepEqual(result.afterUncheckedLogout, { draft: 'private', databases: ['recordings'] })
  assert.equal(result.cookiesAfterLogout, 0)
  assert.deepEqual(result.afterCheckedLogout, { draft: 'private', databases: ['recordings'] })
  assert.deepEqual(result.errors, [])
})

test('real Electron: a sign-out redirected to a provider answering 502 still drops the sign-in', { skip }, () => {
  const result = drive('logout-provider-down')

  assert.deepEqual(result.errors, [])
  assert.equal(result.cookiesAfterLogout, 0)
})

test('real Electron: a logout leaves only what the page kept for its accounts', { skip }, () => {
  const result = drive('account-text')

  assert.deepEqual(result.errors, [])
  assert.equal(result.cookiesAfterLogout, 0)
  assert.deepEqual(result.left, { draft: 'private' })
  assert.deepEqual(result.leftAtProvider, {}, 'the sign-in provider must not remember the last account')
})

test('real Electron: with no login_origins the sign-in redirect is refused with a message', { skip }, () => {
  const { errors } = drive('no-login-origins')

  assert.equal(errors.length, 1)
  assert.match(errors[0], /허용 목록에 없는 주소\(https:\/\/localhost:\d+\)/)
})

test('real Electron: with the server off the app quits after the message, with no close question', { skip }, () => {
  const result = drive('server-off')

  assert.equal(result.errors.length, 1)
  assert.equal(result.closeQuestions, undefined)
  assert.equal(result.quit, true)
})

test('real Electron: a failure that leaves the meeting page open still asks before closing', { skip }, () => {
  const result = drive('refused-redirect')

  assert.equal(result.errors.length, 1)
  assert.equal(result.closeQuestions, 1)
  assert.equal(result.pageAfterQuestion, true)
  assert.equal(result.quit, undefined)
})

test('real Electron: a shared PC still warns when the sign-in page is refused mid-session', { skip }, () => {
  const result = drive('refused-sign-in')

  assert.equal(result.errors.length, 1)
  assert.match(result.closeMessage, /보내지 못한 녹음이 있는지 확인하지 못했습니다/)
  assert.equal(result.urlAfterQuestion, 'idp/authorize')
  assert.equal(result.quit, undefined)
})

test('real Electron: a shared PC deletes and quits without an error while the page is still sending', { skip }, () => {
  const result = drive('delete-and-quit')

  assert.match(result.closeMessage, /보내지 못한 녹음이 있습니다/)
  assert.equal(result.uncaught, undefined)
  assert.deepEqual(result.errors, [])
  assert.equal(result.quit, true)
  assert.equal(result.partitionOnDisk, true)
})

for (const [left, name] of [['reopen', 'the app was closed'], ['logout', 'a logout'], ['shared-close', 'a shared PC was closed']]) {
  test(`real Electron: the offline screen opens with the server off after ${name}`, { skip }, () => {
    const result = drive(`prepare-${left}`, 'offline')

    assert.deepEqual(result.errors, [])
    assert.equal(result.screen, 'offline')
  })
}
