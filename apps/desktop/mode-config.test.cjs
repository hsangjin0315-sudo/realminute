const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const {
  createServerLogger,
  defaultConfig,
  ensureWritableMeetingsDir,
  getConfigPath,
  getDefaultMeetingsDir,
  getSessionPartition,
  isAllowedDownload,
  isAllowedEnterpriseNavigationUrl,
  isAllowedEnterpriseRequestHeaders,
  isAllowedEnterpriseRequestUrl,
  isAllowedExternalAuthUrl,
  isAllowedNavigationUrl,
  isCheckedLogoutRequest,
  isAllowedRequestUrl,
  isLogoutUrl,
  loadModeConfig,
  parseModeConfig,
  resolveMeetingsDir,
  sanitizeLogText,
  validateServerUrl
} = require('./mode-config.cjs')

function withProfile(fn) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-mode-'))
  try {
    return fn(dir)
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
}

function writeConfig(profileDir, payload) {
  const filePath = getConfigPath(profileDir)
  fs.mkdirSync(path.dirname(filePath), { recursive: true })
  fs.writeFileSync(filePath, typeof payload === 'string' ? payload : JSON.stringify(payload), 'utf8')
  return filePath
}

test('missing install-mode.json defaults to personal mode', () => {
  withProfile(dir => {
    const result = loadModeConfig(dir)
    assert.equal(result.ok, true)
    assert.equal(result.source, 'default')
    assert.deepEqual(result.config, defaultConfig())
    assert.equal(result.config.mode, 'personal')
    assert.equal(result.config.sharedPcAccount, false)
    assert.equal(result.config.externalAccess, false)
    assert.equal(result.config.serverUrl, null)
    assert.equal(result.config.serverOrigin, null)
    assert.equal(result.config.serverPort, 18877)
    assert.equal(result.config.dataDir, null)
  })
})

test('valid personal and enterprise-connect files load', () => {
  withProfile(dir => {
    writeConfig(dir, {
      schema: 1,
      mode: 'personal',
      shared_pc_account: true,
      external_access: false,
      server_url: null,
      server_port: 8877,
      data_dir: null
    })
    const personal = loadModeConfig(dir)
    assert.equal(personal.ok, true)
    assert.equal(personal.source, 'file')
    assert.equal(personal.config.mode, 'personal')
    assert.equal(personal.config.sharedPcAccount, true)

    writeConfig(dir, {
      schema: 1,
      mode: 'enterprise-connect',
      shared_pc_account: true,
      external_access: false,
      server_url: 'https://minutes.example/'
    })
    const enterprise = loadModeConfig(dir)
    assert.equal(enterprise.ok, true)
    assert.equal(enterprise.config.mode, 'enterprise-connect')
    assert.equal(enterprise.config.serverOrigin, 'https://minutes.example')
    assert.equal(enterprise.config.serverUrl, 'https://minutes.example')
    assert.equal(enterprise.config.sharedPcAccount, true)
    assert.equal(enterprise.config.externalAccess, false)
  })
})

test('validateServerUrl accepts single https or loopback http origin', () => {
  assert.deepEqual(validateServerUrl('https://minutes.example'), {
    ok: true,
    origin: 'https://minutes.example'
  })
  assert.deepEqual(validateServerUrl('https://minutes.example:8443/'), {
    ok: true,
    origin: 'https://minutes.example:8443'
  })
  assert.deepEqual(validateServerUrl('http://127.0.0.1:8877'), {
    ok: true,
    origin: 'http://127.0.0.1:8877'
  })
  assert.deepEqual(validateServerUrl('http://localhost:8877'), {
    ok: true,
    origin: 'http://localhost:8877'
  })
})

