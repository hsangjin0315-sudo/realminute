const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

const SID = 'example-finished-1';
const BODY = 'Example minutes that were already open';
const VIEW_ONLY = /열람 권한만 있어 이 회의는 고칠 수 없습니다/;
const WITHDRAWN = /이 회의를 볼 권한이 없어졌습니다/;

async function scene(browser, name, run) {
  const context = await browser.newContext({ viewport: { width: 1280, height: 850 }, permissions: ['clipboard-read', 'clipboard-write'] });
  const world = meetingWorld();
  await world.install(context);
  const row = world.sessions.get(SID);
  Object.assign(row, { can_edit: true, minutes_current_version: 1, review_stage: 'review_pending' });
  let level = 'edit';
  let accessDelay = 0;
  let accessDown = false;
  const chats = [];
  const saved = [];
  const reply = (route, status, json) => route.fulfill({ status, json });
  await context.route('**/api/meetings/live', (route) => reply(route, 200, { ok: true, screens: 1, editing: 0, access: true }));
  await context.route(`${ORIGIN}/api/meetings/access`, (route) => reply(route, 403, { ok: false }));
  await context.route((url) => url.pathname.startsWith('/api/meetings/'), async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const mine = url.searchParams.get('id') ?? url.searchParams.get('session_id') ?? request.postDataJSON()?.session_id;
    const writing = request.method() === 'POST';
    if (url.searchParams.get('part') === 'access') {
      if (accessDown) return route.abort();
      await new Promise((done) => setTimeout(done, accessDelay));
    }
    if (url.pathname.endsWith('/chat')) chats.push(level);
    if (mine === SID && level === 'none') return reply(route, 404, { ok: false, error: '녹음 세션을 찾을 수 없습니다.' });
    if (mine === SID && level === 'trash') return reply(route, url.searchParams.get('part') === 'access' ? 410 : 404, { ok: false, error: '회의가 없습니다' });
    if (mine === SID && level === 'view' && writing) return reply(route, 403, { ok: false, error: '이 회의에서 이 작업을 할 권한이 없습니다.' });
    if (mine === SID && writing && url.pathname.endsWith('/memo')) saved.push(request.postData());
    if (url.pathname.endsWith('/minutes/html')) return reply(route, 200, { ok: true, version: 1, html: `<p>${BODY}</p>` });
    if (url.pathname.endsWith('/minutes/preview')) return reply(route, 200, { ok: true, html: `<p>${BODY}</p>`, errors: [] });
    if (url.pathname.endsWith('/minutes')) return reply(route, 200, { ok: true, version: 1, minutes: `# Example\n\n${BODY}\n` });
    if (url.pathname.endsWith('/versions')) return reply(route, 200, { ok: true, versions: [{ version: 1 }], current_version: 1 });
    if (url.pathname.endsWith('/chat')) return reply(route, 200, { ok: true, messages: [], stage: 'review_pending' });
    return route.fallback();
  });
  const errors = [];
  const open = async () => {
    const page = await context.newPage();
    page.setDefaultTimeout(9000);
    page.on('pageerror', (error) => errors.push(error.message));
    await page.goto(`${ORIGIN}/#past-${SID}`);
    await page.getByText(BODY).first().waitFor();
    return page;
  };
  const setLevel = (next) => { level = next; row.can_edit = next === 'edit'; };
  try {
    await run({ context, world, open, setLevel, saved, chats, slowAccess: (ms) => { accessDelay = ms; }, dropAccess: (down) => { accessDown = down; } });
    assert.deepEqual(errors, []);
    console.log(`access lost: ${name}`);
  } finally {
    await context.close();
  }
}

const title = (page) => page.getByRole('textbox', { name: '회의명' });
const memo = (page) => page.locator('[data-memo-scope="past"] textarea').last();
const showMemo = (page) => page.getByRole('radio', { name: /^메모/ }).or(page.getByRole('tab', { name: /^메모/ })).or(page.getByRole('button', { name: /^메모/ })).first().click();

async function copied(page, box) {
  await page.evaluate(() => navigator.clipboard.writeText(''));
  await box.focus();
  await page.keyboard.press('ControlOrMeta+A');
  await page.keyboard.press('ControlOrMeta+C');
  return page.evaluate(() => navigator.clipboard.readText());
}

