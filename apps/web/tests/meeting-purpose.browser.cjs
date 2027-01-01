const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { meetingWorld, ORIGIN } = require('./meeting-world.cjs');

(async () => {
  const browser = await chromium.launch({headless:true, args:['--no-sandbox']});
  try {
    const context = await browser.newContext({viewport:{width:1280,height:960}});
    const calls = [], errors = [];
    const session = {session_id:'demo-purpose', title:'Demo purpose meeting', status:'completed', status_bucket:'active',
      review_stage:'review_pending', minutes_current_version:2, minutes_versions:[1,2],
      meeting_date:'2026-10-15', agenda:'Review the demo proposal', meeting_purpose:'auto',
      created_at:'2026-10-15T09:00:00', duration_seconds:3600, transcribe_status:'completed'};
    const world = meetingWorld({finished:[]});
    world.sessions.set(session.session_id, session);
    world.memos.set(session.session_id, []);
    await world.install(context);
    await context.route('**/*', async route => {
      const request = route.request(), url = new URL(request.url()), p = url.pathname;
      if (url.origin !== ORIGIN || p === '/' || p.startsWith('/meetings-app.')) return route.fallback();
      const body = request.headers()['content-type']?.includes('json') ? request.postDataJSON() : null;
      calls.push({path:p, body, query:Object.fromEntries(url.searchParams)});
      const json = data => route.fulfill({contentType:'application/json',body:JSON.stringify(data)});
      const mine = (url.searchParams.get('id') ?? url.searchParams.get('session_id')) === 'demo-purpose';
      if (p.endsWith('/versions') && mine) return json({ok:true,index:{current_version:2,versions:[
        {version:1,stage:'review_pending',files:[{name:'minutes.md',kind:'main'}]},
        {version:2,stage:'user_edited',origin:'user_edit',meeting_purpose:'cooperation',meeting_purpose_mode:'auto',files:[{name:'minutes.md',kind:'main'}]},
      ]}});
      if (p.endsWith('/session') && mine) {
        const current = world.sessions.get('demo-purpose');
        return json({ok:true,session:{...current,rebuild_recommendations:{
          can_retranscribe:true,can_rewrite:true,speech_language_changed:false,transcript_changed:false,meeting_info_changed:current.meeting_purpose !== 'auto',
        }}});
      }
      if (p.endsWith('/html') && mine) {
        const version = Number(url.searchParams.get('version')) || 2;
        const content = version === 1 ? 'Original draft: 40 demo units.' : 'Human correction: 42 demo units.';
        return json({ok:true,version,html:`<h1>Demo purpose meeting</h1><p>${content}</p>`});
      }
      if (p.endsWith('/raw') && mine) return json({ok:true,version:2,markdown:'# Demo purpose meeting\nHuman correction: 42 demo units.'});
      if (p.endsWith('/chat')) return json({ok:true,messages:[],stage:'review_pending'});
      if (p.endsWith('/transcribe')) return route.fulfill({status:409,contentType:'application/json',body:JSON.stringify({ok:false,error:'Synthetic busy response'})});
      return route.fallback();
    });
    await context.routeWebSocket('**/api/meetings/ws**', socket => {
      socket.send(JSON.stringify({t:'hello',me:{id:'owner@example.com',name:'Example Owner',screen:'screen-1'},sessions:[],presence:{online:[],editing:{},memo_editing:{},people:[]}}));
      socket.onMessage(raw => {
        const message = JSON.parse(String(raw));
        if (message.t === 'edit.join') socket.send(JSON.stringify({t:'edit.state',sid:message.sid,doc:message.doc,revision:message.revision ?? '',memo_epoch:`epoch-${message.sid}`,updates:[],seed:true,seq:0}));
      });
    });
    const page = await context.newPage();
    page.on('pageerror', e => errors.push(e.message));
    await page.goto(ORIGIN + '/');
    await page.getByRole('button', {name:/새 회의/}).first().click();
    await page.locator('#note-agenda').fill('Discuss demo priorities\nReview next steps');
    await page.getByRole('button', {name:'세부 설정', exact:true}).click();
    assert.equal(await page.locator('#note-purpose').inputValue(), 'auto');
    await page.locator('#note-purpose').selectOption('progress');
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => document.querySelector('#note-agenda')?.value === 'Discuss demo priorities\nReview next steps');
    await page.waitForTimeout(1500);
    await page.reload();
    await page.getByRole('button', {name:/Example recording meeting|새 회의/}).first().click();
    await page.waitForFunction(() => document.querySelector('#note-agenda')?.value === 'Discuss demo priorities\nReview next steps');
    await page.getByRole('button', {name:'세부 설정', exact:true}).click();
    assert.equal(await page.locator('#note-purpose').inputValue(), 'progress');
    await page.keyboard.press('Escape');
    await page.getByText('Demo purpose meeting', {exact:true}).first().click();
    const pickVersion = async (n) => {
      await page.getByRole('button', {name:'볼 판본 선택'}).click();
      await page.getByRole('menuitem', {name:new RegExp('^v'+n+'(\\s|$)')}).click();
    };
    await page.getByText('Human correction: 42 demo units.', {exact:true}).waitFor();
    await pickVersion(1);
    await page.getByText('Original draft: 40 demo units.', {exact:true}).waitFor();
    assert.equal(await page.getByRole('button', {name:'편집',exact:true}).isDisabled(), true);
    await pickVersion(2);
    await page.getByText('Human correction: 42 demo units.', {exact:true}).waitFor();

    await page.getByRole('button', {name:'세부 설정', exact:true}).click();
    const savedPurpose = page.waitForResponse(resp => resp.url().endsWith('/memo') && resp.request().method() === 'POST');
    await page.locator('#note-purpose').selectOption('deliberation');
    await page.keyboard.press('Escape');
    await savedPurpose;
    const purposeEdit = calls.find(x => x.path.endsWith('/memo') && x.body?.info_cas?.meeting_purpose?.value === 'deliberation');
    assert.equal(purposeEdit?.body.session_id, 'demo-purpose');
    const recommended = '회의 정보가 바뀌어 회의록 다시 작성을 추천합니다';
    const recommendation = page.locator('section[data-notice="warn"]').filter({has: page.getByText(recommended, {exact:true})});
    await recommendation.waitFor();
    await recommendation.getByRole('status').filter({hasText: recommended}).waitFor();
    await recommendation.getByRole('button', {name:'회의록 다시 작성',exact:true}).waitFor();
    assert.equal(calls.some(x => x.path.endsWith('/revise') || x.path.endsWith('/transcribe')), false);
    await page.getByRole('button', {name:'더 보기',exact:true}).click();
    await page.getByRole('menuitem', {name:'회의록 다시 작성 추천',exact:true}).click();
    await page.getByRole('alert').filter({hasText:'Synthetic busy response'}).waitFor();
    const rewrite = calls.find(x => x.path.endsWith('/transcribe'));
    assert.deepEqual(rewrite?.body, {session_id:'demo-purpose',dry_run:false,operation:'author_only'});
    await page.getByText('Human correction: 42 demo units.', {exact:true}).waitFor();
    // Info rows are read-only until 「편집」; saving sends the info together with the body in one request.
    assert.equal(await page.locator('#note-agenda').count(), 0, 'agenda is not an input in the normal view');
    await page.getByRole('button', {name:'편집', exact:true}).click();
    await page.locator('#note-agenda').fill('Updated demo agenda');
    await page.getByRole('button', {name:'저장', exact:true}).click();
    await page.waitForFunction(() => !document.querySelector('#note-agenda'));
    const editCall = calls.find(x => x.path.endsWith('/minutes/edit'));
    assert.ok(editCall, 'edit request sent');
    assert.equal(editCall.body.info.agenda, 'Updated demo agenda');
    assert.equal(typeof editCall.body.minutes, 'string');
    assert.deepEqual(editCall.body.info, { agenda: 'Updated demo agenda' });
    await page.getByRole('button', {name:'세부 설정', exact:true}).click();
    await page.locator('#note-purpose').selectOption('research');
    await page.keyboard.press('Escape');
    await page.waitForResponse((resp) => resp.url().includes('/memo'));
    // The agenda and the purpose are saved by separate edits now (rows and settings dialog), each as its own diff.
    await page.waitForFunction(() => true);
    const memos = calls.filter(x => x.path.endsWith('/memo'));
    const purposeSave = memos.find(x => x.body.info_cas?.meeting_purpose?.value === 'research');
    assert.ok(purposeSave, 'purpose was saved');
    assert.equal(purposeSave.body.session_id, 'demo-purpose');
    for (const width of [390,768,1280]) {
      await page.setViewportSize({width,height:960});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, 'Overflow at '+width);
    }
    assert.deepEqual(errors, []);
    console.log('Meeting purpose browser checks passed: prepared-meeting reload, saved purpose, rewrite request, historical version, agenda edit and responsive layout.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error);process.exitCode=1;});