test('validateServerUrl rejects unsafe or non-single-origin URLs', () => {
  const invalid = [
    '',
    null,
    'http://minutes.example',
    'javascript:alert(1)',
    'file:///etc/passwd',
    'https://minutes.example/app',
    'https://minutes.example?x=1',
    'https://minutes.example?',
    'https://minutes.example#top',
    'https://minutes.example#',
    'https://user:pass@minutes.example',
    'https://@minutes.example',
    'https://minutes.example:0',
    'https://a.example,https://b.example',
    'https://a.example https://b.example',
    ' https://minutes.example'
  ]
  for (const url of invalid) {
    assert.equal(validateServerUrl(url).ok, false, `expected rejection for ${String(url)}`)
  }
})

test('parseModeConfig rejects unsupported modes, external access, and bad fields', () => {
  assert.equal(parseModeConfig(null).ok, false)
  assert.equal(parseModeConfig([]).ok, false)
  assert.equal(parseModeConfig({ schema: 2, mode: 'personal' }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'unknown' }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'enterprise-server' }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'personal', external_access: true }).ok, false)
  assert.equal(parseModeConfig({
    schema: 1,
    mode: 'enterprise-connect',
    external_access: true,
    server_url: 'https://minutes.example'
  }).ok, false)
  assert.equal(parseModeConfig({
    schema: 1,
    mode: 'personal',
    server_url: 'https://minutes.example'
  }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'personal', shared_pc_account: 'yes' }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'personal', server_port: 0 }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'personal', server_port: 70000 }).ok, false)
  assert.equal(parseModeConfig({ schema: 1, mode: 'personal', data_dir: '   ' }).ok, false)
})

test('invalid JSON config file is rejected', () => {
  withProfile(dir => {
    writeConfig(dir, '{not-json')
    const result = loadModeConfig(dir)
    assert.equal(result.ok, false)
  })
})

test('getSessionPartition separates personal, enterprise persistent, and shared ephemeral sessions', () => {
  assert.equal(getSessionPartition({ mode: 'personal', sharedPcAccount: false }), 'persist:realminute')
  assert.equal(getSessionPartition({ mode: 'personal', sharedPcAccount: true }), 'persist:realminute')
  assert.equal(
    getSessionPartition({ mode: 'enterprise-connect', sharedPcAccount: false }),
    'persist:realminute-enterprise'
  )
  const shared = getSessionPartition({ mode: 'enterprise-connect', sharedPcAccount: true })
  assert.equal(shared.startsWith('persist:'), true)
  assert.notEqual(shared, 'persist:realminute-enterprise')
  assert.notEqual(shared, 'realminute')
})

test('origin helpers enforce exact origin boundaries', () => {
  const origin = 'https://minutes.example'
  assert.equal(isAllowedNavigationUrl('https://minutes.example', origin), true)
  assert.equal(isAllowedNavigationUrl('https://minutes.example/meetings', origin), true)
  assert.equal(isAllowedNavigationUrl('https://minutes.example.evil/meetings', origin), false)
  assert.equal(isAllowedNavigationUrl('https://other.example/', origin), false)
  assert.equal(isAllowedNavigationUrl('data:text/html,hi', origin), false)

  assert.equal(isAllowedRequestUrl('https://minutes.example/api', origin), true)
  assert.equal(isAllowedRequestUrl('wss://minutes.example/live', origin), true)
  assert.equal(isAllowedRequestUrl('ws://minutes.example/live', origin), false)
  assert.equal(isAllowedRequestUrl('blob:https://minutes.example/123', origin), true)
  assert.equal(isAllowedRequestUrl('data:image/png;base64,aa', origin), true)
  assert.equal(isAllowedRequestUrl('https://other.example/api', origin), false)
})

