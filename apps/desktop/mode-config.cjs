const fs = require('node:fs')
const { randomBytes } = require('node:crypto')
const os = require('node:os')
const path = require('node:path')

const CONFIG_SCHEMA = 1
const DEFAULT_SERVER_PORT = 18877
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]'])

function defaultConfig() {
  return {
    schema: CONFIG_SCHEMA,
    mode: 'personal',
    sharedPcAccount: false,
    externalAccess: false,
    serverUrl: null,
    serverOrigin: null,
    loginOrigins: [],
    serverPort: DEFAULT_SERVER_PORT,
    dataDir: null
  }
}

function getConfigPath(profileDir) {
  return path.join(profileDir, 'config', 'install-mode.json')
}

function validateServerUrl(value) {
  if (typeof value !== 'string' || value.length === 0) {
    return { ok: false, error: '서버 주소를 입력해 주세요.' }
  }
  if (value !== value.trim() || /\s/.test(value) || value.includes(',')) {
    return { ok: false, error: '서버 주소는 하나의 URL만 입력해 주세요.' }
  }
  if (value.includes('?') || value.includes('#')) {
    return { ok: false, error: '서버 주소에는 쿼리나 프래그먼트를 넣을 수 없습니다.' }
  }
  let parsed
  try {
    parsed = new URL(value)
  } catch {
    return { ok: false, error: '올바른 서버 주소(https://...)를 입력해 주세요.' }
  }
  if (parsed.username || parsed.password || value.includes('@')) {
    return { ok: false, error: '서버 주소에는 계정 정보를 포함할 수 없습니다.' }
  }
  if (parsed.port === '0') {
    return { ok: false, error: '올바른 서버 주소(https://...)를 입력해 주세요.' }
  }
  if (parsed.pathname !== '/') {
    return { ok: false, error: '서버 주소에는 경로 없이 origin만 입력해 주세요.' }
  }
  const isHttps = parsed.protocol === 'https:'
  const isLoopbackHttp = parsed.protocol === 'http:' && LOOPBACK_HOSTS.has(parsed.hostname)
  if (!isHttps && !isLoopbackHttp) {
    return { ok: false, error: '서버 주소는 https:// 또는 로컬 루프백(http://127.0.0.1, http://localhost)만 허용됩니다.' }
  }
  return { ok: true, origin: parsed.origin }
}

function parseLoginOrigins(value) {
  const invalid = { ok: false, error: '로그인 제공자 주소는 https:// 로 시작하는 주소만 경로 없이 입력해 주세요.' }
  if (value === undefined || value === null) return { ok: true, origins: [] }
  if (!Array.isArray(value)) return invalid
  const origins = []
  for (const entry of value) {
    const validated = validateServerUrl(entry)
    if (!validated.ok || !validated.origin.startsWith('https://')) return invalid
    origins.push(validated.origin)
  }
  return { ok: true, origins }
}

