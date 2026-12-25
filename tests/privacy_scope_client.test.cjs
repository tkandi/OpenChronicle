const test=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const {randomUUID}=require('node:crypto');
const source=fs.readFileSync(path.join(__dirname,'../src/openchronicle/_console/scope.js'),'utf8');
function harness(){
 class Element{
  constructor(tag='div',text=''){this.tag=tag;this.textContent=text;this.children=[];this.handlers={};this.dataset={};this.value='';this.open=false;this.disabled=false;}
  addEventListener(n,f){this.handlers[n]=f;}
  setAttribute(){}
  append(...nodes){for(const n of nodes){n.parent=this;this.children.push(n);}}
  replaceChildren(...nodes){this.children=[];this.append(...nodes);}
  remove(){if(this.parent)this.parent.children=this.parent.children.filter(n=>n!==this);}
  showModal(){this.open=true;}
  close(){this.open=false;}
  click(){if(!this.disabled)return this.handlers.click?.();}
  querySelectorAll(query){const list=[];function walk(n){for(const c of n.children){if(c.tag===query)list.push(c);walk(c);}}walk(this);return list;}
  querySelector(query){const tag=query.split('[')[0],kind=query.match(/data-kind="([^"]+)"/)?.[1];return this.querySelectorAll(tag).find(n=>!kind||n.dataset.kind===kind);}
 }
 const elements=new Map(),events={},docEvents={},timers=new Map(),calls=[];let now=0,focused=true,deferredReveal,deferredEdit,deferredSearch;
 const $=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
 const state={page:'scope'},meta={mode:'personal',revision:'revision',member_count:1,unrelated_count:0,members:[{id:'1'.repeat(32),role:'self'}]};
 const document={hidden:false,hasFocus:()=>focused,addEventListener:(n,f)=>docEvents[n]=f};
 const api=async (name,options={})=>{calls.push({name,...options});if(name==='scope')return meta;if(name==='scope/search')return deferredSearch?deferredSearch():{total:1,offset:0,snapshot:12,revision:meta.revision,items:[{alias:'[PRIVATE_PERSON_'+'a'.repeat(20)+']',label:'private_person',characters:18}],next:null};if(name==='scope/reveal')return deferredReveal?deferredReveal():{value:'SYNTHETIC UNRELATED',proof:'proof',protected:false,visible_seconds:30};if(name==='scope/edit')return deferredEdit?deferredEdit():{revision:'revision',policy:{mode:'personal',unknown_action:'mask',members:[{id:'1'.repeat(32),role:'self',names:['SYNTHETIC SELF'],identifiers:{}}],unrelated:[]}};if(name==='scope/save'||name==='scope/confirm')return meta;throw Error('unexpected API');};
 const context=vm.createContext({$,state,api,AbortController,crypto:{randomUUID},labelNames:{private_person:'姓名'},number:x=>String(x),node:(tag,text)=>new Element(tag,text),empty:(target,text)=>target.textContent=text,document,window:{addEventListener:(n,f)=>events[n]=f},performance:{now:()=>now},setInterval:fn=>{const id=Symbol();timers.set(id,fn);return id;},clearInterval:id=>timers.delete(id)});
 $('scope-view').value='related';$('scope-label').value='all';
 vm.runInContext(source,context);
 const row=()=>$('scope-pending').children[0];
 return{$,state,calls,context,deferSearch(fn){deferredSearch=fn;},async load(){await context.privacyScope.enter();},show:()=>row().children[0].children[2].click(),value:()=>row().children[1].textContent,actions:()=>row().children[2].children,deferReveal(fn){deferredReveal=fn;},deferEdit(fn){deferredEdit=fn;},blur(){focused=false;events.blur();},hide(){document.hidden=true;docEvents.visibilitychange();},advance(ms){now+=ms;for(const fn of [...timers.values()])fn();}};
}
test('pending candidates remain concealed until an explicit local reveal',async()=>{const h=harness();await h.load();assert.equal(h.value(),'尚未显示真实值');assert.equal(h.calls.filter(c=>c.name==='scope/reveal').length,0);await h.show();assert.equal(h.value(),'SYNTHETIC UNRELATED');h.advance(30_000);assert.equal(h.value(),'内容已隐藏');assert.equal(h.actions().length,0);});
test('blur removes both the revealed value and its confirmation controls',async()=>{const h=harness();await h.load();await h.show();const oldConfirm=h.actions()[2];h.blur();assert.equal(h.value(),'内容已隐藏');await oldConfirm.click();assert.equal(h.calls.filter(c=>c.name==='scope/confirm').length,0);});
test('late reveal cannot show information after visibility changes',async()=>{const h=harness();await h.load();let resolve;h.deferReveal(()=>new Promise(r=>resolve=r));const pending=h.show();h.hide();resolve({value:'SYNTHETIC UNRELATED',proof:'proof',protected:false,visible_seconds:30});await pending;assert.notEqual(h.value(),'SYNTHETIC UNRELATED');});
test('confirmation submits only the selected handle and proof, not plaintext',async()=>{const h=harness();await h.load();await h.show();await h.actions()[2].click();const request=h.calls.find(c=>c.name==='scope/confirm');assert.equal(request.body.action,'unrelated');assert.equal(request.body.proof,'proof');assert.ok(!JSON.stringify(request.body).includes('SYNTHETIC UNRELATED'));});
test('leaving settings clears plaintext form values and cancels late edit loads',async()=>{const h=harness();await h.load();await h.$('scope-edit').click();assert.equal(h.$('scope-member-fields').children.length,1);h.context.privacyScope.leave();assert.equal(h.$('scope-member-fields').children.length,0);assert.equal(h.$('scope-edit-dialog').open,false);let resolve;h.deferEdit(()=>new Promise(r=>resolve=r));const pending=h.$('scope-edit').click();h.context.privacyScope.leave();h.state.page='overview';resolve({revision:'new',policy:{mode:'personal',members:[],unrelated:['SYNTHETIC PRIVATE DRAFT']}});await pending;assert.equal(h.$('scope-unrelated-values').value,'');assert.equal(h.$('scope-edit-dialog').open,false);});
test('saving keeps uncertain ownership masked',async()=>{const h=harness();await h.load();await h.$('scope-edit').click();await h.$('scope-save').click();const request=h.calls.find(c=>c.name==='scope/save');assert.equal(request.body.policy.unknown_action,'mask');assert.equal(request.body.policy.members[0].names[0],'SYNTHETIC SELF');});