test('enterprise auth helpers allow only https top-level navigation and protect subresources', () => {
  const origin = 'https://minutes.example'
  const idp = 'https://idp.example/oauth2/authorize?client_id=rm'

  assert.equal(isAllowedExternalAuthUrl(idp), true)
  assert.equal(isAllowedExternalAuthUrl('http://idp.example/login'), false)
  assert.equal(isAllowedExternalAuthUrl('https://user:pass@idp.example/login'), false)
  assert.equal(isAllowedExternalAuthUrl('javascript:alert(1)'), false)
  assert.equal(isAllowedExternalAuthUrl('file:///etc/passwd'), false)
  assert.equal(isAllowedExternalAuthUrl('data:text/html,hi'), false)

  assert.equal(isAllowedEnterpriseNavigationUrl(origin + '/meetings', origin, []), true)
  assert.equal(isAllowedEnterpriseNavigationUrl(idp, origin, ['https://idp.example']), true)
  assert.equal(isAllowedEnterpriseNavigationUrl(idp, origin, []), false)
  assert.equal(isAllowedEnterpriseNavigationUrl('https://idp.example.evil.test/', origin, ['https://idp.example']), false)
  assert.equal(isAllowedEnterpriseNavigationUrl('http://idp.example/login', origin, ['https://idp.example']), false)
  assert.equal(isAllowedEnterpriseNavigationUrl('blob:' + origin + '/123', origin, []), false)

  assert.equal(isAllowedEnterpriseRequestUrl({ url: idp, resourceType: 'mainFrame' }, origin, origin + '/', ['https://idp.example']), true)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'http://idp.example/', resourceType: 'mainFrame' }, origin, origin + '/'), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'https://idp.example/tracker.js', resourceType: 'script' }, origin, origin + '/'), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'https://idp.example/tracker.js', resourceType: 'script' }, origin, origin + '?x=1'), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'https://idp.example/login.css', resourceType: 'stylesheet' }, origin, idp), true)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: origin + '/api/meetings/sessions', resourceType: 'xhr', webContentsId: 1 }, origin, idp), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'https://minutes.example:443/logout', resourceType: 'subFrame', webContentsId: 1 }, origin, idp), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: origin + '/oauth2/callback?code=ok', resourceType: 'mainFrame' }, origin, idp), true)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'data:image/svg+xml,<svg/>', resourceType: 'image' }, origin, idp), true)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'data:text/html,<script/>', resourceType: 'subFrame' }, origin, idp), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'http://idp.example/insecure.js', resourceType: 'script' }, origin, idp), false)
  assert.equal(isAllowedEnterpriseRequestUrl({ url: 'wss://idp.example/socket', resourceType: 'webSocket' }, origin, idp), false)

  assert.equal(isLogoutUrl(origin + '/logout', origin), true)
  assert.equal(isLogoutUrl(origin + '/oauth2/sign_out?rd=%2F', origin), true)
  assert.equal(isLogoutUrl(origin + '/cdn-cgi/access/logout', origin), true)
  assert.equal(isLogoutUrl(origin + '/meetings', origin), false)
  assert.equal(isLogoutUrl('https://idp.example/logout', origin), false)
})

test('enterprise auth helpers let only the server worker reach the server while an external page is shown', () => {
  const origin = 'https://minutes.example'
  const idp = 'https://idp.example/authorize'
  const allowed = (mode, currentUrl = idp) => {
    const details = { url: origin + '/meetings', resourceType: 'xhr', requestHeaders: { 'Sec-Fetch-Mode': mode } }
    return isAllowedEnterpriseRequestUrl(details, origin, currentUrl) &&
      isAllowedEnterpriseRequestHeaders(details, origin, currentUrl)
  }

  assert.equal(allowed('navigate'), true)
  assert.equal(allowed('no-cors'), false)
  assert.equal(allowed('cors'), false)
  assert.equal(allowed(undefined), false)
  assert.equal(allowed('cors', origin + '/meetings'), true)
})

test('login_origins is an optional list of https origins for enterprise mode only', () => {
  const enterprise = { schema: 1, mode: 'enterprise-connect', server_url: 'https://minutes.example' }
  const parse = login_origins => parseModeConfig({ ...enterprise, login_origins })

  assert.deepEqual(parse(undefined).config.loginOrigins, [])
  assert.deepEqual(parse(['https://IdP.example:443/']).config.loginOrigins, ['https://idp.example'])
  for (const bad of ['https://idp.example', ['http://127.0.0.1'], ['https://idp.example/path'],
    ['https://a.example,https://b.example'], ['https://user@idp.example'], [1]]) {
    assert.equal(parse(bad).ok, false, JSON.stringify(bad))
  }
  assert.equal(parseModeConfig({ schema: 1, mode: 'personal', login_origins: ['https://idp.example'] }).ok, false)
})

