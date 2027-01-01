const { primaryFinish } = require('./recording-finish-labels.cjs');
// Synthetic browser checks: no meeting service, model, or real microphone is used.
const {chromium}=require('playwright');
const {meetingWorld,ORIGIN}=require('./meeting-world.cjs');
const wav=Buffer.alloc(44+8000*2*61);wav.write('RIFF');wav.writeUInt32LE(wav.length-8,4);wav.write('WAVEfmt ',8);wav.writeUInt32LE(16,16);wav.writeUInt16LE(1,20);wav.writeUInt16LE(1,22);wav.writeUInt32LE(8000,24);wav.writeUInt32LE(16000,28);wav.writeUInt16LE(2,32);wav.writeUInt16LE(16,34);wav.write('data',36);wav.writeUInt32LE(wav.length-44,40);
const fakeMedia=()=>{
 Object.defineProperty(navigator,'mediaDevices',{value:{getUserMedia:async()=>({getTracks:()=>[{stop(){}}]})},configurable:true});
 window.Audio=class extends EventTarget{duration=5;set src(value){setTimeout(()=>this.dispatchEvent(new Event('loadedmetadata')),1500)}};
 window.AudioContext=class{createMediaStreamSource(){return{connect(){}}}createAnalyser(){return{fftSize:256,frequencyBinCount:128,getByteTimeDomainData(a){a.fill(128)}}}close(){return Promise.resolve()}};
 window.MediaRecorder=class extends EventTarget{static isTypeSupported(){return true}state='inactive';start(){this.state='recording'}stop(){this.state='inactive';queueMicrotask(()=>this.dispatchEvent(new Event('stop')))}};
};
const newNote=async page=>{
 await page.getByRole('button',{name:/새 회의/}).first().click();
 await page.locator('#note-title').waitFor();
};
(async()=>{
 const browser=await chromium.launch({headless:true,args:['--no-sandbox']});
 const errors=[];
 const open=async({finished=[],fake=false}={})=>{
  const context=await browser.newContext({viewport:{width:1280,height:900}});
  const world=meetingWorld({finished});const calls=[];
  await world.install(context);
  if(fake)await context.addInitScript(fakeMedia);
  const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));
  return{context,world,calls,page};
 };
 const spy=(context,calls,over)=>context.route('**/*',async route=>{
  const request=route.request(),url=new URL(request.url()),path=url.pathname;
  if(url.origin!==ORIGIN||path==='/'||path.startsWith('/meetings-app.'))return route.fallback();
  const body=request.headers()['content-type']?.includes('json')?request.postDataJSON():null;
  calls.push({path,query:Object.fromEntries(url.searchParams),method:request.method(),body});
  if(!await over(route,{path,url,body}))return route.fallback();
 });
 const ok=async(route,data)=>{await route.fulfill({contentType:'application/json',body:JSON.stringify(data)});return true;};

 const a=await open();let uploaded=0,jobPoll=0;
 await spy(a.context,a.calls,async(route,{path,url})=>{
  if(path.endsWith('/upload')){uploaded++;await new Promise(r=>setTimeout(r,350));return ok(route,{ok:true,session_id:url.searchParams.get('prepared_session_id')});}
  if(path.endsWith('/job')){jobPoll++;const stage=jobPoll===1?'queued':jobPoll===2?'running':'authoring';return ok(route,{ok:true,now:'2026-10-12T10:01:00',job:{stage,session_id:url.searchParams.get('session_id'),created_at:'2026-10-12T10:00:00',request:{kind:'new'},result:{}}});}
 });
 const page=a.page;
 await page.goto(ORIGIN+'/');
 await newNote(page);
 await page.locator('#note-title').fill('Example audio meeting');
 await page.getByRole('textbox',{name:'새 메모 블록',exact:true}).fill('Review the next steps.');
 await page.getByRole('button',{name:'계정 메뉴',exact:true}).click();
 await page.getByRole('menuitem',{name:'녹음 설정',exact:true}).click();
 await page.locator('#rec-speech-lang').click();await page.getByRole('button',{name:'우즈베크어',exact:true}).click();await page.getByRole('button',{name:'완료',exact:true}).click();
 await page.getByRole('button',{name:'닫기',exact:true}).click();
 await page.locator('#mtg-file').setInputFiles({name:'example.wav',mimeType:'audio/wav',buffer:wav});
 await page.getByRole('region',{name:'선택한 녹음 파일'}).waitFor();
 await page.locator('#mtg-upload-date').fill('');
 await page.getByRole('button',{name:'회의록 만들기',exact:true}).click();
 await page.getByText('실제로 회의한 날짜를 입력하세요.',{exact:true}).waitFor();
 if(uploaded!==0)throw new Error('Invalid date started upload');
 await page.locator('#mtg-upload-date').fill('2026-10-09');
 await page.getByRole('button',{name:'회의록 만들기',exact:true}).evaluate(b=>{b.click();b.click();});
 await page.getByRole('list',{name:'처리 단계'}).first().waitFor();
 await page.getByRole('region',{name:'선택한 녹음 파일'}).waitFor({state:'detached',timeout:5000}).catch(()=>{throw new Error('Accepted upload left a stale next-meeting selection')});
 const upload=a.calls.find(x=>x.path.endsWith('/upload'));
 if(uploaded!==1)throw new Error('Duplicate upload count '+uploaded);
 if(upload.query.meeting_date!=='2026-10-09')throw new Error('Meeting date not preserved');
 if(upload.query.speech_language!=='ko-uz')throw new Error('Language not preserved '+upload.query.speech_language);
 if(upload.query.title!=='Example audio meeting')throw new Error('Title not preserved');
 const sid=upload.query.prepared_session_id;
 if(!sid)throw new Error('Upload did not take over the prepared meeting');
 const memoSaved=a.world.memos.get(sid)?.[0]?.text==='Review the next steps.';
 const stop=a.calls.find(x=>x.path.endsWith('/stop'));if(!stop||stop.body.session_id!==sid)throw new Error('Stop session mismatch');
 if(!memoSaved&&stop.body.memo_blocks?.[0]?.text!=='Review the next steps.')throw new Error('Memo not preserved');
 if(await page.locator('[data-note-sid]').getAttribute('data-note-sid')!==sid)throw new Error('Note screen left the uploaded meeting');
 for(const width of [390,768,1280]){await page.setViewportSize({width,height:900});if(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth))throw new Error('Overflow '+width);}

 const b=await open({fake:true});
 const p2=b.page;await p2.goto(ORIGIN+'/');
 await newNote(p2);
 await p2.locator('#note-title').fill('Example recording');
 await p2.locator('#mtg-file').setInputFiles({name:'example.wav',mimeType:'audio/wav',buffer:wav});
 await p2.getByRole('button',{name:'회의록 만들기',exact:true}).click();
 await p2.getByRole('button',{name:'녹음 시작',exact:true}).click();
 await p2.getByRole('button',{name: primaryFinish,exact:true}).waitFor();
 if(await p2.getByRole('region',{name:'선택한 녹음 파일'}).count())throw new Error('Upload file not cleared after recording started');
 if(await p2.locator('#note-title').inputValue()!=='Example recording')throw new Error('Title lost on recording');
 await p2.waitForTimeout(1800);
 if(await p2.locator('[data-mode=recording]').count()!==1)throw new Error('Stale file probe took over recording');

 const c=await open();let stopWarnings=true;
 await spy(c.context,c.calls,async(route,{path,url})=>{
  if(path.endsWith('/upload'))return ok(route,{ok:true,session_id:url.searchParams.get('prepared_session_id')});
  if(path.endsWith('/stop'))return ok(route,{ok:true,warnings:stopWarnings?['Synthetic input warning']:[]});
 });
 const p3=c.page;await p3.goto(ORIGIN+'/');
 await newNote(p3);
 await p3.locator('#note-title').fill('Example recovery');
 await p3.locator('#mtg-file').setInputFiles({name:'example.wav',mimeType:'audio/wav',buffer:wav});
 await p3.locator('#mtg-upload-date').fill('2026-10-09');
 await p3.getByRole('button',{name:'회의록 만들기',exact:true}).click();
 await p3.getByRole('button',{name:'입력 다시 저장하고 만들기',exact:true}).waitFor();
 if(!await p3.locator('#mtg-upload-date').isDisabled())throw new Error('Stored audio date became editable during recovery');
 if(await p3.locator('#mtg-upload-date').inputValue()!=='2026-10-09')throw new Error('Recovery lost stored date');
 stopWarnings=false;
 await p3.getByRole('button',{name:'입력 다시 저장하고 만들기',exact:true}).click();
 await p3.waitForFunction(()=>!document.querySelector('[aria-label="선택한 녹음 파일"]'));

 // 회의 서버에 닿지 않으면(올리기 연결 실패) 파일을 클라우드 접수에 조각으로 맡기고 끝낸다.
 const d=await open();const intake={parts:new Map(),seal:null,preflights:0},pcCalls=[];
 let confirmHandoff; const handoff=new Promise(resolve=>{confirmHandoff=resolve;});
 await d.context.route('**/*',async route=>{
  const request=route.request(),url=new URL(request.url()),path=url.pathname;
  if(url.host==='intake.example'){
   const cors={'Access-Control-Allow-Origin':ORIGIN,'Access-Control-Allow-Methods':'GET, PUT, POST, OPTIONS','Access-Control-Allow-Headers':'Authorization, Content-Type'};
   if(request.method()==='OPTIONS'){intake.preflights++;return route.fulfill({status:204,headers:cors});}
   if(request.headers()['authorization']!=='Intake synthetic-key')return route.fulfill({status:401,headers:cors,contentType:'application/json',body:'{"ok":false}'});
   const m=path.match(/^\/intake\/v1\/items\/([A-Za-z0-9-]+)(?:\/(parts\/\d+|seal))?$/);let data={ok:true};
   if(request.method()==='GET'){
    if(intake.seal){await handoff;data={ok:true,done:true,session_id:new URLSearchParams(intake.seal.meta.upload_query).get('prepared_session_id')};}
    else data={ok:true,parts:[...intake.parts.keys()],sealed:false};
   }
   else if(m[2]?.startsWith('parts/'))intake.parts.set(Number(m[2].slice(6)),request.postDataBuffer().length);
   else if(m[2]==='seal')intake.seal={id:m[1],...request.postDataJSON()};
   return route.fulfill({headers:cors,contentType:'application/json',body:JSON.stringify(data)});
  }
  if(url.origin!==ORIGIN||path==='/'||path.startsWith('/meetings-app.'))return route.fallback();
  pcCalls.push(path);
  if(path.endsWith('/upload'))return route.abort('connectionfailed');
  if(path.endsWith('/intake-key'))return ok(route,{ok:true,enabled:true,url:'https://intake.example',key:'synthetic-key',expires_at:4102444800});
  return route.fallback();
 });
 const p4=d.page;await p4.goto(ORIGIN+'/');
 await newNote(p4);
 await p4.locator('#note-title').fill('Example offline upload');
 await p4.getByRole('textbox',{name:'새 메모 블록',exact:true}).fill('Synthetic memo kept for the server.');
 await p4.locator('#mtg-file').setInputFiles({name:'example.wav',mimeType:'audio/wav',buffer:wav});
 await p4.locator('#mtg-upload-date').fill('2026-10-09');
 await p4.waitForFunction(()=>{try{return !!localStorage.getItem('realminute-intake')}catch{return false}});
 await p4.getByRole('button',{name:'회의록 만들기',exact:true}).click();
 await p4.getByText(/보냈습니다\. 서버가 받으면 회의록을 만듭니다\. 이 창을 닫아도 됩니다/).first().waitFor({timeout:20000});
 if(await p4.getByText(/클라우드로 보내는 중/).count())throw new Error('Finished upload still shown as in progress');
 if(!await p4.getByRole('region',{name:'선택한 녹음 파일'}).count())throw new Error('Original file cleared before server handoff');
 for(let i=0;i<200&&!intake.seal;i++)await p4.waitForTimeout(100);
 const seal=intake.seal;
 if(!seal||seal.parts!==Math.ceil(wav.length/(512*1024))||seal.bytes!==wav.length)throw new Error('Intake seal mismatch '+JSON.stringify(seal&&{parts:seal.parts,bytes:seal.bytes}));
 if([...intake.parts.values()].reduce((a,b)=>a+b,0)!==wav.length)throw new Error('Intake parts do not add up');
 const sealQuery=new URLSearchParams(seal.meta.upload_query);
 if(sealQuery.get('title')!=='Example offline upload'||!sealQuery.get('upload_key')||sealQuery.get('meeting_date')!=='2026-10-09')throw new Error('Intake query lost inputs');
 if(seal.meta.steps.map(s=>s.path).join()!=='/api/meetings/stop,/api/meetings/transcribe')throw new Error('Intake steps '+JSON.stringify(seal.meta.steps));
 const memoSent=seal.meta.steps[0].body.memo_blocks?.[0]?.text==='Synthetic memo kept for the server.';
 const memoOnServer=[...d.world.memos.values()].some(m=>m[0]?.text==='Synthetic memo kept for the server.');
 if(!memoSent&&!memoOnServer)throw new Error('Intake lost memo');
 if(pcCalls.some(x=>x.endsWith('/stop')||x.endsWith('/transcribe')))throw new Error('Steps sent to the unreachable server');
 confirmHandoff();
 await p4.getByText(/서버가 파일을 받았습니다/).first().waitFor({timeout:20000});
 if(await p4.getByRole('region',{name:'선택한 녹음 파일'}).count())throw new Error('Intake left the file selected');
 if(errors.length)throw new Error(errors.join('\n'));
 console.log(JSON.stringify({uploadDateAndTitle:'passed',intakeDiversion:{parts:seal.parts,bytes:seal.bytes,preflights:intake.preflights},mergedLanguageSelection:'ko-uz',doubleClickUploads:1,storedDateDuringRecovery:'locked',recordingControls:'passed',responsive:[390,768,1280],pageErrors:errors}));
 await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
