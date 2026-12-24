import fs from 'node:fs/promises';
import path from 'node:path';
import puppeteer from 'puppeteer-core';

export const RW='jjhefcfhmnkfeepcpnilbbkaadhngkbi';
const READER='https://read.readwise.io';
const delay=ms=>new Promise(r=>setTimeout(r,ms));
export function normalizedUrl(s){
  const u=new URL(s);
  if(u.protocol!=='https:'||u.username||u.password||u.port) throw Error('invalid_url');
  return u.hostname.replace(/^www\./,'')+u.pathname.replace(/\/amp\/?$/,'/').replace(/\/$/,'');
}
export function normalizeParagraph(t){return t.normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}_]+/gu,' ').trim();}
export function compareParagraphs(source, target){
  const a=source.map(normalizeParagraph).filter(x=>x.split(' ').length>=10);
  const b=target.map(normalizeParagraph).filter(x=>x.split(' ').length>=10);
  const body=b.join(' '), matched=a.filter(x=>body.includes(x));
  return {sourceParagraphs:a.length, matchedParagraphs:matched.length, sourceWords:a.reduce((n,x)=>n+x.split(' ').length,0), matchedWords:matched.reduce((n,x)=>n+x.split(' ').length,0), savedWords:b.reduce((n,x)=>n+x.split(' ').length,0)};
}
async function connectLink(browser){
  let p=(await browser.pages()).find(x=>x.url().startsWith('chrome-extension://'+RW+'/')&&x.url().includes('installed/index.html'));
  if(!p){p=await browser.newPage();await p.goto('chrome-extension://'+RW+'/extension/source/installed/index.html',{waitUntil:'domcontentloaded',timeout:15000});}
  return p;
}
async function connectionState(p, ms=10000, allowNoAuth=true){
  const end=Date.now()+ms;let status='unknown';
  do{status=await p.evaluate(()=>document.body.dataset.rwStatus||'unknown').catch(()=> 'closed');
    if(status==='connected'||(allowNoAuth&&status==='no-auth'))return status;
    await delay(500);
  }while(Date.now()<end);return status;
}
async function nativeConnect(browser){
  const installed=await connectLink(browser);
  await installed.bringToFront();
  return {status:await connectionState(installed,120000,false)};
}
async function docLinks(pg){
  return pg.evaluate(()=>[...new Set([...document.querySelectorAll('a[href]')].map(a=>{let u=new URL(a.href);return u.origin==='https://read.readwise.io'&&/\/read\/[a-z0-9]+$/i.test(u.pathname)?u.href:null;}).filter(Boolean))]);
}
async function overlayLinks(pg){
  return pg.evaluate(()=>[...document.querySelectorAll('*')].filter(e=>e.shadowRoot&&e.tagName.includes('READWISE')).flatMap(e=>[...e.shadowRoot.querySelectorAll('a[href]')].map(a=>a.href)).filter(s=>{try{const u=new URL(s);return u.origin==='https://read.readwise.io'&&/\/read\/[a-z0-9]+$/i.test(u.pathname)}catch{return false}}));
}
async function verifyCandidate(browser,url,canonical,source){
  const p=await browser.newPage();
  try{
    await p.goto(url,{waitUntil:'domcontentloaded',timeout:25000});
    await p.waitForFunction(()=>[...document.querySelectorAll('#document-text-content p')].some(x=>x.innerText.trim().length>0),{timeout:15000});
    const v=await p.evaluate(()=>({sources:[...document.querySelectorAll('a[href]')].map(a=>a.href), paragraphs:[...document.querySelectorAll('#document-text-content p')].map(x=>x.innerText)}));
    const key=normalizedUrl(canonical);
    if(!v.sources.some(x=>{try{return normalizedUrl(x)===key}catch{return false}}))return null;
    const counts=compareParagraphs(source,v.paragraphs);
    const final=new URL(p.url());
    if(final.origin!==READER||!/^\/(?:(?:new|later|archive|shortlist|feed)\/)?read\/[a-z0-9]+\/?$/i.test(final.pathname))return null;
    return {status:counts.sourceParagraphs>0&&counts.sourceParagraphs===counts.matchedParagraphs?'saved':'saved_partial',readerUrl:final.origin+final.pathname.replace(/\/$/,''),...counts};
  }finally{await p.close();}
}
async function save(browser,input,extension){
  const installed=await connectLink(browser);
  if(await connectionState(installed)!=='connected')return {status:'auth_required'};
  const reader=await browser.newPage();await reader.goto(READER+'/new',{waitUntil:'domcontentloaded',timeout:25000});
  if(new URL(reader.url()).origin!==READER)return {status:'auth_required'};
  await delay(4000);const before=new Set(await docLinks(reader));
  const article=await browser.newPage();
  const allowed=new Set(input.allowedHosts);let blocked=false;
  await article.setRequestInterception(true);
  article.on('request',req=>{
    try{if(req.isNavigationRequest()&&req.frame()===article.mainFrame()){const u=new URL(req.url());if(u.protocol!=='https:'||!allowed.has(u.hostname)||u.username||u.password||u.port){blocked=true;return void req.abort();}}void req.continue();}
    catch{void req.abort().catch(()=>{});}
  });
  const result=await article.goto(input.url,{waitUntil:'domcontentloaded',timeout:30000});
  if(blocked||result?.status()!==200)return {status:'source_unavailable'};
  await delay(4000);await article.bringToFront();
  const data=await article.evaluate(()=>{const a=[...document.querySelectorAll('article')].sort((a,b)=>b.innerText.length-a.innerText.length)[0]||document.querySelector('main');return {canonical:document.querySelector('link[rel=canonical]')?.href||location.href,paragraphs:[...(a?.querySelectorAll('p')||[])].map(p=>p.innerText)};});
  let canonical;
  try{canonical=new URL(data.canonical);if(canonical.protocol!=='https:'||!allowed.has(canonical.hostname)||canonical.username||canonical.password||canonical.port)throw Error('canonical');}catch{return {status:'source_unavailable'};}
  if(compareParagraphs(data.paragraphs,[]).sourceParagraphs<2)return {status:'source_unavailable'};
  // After invoking a write, never blindly retry. Inspect only the native result.
  process.stderr.write('ACTION_STARTED\n');
  try{
    await extension.triggerAction(article);
    for(let i=0;i<3;i++){
      await delay(6000);
      const direct=await overlayLinks(article);
      await reader.reload({waitUntil:'domcontentloaded',timeout:25000});
      await delay(3000);
      const candidates=[...new Set([...direct,...(await docLinks(reader)).filter(x=>!before.has(x))])].slice(0,8);
      for(const url of candidates){
        try{const check=await verifyCandidate(browser,url,canonical.href,data.paragraphs);if(check)return check;}catch{}
      }
    }
  }catch{return {status:'uncertain'};}
  return {status:'uncertain'};
}
async function run(input){
  const state=input.state;const ext=[path.join(state,'extensions','reader')];
  for(const p of ext)await fs.access(path.join(p,'manifest.json'));
  let browser;
  try{
    browser=await puppeteer.launch({executablePath:process.env.READWISE_BROWSER || '/usr/bin/chromium',headless:input.mode!=='connect',userDataDir:path.join(state,'profile'),enableExtensions:true,ignoreDefaultArgs:['--disable-extensions'],args:['--disable-extensions-except='+ext.join(','),'--load-extension='+ext.join(',')]});
    const es=await browser.extensions();const e=es.get(RW);if(!e?.enabled)return {status:'extensions_unavailable'};
    if(input.mode==='connect')return await nativeConnect(browser);
    if(input.mode==='status')return {status:await connectionState(await connectLink(browser))};
    return await save(browser,input,e);
  }finally{if(browser)await browser.close();}
}
if(process.argv[1]&&path.resolve(process.argv[1])===path.resolve(new URL(import.meta.url).pathname)){
  let raw='';for await(const chunk of process.stdin)raw+=chunk;
  let input;
  try{input=JSON.parse(raw);raw='';const result=await run(input);console.log(JSON.stringify(result));}
  catch{console.log(JSON.stringify({status:'runtime_error'}));process.exitCode=1;}
}