test('only logouts the web app starts itself count as checked', () => {
  const origin = 'https://minutes.example'
  const checked = (method, url, currentUrl = origin + '/meetings') =>
    isCheckedLogoutRequest({ url, method, resourceType: 'mainFrame' }, origin, currentUrl)

  assert.equal(checked('POST', origin + '/logout'), true)
  assert.equal(checked('GET', origin + '/cdn-cgi/access/logout'), true)
  assert.equal(checked('GET', origin + '/logout'), false)
  assert.equal(checked('GET', origin + '/oauth2/sign_out'), false)
  assert.equal(checked('POST', origin + '/logout', 'https://idp.example/page'), false)
  assert.equal(checked('GET', origin + '/cdn-cgi/access/logout', 'https://idp.example/page'), false)
})

test('downloads are limited to the server origin, from its own page', () => {
  const origin = 'https://minutes.example'
  const page = origin + '/meetings'

  assert.equal(isAllowedDownload([origin + '/api/export'], origin, page), true)
  assert.equal(isAllowedDownload(['blob:' + origin + '/1'], origin, page), true)
  assert.equal(isAllowedDownload(['https://other.example/x'], origin, page), false)
  assert.equal(isAllowedDownload([origin + '/x', 'https://other.example/x'], origin, page), false)
  assert.equal(isAllowedDownload([origin + '/x'], origin, 'https://idp.example/'), false)
  assert.equal(isAllowedDownload([], origin, page), false)
})

test('server logger redacts secrets, paths, and speech, rotates, and restricts mode', () => {
  const secret = 'a1b2c3d4'.repeat(8)
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-log-test-'))
  try {
    const logger = createServerLogger(dir, { maxBytes: 120, secrets: [secret] })
    logger.write(Buffer.from(`startup secret=${secret} C:\\Users\\Jane Doe\\My Meetings\\a.webm\n`))
    logger.write(Buffer.from('unc \\\\server\\my share\\dir\\file.wav rel ..\\bin\\ggml-base.bin\n'))
    logger.write(Buffer.from('[00:00:00.000 --> 00:00:02.000] 비밀 회의 발언\n'))
    logger.write(Buffer.from('final partial line'))
    logger.flush()

    const combined = [logger.logPath, logger.backupPath]
      .filter(file => fs.existsSync(file))
      .map(file => fs.readFileSync(file, 'utf8'))
      .join('')
    assert.ok(fs.existsSync(logger.backupPath), 'expected rotation backup file')
    for (const leaked of [secret, 'Jane Doe', 'My Meetings', '\\\\server', 'ggml-base.bin', '비밀 회의 발언']) {
      assert.equal(combined.includes(leaked), false, `leaked: ${leaked}`)
    }
    assert.match(combined, /\[redacted\]/)
    assert.match(combined, /\[path\]/)
    assert.match(combined, /\[speech redacted\]/)
    assert.match(combined, /final partial line/)
    if (process.platform !== 'win32') {
      assert.equal(fs.statSync(path.dirname(logger.logPath)).mode & 0o777, 0o700)
      assert.equal(fs.statSync(logger.logPath).mode & 0o777, 0o600)
    }
    assert.equal(sanitizeLogText('clean diagnostic exit=1'), 'clean diagnostic exit=1')
  } finally {
    fs.rmSync(dir, { recursive: true, force: true })
  }
})

