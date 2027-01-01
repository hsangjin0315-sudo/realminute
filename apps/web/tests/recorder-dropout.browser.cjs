const { primaryFinish, primaryConfirmation } = require('./recording-finish-labels.cjs');
// Synthetic browser check: a fake microphone drops out mid-recording and the same recording continues.
// No meeting service, model, or real microphone is used (Chromium fake media device).
const {chromium}=require('playwright');
const {meetingWorld}=require('./meeting-world.cjs');
(async()=>{
 const browser=await chromium.launch({headless:true,args:['--no-sandbox','--use-fake-device-for-media-stream','--use-fake-ui-for-media-stream']});
 const context=await browser.newContext({viewport:{width:1280,height:900},permissions:['microphone']});
 const page=await context.newPage();const errors=[],chunks=[];let stopBody=null,starts=0;
 page.on('pageerror',e=>errors.push(e.message));
 // Keep every stream the page opens so the test can end the mic track like a device reset would.
 await page.addInitScript(()=>{
  window.__streams=[];
  const gum=navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia=async(c)=>{const s=await gum(c);window.__streams.push(s);return s;};
 });
 const world = meetingWorld();
 await world.install(context);
 await context.route('**/*',async route=>{
  const request=route.request(),url=new URL(request.url()),path=url.pathname;
  if(path.endsWith('/start')&&!request.postDataJSON()?.prepare)starts++;
  if(path.endsWith('/chunk')){const buf=request.postDataBuffer();chunks.push({seq:Number(url.searchParams.get('seq')),head:buf?buf.subarray(0,4).toString('hex'):''});}
  if(path.endsWith('/stop'))stopBody=request.postDataJSON();
  return route.fallback();
 });
 await page.goto('https://realminute.example/');
 await page.getByRole('button',{name:'녹음 시작',exact:true}).click();
 await page.getByText('녹음 중',{exact:true}).first().waitFor({timeout:10000});
 await page.waitForTimeout(2500);
 // The mic goes away (device reset): stop the track from the page.
 await page.evaluate(()=>window.__streams[0].getTracks().forEach(t=>t.stop()));
 await page.getByText(/다시 연결됐습니다/).first().waitFor({timeout:20000});
 await page.waitForTimeout(2500);
 const before=chunks.length;
 await page.getByRole('button',{name: primaryFinish,exact:true}).click();
 await page.getByText(primaryConfirmation,{exact:true}).waitFor();
 await page.getByRole('dialog').getByRole('button', { name: primaryFinish }).click();
 await page.waitForTimeout(1500);
 const seqs=chunks.map(c=>c.seq).sort((a,b)=>a-b);
 if(starts!==1)throw new Error('A new session was started: '+starts);
 if(new Set(seqs).size!==seqs.length||seqs[0]!==0||seqs.some((s,i)=>s!==i))throw new Error('Chunk numbers did not continue: '+seqs);
 const headers=chunks.filter(c=>c.head==='1a45dfa3').map(c=>c.seq).sort((a,b)=>a-b);
 if(headers.length<2||headers[0]!==0)throw new Error('The restarted recorder did not begin with a fresh header: '+headers);
 if(!stopBody)throw new Error('Stop was never sent');
 if(!(stopBody.mic_events||[]).some(e=>e.kind==='restarted'))throw new Error('No restarted event: '+JSON.stringify(stopBody.mic_events));
 if(errors.length)throw new Error(errors.join('\n'));
 console.log(JSON.stringify({recorderDropout:'passed',chunks:seqs.length,headerSeqs:headers,micEvents:stopBody.mic_events.map(e=>e.kind),before}));
 await browser.close();
})().catch(e=>{console.error(e);process.exit(1)});
