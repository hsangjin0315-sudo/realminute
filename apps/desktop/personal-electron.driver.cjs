const { app, BrowserWindow, dialog } = require('electron')
const childProcess = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')

const work = process.env.RM_DRIVER_DIR
const step = process.env.RM_STEP
const appDir = process.env.RM_APP_DIR || __dirname
const repo = path.resolve(__dirname, '..', '..')
process.env.LOCALAPPDATA = path.join(work, 'localappdata')

const result = { errors: [], opened: false }
const save = () => fs.writeFileSync(path.join(work, `result-${step}.json`), JSON.stringify(result))
const holdErrorDialogOpen = () => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 1500)
dialog.showErrorBox = (_title, message) => {
  result.errors.push(message)
  if (step !== 'server-dies') return
  try {
    app.emit('second-instance')
  } catch (error) {
    result.failure = error.message
  }
  save()
  fs.writeFileSync(path.join(work, 'error-dialog-open'), '')
  holdErrorDialogOpen()
  setTimeout(() => app.exit(0), 500)
}
dialog.showMessageBoxSync = () => step === 'server-dies' ? 0 : 1
BrowserWindow.prototype.show = function () {}
app.dock?.hide()
app.setLoginItemSettings = () => {}
app.on('quit', save)

const spawn = childProcess.spawn
let server
function startRepoServerWithStandIns(_command, args, options) {
  const serverArgs = args.slice(args.indexOf('--desktop'))
  serverArgs[serverArgs.indexOf('--model') + 1] = path.join(work, 'model.bin')
  const bin = path.join(work, 'bin')
  server = spawn(process.env.REALMINUTE_PYTHON, [
    '-I', '-X', 'utf8', path.join(repo, 'scripts', 'local_server.py'), ...serverArgs, '--dist', path.join(work, 'dist')
  ], { ...options, cwd: bin, env: { ...options.env, PATH: bin }, stdio: ['pipe', 'pipe', 'pipe'] })
  return server
}
childProcess.spawn = startRepoServerWithStandIns

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
let window
const run = code => window.webContents.executeJavaScript(code, true)
async function until(what, check) {
  for (const end = Date.now() + 15000; Date.now() < end; await sleep(100)) {
    if (await Promise.resolve().then(check).catch(() => false)) return
  }
  throw new Error(`timed out: ${what} at ${window.webContents.getURL()}`)
}

const database = body => `new Promise((resolve, reject) => {
  const open = indexedDB.open('recordings', 1)
  open.onupgradeneeded = () => open.result.createObjectStore('unsent')
  open.onerror = () => reject(open.error)
  open.onsuccess = () => {
    const transaction = open.result.transaction('unsent', 'readwrite')
    const request = ${body}
    transaction.oncomplete = () => { open.result.close(); resolve(request.result ?? null) }
  }
})`
const stored = () => run(`(async () => ({
  draft: localStorage.getItem('draft'),
  chunk: await ${database(`transaction.objectStore('unsent').get('chunk')`)}
}))()`)

async function scenario() {
  await until('meeting page', () => run('!!document.getElementById("app")'))
  result.opened = true
  result.origin = new URL(window.webContents.getURL()).origin
  result.found = await stored()
  if (step === 'server-dies') {
    await run(`void setInterval(() => fetch('/after-death', { method: 'POST', body: 'audio' }).catch(() => {}), 50)`)
    server.kill('SIGKILL')
    await new Promise(() => {})
  }
  if (step !== 'write') return
  await run(`localStorage.setItem('draft', 'private')`)
  await run(database(`transaction.objectStore('unsent').put('audio', 'chunk')`))
  await run(`const form = Object.assign(document.createElement('form'), { method: 'post', action: '/logout' })
    form.append(Object.assign(document.createElement('input'), { name: 'csrf', value: document.getElementById('app').dataset.logoutCsrf }))
    document.body.append(form)
    form.submit()`)
  await until('logged-out page', () => run('document.body.textContent.includes("로그아웃했습니다")'))
  result.afterLogout = await stored()
}

app.on('browser-window-created', (_event, created) => {
  window = created
  scenario().catch(error => { result.failure = error.message }).finally(() => window.close())
})
setTimeout(() => { result.failure ||= 'driver timeout'; save(); app.exit(1) }, 45000)

require(path.join(appDir, 'main.cjs'))