test('resolveMeetingsDir uses default folder when data_dir is unset and rejects relative paths', () => {
  withProfile(dir => {
    const profileDir = path.join(dir, 'profile')
    const defaultDir = getDefaultMeetingsDir(profileDir)
    const unset = resolveMeetingsDir(profileDir, null)
    assert.equal(unset.ok, true)
    assert.equal(unset.dir, defaultDir)
    assert.equal(unset.isCustom, false)

    const sameAsDefault = resolveMeetingsDir(profileDir, defaultDir)
    assert.equal(sameAsDefault.ok, true)
    assert.equal(sameAsDefault.dir, path.resolve(defaultDir))
    assert.equal(sameAsDefault.isCustom, false)

    const customDir = path.join(dir, 'custom-meetings')
    const custom = resolveMeetingsDir(profileDir, customDir)
    assert.equal(custom.ok, true)
    assert.equal(custom.dir, path.resolve(customDir))
    assert.equal(custom.isCustom, true)

    const relative = resolveMeetingsDir(profileDir, 'relative/meetings')
    assert.equal(relative.ok, false)
    assert.match(relative.error, /저장 위치/)

    const blank = resolveMeetingsDir(profileDir, '   ')
    assert.equal(blank.ok, false)
    assert.match(blank.error, /저장 위치/)
  })
})

test('resolveMeetingsDir rejects UNC, device, root-relative, drive-relative, profile, and install paths', () => {
  withProfile(dir => {
    const appDir = path.join(dir, 'app')
    const profileDir = path.join(dir, 'profile')
    fs.mkdirSync(appDir, { recursive: true })
    fs.mkdirSync(profileDir, { recursive: true })

    for (const bad of [
      '\\\\server\\share\\meetings',
      '//server/share/meetings',
      '\\\\.\\pipe\\realminute',
      '\\\\?\\C:\\meetings',
      '\\meetings',
      'C:meetings',
      path.join(dir, 'NUL'),
      path.join(dir, 'COM1.txt'),
      path.join(dir, 'con', 'meetings'),
      profileDir,
      path.join(profileDir, 'config'),
      path.join(profileDir, 'logs'),
      dir,
      appDir,
      path.join(appDir, 'bin')
    ]) {
      const result = resolveMeetingsDir(profileDir, bad, { appDir })
      assert.equal(result.ok, false, `expected rejection for ${bad}`)
      assert.match(result.error, /자동으로 옮기지 않습니다/)
    }
  })
})

test('resolveMeetingsDir rejects symlink leaf and symlink ancestor into profile or app dir', () => {
  if (process.platform === 'win32') return
  withProfile(dir => {
    const appDir = path.join(dir, 'app')
    const profileDir = path.join(dir, 'profile')
    const outsideDir = path.join(dir, 'outside')
    fs.mkdirSync(appDir, { recursive: true })
    fs.mkdirSync(profileDir, { recursive: true })
    fs.mkdirSync(outsideDir, { recursive: true })

    const linkToOutside = path.join(dir, 'link-outside')
    fs.symlinkSync(outsideDir, linkToOutside)
    const leafResult = resolveMeetingsDir(profileDir, linkToOutside, { appDir })
    assert.equal(leafResult.ok, false)
    assert.match(leafResult.error, /심볼릭 링크/)

    const linkToProfile = path.join(dir, 'link-profile')
    fs.symlinkSync(profileDir, linkToProfile)
    const nestedResult = resolveMeetingsDir(profileDir, path.join(linkToProfile, 'nested-meetings'), { appDir })
    assert.equal(nestedResult.ok, false)
    assert.match(nestedResult.error, /프로필 폴더/)

    const linkToApp = path.join(dir, 'link-app')
    fs.symlinkSync(appDir, linkToApp)
    const appNestedResult = resolveMeetingsDir(profileDir, path.join(linkToApp, 'nested-meetings'), { appDir })
    assert.equal(appNestedResult.ok, false)
    assert.match(appNestedResult.error, /설치 폴더/)
  })
})