function parseModeConfig(raw) {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ok: false, error: '설치 모드 설정 파일 형식이 올바르지 않습니다.' }
  }
  if (raw.schema !== CONFIG_SCHEMA) {
    return { ok: false, error: '지원하지 않는 설치 모드 설정 스키마입니다.' }
  }
  if (raw.mode !== 'personal' && raw.mode !== 'enterprise-connect') {
    return { ok: false, error: '알 수 없는 설치 모드입니다.' }
  }
  if (raw.shared_pc_account !== undefined && typeof raw.shared_pc_account !== 'boolean') {
    return { ok: false, error: '설치 모드 설정 파일의 shared_pc_account 값이 올바르지 않습니다.' }
  }
  if (raw.external_access !== undefined && typeof raw.external_access !== 'boolean') {
    return { ok: false, error: '외부 기기 접속 설정값이 올바르지 않습니다.' }
  }
  if (raw.external_access === true) {
    return { ok: false, error: '외부 기기 접속은 기본 차단되어 있으며 현재 지원하지 않습니다.' }
  }
  let serverPort = DEFAULT_SERVER_PORT
  if (raw.server_port !== undefined && raw.server_port !== null) {
    if (!Number.isInteger(raw.server_port) || raw.server_port < 1 || raw.server_port > 65535) {
      return { ok: false, error: '서버 포트 설정값이 올바르지 않습니다.' }
    }
    serverPort = raw.server_port
  }
  let dataDir = null
  if (raw.data_dir !== undefined && raw.data_dir !== null) {
    if (typeof raw.data_dir !== 'string' || raw.data_dir.trim().length === 0) {
      return { ok: false, error: '데이터 폴더 설정값이 올바르지 않습니다.' }
    }
    dataDir = raw.data_dir
  }
  let serverUrl = null
  let serverOrigin = null
  const login = parseLoginOrigins(raw.login_origins)
  if (!login.ok) return login
  if (raw.mode === 'personal' && login.origins.length > 0) {
    return { ok: false, error: '이 PC를 서버로 사용할 때는 로그인 제공자 주소를 지정할 수 없습니다.' }
  }
  if (raw.mode === 'enterprise-connect') {
    const validated = validateServerUrl(raw.server_url)
    if (!validated.ok) return validated
    serverUrl = validated.origin
    serverOrigin = validated.origin
  } else if (raw.server_url !== undefined && raw.server_url !== null) {
    return { ok: false, error: '이 PC를 서버로 사용할 때는 서버 주소를 지정할 수 없습니다.' }
  }
  return {
    ok: true,
    config: {
      schema: CONFIG_SCHEMA,
      mode: raw.mode,
      sharedPcAccount: raw.shared_pc_account ?? false,
      externalAccess: false,
      serverUrl,
      serverOrigin,
      loginOrigins: login.origins,
      serverPort,
      dataDir
    }
  }
}

function loadModeConfig(profileDir) {
  const filePath = getConfigPath(profileDir)
  let text
  try {
    text = fs.readFileSync(filePath, 'utf8')
  } catch (error) {
    if (error && error.code === 'ENOENT') {
      return { ok: true, config: defaultConfig(), source: 'default', path: filePath }
    }
    return { ok: false, error: '설치 모드 설정 파일을 읽을 수 없습니다.', path: filePath }
  }
  let parsed
  try {
    parsed = JSON.parse(text)
  } catch {
    return { ok: false, error: '설치 모드 설정 파일(JSON)을 해석할 수 없습니다.', path: filePath }
  }
  const result = parseModeConfig(parsed)
  if (!result.ok) return { ...result, path: filePath }
  return { ...result, source: 'file', path: filePath }
}

const MIN_FREE_BYTES = 256 * 1024 * 1024
const WINDOWS_RESERVED_DEVICE_RE = /^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$/i
const UNSAFE_DATA_DIR_CONTROL_RE = /[\x00-\x1f\x7f]/

function getDefaultMeetingsDir(profileDir) {
  return path.join(profileDir, 'meetings')
}

function isUnsafeDataDirSyntax(trimmed) {
  if (UNSAFE_DATA_DIR_CONTROL_RE.test(trimmed)) return 'control'
  if (/^[\\/]{2}/.test(trimmed)) return 'unc-or-device'
  if (/^\\/.test(trimmed)) return 'root-relative'
  if (/^[A-Za-z]:(?![\\/])/.test(trimmed)) return 'drive-relative'
  if (!path.isAbsolute(trimmed)) return 'relative'
  const parts = trimmed.split(/[\\/]+/).filter(Boolean)
  for (const part of parts) {
    if (WINDOWS_RESERVED_DEVICE_RE.test(part)) return 'device-name'
  }
  return null
}

function realpathForCompare(targetPath) {
  let current = path.resolve(targetPath)
  const suffix = []
  while (true) {
    try {
      const resolved = fs.realpathSync(current)
      const combined = suffix.length ? path.join(resolved, ...suffix.reverse()) : resolved
      return process.platform === 'win32' ? combined.toLowerCase() : combined
    } catch (error) {
      if (error && error.code !== 'ENOENT' && error.code !== 'ENOTDIR') break
      const parent = path.dirname(current)
      if (parent === current) break
      suffix.push(path.basename(current))
      current = parent
    }
  }
  const fallback = path.resolve(targetPath)
  return process.platform === 'win32' ? fallback.toLowerCase() : fallback
}