test('search submits a local POST body and searches the whole vault, never a URL query',async()=>{const h=harness();await h.load();h.$('scope-query').value='SYNTHETIC PRIVATE';await h.$('scope-search-form').handlers.submit({preventDefault(){}});const request=h.calls.filter(c=>c.name==='scope/search').at(-1);assert.equal(request.method,'POST');assert.equal(request.body.view,'all');assert.equal(request.body.query,'SYNTHETIC PRIVATE');assert.ok(h.calls.every(c=>!c.name.includes('SYNTHETIC')));h.context.privacyScope.leave();assert.equal(h.$('scope-query').value,'');});
test('changing the query cancels a stale search response',async()=>{const h=harness();let resolve;h.deferSearch(()=>new Promise(r=>resolve=r));const pending=h.load();await new Promise(r=>setImmediate(r));h.$('scope-query').value='new';h.$('scope-query').handlers.input();resolve({items:[{alias:'STALE',characters:10,label:'private_person'}],total:1,offset:0,next:null,snapshot:1});await pending;assert.equal(h.$('scope-pending').children.length,0);assert.equal(h.$('scope-next').disabled,true);});

test('protected containing candidates show the protected reason and cannot be released',async()=>{
 const h=harness();
 h.deferSearch(()=>({revision:'revision',total:1,offset:0,snapshot:1,next:null,items:[{alias:'[PRIVATE_PERSON_'+'a'.repeat(20)+']',label:'private_person',characters:21,status:'protected',reason:'contains_registered'}]}));
 h.deferReveal(()=>({value:'SYNTHETIC SELF and notes',proof:'proof',protected:true,visible_seconds:30}));
 await h.load();
 assert.match(h.$('scope-pending').children[0].children[0].children[1].textContent,/包含已登记信息，已保护/);
 await h.show();
 assert.equal(h.actions().length,2);
 assert.match(h.actions()[0].textContent,/无需重复加入/);
 assert.equal(h.actions()[1].textContent,'立即隐藏');
 assert.equal(h.calls.filter(c=>c.name==='scope/confirm').length,0);
 h.advance(30_000);assert.equal(h.value(),'内容已隐藏');
});