test('resolveMeetingsDir reports existing default meetings without moving them', () => {
  withProfile(dir => {
    const appDir = path.join(dir, 'app')
    const profileDir = path.join(dir, 'profile')
    const defaultDir = getDefaultMeetingsDir(profileDir)
    fs.mkdirSync(defaultDir, { recursive: true })
    const oldMeeting = path.join(defaultDir, 'old-meeting.txt')
    fs.writeFileSync(oldMeeting, 'keep me', 'utf8')

    const customDir = path.join(dir, 'new-meetings')
    const resolved = resolveMeetingsDir(profileDir, customDir, { appDir })
    assert.equal(resolved.ok, true)
    assert.equal(resolved.isCustom, true)
    assert.equal(resolved.hasExistingMeetings, true)
    assert.match(resolved.notice, /자동으로 옮기지 않으며/)

    const writable = ensureWritableMeetingsDir(resolved.dir, { isCustom: resolved.isCustom })
    assert.equal(writable.ok, true)
    assert.deepEqual(fs.readdirSync(customDir), [])
    assert.equal(fs.readFileSync(oldMeeting, 'utf8'), 'keep me')
    if (process.platform !== 'win32') {
      assert.equal(fs.statSync(customDir).mode & 0o777, 0o700)
    }
  })
})

test('ensureWritableMeetingsDir rejects low disk space clearly', () => {
  withProfile(dir => {
    const target = path.join(dir, 'meetings')
    const result = ensureWritableMeetingsDir(target, {
      isCustom: true,
      minFreeBytes: 1024,
      statfsSync: () => ({ bavail: 1, bsize: 512 })
    })
    assert.equal(result.ok, false)
    assert.match(result.error, /용량이 부족/)
    assert.match(result.error, /권장 10GB 이상/)
    assert.match(result.error, /자동으로 옮기지 않습니다/)

    const ok = ensureWritableMeetingsDir(target, {
      isCustom: true,
      minFreeBytes: 1024,
      statfsSync: () => ({ bavail: 4, bsize: 512 })
    })
    assert.equal(ok.ok, true)
  })
})

test('ensureWritableMeetingsDir explains unwritable targets clearly', () => {
  withProfile(dir => {
    const fileTarget = path.join(dir, 'not-a-directory')
    fs.writeFileSync(fileTarget, 'data', 'utf8')
    const fileResult = ensureWritableMeetingsDir(fileTarget, { isCustom: true })
    assert.equal(fileResult.ok, false)
    assert.match(fileResult.error, /저장할 수 없습니다/)
    assert.match(fileResult.error, /쓰기 권한/)
    assert.match(fileResult.error, /자동으로 옮기지 않습니다/)

    const defaultFile = ensureWritableMeetingsDir(fileTarget, { isCustom: false })
    assert.equal(defaultFile.ok, false)
    assert.match(defaultFile.error, /기본 저장 폴더에 저장할 수 없습니다/)

    if (process.platform !== 'win32' && process.getuid?.() !== 0) {
      const readOnlyDir = path.join(dir, 'readonly')
      fs.mkdirSync(readOnlyDir, { mode: 0o500 })
      try {
        const roResult = ensureWritableMeetingsDir(readOnlyDir, { isCustom: true })
        assert.equal(roResult.ok, false)
        assert.match(roResult.error, /저장할 수 없습니다/)
      } finally {
        fs.chmodSync(readOnlyDir, 0o700)
      }
    }
  })
})

test('resolveMeetingsDir refuses a profile child whose name starts with two dots', () => {
  withProfile(dir => {
    const profile = path.join(dir, 'profile')
    fs.mkdirSync(profile, { recursive: true })
    assert.equal(resolveMeetingsDir(profile, path.join(profile, '..hidden')).ok, false)
    assert.equal(resolveMeetingsDir(profile, path.join(dir, '..sibling')).ok, true)
  })
})

test('resolveMeetingsDir accepts an ordinary folder reached through a linked parent', () => {
  withProfile(dir => {
    const real = path.join(dir, 'real')
    fs.mkdirSync(path.join(real, 'records'), { recursive: true })
    const linkedParent = path.join(dir, 'linked')
    fs.symlinkSync(real, linkedParent, 'junction')
    const resolved = resolveMeetingsDir(path.join(dir, 'profile'), path.join(linkedParent, 'records'))
    assert.equal(resolved.ok, true)
    assert.equal(ensureWritableMeetingsDir(resolved.dir, { isCustom: true, minFreeBytes: 0 }).ok, true)
  })
})