function isSymlinkPath(targetPath) {
  try {
    return fs.lstatSync(targetPath).isSymbolicLink()
  } catch {
    return false
  }
}

function isSameOrInside(candidate, base) {
  const rel = path.relative(realpathForCompare(base), realpathForCompare(candidate))
  return rel === '' || (rel !== '..' && !rel.startsWith('..' + path.sep) && !path.isAbsolute(rel))
}

function directoryHasEntries(dirPath) {
  try {
    return fs.readdirSync(dirPath).length > 0
  } catch {
    return false
  }
}

function resolveMeetingsDir(profileDir, dataDir, { appDir = null } = {}) {
  const defaultDir = getDefaultMeetingsDir(profileDir)
  if (dataDir === undefined || dataDir === null) {
    return { ok: true, dir: defaultDir, isCustom: false, defaultDir, hasExistingMeetings: false, notice: null }
  }
  if (typeof dataDir !== 'string' || dataDir.trim().length === 0) {
    return {
      ok: false,
      error: '저장 위치 설정이 올바르지 않습니다. 다른 폴더를 지정하거나 기본 폴더를 사용하세요.',
      defaultDir
    }
  }
  const trimmed = dataDir.trim()
  const unsafe = isUnsafeDataDirSyntax(trimmed)
  if (unsafe) {
    const error = unsafe === 'unc-or-device' || unsafe === 'device-name'
      ? '네트워크 공유 폴더나 장치 경로는 저장 위치로 쓸 수 없습니다. 이 기기의 일반 폴더를 지정하거나 기본 폴더를 사용하세요. 기존 회의는 자동으로 옮기지 않습니다.'
      : '저장 위치 설정이 올바르지 않습니다. 전체 경로(절대 경로)를 지정하거나 기본 폴더를 사용하세요. 기존 회의는 자동으로 옮기지 않습니다.'
    return { ok: false, error, defaultDir }
  }
  const dir = path.resolve(trimmed)
  if (isSymlinkPath(dir)) {
    return {
      ok: false,
      error: '바로가기(심볼릭 링크·정션)는 저장 위치로 쓸 수 없습니다. 이 기기의 일반 폴더를 지정하거나 기본 폴더를 사용하세요. 기존 회의는 자동으로 옮기지 않습니다.',
      defaultDir
    }
  }
  if (realpathForCompare(dir) === realpathForCompare(defaultDir)) {
    return { ok: true, dir, isCustom: false, defaultDir, hasExistingMeetings: false, notice: null }
  }
  if (isSameOrInside(dir, profileDir) || isSameOrInside(profileDir, dir)) {
    return {
      ok: false,
      error: '앱 설정·프로필 폴더나 그 상위 폴더는 저장 위치로 쓸 수 없습니다. 별도의 일반 폴더를 지정하거나 기본 폴더를 사용하세요. 기존 회의는 자동으로 옮기지 않습니다.',
      defaultDir
    }
  }
  if (appDir && (isSameOrInside(dir, appDir) || isSameOrInside(appDir, dir))) {
    return {
      ok: false,
      error: '앱 설치 폴더나 그 상위 폴더는 저장 위치로 쓸 수 없습니다. 별도의 일반 폴더를 지정하거나 기본 폴더를 사용하세요. 기존 회의는 자동으로 옮기지 않습니다.',
      defaultDir
    }
  }
  const hasExistingMeetings = directoryHasEntries(defaultDir)
  const notice = hasExistingMeetings
    ? `새 회의는 선택한 폴더(${dir})에 저장합니다. 기존 기본 폴더의 회의는 자동으로 옮기지 않으며, 필요하면 직접 복사하세요.`
    : null
  return { ok: true, dir, isCustom: true, defaultDir, hasExistingMeetings, notice }
}

function unwritableMeetingsDirMessage(meetingsDir, isCustom) {
  if (isCustom) {
    return `선택한 폴더(${meetingsDir})에 저장할 수 없습니다. 쓰기 권한과 남은 용량(권장 10GB 이상)을 확인하거나 다른 폴더를 지정하세요. 기존 회의는 자동으로 옮기지 않습니다.`
  }
  return '기본 저장 폴더에 저장할 수 없습니다. 쓰기 권한과 남은 용량(권장 10GB 이상)을 확인한 뒤 다시 시작하세요.'
}