async function editor(page, world) {
  await page.getByRole('button', { name: /편집|고치기/ }).first().click();
  await page.waitForTimeout(500);
  const join = world.frames.filter((f) => f.t === 'edit.join').at(-1);
  world.sockets.at(-1).send(JSON.stringify({ t: 'edit.state', sid: SID, join: join.join, room: 'example-room', base: 1, seed: true, updates: [], seq: 0 }));
  return page.locator('#mtg-edit-source-past');
}

async function locked(page, notice) {
  await page.getByText(notice).waitFor();
  assert.equal(await title(page).isEditable(), false, 'the title is locked');
  assert.equal(await page.getByText(BODY).first().isVisible(), true, 'what was already open stays');
  assert.equal(await page.getByText('휴지통에 있는 회의입니다').count(), 0, 'nobody trashed the meeting');
}

async function changed(browser, level, notice) {
  await scene(browser, `${level}: words typed in two tabs stay and copy`, async ({ open, setLevel, saved, world }) => {
    const pages = [await open(), await open()];
    const before = saved.length;
    setLevel(level);
    for (const [i, page] of pages.entries()) {
      await page.bringToFront();
      await showMemo(page);
      await title(page).fill(`Title typed in tab ${i}`);
      await memo(page).fill(`Memo typed in tab ${i}`);
    }
    for (const page of pages) { await page.bringToFront(); await locked(page, notice); }
    const row = world.sessions.get(SID);
    row.title = 'Title from the owner';
    for (let i = 0; i < world.sockets.length; i++) world.sockets[i].send(JSON.stringify({ t: 'session', session: { ...row, info_rev: 'later' } }));
    await pages[0].waitForTimeout(1000);
    for (const [i, page] of pages.entries()) {
      await page.bringToFront();
      assert.equal(await copied(page, title(page)), `Title typed in tab ${i}`);
      assert.equal(await copied(page, memo(page)), `Memo typed in tab ${i}`);
      const lines = await page.locator('[data-memo-scope="past"] textarea').count();
      await page.keyboard.press('Control+End');
      await page.keyboard.press('Enter');
      await page.keyboard.type('x');
      assert.equal(await memo(page).inputValue(), `Memo typed in tab ${i}`);
      assert.equal(await page.locator('[data-memo-scope="past"] textarea').count(), lines, 'Enter adds no line');
    }
    assert.equal(saved.length, before, 'nothing was saved after the change');
  });
  await scene(browser, `${level}: a Korean syllable being composed when the lock lands stays`, async ({ open, setLevel, context }) => {
    const page = await open();
    const ime = await context.newCDPSession(page);
    await title(page).fill('Example ');
    await page.waitForTimeout(1500);
    for (const text of ['ㅎ', '하', '한']) await ime.send('Input.imeSetComposition', { text, selectionStart: 1, selectionEnd: 1 });
    assert.equal(await title(page).inputValue(), 'Example 한');
    setLevel(level);
    await locked(page, notice);
    await title(page).blur();
    assert.equal(await copied(page, title(page)), 'Example 한');
  });
  await scene(browser, `${level}: an idle screen locks by itself`, async ({ open, setLevel }) => {
    const page = await open();
    setLevel(level);
    await locked(page, notice);
  });
  await scene(browser, `${level}: words typed offline stay after reconnecting`, async ({ open, setLevel, context }) => {
    const page = await open();
    await context.setOffline(true);
    await title(page).fill('Title typed offline');
    setLevel(level);
    await context.setOffline(false);
    await locked(page, notice);
    assert.equal(await copied(page, title(page)), 'Title typed offline');
  });
  await scene(browser, `${level}: an open minutes editor locks with its words`, async ({ open, setLevel, world }) => {
    const page = await open();
    const source = await editor(page, world);
    await source.fill('Minutes typed before the change');
    await page.getByRole('textbox', { name: '장소' }).fill('Place typed in the editor');
    setLevel(level);
    await page.getByText(notice).waitFor();
    assert.equal(await source.isEditable(), false);
    assert.equal(await page.getByRole('textbox', { name: '장소' }).isEditable(), false);
    assert.equal(await page.getByRole('button', { name: '저장', exact: true }).isEnabled(), false);
    world.sockets.at(-1).close();
    await page.waitForTimeout(2500);
    await source.focus();
    await page.keyboard.press('Escape');
    assert.equal((await copied(page, source)).trim(), 'Minutes typed before the change');
    assert.equal(await copied(page, page.getByRole('textbox', { name: '장소' })), 'Place typed in the editor');
  });
  await scene(browser, `${level}: a minutes editor refused on reconnect keeps its words`, async ({ open, setLevel, world, slowAccess }) => {
    const page = await open();
    const source = await editor(page, world);
    await source.fill('Minutes typed offline');
    slowAccess(1500);
    setLevel(level);
    const joins = world.frames.filter((f) => f.t === 'edit.join').length;
    world.sockets.at(-1).close();
    for (let i = 0; i < 80 && world.frames.filter((f) => f.t === 'edit.join').length === joins; i++) await page.waitForTimeout(100);
    const join = world.frames.filter((f) => f.t === 'edit.join').at(-1);
    assert.ok(world.frames.filter((f) => f.t === 'edit.join').length > joins, 'the editor asked to join again');
    world.sockets.at(-1).send(JSON.stringify({ t: 'error', sid: SID, doc: 'minutes', join: join.join, error: '이 회의를 고칠 권한이 없습니다.' }));
    await page.getByText(notice).waitFor();
    assert.equal((await copied(page, source)).trim(), 'Minutes typed offline');
  });
  await scene(browser, `${level}: an unsent request stays and cannot be sent`, async ({ open, setLevel }) => {
    const page = await open();
    await page.getByRole('radio', { name: '대화' }).or(page.getByRole('tab', { name: '대화' })).or(page.getByRole('button', { name: '대화', exact: true })).first().click();
    const box = page.locator('#ws-chat-input-past');
    await box.fill('Request typed before the change');
    setLevel(level);
    await page.getByText(notice).waitFor();
    assert.equal(await box.isEditable(), false);
    assert.equal(await copied(page, box), 'Request typed before the change');
  });
}

