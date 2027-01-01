const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')
const { planDataDirChange } = require('./mode-config.cjs')

function world(t) {
  const root = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'realminute-vault-dir-')))
  t.after(() => {
    delete process.env.REALMINUTE_VAULT_HOME
    fs.rmSync(root, { recursive: true, force: true })
  })
  process.env.REALMINUTE_VAULT_HOME = path.join(root, 'vaults')
  const profile = path.join(root, 'profile')
  const meetings = path.join(profile, 'meetings')
  const picked = path.join(root, 'picked')
  fs.mkdirSync(meetings, { recursive: true })
  fs.mkdirSync(picked)
  return { root, profile, meetings, picked }
}

function vaultState(root, vaultId, state) {
  const dir = path.join(root, 'vaults', '.realminute-vaults', vaultId)
  fs.mkdirSync(dir, { recursive: true })
  fs.writeFileSync(path.join(dir, 'vault.json'), JSON.stringify(state))
  return vaultId
}

test('a vault pointer marks an earlier data folder', t => {
  const { root, profile, picked } = world(t)
  const id = vaultState(root, 'a'.repeat(32), {
    version: 3, vault_id: 'a'.repeat(32), pc_id: '', pc_pin: '',
    private_key_pem: '', public_key_spki_der_hex: '', listener_enabled: false,
    devices: { ['b'.repeat(32)]: { device_id: 'b'.repeat(32), revoked: true } }, uploads: {}
  })
  fs.mkdirSync(path.join(picked, 'recordings'))
  fs.writeFileSync(path.join(picked, 'vault-id'), id + '\n')
  assert.equal(planDataDirChange(profile, null, picked).dir, picked)
})

test('a paired vault device blocks the storage change', t => {
  const { root, profile, meetings, picked } = world(t)
  const id = vaultState(root, 'c'.repeat(32), {
    version: 3, vault_id: 'c'.repeat(32), pc_id: '', pc_pin: '',
    private_key_pem: '', public_key_spki_der_hex: '', listener_enabled: false,
    devices: { ['d'.repeat(32)]: { device_id: 'd'.repeat(32), revoked: false } }, uploads: {}
  })
  fs.writeFileSync(path.join(meetings, 'vault-id'), id + '\n')
  const plan = planDataDirChange(profile, null, picked)
  assert.equal(plan.ok, false)
  assert.match(plan.error, /휴대폰/)
})

test('a revoked vault device allows changing the storage location', t => {
  const { root, profile, meetings, picked } = world(t)
  const id = vaultState(root, 'e'.repeat(32), {
    version: 3, vault_id: 'e'.repeat(32), pc_id: '', pc_pin: '',
    private_key_pem: '', public_key_spki_der_hex: '', listener_enabled: false,
    devices: { ['f'.repeat(32)]: { device_id: 'f'.repeat(32), revoked: true } }, uploads: {}
  })
  fs.writeFileSync(path.join(meetings, 'vault-id'), id + '\n')
  assert.equal(planDataDirChange(profile, null, picked).ok, true)
})

test('a stale phone list cannot override a revoked vault device', t => {
  const { root, profile, meetings, picked } = world(t)
  const id = vaultState(root, 'e'.repeat(32), { devices: { demo: { revoked: true } } })
  fs.writeFileSync(path.join(meetings, 'vault-id'), id)
  fs.writeFileSync(path.join(meetings, 'paired-devices.json'), JSON.stringify({ devices: { demo: { revoked: false } } }))
  assert.equal(planDataDirChange(profile, null, picked).ok, true)
})