function lowSpaceMeetingsDirMessage(meetingsDir, isCustom) {
  if (isCustom) {
    return `선택한 폴더(${meetingsDir})의 남은 용량이 부족해 저장할 수 없습니다. 공간을 확보하거나 다른 폴더를 지정하세요(권장 10GB 이상). 기존 회의는 자동으로 옮기지 않습니다.`
  }
  return '기본 저장 폴더의 남은 용량이 부족해 저장할 수 없습니다. 공간을 확보한 뒤 다시 시작하세요(권장 10GB 이상).'
}

function ensureWritableMeetingsDir(
  meetingsDir,
  { isCustom = false, minFreeBytes = MIN_FREE_BYTES, statfsSync = fs.statfsSync } = {}
) {
  let probePath = null
  try {
    fs.mkdirSync(meetingsDir, { recursive: true, mode: 0o700 })
    const stat = fs.statSync(meetingsDir)
    if (!stat.isDirectory()) {
      return { ok: false, error: unwritableMeetingsDirMessage(meetingsDir, isCustom) }
    }
    if (typeof statfsSync === 'function' && Number.isFinite(minFreeBytes) && minFreeBytes > 0) {
      const fsStats = statfsSync(meetingsDir)
      const freeBytes = Number(fsStats.bavail) * Number(fsStats.bsize)
      if (Number.isFinite(freeBytes) && freeBytes < minFreeBytes) {
        return { ok: false, error: lowSpaceMeetingsDirMessage(meetingsDir, isCustom) }
      }
    }
    probePath = path.join(meetingsDir, `.realminute-write-check-${randomBytes(8).toString('hex')}`)
    const fd = fs.openSync(probePath, 'wx', 0o600)
    fs.closeSync(fd)
    return { ok: true, dir: meetingsDir }
  } catch {
    return { ok: false, error: unwritableMeetingsDirMessage(meetingsDir, isCustom) }
  } finally {
    if (probePath) {
      try { fs.unlinkSync(probePath) } catch {}
    }
  }
}

function getSessionPartition(config) {
  if (config.mode === 'personal') return 'persist:realminute'
  return config.sharedPcAccount ? 'persist:realminute-enterprise-shared' : 'persist:realminute-enterprise'
}

const LOGOUT_PATHS = new Set(['/logout', '/oauth2/sign_out', '/cdn-cgi/access/logout'])

function parseUrl(value) {
  if (typeof value !== 'string' || value.length === 0) return null
  if (value !== value.trim()) return null
  try {
    return new URL(value)
  } catch {
    return null
  }
}

function isAllowedNavigationUrl(url, origin) {
  return typeof url === 'string' && (url === origin || url.startsWith(origin + '/'))
}

function isAllowedExternalAuthUrl(url) {
  const parsed = parseUrl(url)
  if (!parsed) return false
  if (parsed.protocol !== 'https:') return false
  if (parsed.username || parsed.password) return false
  return true
}

function isAllowedEnterpriseNavigationUrl(url, origin, loginOrigins) {
  return isAllowedNavigationUrl(url, origin) ||
    (isAllowedExternalAuthUrl(url) && loginOrigins.includes(new URL(url).origin))
}

function isAllowedRequestUrl(url, origin) {
  if (typeof url !== 'string') return false
  const wsOrigin = origin.replace(/^http/, 'ws')
  return isAllowedNavigationUrl(url, origin) ||
    url.startsWith(wsOrigin + '/') ||
    url.startsWith('blob:' + origin + '/') ||
    url.startsWith('data:')
}

function isSameOriginUrl(url, origin) {
  const parsed = parseUrl(url)
  return Boolean(parsed && parsed.origin === origin)
}

function isExternalPage(currentUrl, origin) {
  return !isSameOriginUrl(currentUrl, origin) && isAllowedExternalAuthUrl(currentUrl)
}

