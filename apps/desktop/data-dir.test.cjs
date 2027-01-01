const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { getConfigPath, loadModeConfig, planDataDirChange, saveDataDir } = require('./mode-config.cjs')

function world(t) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-data-dir-')))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  const profile = path.join(root, 'profile')
  const meetings = path.join(profile, 'meetings')
  const picked = path.join(root, 'picked')
  fs.mkdirSync(meetings, { recursive: true })
  fs.mkdirSync(picked)
  return { profile, meetings, picked }
}

test('a new folder is saved with the setup answers and survives a reload', t => {
  const { profile, meetings, picked } = world(t)
  fs.writeFileSync(path.join(meetings, 'onboarding.json'), '{"step":1}')
  const plan = planDataDirChange(profile, null, picked)
  assert.deepEqual([plan.ok, plan.changed, plan.dir], [true, true, picked])
  saveDataDir(profile, plan.from, plan.dir)
  assert.equal(loadModeConfig(profile).config.dataDir, picked)
  assert.equal(fs.readFileSync(path.join(picked, 'onboarding.json'), 'utf8'), '{"step":1}')
  assert.equal(fs.existsSync(path.join(meetings, 'onboarding.json')), true)
})

test('other settings in the file are kept', t => {
  const { profile, meetings, picked } = world(t)
  fs.mkdirSync(path.dirname(getConfigPath(profile)), { recursive: true })
  fs.writeFileSync(getConfigPath(profile), JSON.stringify({ schema: 1, mode: 'personal', shared_pc_account: true, server_port: 19000 }))
  saveDataDir(profile, meetings, picked)
  const { config } = loadModeConfig(profile)
  assert.deepEqual([config.sharedPcAccount, config.serverPort, config.dataDir], [true, 19000, picked])
})

test('a folder that already holds other files gets its own RealMinute folder', t => {
  const { profile, picked } = world(t)
  fs.writeFileSync(path.join(picked, 'note.md'), 'x')
  assert.equal(planDataDirChange(profile, null, picked).dir, path.join(picked, 'RealMinute'))
})

test('a folder that only holds someone else\'s recordings is not taken over', t => {
  const { profile, picked } = world(t)
  fs.mkdirSync(path.join(picked, 'recordings'))
  fs.writeFileSync(path.join(picked, 'recordings', 'song.wav'), 'x')
  assert.equal(planDataDirChange(profile, null, picked).dir, path.join(picked, 'RealMinute'))
})

test('an earlier desktop data folder is used as it is', t => {
  for (const mark of [
    dir => { fs.mkdirSync(path.join(dir, 'recordings')); fs.writeFileSync(path.join(dir, 'lock'), '') },
    dir => fs.writeFileSync(path.join(dir, 'pc-identity.json'), '{}')
  ]) {
    const { profile, picked } = world(t)
    mark(picked)
    assert.equal(planDataDirChange(profile, null, picked).dir, picked)
  }
})

test('a password-protected local server folder is never picked as the data folder', t => {
  const { profile, picked } = world(t)
  fs.mkdirSync(path.join(picked, 'recordings'))
  fs.writeFileSync(path.join(picked, 'lock'), '')
  fs.writeFileSync(path.join(picked, 'account.json'), '{}')
  const plan = planDataDirChange(profile, null, picked)
  assert.equal(plan.dir, path.join(picked, 'RealMinute'))
  fs.writeFileSync(path.join(plan.dir, 'account.json'), '{}')
  assert.equal(planDataDirChange(profile, null, picked).ok, false)
})

test('meetings, deleted meetings and linked phones each block the change', t => {
  for (const block of [
    dir => fs.mkdirSync(path.join(dir, 'recordings', 'session-a'), { recursive: true }),
    dir => fs.mkdirSync(path.join(dir, 'recordings', '_trash', 'session-a'), { recursive: true }),
    dir => fs.writeFileSync(path.join(dir, 'paired-devices.json'), JSON.stringify({ devices: { a: { revoked: false } } })),
    dir => fs.writeFileSync(path.join(dir, 'paired-devices.json'), '{broken')
  ]) {
    const { profile, meetings, picked } = world(t)
    block(meetings)
    assert.equal(planDataDirChange(profile, null, picked).ok, false)
    assert.equal(loadModeConfig(profile).source, 'default')
  }
})

