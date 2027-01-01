const { execFile } = require('node:child_process')
const { createHash, randomBytes } = require('node:crypto')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')

const KEYCHAIN_SERVICE = 'com.realminute.desktop'
const SECRET_RE = /^[0-9a-f]{64}$/
const TRAY_SIZE = 16

function desktopPlatform(env = process.env, platform = process.platform) {
  if (env.REALMINUTE_DESKTOP_PLATFORM) return env.REALMINUTE_DESKTOP_PLATFORM
  if (env.LOCALAPPDATA) return 'win32'
  return platform
}

function systemAudioSupported(platform, osVersion = '') {
  if (platform === 'win32') return true
  if (platform !== 'darwin') return false
  const [major, minor] = String(osVersion || '').split('.').map(part => Number.parseInt(part, 10))
  if (!Number.isFinite(major)) return false
  return major > 14 || (major === 14 && minor >= 2)
}

function resolveProfile(platform, env = process.env, home = os.homedir()) {
  if (platform === 'darwin') {
    return path.join(home, 'Library', 'Application Support', 'RealMinute', 'Desktop')
  }
  return path.join(env.LOCALAPPDATA, 'RealMinute', 'Desktop')
}

function keychainAccount(dataDir) {
  return createHash('sha256').update(String(dataDir)).digest('hex').slice(0, 32)
}

function keychainArgs(action, dataDir, secret = null, keychainPath = null) {
  const account = keychainAccount(dataDir)
  const verb = action === 'store' ? 'add' : action === 'read' ? 'find' : action
  const args = verb === 'add'
    ? ['add-generic-password', '-U', '-a', account, '-s', KEYCHAIN_SERVICE, '-w', secret]
    : [`${verb}-generic-password`, '-a', account, '-s', KEYCHAIN_SERVICE]
  if (verb === 'find') args.push('-w')
  if (keychainPath) args.push(keychainPath)
  return args
}

function runSecurity(args, { securityBin = process.env.REALMINUTE_SECURITY_BIN || '/usr/bin/security', input } = {}) {
  return new Promise((resolve, reject) => {
    const child = execFile(securityBin, args, { windowsHide: true, timeout: 15000 }, (error, stdout, stderr) => {
      if (error || (input && stderr)) {
        reject(Object.assign(new Error('Keychain command failed'), { code: error?.code }))
      } else resolve(stdout.trim())
    })
    if (input) {
      child.stdin.on('error', () => reject(new Error('Keychain input failed')))
      child.stdin.end(input)
    }
  })
}

