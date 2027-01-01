const assert = require('node:assert/strict')
const { execFileSync, spawn } = require('node:child_process')
const fs = require('node:fs')
const http = require('node:http')
const net = require('node:net')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const electron = process.env.REALMINUTE_ELECTRON
const skip = !electron ? 'set REALMINUTE_ELECTRON to an Electron executable'
  : process.platform === 'win32' ? 'the stand-in media tools are shell scripts' : false

const listen = () => new Promise(resolve => {
  const server = net.createServer()
  server.listen(0, '127.0.0.1', () => resolve(server))
})
const freePort = async () => {
  const server = await listen()
  const { port } = server.address()
  await new Promise(resolve => server.close(resolve))
  return port
}

const absolutePythonPath = () => execFileSync(process.env.REALMINUTE_PYTHON || 'python3',
  ['-c', 'import sys; print(sys.executable)'], { encoding: 'utf8' }).trim()

async function withInstall(config, run) {
  const work = fs.mkdtempSync(path.join(os.tmpdir(), 'rm-personal-test-'))
  try {
    for (const dir of ['bin', 'dist', 'localappdata/RealMinute/Desktop/config']) {
      fs.mkdirSync(path.join(work, dir), { recursive: true })
    }
    for (const name of ['ffmpeg', 'ffprobe', 'whisper-cli']) {
      fs.writeFileSync(path.join(work, 'bin', name), '#!/bin/sh\nexit 0\n', { mode: 0o755 })
    }
    for (const name of ['meetings-app.js', 'meetings-app.css', 'meetings-app.wasm', 'caption-processor.js']) {
      fs.writeFileSync(path.join(work, 'dist', name), '\n')
    }
    fs.writeFileSync(path.join(work, 'model.bin'), 'synthetic')
    fs.writeFileSync(path.join(work, 'localappdata/RealMinute/Desktop/config/install-mode.json'),
      JSON.stringify({ schema: 1, mode: 'personal', ...config }))
    return await run(step => launch(work, step), work)
  } finally {
    fs.rmSync(work, { recursive: true, force: true })
  }
}

function launch(work, step) {
  return new Promise((resolve, reject) => {
    const child = spawn(electron, [path.join(__dirname, 'personal-electron.driver.cjs')], {
      env: { ...process.env, REALMINUTE_PYTHON: absolutePythonPath(), RM_DRIVER_DIR: work, RM_STEP: step }, stdio: ['ignore', 'ignore', 'pipe'], timeout: 60000
    })
    let stderr = ''
    child.stderr.on('data', data => { stderr += data })
    child.on('error', reject)
    child.on('close', () => {
      try {
        const result = JSON.parse(fs.readFileSync(path.join(work, `result-${step}.json`), 'utf8'))
        assert.equal(result.failure, undefined, stderr)
        resolve(result)
      } catch (error) {
        reject(error)
      }
    })
  })
}

const kept = { draft: 'private', chunk: 'audio' }
const nothing = { draft: null, chunk: null }

test('real Electron: a personal install keeps browser data across a restart, including after logout', { skip }, async () => {
  await withInstall({ server_port: await freePort() }, async start => {
    const first = await start('write')
    const second = await start('read')

    assert.deepEqual(first.errors, [])
    assert.deepEqual(first.found, nothing)
    assert.deepEqual(first.afterLogout, kept)
    assert.equal(second.origin, first.origin)
    assert.deepEqual(second.found, kept)
  })
})

test('real Electron: a personal install on a shared PC keeps unsent recordings but no sign-in data across a restart', { skip }, async () => {
  await withInstall({ server_port: await freePort(), shared_pc_account: true }, async start => {
    const first = await start('write')
    const second = await start('read')

    assert.equal(second.origin, first.origin)
    assert.deepEqual(second.found, { draft: null, chunk: 'audio' })
  })
})

async function takePortOnceErrorIsShown(work, port) {
  const requests = []
  const impostor = http.createServer((request, response) => {
    requests.push(`${request.method} ${request.url}`)
    response.end()
  })
  while (!fs.existsSync(path.join(work, 'error-dialog-open'))) await new Promise(resolve => setTimeout(resolve, 10))
  await new Promise((resolve, reject) => impostor.once('error', reject).listen(port, '127.0.0.1', resolve))
  return { requests, close: () => { impostor.closeAllConnections(); impostor.close() } }
}

test('real Electron: nothing reaches a program that takes the port after the local server dies', { skip }, async () => {
  const port = await freePort()
  await withInstall({ server_port: port }, async (start, work) => {
    const finished = start('server-dies')
    const impostor = await Promise.race([takePortOnceErrorIsShown(work, port), finished.then(() => assert.fail('no error dialog'))])
    try {
      const result = await finished

      assert.equal(result.opened, true)
      assert.deepEqual(impostor.requests, [])
      assert.equal(result.errors.length, 1)
    } finally {
      impostor.close()
    }
  })
})

test('real Electron: a taken port is explained and no other port is used', { skip }, async () => {
  const holder = await listen()
  const { port } = holder.address()
  try {
    await withInstall({ server_port: port }, async start => {
      const result = await start('read')

      assert.equal(result.opened, false)
      assert.equal(result.errors.length, 1)
      assert.match(result.errors[0], new RegExp(`다른 프로그램.*포트 ${port}`, 's'))
    })
  } finally {
    holder.close()
  }
})
