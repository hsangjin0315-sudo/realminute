const { readdirSync } = require('node:fs');
const { join } = require('node:path');
const { spawnSync } = require('node:child_process');

const files = readdirSync(__dirname).filter(name => name.endsWith('.browser.cjs')).sort();
if (!files.length) throw new Error('No browser checks found');
const failed = [];
const started = Date.now();
for (const file of files) {
  const before = Date.now();
  const env = file === 'offline-recording.browser.cjs' ? { ...process.env, RM_OFFLINE_SECONDS: '32' } : process.env;
  const result = spawnSync(process.execPath, [join(__dirname, file)], { env, stdio: 'inherit', timeout: 180_000 });
  const ok = !result.error && result.status === 0;
  console.log(`[browser] ${ok ? 'OK' : 'FAIL'} ${file} (${((Date.now() - before) / 1000).toFixed(1)}s)`);
  if (!ok) failed.push(file);
}
console.log(`[browser] ${files.length - failed.length}/${files.length} passed (${((Date.now() - started) / 1000).toFixed(1)}s)`);
if (failed.length) {
  console.error(`FAILED browser: ${failed.join(' ')}`);
  process.exit(1);
}
