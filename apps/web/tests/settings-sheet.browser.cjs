const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

function shell(attrs = '') {
  return `<!doctype html><html lang="ko"><link rel="stylesheet" href="/meetings-app.css"><div id="app" ${attrs}></div><script type="module" src="/meetings-app.js"></script></html>`;
}

async function nativeApp(context) {
  await context.addInitScript(() => {
    window.webkit = { messageHandlers: { realminuteNative: { postMessage(body) {
      if (body.action === 'getCapabilities') return reply({ ok: true, features: ['recording', 'localNotifications'], serverOrigin: location.origin });
      if (body.action === 'requestNotifications') return reply({ ok: true, granted: true });
      if (body.action === 'showNotification') return reply({ ok: true });
      return reply({ ok: true });
      function reply(payload) {
        setTimeout(() => window.dispatchEvent(new CustomEvent('realminute-native-reply', { detail: { id: body.id, payload } })), 0);
      }
    } } } };
  });
}

async function openSheet(page) {
  const gear = page.getByRole('button', { name: '환경설정' });
  await gear.waitFor();
  const box = await gear.boundingBox();
  assert.ok(box && box.width >= 44 && box.height >= 44, `gear touch target is 44px: ${JSON.stringify(box)}`);
  await gear.click();
  const sheet = page.getByRole('dialog', { name: '환경설정' });
  await sheet.waitFor();
  return sheet;
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  try {
    {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
      await meetingWorld().install(context);
      await nativeApp(context);
      await context.route('**/api/meetings/authoring-choices', (route) => route.fulfill({ json: { ok: true, voice: [], choices: [], settings: { personal: false, readable: true, default: 'spark', items: [] } } }));
      await context.route('**/api/meetings/projects', (route) => route.fulfill({ json: { ok: true, projects: [], can_manage: true, access: true } }));
      await context.route(`${ORIGIN}/`, (route) => route.fulfill({ contentType: 'text/html', body: shell(
        'data-features="app-header accounts wiki wiki-menu backup" data-onboarding="1" data-admin="1" data-auth-mode="local" data-user-email="owner@example.com" data-logout-csrf="example" data-phone-link="1" data-personal-key="1"') }));
      const page = await context.newPage();
      const errors = [];
      page.on('pageerror', (error) => errors.push(error.message));
      await page.goto(`${ORIGIN}/`);
      const sheet = await openSheet(page);
      await sheet.getByRole('radio', { name: '일반' }).waitFor();
      for (const tab of ['회의·AI', '자료·연결', '계정']) await sheet.getByRole('radio', { name: tab }).waitFor();
      assert.ok(await sheet.getByRole('switch', { name: '다크 모드' }).isVisible());
      assert.ok(await sheet.getByRole('button', { name: '작업 알림 켜기' }).isVisible());
      assert.ok(await sheet.getByText('대화 언어', { exact: true }).isVisible());
      assert.ok(await sheet.getByText('공유 대상', { exact: true }).isVisible());
      assert.ok(await sheet.getByText('시간대', { exact: true }).isVisible());
      const layout = await page.evaluate(() => {
        const d = document.querySelector('[role="dialog"]').getBoundingClientRect();
        return { left: d.left, right: d.right, scrollWidth: document.documentElement.scrollWidth, width: innerWidth };
      });
      assert.ok(layout.left >= 0 && layout.right <= layout.width, `dialog fits 390px: ${JSON.stringify(layout)}`);
      assert.ok(layout.scrollWidth <= layout.width, `no horizontal overflow at 390px: ${JSON.stringify(layout)}`);

      await sheet.getByRole('button', { name: '작업 알림 켜기' }).click();
      await sheet.getByText('회의록 작성 완료', { exact: false }).first().waitFor();
      assert.equal(await sheet.getByText(/브라우저 설정|브라우저는 작업 알림/).count(), 0);
      await sheet.getByRole('switch', { name: '다크 모드' }).click();
      assert.equal(await sheet.getByRole('switch', { name: '다크 모드' }).getAttribute('aria-checked'), 'true');

      await sheet.getByRole('radio', { name: '회의·AI' }).click();
      await sheet.getByRole('button', { name: '작성 AI 관리' }).waitFor();
      assert.ok(await sheet.getByRole('button', { name: '작성 AI 관리' }).isVisible());
      assert.ok(await sheet.getByRole('button', { name: '첫 설정' }).isVisible());

      await sheet.getByRole('radio', { name: '자료·연결' }).click();
      for (const name of ['백업', '휴대폰 연결', '다른 기기 접속', '서버 설정 변경']) {
        assert.ok(await sheet.getByRole('button', { name }).isVisible(), `data tab shows ${name}`);
      }
      assert.ok(await sheet.getByText('자료·연결 설정', { exact: true }).isVisible());
      for (const name of ['위키 폴더', '자료 폴더', '데이터베이스']) {
        assert.ok(await sheet.getByRole('radio', { name }).isVisible(), `data settings shows ${name}`);
      }
      assert.equal(await sheet.getByRole('button', { name: '사람 초대' }).count(), 0, 'local auth hides invite');

      await sheet.getByRole('radio', { name: '계정' }).click();
      await sheet.getByRole('button', { name: '프로젝트 관리' }).waitFor();
      for (const name of ['내 계정', '내 AI 키', '접근 권한 관리', '프로젝트 관리', '로그아웃']) {
        assert.ok(await sheet.getByRole('button', { name }).isVisible(), `account tab shows ${name}`);
      }
      await sheet.getByRole('button', { name: '메뉴 접기' }).click();
      await sheet.waitFor({ state: 'detached' });
      assert.deepEqual(errors, []);
      console.log('settings sheet 390px + four tabs: ok');
      await context.close();
    }

    {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
      await meetingWorld().install(context);
      await context.route(`${ORIGIN}/`, (route) => route.fulfill({ contentType: 'text/html', body: shell(
        'data-features="app-header accounts" data-guest="1" data-onboarding="1"') }));
      const page = await context.newPage();
      await page.goto(`${ORIGIN}/`);
      const sheet = await openSheet(page);
      await sheet.getByRole('radio', { name: '계정' }).click();
      assert.equal(await sheet.getByRole('button', { name: '접근 권한 관리' }).count(), 0);
      assert.equal(await sheet.getByRole('button', { name: '프로젝트 관리' }).count(), 0);
      assert.equal(await sheet.getByRole('button', { name: '내 계정' }).count(), 0);
      assert.equal(await sheet.getByRole('button', { name: '로그아웃' }).count(), 1, 'a guest can still sign out');
      await sheet.getByRole('radio', { name: '자료·연결' }).click();
      assert.equal(await sheet.getByRole('button', { name: '백업' }).count(), 0);
      assert.equal(await sheet.getByRole('button', { name: '서버 설정 변경' }).count(), 0);
      console.log('guest exposure: ok');
      await context.close();
    }

    {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
      await meetingWorld().install(context);
      await context.route(`${ORIGIN}/`, (route) => route.fulfill({ contentType: 'text/html', body: shell(
        'data-offline="1" data-device-offline="1" data-features="app-header accounts"') }));
      const page = await context.newPage();
      await page.goto(`${ORIGIN}/`);
      const sheet = await openSheet(page);
      assert.ok(await sheet.getByRole('switch', { name: '다크 모드' }).isVisible());
      assert.ok(await sheet.getByRole('button', { name: '작업 알림 켜기' }).isVisible());
      await sheet.getByRole('radio', { name: '계정' }).click();
      assert.equal(await sheet.getByRole('button', { name: '로그아웃' }).count(), 0);
      assert.equal(await sheet.getByRole('button', { name: '내 계정' }).count(), 0);
      console.log('offline exposure: ok');
      await context.close();
    }

    {
      const world = meetingWorld();
      const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
      await world.install(context);
      let signedIn = true;
      let holdMemo = true;
      let logoutPosts = 0;
      const sid = 'example-finished-1';
      await context.route(`${ORIGIN}/**`, async (route) => {
        const { pathname } = new URL(route.request().url());
        if (pathname === '/logout' && route.request().method() === 'POST') {
          logoutPosts++;
          signedIn = false;
          return route.fulfill({ contentType: 'text/html', body: 'signed out' });
        }
        if ((pathname === '/' || pathname === '/meetings') && !signedIn) {
          return route.fulfill({ contentType: 'text/html', body: 'signed out' });
        }
        if (pathname.endsWith('/memo') && holdMemo && route.request().method() === 'POST') {
          return route.abort();
        }
        return route.fallback();
      });
      await context.route(`${ORIGIN}/`, (route) => route.fulfill({ contentType: 'text/html', body: shell(
        'data-features="app-header accounts" data-logout-csrf="example" data-auth-mode="local"') }));
      const page = await context.newPage();
      await page.goto(`${ORIGIN}/#past-${sid}`);
      const memo = page.locator('textarea[data-block="example-finished-1-m1"]');
      await memo.waitFor();
      await page.waitForTimeout(700);
      await memo.fill('Draft kept while the server is down');
      await page.waitForTimeout(700);
      const sheet = await openSheet(page);
      await sheet.getByRole('radio', { name: '계정' }).click();
      await sheet.getByRole('button', { name: '로그아웃' }).click();
      await page.getByText('편집과 저장을 마친 뒤 로그아웃하세요.').first().waitFor({ timeout: 5000 });
      assert.equal(logoutPosts, 0);
      assert.equal(await memo.inputValue(), 'Draft kept while the server is down');
      holdMemo = false;
      await page.waitForTimeout(9000);
      await sheet.getByRole('button', { name: '로그아웃' }).click();
      await page.getByText('signed out').waitFor({ timeout: 10000 });
      assert.equal(logoutPosts, 1);
      console.log('settings logout isolation + unsaved draft guard: ok');
      await context.close();
    }

    {
      const context = await browser.newContext({ viewport: { width: 390, height: 844 } });
      await meetingWorld().install(context);
      await context.route(`${ORIGIN}/`, (route) => route.fulfill({ contentType: 'text/html', body: shell(
        'data-features="app-header accounts" data-logout-csrf="example" data-auth-mode="local"') }));
      const page = await context.newPage();
      await page.goto(`${ORIGIN}/#past-example-finished-1`);
      await page.getByRole('button', { name: '세부 설정', exact: true }).click();
      assert.equal(await page.getByRole('button', { name: '녹음 설정', exact: true }).count(), 0, 'no duplicate global recording settings in note info');
      console.log('note info duplicate removed: ok');
      await context.close();
    }
  } finally {
    await browser.close();
  }
})().catch((error) => { console.error(error); process.exit(1); });
