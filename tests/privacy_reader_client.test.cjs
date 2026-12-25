const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../src/openchronicle/_console/reader.js'),'utf8');
const MASKED='[PRIVATE_PERSON_00000000000000000000] · [SECRET]';
const REVEALED='SYNTHETIC Alice · [SECRET]';

function harness(){
  class Element {
    constructor(){this.children=[];this.handlers={};this.textContent='';this.value='summary';this.classList={add(){},remove(){}};}
    addEventListener(name,fn){this.handlers[name]=fn;}
    append(...nodes){this.children.push(...nodes);}
    replaceChildren(...nodes){this.children=[...nodes];}
    click(){return this.handlers.click?.();}
  }
  const elements=new Map(),events={},docEvents={},timers=new Map();let now=0,focused=true,revealImpl;
  const $=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const document={hidden:false,hasFocus:()=>focused,addEventListener:(n,f)=>docEvents[n]=f,querySelectorAll:()=>$('reader-records').children};
  const state={page:'reader'};
  const api=async name=>{
    if(name.startsWith('reader?'))return {items:[{ref:'record',kind:'summary',time:'2026-10-09T12:00:00+08:00',chars:100,readable:true}],has_more:false};
    if(name==='reader/open')return {kind:'summary',time:'2026-10-09T12:00:00+08:00',body:MASKED,alias_count:1,reveal_token:'version-bound-token'};
    if(name==='reader/reveal')return revealImpl?revealImpl():{body:REVEALED,restored:1,unresolved:0,visible_seconds:30};
    throw Error('unexpected API');
  };
  const context=vm.createContext({$,state,api,AbortController,number:x=>String(x),node:(tag,text)=>Object.assign(new Element(),{textContent:text}),empty:(target,text)=>target.textContent=text,document,window:{addEventListener:(n,f)=>events[n]=f},performance:{now:()=>now},setInterval:fn=>{const id=Symbol();timers.set(id,fn);return id;},clearInterval:id=>timers.delete(id)});
  vm.runInContext(source,context);
  return {$,state,context,async open(){await context.privacyReader.enter();await $('reader-records').children[0].click();},reveal:()=>$('reader-reveal').click(),defer(fn){revealImpl=fn;},blur(){focused=false;events.blur();},hidden(){document.hidden=true;docEvents.visibilitychange();},pagehide(){events.pagehide();},advance(ms){now+=ms;for(const fn of [...timers.values()])fn();},body:()=>$('reader-body').textContent};
}

test('explicit reveal automatically conceals after 30 seconds',async()=>{
  const h=harness();await h.open();assert.equal(h.body(),MASKED);
  await h.reveal();assert.equal(h.body(),REVEALED);
  h.advance(29_999);assert.equal(h.body(),REVEALED);
  h.advance(1);assert.equal(h.body(),MASKED);
});
for(const action of ['blur','hidden','pagehide'])test(`${action} removes decoded text`,async()=>{
  const h=harness();await h.open();await h.reveal();h[action]();assert.ok(!h.body().includes('SYNTHETIC Alice'));
});
test('late response cannot redisplay plaintext after window blur',async()=>{
  const h=harness();await h.open();let resolve;
  h.defer(()=>new Promise(r=>resolve=r));const pending=h.reveal();h.blur();
  resolve({body:REVEALED,restored:1,unresolved:0,visible_seconds:30});await pending;
  assert.equal(h.body(),MASKED);
});
test('late response cannot populate a different page',async()=>{
  const h=harness();await h.open();let resolve;
  h.defer(()=>new Promise(r=>resolve=r));const pending=h.reveal();h.context.privacyReader.leave();h.state.page='overview';
  resolve({body:REVEALED,restored:1,unresolved:0,visible_seconds:30});await pending;
  assert.ok(!h.body().includes('SYNTHETIC Alice'));
});
test('immediate hide restores the original masked snapshot',async()=>{
  const h=harness();await h.open();await h.reveal();await h.$('reader-hide').click();assert.equal(h.body(),MASKED);
});