test('choosing the current folder changes nothing', t => {
  const { profile, meetings } = world(t)
  fs.mkdirSync(path.join(meetings, 'recordings'))
  assert.deepEqual(planDataDirChange(profile, null, meetings), { ok: true, changed: false })
})

const CONSENT = JSON.stringify({ org_name: '옛 조직', authoring_consent: { provider: 'gemini', at: 'x', auto: true } })

test('a folder used before cannot bring back settings that are off now', t => {
  const { profile, meetings, picked } = world(t)
  fs.writeFileSync(path.join(picked, 'onboarding.json'), CONSENT)
  fs.writeFileSync(path.join(meetings, 'onboarding.json'), '{"authoring_consent":null}')
  const plan = planDataDirChange(profile, null, picked)
  saveDataDir(profile, plan.from, plan.dir)
  assert.equal(fs.readFileSync(path.join(picked, 'onboarding.json'), 'utf8'), '{"authoring_consent":null}')
  const kept = fs.readdirSync(picked).filter(name => name.startsWith('onboarding.replaced-'))
  assert.equal(fs.readFileSync(path.join(picked, kept[0]), 'utf8'), CONSENT)
})

test('without current settings, an earlier folder starts with none', t => {
  const { profile, picked } = world(t)
  fs.writeFileSync(path.join(picked, 'onboarding.json'), CONSENT)
  const plan = planDataDirChange(profile, null, picked)
  saveDataDir(profile, plan.from, plan.dir)
  assert.equal(fs.existsSync(path.join(picked, 'onboarding.json')), false)
})

test('a linked settings file is not turned into real settings', { skip: process.platform === 'win32' }, t => {
  const { profile, meetings, picked } = world(t)
  const elsewhere = path.join(path.dirname(picked), 'elsewhere.json')
  fs.writeFileSync(elsewhere, CONSENT)
  fs.symlinkSync(elsewhere, path.join(meetings, 'onboarding.json'))
  saveDataDir(profile, meetings, picked)
  assert.equal(fs.existsSync(path.join(picked, 'onboarding.json')), false)
})

const SOLO = JSON.stringify({ wiki_dir: '/demo/wiki', local_ai: { url: 'http://127.0.0.1:11434', model: 'demo' } })

test('a new folder keeps the wiki folder and the local AI connection', t => {
  const { profile, meetings, picked } = world(t)
  fs.writeFileSync(path.join(meetings, 'solo_settings.json'), SOLO)
  const plan = planDataDirChange(profile, null, picked)
  saveDataDir(profile, plan.from, plan.dir)
  assert.equal(fs.readFileSync(path.join(plan.dir, 'solo_settings.json'), 'utf8'), SOLO)
  assert.equal(fs.readFileSync(path.join(meetings, 'solo_settings.json'), 'utf8'), SOLO)
})

test('an earlier folder cannot bring back a wiki folder or local AI that is not set now', t => {
  const { profile, meetings, picked } = world(t)
  fs.writeFileSync(path.join(picked, 'solo_settings.json'), SOLO)
  fs.writeFileSync(path.join(picked, 'pc-identity.json'), '{}')
  const plan = planDataDirChange(profile, null, picked)
  saveDataDir(profile, plan.from, plan.dir)
  assert.equal(fs.existsSync(path.join(plan.dir, 'solo_settings.json')), false)
  const kept = fs.readdirSync(picked).filter(name => name.startsWith('solo_settings.replaced-'))
  assert.equal(fs.readFileSync(path.join(picked, kept[0]), 'utf8'), SOLO)
})