function isAllowedEnterpriseRequestUrl(details, origin, currentUrl, loginOrigins) {
  const { url, resourceType, webContentsId } = details
  if (typeof url !== 'string') return false
  if (resourceType === 'mainFrame') {
    return isAllowedEnterpriseNavigationUrl(url, origin, loginOrigins)
  }
  if (isExternalPage(currentUrl, origin)) {
    if (isSameOriginUrl(url, origin)) return webContentsId === undefined
    if (isAllowedExternalAuthUrl(url)) return true
    if (url.startsWith('data:image/') || url.startsWith('data:font/')) return true
    return false
  }
  return isAllowedRequestUrl(url, origin)
}

// Service and shared worker requests have no webContentsId. Of those, only the server's own service worker can send it a navigate-mode request.
function isAllowedEnterpriseRequestHeaders(details, origin, currentUrl) {
  const { url, webContentsId, requestHeaders } = details
  if (webContentsId !== undefined || !isSameOriginUrl(url, origin) || !isExternalPage(currentUrl, origin)) return true
  return requestHeaders['Sec-Fetch-Mode'] === 'navigate'
}

function isLogoutUrl(url, origin) {
  if (!isAllowedNavigationUrl(url, origin)) return false
  const parsed = parseUrl(url)
  return Boolean(parsed && LOGOUT_PATHS.has(parsed.pathname))
}

const RECORDING_CHECKED_LOGOUTS = new Set(['POST /logout', 'GET /cdn-cgi/access/logout'])

function isCheckedLogoutRequest(details, origin, currentUrl) {
  const { url, method, resourceType } = details
  if (resourceType !== 'mainFrame' || !isSameOriginUrl(currentUrl, origin) || !isLogoutUrl(url, origin)) return false
  return RECORDING_CHECKED_LOGOUTS.has(`${method} ${new URL(url).pathname}`)
}

function isAllowedDownload(urlChain, origin, currentUrl) {
  return isSameOriginUrl(currentUrl, origin) && urlChain.length > 0 &&
    urlChain.every(url => isAllowedNavigationUrl(url, origin) || url.startsWith('blob:' + origin + '/'))
}