async function selectedKeychain(options, run, previous) {
  const file = options.keychainPath ?? process.env.REALMINUTE_KEYCHAIN
  if (file == null && !previous) return null
  if (!path.isAbsolute(file) || /["\\\x00-\x1f\x7f]/.test(file)) throw new Error('Invalid keychain path')
  const actual = file.endsWith('.keychain') && !fs.lstatSync(file, { throwIfNoEntry: false }) ? file + '-db' : file
  const { dev, ino } = previous ?? fs.lstatSync(actual, { bigint: true })
  if (previous && previous.path !== actual) throw new Error('Keychain path changed')
  const check = () => {
    const stat = fs.lstatSync(actual, { bigint: true })
    if (!stat.isFile() || stat.dev !== dev || stat.ino !== ino) throw new Error('Invalid keychain')
  }
  check()
  await run(['show-keychain-info', actual], options)
  check()
  return { path: actual, dev, ino }
}

async function loadOrCreateSecret(dataDir, options = {}) {
  const run = options.run || runSecurity
  const account = keychainAccount(dataDir)
  try {
    const keychain = await selectedKeychain(options, run)
    const read = keychainArgs('read', dataDir, null, keychain?.path)
    const existing = await run(read, options).catch(error => {
      if (error.code !== 44) throw error
      return null
    })
    if (existing !== null) {
      if (!SECRET_RE.test(existing)) throw new Error('Invalid keychain item')
      return { secret: existing, created: false, account }
    }
    if (keychain) await selectedKeychain(options, run, keychain)
    const secret = (options.generate || (() => randomBytes(32).toString('hex')))()
    if (!SECRET_RE.test(secret)) throw new Error('Invalid start key')
    const command = keychainArgs('store', dataDir, secret)
    if (keychain) command.push(`"${keychain.path}"`)
    await run(['-i'], { ...options, input: command.join(' ') + '\n' })
    if (keychain && await run(read, options) !== secret) throw new Error('Keychain write failed')
    return { secret, created: true, account }
  } catch {
    throw new Error('Keychain lookup or storage failed')
  }
}

async function deleteSecret(dataDir, options = {}) {
  const run = options.run || runSecurity
  try {
    const keychain = await selectedKeychain(options, run)
    return await run(keychainArgs('delete', dataDir, null, keychain?.path), options)
      .then(() => true, error => error.code === 44)
  } catch {
    return false
  }
}

function trayImage(nativeImage) {
  const buffer = Buffer.alloc(TRAY_SIZE * TRAY_SIZE * 4)
  for (let y = 0; y < TRAY_SIZE; y += 1) {
    for (let x = 0; x < TRAY_SIZE; x += 1) {
      const dx = x - (TRAY_SIZE - 1) / 2
      const dy = y - (TRAY_SIZE - 1) / 2
      const offset = (y * TRAY_SIZE + x) * 4
      buffer[offset] = 255
      buffer[offset + 1] = 255
      buffer[offset + 2] = 255
      buffer[offset + 3] = dx * dx + dy * dy <= 49 ? 255 : 0
    }
  }
  return nativeImage.createFromBitmap(buffer, { width: TRAY_SIZE, height: TRAY_SIZE, scaleFactor: 1 })
}

function createMenuBarTray({ Tray, Menu, nativeImage }, { tooltip, onOpen, onServerOff }) {
  const tray = new Tray(trayImage(nativeImage))
  tray.setToolTip(tooltip)
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '열기', click: onOpen },
    { label: '부팅 시 시작 (개발중)', enabled: false },
    { label: '서버 끄기', click: onServerOff }
  ]))
  tray.on('click', onOpen)
  return tray
}

function serverCommand(platform, {
  appDir, resourcesDir = appDir, dataDir, port, sharedPcAccount = false,
  python = null, distDir = null, modelPath = null
}) {
  const mac = platform === 'darwin'
  const resources = mac ? resourcesDir : appDir
  const localTools = path.join(resources, 'build', 'macos', 'bin')
  const bin = mac && !fs.existsSync(path.join(resources, 'bin')) && fs.existsSync(localTools)
    ? localTools : path.join(resources, 'bin')
  const bundledPython = path.join(resources, 'python', 'bin', 'python3')
  const command = mac
    ? python || (fs.existsSync(bundledPython) ? bundledPython : 'python3')
    : path.join(appDir, 'python', 'python.exe')
  const args = [
    '-I', '-B', '-X', 'utf8', path.join(resources, 'scripts', 'local_server.py'),
    '--desktop', '--data', dataDir, '--port', String(port),
    '--model', modelPath || path.join(bin, 'ggml-base.bin'),
    ...(distDir ? ['--dist', distDir] : []),
    ...(sharedPcAccount ? ['--shared-pc'] : [])
  ]
  return {
    command,
    args,
    options: {
      cwd: bin,
      env: {
        ...process.env,
        PATH: mac ? `${bin}${path.delimiter}${process.env.PATH ?? ''}` : bin,
        REALMINUTE_TOOL_PATH: process.env.PATH ?? ''
      },
      ...(mac ? {} : { windowsHide: true }),
      stdio: ['pipe', 'pipe', 'pipe']
    }
  }
}

module.exports = {
  KEYCHAIN_SERVICE,
  desktopPlatform,
  systemAudioSupported,
  resolveProfile,
  keychainAccount,
  keychainArgs,
  loadOrCreateSecret,
  deleteSecret,
  trayImage,
  createMenuBarTray,
  serverCommand
}
