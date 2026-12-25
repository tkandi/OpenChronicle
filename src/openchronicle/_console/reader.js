"use strict";
(() => {
  const kinds = {summary:"会话摘要",timeline:"时间线",memory:"长期记忆"};
  const messages = {reader_unavailable:"本机阅读暂不可用，请稍后重试。",reader_reference_expired:"阅读授权已过期，请刷新列表后重新打开。",reader_record_missing:"这条记录已不存在，请刷新列表。",reader_record_changed:"记录内容已更新，请重新打开后再显示真实信息。",reader_record_too_large:"这条记录较长，超出本机阅读的单条长度上限。",reader_protection_required:"请先在应用设置中开启内容隐私保护。"};
  let offset=0, catalogGeneration=0, generation=0, pending=null, timer=null, deadline=0;
  let selected=null, masked="", selectedRef="";
  const textTime = stamp => stamp ? new Date(stamp).toLocaleString("zh-CN",{hour12:false}) : "时间未记录";
  const problem = error => messages[error.code] || error.message || messages.reader_unavailable;
  function conceal({clear=false}={}) {
    generation++;
    if(pending)pending.abort();pending=null;
    if(timer)clearInterval(timer);timer=null;deadline=0;
    $("reader-body").textContent=clear?"打开后，内容会显示在这里。":masked||"打开后，内容会显示在这里。";
    $("reader-state").textContent="代号视图";$("reader-state").className="badge neutral";
    $("reader-hide").hidden=true;$("reader-reveal").hidden=false;
    if(clear){selected=null;masked="";selectedRef="";$("reader-title").textContent="选择一条记录";$("reader-meta").textContent="从左侧打开一条已保存的内容";}
    $("reader-reveal").disabled=!selected||selected.alias_count===0;
    $("reader-message").textContent="姓名、联系方式等可按需显示；密码和密钥始终保持隐藏。";
  }
  function leave(){catalogGeneration++;conceal({clear:true});}
  async function loadCatalog(){
    conceal({clear:true});const current=++catalogGeneration;
    empty($("reader-records"),"正在读取本机目录…");
    try {
      const data=await api(`reader?kind=${$("reader-kind").value}&offset=${offset}`);
      if(current!==catalogGeneration||state.page!=="reader")return;
      const target=$("reader-records");target.replaceChildren();
      if(!data.items.length)empty(target,"这个分类还没有可阅读的记录");
      for(const item of data.items){
        const button=node("button",undefined,"reader-record");button.disabled=!item.readable;
        button.append(node("strong",textTime(item.time)),node("small",`${kinds[item.kind]} · ${number(item.chars)} 字符${item.readable?"":" · 暂不支持打开"}`));
        button.addEventListener("click",()=>openRecord(item,button));target.append(button);
      }
      $("reader-previous").disabled=offset===0;$("reader-next").disabled=!data.has_more;
      $("reader-page").textContent=`第 ${Math.floor(offset/20)+1} 页`;
    } catch(error){if(current===catalogGeneration)empty($("reader-records"),problem(error));}
  }
  async function openRecord(item,button){
    conceal({clear:true});const current=generation;pending=new AbortController();
    $("reader-message").textContent="正在打开已保存的内容…";
    try {
      const data=await api("reader/open",{method:"POST",body:{ref:item.ref},signal:pending.signal});
      if(current!==generation||state.page!=="reader"||document.hidden)return;
      pending=null;selected=data;masked=data.body;selectedRef=item.ref;
      $("reader-body").textContent=masked;$("reader-title").textContent=kinds[data.kind];
      $("reader-meta").textContent=`${textTime(data.time)} · ${number(data.alias_count)} 处代号`;
      $("reader-reveal").disabled=data.alias_count===0;
      $("reader-message").textContent=data.alias_count?"可临时还原当前记录中的已知代号。内容不会发送到 ITX 或云端 LLM。":"这条记录没有可还原的代号。内容不会发送到模型。";
      document.querySelectorAll(".reader-record").forEach(el=>el.classList.remove("selected"));button.classList.add("selected");
    } catch(error){if(current===generation&&error.name!=="AbortError")$("reader-message").textContent=problem(error);}
  }
  async function reveal(){
    if(!selected||!selectedRef||document.hidden||!document.hasFocus())return;
    conceal();const current=generation;pending=new AbortController();
    $("reader-reveal").disabled=true;$("reader-message").textContent="正在本机解码…";
    try {
      const data=await api("reader/reveal",{method:"POST",body:{token:selected.reveal_token},signal:pending.signal});
      if(current!==generation||document.hidden||!document.hasFocus()||state.page!=="reader")return;
      pending=null;
      if(typeof data.body!=="string"||data.visible_seconds!==30)throw new Error(messages.reader_unavailable);
      // Keep decoded text in the visible node only, never in saved state or storage.
      $("reader-body").textContent=data.body;data.body="";
      $("reader-reveal").hidden=true;$("reader-hide").hidden=false;
      $("reader-state").className="badge warning";
      $("reader-message").textContent=`已在本机还原 ${number(data.restored)} 处；${number(data.unresolved)} 处缺少映射。密码和密钥保持隐藏。`;
      deadline=performance.now()+30_000;
      const tick=()=>{const seconds=Math.ceil((deadline-performance.now())/1000);if(seconds<=0){conceal();return;}$("reader-state").textContent=`真实信息 · ${seconds} 秒后隐藏`;};
      tick();timer=setInterval(tick,250);
    } catch(error){if(current===generation&&error.name!=="AbortError"){$("reader-message").textContent=problem(error);$("reader-reveal").disabled=false;}}
  }
  $("reader-reveal").addEventListener("click",reveal);
  $("reader-hide").addEventListener("click",()=>conceal());
  $("reader-kind").addEventListener("change",()=>{offset=0;loadCatalog();});
  $("reader-previous").addEventListener("click",()=>{offset=Math.max(0,offset-20);loadCatalog();});
  $("reader-next").addEventListener("click",()=>{offset+=20;loadCatalog();});
  window.addEventListener("blur",()=>conceal());
  document.addEventListener("visibilitychange",()=>{if(document.hidden)conceal();});
  window.addEventListener("pagehide",leave);
  window.addEventListener("pageshow",event=>{if(event.persisted)leave();});
  window.addEventListener("beforeprint",()=>conceal());
  globalThis.privacyReader={enter:loadCatalog,refresh:loadCatalog,leave};
})();