const LOG_MAX_BYTES = 256 * 1024
const LOG_PENDING_MAX = 16 * 1024
const LOG_SPEECH_RE = /\[\d{2}:\d{2}:\d{2}[.,]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[.,]\d{3}\][^\r\n]*/g
const LOG_SECRET_RE = /(?:sk-|key-|ghp_|xox[a-z]-|bearer\s+)[A-Za-z0-9._-]+|(?:api[_-]?key|token|secret|password|x-app-start)\s*[=:]\s*\S+|\b[A-Za-z0-9+/_\-]{32,}={0,2}/gi
const LOG_QUOTED_PATH_RE = /(['"])(?:[A-Za-z]:[\\/]|\\\\|\/\/|\.{1,2}[\\/]|\/(?:Users|home|private|var|tmp|opt|mnt)\/)[^'"\r\n]+\1/g
const LOG_WIN_PATH_RE = /[A-Za-z]:[\\/](?:[^\r\n'":;,()<>|]+[\\/])*[^\s\r\n'":;,()<>|]+/g
const LOG_UNC_PATH_RE = /(?:\\\\[^\r\n'":;,()<>|]+\\|\/\/[^\r\n'":;,()<>|]+\/)(?:[^\r\n'":;,()<>|]+[\\/])*[^\s\r\n'":;,()<>|]+/g
const LOG_POSIX_USER_PATH_RE = /\/(?:Users|home|private|var|tmp|opt|mnt)\/(?:[^\r\n'":;,()<>|]+\/)*[^\s\r\n'":;,()<>|]+/g
const LOG_WIN_REL_PATH_RE = /(?:\.{1,2}\\[^\s\r\n'":;,()<>|]+|\b[A-Za-z0-9_.-]+(?:\\[A-Za-z0-9_.-]+)+)/g

function sanitizeLogText(text, secrets = []) {
  let out = String(text ?? '')
  for (const secret of secrets) {
    if (secret) out = out.split(secret).join('[redacted]')
  }
  out = out.replace(LOG_SPEECH_RE, '[speech redacted]')
  out = out.replace(LOG_SECRET_RE, '[redacted]')
  out = out.replace(LOG_QUOTED_PATH_RE, '$1[path]$1')
  out = out.replace(LOG_UNC_PATH_RE, '[path]')
  out = out.replace(LOG_WIN_PATH_RE, '[path]')
  out = out.replace(LOG_POSIX_USER_PATH_RE, '[path]')
  out = out.replace(LOG_WIN_REL_PATH_RE, '[path]')
  return out
}

function createServerLogger(profileDir, { maxBytes = LOG_MAX_BYTES, secrets = [] } = {}) {
  const dir = path.join(profileDir, 'logs')
  const logPath = path.join(dir, 'local-server.log')
  const backupPath = path.join(dir, 'local-server.log.1')
  let pending = ''

  function ensureDir() {
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    try { fs.chmodSync(dir, 0o700) } catch {}
  }

  function appendLine(rawLine) {
    const clean = sanitizeLogText(rawLine, secrets).replace(/\r+$/, '')
    if (!clean) return
    const entry = `${new Date().toISOString()} ${clean}\n`
    const size = Buffer.byteLength(entry, 'utf8')
    try {
      ensureDir()
      let currentSize = 0
      try { currentSize = fs.statSync(logPath).size } catch {}
      if (currentSize > 0 && currentSize + size > maxBytes) {
        try { fs.rmSync(backupPath, { force: true }) } catch {}
        fs.renameSync(logPath, backupPath)
      }
      fs.appendFileSync(logPath, entry, { encoding: 'utf8', mode: 0o600 })
      try { fs.chmodSync(logPath, 0o600) } catch {}
    } catch {}
  }

  return {
    logPath,
    backupPath,
    write(chunk) {
      pending += chunk.toString('utf8')
      if (pending.length > LOG_PENDING_MAX) pending = pending.slice(-LOG_PENDING_MAX)
      let idx
      while ((idx = pending.indexOf('\n')) !== -1) {
        appendLine(pending.slice(0, idx))
        pending = pending.slice(idx + 1)
      }
    },
    flush() {
      if (pending) {
        appendLine(pending)
        pending = ''
      }
    }
  }
}

function entries(dir) {
  try {
    return fs.readdirSync(dir, { withFileTypes: true })
  } catch (error) {
    if (error && error.code === 'ENOENT') return []
    throw error
  }
}

function hasMeetingData(dataDir) {
  const recordings = path.join(dataDir, 'recordings')
  return entries(recordings).some(entry => entry.isDirectory() && !/^[_.]/.test(entry.name)) ||
    entries(path.join(recordings, '_trash')).length > 0
}

function hasPairedPhone(dataDir) {
  let file = path.join(dataDir, 'paired-devices.json')
  try {
    const vaultId = fs.readFileSync(path.join(dataDir, 'vault-id'), 'utf8').trim()
    if (!/^[0-9a-f]{32}$/.test(vaultId)) return true
    const home = process.env.REALMINUTE_VAULT_HOME || os.homedir()
    file = path.join(home, '.realminute-vaults', vaultId, 'vault.json')
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
  }
  try {
    const state = JSON.parse(fs.readFileSync(file, 'utf8'))
    return Object.values(state.devices || {}).some(device => !device.revoked)
  } catch (error) {
    if (error.code === 'ENOENT') return false
    if (error instanceof SyntaxError) return true
    throw error
  }
}

function hasAccounts(dataDir) {
  return fs.existsSync(path.join(dataDir, 'recordings', '_auth', 'accounts.sqlite'))
}

function isDataDir(dir) {
  const found = new Map(entries(dir).map(entry => [entry.name, entry]))
  if (found.has('account.json')) return false
  if (found.has('onboarding.json') || found.has('pc-identity.json') || found.has('vault-id')) return true
  const lock = found.get('lock')
  return !!found.get('recordings')?.isDirectory() && !!lock?.isFile() && fs.statSync(path.join(dir, 'lock')).size === 0
}

function planDataDirChange(profileDir, currentDataDir, picked, { appDir } = {}) {
  const current = resolveMeetingsDir(profileDir, currentDataDir, { appDir })
  if (!current.ok) return current
  let target
  try {
    if (hasAccounts(current.dir)) {
      return { ok: false, error: '로그인 계정이 있어 저장 위치를 바꿀 수 없습니다. 계정과 회의는 자동으로 옮기지 않습니다.' }
    }
    if (hasMeetingData(current.dir)) {
      return { ok: false, error: '회의가 있어 저장 위치를 바꿀 수 없습니다. 기존 회의는 자동으로 옮기지 않습니다.' }
    }
    if (hasPairedPhone(current.dir)) {
      return { ok: false, error: '연결한 휴대폰이 있어 저장 위치를 바꿀 수 없습니다. 「휴대폰 연결」에서 먼저 해제하세요.' }
    }
    if (realpathForCompare(picked) === realpathForCompare(current.dir)) return { ok: true, changed: false }
    target = entries(picked).length === 0 || isDataDir(picked) ? picked : path.join(picked, 'RealMinute')
    if (hasAccounts(target)) {
      return { ok: false, error: '로그인 계정이 있는 폴더입니다. 다른 폴더를 고르세요.' }
    }
    if (entries(target).some(entry => entry.name === 'account.json')) {
      return { ok: false, error: '다른 RealMinute 로컬 서버가 쓰는 폴더입니다. 다른 폴더를 고르세요.' }
    }
  } catch {
    return { ok: false, error: '폴더 내용을 확인하지 못해 저장 위치를 바꾸지 않았습니다.' }
  }
  const resolved = resolveMeetingsDir(profileDir, target, { appDir })
  if (!resolved.ok) return resolved
  if (realpathForCompare(resolved.dir) === realpathForCompare(current.dir)) return { ok: true, changed: false }
  const writable = ensureWritableMeetingsDir(resolved.dir, { isCustom: true })
  if (!writable.ok) return writable
  return { ok: true, changed: true, dir: resolved.dir, from: current.dir }
}

function saveDataDir(profileDir, from, dir) {
  for (const name of ['onboarding', 'solo_settings']) {
    const settings = path.join(from, `${name}.json`)
    const copy = path.join(dir, `${name}.json`)
    if (fs.lstatSync(copy, { throwIfNoEntry: false })) {
      fs.renameSync(copy, path.join(dir, `${name}.replaced-${randomBytes(6).toString('hex')}.json`))
    }
    if (fs.lstatSync(settings, { throwIfNoEntry: false })?.isFile()) {
      fs.copyFileSync(settings, copy, fs.constants.COPYFILE_EXCL)
    }
  }
  const filePath = getConfigPath(profileDir)
  let raw
  try {
    raw = JSON.parse(fs.readFileSync(filePath, 'utf8'))
  } catch (error) {
    if (!error || error.code !== 'ENOENT') throw error
    raw = {
      schema: CONFIG_SCHEMA, mode: 'personal', shared_pc_account: false,
      external_access: false, server_url: null, server_port: DEFAULT_SERVER_PORT
    }
  }
  fs.mkdirSync(path.dirname(filePath), { recursive: true })
  const temp = `${filePath}.${randomBytes(6).toString('hex')}.tmp`
  fs.writeFileSync(temp, JSON.stringify({ ...raw, data_dir: dir }, null, 2) + '\n', { flag: 'wx' })
  fs.renameSync(temp, filePath)
}

module.exports = {
  planDataDirChange,
  saveDataDir,
  CONFIG_SCHEMA,
  DEFAULT_SERVER_PORT,
  MIN_FREE_BYTES,
  defaultConfig,
  getConfigPath,
  validateServerUrl,
  parseModeConfig,
  loadModeConfig,
  getDefaultMeetingsDir,
  resolveMeetingsDir,
  ensureWritableMeetingsDir,
  getSessionPartition,
  isAllowedNavigationUrl,
  isAllowedExternalAuthUrl,
  isAllowedEnterpriseNavigationUrl,
  isAllowedRequestUrl,
  isAllowedEnterpriseRequestUrl,
  isAllowedEnterpriseRequestHeaders,
  isLogoutUrl,
  isCheckedLogoutRequest,
  isAllowedDownload,
  sanitizeLogText,
  createServerLogger
}