async function others(browser) {
  await scene(browser, 'an unanswered check is asked again and hides nothing', async ({ open, setLevel, dropAccess }) => {
    const page = await open();
    dropAccess(true);
    setLevel('none');
    await title(page).fill('Title typed while the check fails');
    await page.waitForTimeout(3000);
    assert.equal(await page.getByText('휴지통에 있는 회의입니다').count(), 0);
    assert.equal(await page.getByText(BODY).first().isVisible(), true);
    dropAccess(false);
    await locked(page, WITHDRAWN);
    assert.equal(await copied(page, title(page)), 'Title typed while the check fails');
  });
  await scene(browser, 'given back: the locked words stay until a reload opens the meeting', async ({ open, setLevel, chats, world }) => {
    const page = await open();
    setLevel('none');
    await title(page).fill('Title typed before access returned');
    await locked(page, WITHDRAWN);
    const asked = chats.length;
    await page.waitForTimeout(11000);
    assert.equal(chats.length, asked, 'a withdrawn screen asks for nothing more');
    setLevel('edit');
    world.sockets.at(-1).send(JSON.stringify({ t: 'session', session: { ...world.sessions.get(SID), info_rev: 'later' } }));
    await page.waitForTimeout(6000);
    await page.evaluate((sid) => { location.hash = ''; location.hash = `#past-${sid}`; }, SID);
    await page.waitForTimeout(1000);
    assert.equal(await copied(page, title(page)), 'Title typed before access returned');
    await page.reload();
    await page.getByText(BODY).first().waitFor();
    assert.equal(await title(page).isEditable(), true);
  });
  await scene(browser, 'a trashed meeting still says so', async ({ open, setLevel }) => {
    const page = await open();
    setLevel('trash');
    await title(page).fill('Title typed after the trash');
    await page.getByText('휴지통에 있는 회의입니다').waitFor();
    await page.getByText('Title typed after the trash').first().waitFor();
    setLevel('edit');
    await page.getByRole('button', { name: '복원', exact: true }).first().click();
    await page.getByText('휴지통에 있는 회의입니다').waitFor({ state: 'detached' });
    await page.waitForTimeout(6000);
    assert.equal(await title(page).isEditable(), true, 'a restored meeting is editable');
  });
}

// Each browser has a clipboard of its own, so the groups can run side by side.
async function inBrowser(run) {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    await run(browser);
  } finally {
    await browser.close();
  }
}

Promise.all([
  inBrowser((browser) => changed(browser, 'none', WITHDRAWN)),
  inBrowser((browser) => changed(browser, 'view', VIEW_ONLY)),
  inBrowser(others),
]).catch((error) => {
  console.error(error);
  process.exit(1);
});
