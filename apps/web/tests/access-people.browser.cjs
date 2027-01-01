const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const shell = (attrs) => `<!doctype html><html lang="ko"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/meetings-app.css"><div id="app" data-features="app-header accounts upload-90mb photo hwpx review materials practice-run${attrs.includes('data-admin') || attrs.includes('data-auth-mode="local"') ? ' wiki' : ''}" ${attrs}></div><script type="module" src="/meetings-app.js"></script></html>`;
const SID = 'example-finished-1';

async function open(browser, attrs, routes) {
  const context = await browser.newContext({ viewport: { width: 390, height: 700 } });
  await meetingWorld().install(context);
  await context.route(`${ORIGIN}/app`, (route) => route.fulfill({ contentType: 'text/html', body: shell(attrs) }));
  await context.route('**/api/meetings/live', (route) => route.fulfill({ json: { ok: true, screens: 1, editing: 0 } }));
  for (const [url, handler] of Object.entries(routes)) await context.route(url, handler);
  const page = await context.newPage();
  page.setDefaultTimeout(8000);
  await page.goto(`${ORIGIN}/app`);
  await page.getByRole('button', { name: '계정 메뉴' }).click();
  await page.getByRole('menuitem', { name: '접근 권한 관리' }).click();
  await page.getByRole('dialog', { name: '접근 권한 관리' }).getByRole('button', { name: '권한 관리' }).first().waitFor();
  return page;
}

(async () => {
  const browser = await chromium.launch();
  try {
    const sent = [];
    const grants = [{ user: 'oidc|viewer-0001', role: 'viewer' }, { user: 'oidc|stranger-0001', role: 'viewer' }];
    const access = (people) => (route) => {
      const request = route.request();
      if (request.method() === 'POST') { sent.push(request.postDataJSON()); return route.fulfill({ json: { ok: true, session_id: SID, grants } }); }
      if (new URL(request.url()).searchParams.get('session_id')) {
        return route.fulfill({ json: { ok: true, me: 'oidc|admin-0001', session_id: SID, owner: 'oidc|owner-0001', owner_name: '합성 녹음자', prepared_by: null, grants: people } });
      }
      return route.fulfill({ json: { ok: true, me: 'oidc|admin-0001', meetings: [{ session_id: SID, ref: SID, owner: 'oidc|owner-0001', owner_name: '합성 녹음자', created_at: '2026-10-20T01:00:00Z' }] } });
    };

    const proxy = await open(browser, 'data-admin="1"', {
      '**/api/meetings/access**': access(grants),
      '**/api/meetings/projects/manage': (route) => route.fulfill({ json: { ok: true, me: 'oidc|admin-0001', admin: true, projects: [], people: null, creators: [] } }),
      '**/api/meetings/access/audit**': (route) => route.fulfill({ json: { ok: true, month: '2026-10', truncated: false, events: grants.map((g) => ({ at: '2026-10-20T01:00:00Z', actor: g.user, action: 'access/grant', session_id: SID, result: 'allowed' })) } }),
    });
    await proxy.getByRole('radio', { name: '권한 사용 기록' }).or(proxy.getByRole('tab', { name: '권한 사용 기록' })).or(proxy.getByRole('button', { name: '권한 사용 기록' })).first().click();
    const admin = proxy.getByRole('dialog', { name: '접근 권한 관리' });
    for (const { user } of grants) await admin.getByText(user).waitFor();
    await proxy.getByText('회의 권한', { exact: true }).click();
    await admin.getByRole('button', { name: '권한 관리' }).first().click();
    const meeting = proxy.getByRole('dialog', { name: '접근 권한', exact: true });
    for (const { user } of grants) await meeting.getByText(`이름 없는 계정 (${user})`, { exact: true }).waitFor();
    await meeting.getByRole('listitem').filter({ hasText: grants[1].user }).getByRole('button', { name: '권한 삭제' }).click();
    const confirm = proxy.getByRole('alertdialog').or(proxy.getByRole('dialog', { name: '권한을 삭제할까요?' }));
    assert.match(await confirm.innerText(), /stranger-0001/);
    assert.doesNotMatch(await confirm.innerText(), /viewer-0001/);

    const people = [{ id: 'local:aaaaaa111111', name: '합성 사용자' }, { id: 'local:bbbbbb222222', name: '합성 사용자' },
      { id: 'local:cccccc333333', name: '이름 없는 사용자' }, { id: 'local:dddddd444444', name: '박서준' }];
    const manager = await open(browser, 'data-admin="1"', {
      '**/api/meetings/access**': access([{ user: people[1].id, role: 'viewer', name: '합성 사용자' }]),
      '**/api/meetings/projects/manage': (route) => route.fulfill({ json: { ok: true, me: 'local:synthetic-manager', admin: false, projects: [], people, creators: null } }),
    });
    await manager.getByRole('dialog', { name: '접근 권한 관리' }).getByRole('button', { name: '권한 관리' }).first().click();
    const dialog = manager.getByRole('dialog', { name: '접근 권한', exact: true });
    await dialog.getByText('합성 사용자 (222222)', { exact: true }).waitFor();
    const select = dialog.locator('#access-subject');
    await select.locator('option', { hasText: '박서준' }).waitFor({ state: 'attached' });
    const state = await select.locator('option').evaluateAll((all) => all.filter((o) => o.value.startsWith('local:')).map((o) => [o.value, o.disabled]));
    assert.deepEqual(state, people.map((p, i) => [p.id, i < 3]));
    await select.selectOption({ label: '계정 ID 직접 입력' });
    await dialog.getByRole('textbox', { name: '계정 ID' }).fill(people[0].id);
    sent.length = 0;
    await dialog.getByRole('button', { name: '권한 추가' }).click();
    await dialog.getByText('권한을 저장했습니다.').waitFor();
    assert.equal(sent[0].user, people[0].id);
  } finally {
    await browser.close();
  }
  console.log('access people ok');
})().catch((error) => { console.error(error); process.exit(1); });
