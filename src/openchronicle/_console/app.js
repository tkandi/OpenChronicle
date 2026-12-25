"use strict";
const $ = id => document.getElementById(id);
const sourceNames = {capture:"采集",llm_input:"LLM 输入",llm_output:"LLM 返回",mcp:"MCP 输出",cli:"命令行",test:"自检",reader:"本机阅读",other:"其他"};
const stageNames = {timeline:"时间线",reducer:"会话摘要",classifier:"长期记忆分类",compact:"记忆整理",prefilter:"规则初筛",storage:"保存前检查",list_memories:"记忆目录",read_memory:"读取记忆",search:"搜索记忆",recent_activity:"近期活动",get_schema:"记忆结构",read_recent_capture:"读取采集",search_captures:"搜索采集",current_context:"当前上下文",local_view:"本机查看",other:"通用检查"};
const labelNames = {private_person:"姓名",private_email:"邮箱",private_phone:"电话",private_address:"地址",account_number:"账号／证件",private_url:"私人链接",private_date:"私人日期",secret:"凭据"};
const resultNames = {ok:"已完成",detector_busy:"模型繁忙",inspection_timeout:"检查超时",detector_unavailable:"服务不可用",invalid_response:"响应异常",payload_too_large:"内容过长",unsupported_payload:"格式未支持",image_not_inspected:"图片未检查",vault_unavailable:"本机存储异常",invalid_configuration:"配置异常",policy_blocked:"按规则拦截",inspection_failed:"检查受阻",scope_unavailable:"归属策略不可用",scope_changed:"归属策略已更新"};
const actionNames = {worker_start:"启动模型",worker_stop:"暂停模型",worker_restart:"重新加载模型",retry_once:"重试待处理任务",capture_pause:"暂停采集",capture_resume:"恢复采集"};
const errors = {login_required:"请从应用重新打开控制台。",grant_expired:"打开链接已过期或已使用，请从应用重新打开。",operation_in_progress:"上一项管理操作仍在进行，请稍后再试。",management_not_configured:"尚未配置 ITX 管理连接",management_credentials_unavailable:"管理凭据暂不可用",management_unavailable:"暂时无法连接 ITX 管理服务",statistics_unavailable:"本机统计暂不可用",console_unavailable:"控制台暂不可用",operation_failed:"操作未完成，请查看服务状态后重试。"};
const state = {csrf:"",hours:24,page:"overview",offset:0,total:0,rows:[],localBusy:false,remoteBusy:false,opsBusy:false,loggedIn:false,remote:null,pipeline:null};
const nf = new Intl.NumberFormat("zh-CN");
const number = value => typeof value === "number" && Number.isFinite(value) ? nf.format(Math.round(value)) : "—";
const duration = value => typeof value !== "number" ? "—" : value<1000 ? `${Math.round(value)} ms` : `${(value/1000).toFixed(1)} s`;
const clock = value => value ? new Date(value*1000).toLocaleTimeString("zh-CN",{hour12:false}) : "—";
const dateTime = value => value ? new Date(value*1000).toLocaleString("zh-CN",{hour12:false}) : "—";
const mib = value => typeof value === "number" ? `${(value/1024).toFixed(1)} GiB` : "—";
const percent = value => typeof value === "number" && Number.isFinite(value) ? `${Math.round(value)}%` : "—";
function node(tag,text,cls){const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;return el;}
function empty(target,text){target.replaceChildren(node("div",text,"empty"));}
function notice(text){$("notice").hidden=!text;$("notice").textContent=text;}
function showLogin(message=""){globalThis.privacyReader?.leave();globalThis.privacyScope?.leave();state.loggedIn=false;$("console").hidden=true;$("login").hidden=false;$("login-error").textContent=message;$("connection").className="status";$("connection").lastChild.textContent=" 等待本机登录";}
function showConsole(){state.loggedIn=true;$("console").hidden=false;$("login").hidden=true;}
async function api(path,{method="GET",body,signal}={}){
  const headers={};if(body!==undefined)headers["Content-Type"]="application/json";if(method!=="GET"&&state.csrf)headers["X-OC-CSRF"]=state.csrf;
  const response=await fetch(`/privacy/api/${path}`,{method,headers,body:body===undefined?undefined:JSON.stringify(body),credentials:"same-origin",cache:"no-store",signal});
  const data=await response.json().catch(()=>({error:"console_unavailable"}));
  if(response.status===401&&path!=="login")showLogin(errors.login_required);
  if(!response.ok){const error=new Error(errors[data.error]||"暂时无法完成请求，请稍后重试。");error.code=data.error;throw error;}
  return data;
}
function badge(result){const good=result==="ok";const warning=["detector_busy","inspection_timeout","detector_unavailable"].includes(result);return node("span",resultNames[result]||"检查受阻",`badge ${good?"good":warning?"warning":"bad"}`);}
function page(name){globalThis.privacyReader?.leave();globalThis.privacyScope?.leave();state.page=name;$("period").hidden=["reader","scope"].includes(name);document.querySelectorAll(".page").forEach(el=>el.hidden=el.id!==name);document.querySelectorAll(".nav-item").forEach(el=>{el.classList.toggle("active",el.dataset.page===name);el.setAttribute("aria-current",el.dataset.page===name?"page":"false");});$("page-title").textContent={overview:"隐私运行总览",requests:"数据请求记录",reader:"本机阅读",scope:"保护范围",service:"ITX 服务管理"}[name];if(name==="requests")loadRequests();if(name==="service")loadOperations();if(name==="reader")globalThis.privacyReader?.enter();if(name==="scope")globalThis.privacyScope?.enter();}
function svgElement(tag,attrs={}){const el=document.createElementNS("http://www.w3.org/2000/svg",tag);for(const[k,v]of Object.entries(attrs))el.setAttribute(k,String(v));return el;}
function chart(stats){
  const target=$("chart");const buckets=stats.buckets||[];$("chart-labels").replaceChildren();
  if(!buckets.length){empty(target,"请求产生后，这里会显示真实处理趋势");return;}
  const step=state.hours===1?60:state.hours===24?3600:21600;
  const end=Math.floor(Date.now()/1000/step)*step;const start=end-(state.hours===1?59:state.hours===24?23:27)*step;
  const lookup=new Map(buckets.map(b=>[b.time,b]));const points=[];for(let t=start;t<=end;t+=step)points.push(lookup.get(t)||{time:t,ok:0,blocked:0});
  const max=Math.max(1,...points.map(b=>Math.max(b.ok,b.blocked)));const w=650,h=218,left=25,top=12,bottom=20;
  const svg=svgElement("svg",{viewBox:`0 0 ${w} ${h}`,role:"img","aria-label":"按时段显示已完成及受阻检查数量"});
  for(let i=0;i<4;i++){const y=top+(h-top-bottom)*i/3;svg.append(svgElement("line",{x1:left,y1:y,x2:w,y2:y,class:"grid"}));const text=svgElement("text",{x:0,y:y+3,class:"axis-text"});text.textContent=Math.round(max*(1-i/3));svg.append(text);}
  const pathFor=key=>points.map((p,i)=>`${i?"L":"M"}${(left+i*(w-left)/(points.length-1)).toFixed(2)},${(h-bottom-p[key]/max*(h-top-bottom)).toFixed(2)}`).join(" ");
  svg.append(svgElement("path",{d:pathFor("ok")+` L${w},${h-bottom} L${left},${h-bottom} Z`,class:"area"}));
  svg.append(svgElement("path",{d:pathFor("ok"),class:"ok-line"}));svg.append(svgElement("path",{d:pathFor("blocked"),class:"bad-line"}));target.replaceChildren(svg);
  for(const index of [0,Math.floor(points.length/3),Math.floor(points.length*2/3),points.length-1]){const d=new Date(points[index].time*1000);$("chart-labels").append(node("span",state.hours===168?d.toLocaleDateString("zh-CN",{month:"numeric",day:"numeric"}):d.toLocaleTimeString("zh-CN",{hour:"2-digit",minute:"2-digit",hour12:false})));}
}
function labelBars(labels){const target=$("labels");const values=Object.entries(labels||{}).filter(([k,v])=>labelNames[k]&&v>0).sort((a,b)=>b[1]-a[1]);if(!values.length){empty(target,"尚无命中片段记录");return;}const max=Math.max(...values.map(v=>v[1]));target.replaceChildren();for(const[k,v]of values){const row=node("div",undefined,"label-row");row.append(node("span",labelNames[k]));const bar=node("progress");bar.max=max;bar.value=v;row.append(bar,node("b",number(v)));target.append(row);}}
function renderPipelineHealth(p){
  const h=p.health||{},q=p.capture_queue||{},age=Date.now()/1000-h.time;
  const disabled=p.content_privacy_enabled===false;
  const validAlert=a=>a&&["privacy_unavailable","queue_expiring","queue_capacity","records_lost"].includes(a.code)&&typeof a.message==="string"&&a.message.trim();
  const fresh=Number.isFinite(h.time)&&h.time>0&&age>=0&&age<180&&["ready","blocked"].includes(h.state)
    &&(h.pending_count===undefined||(Number.isSafeInteger(h.pending_count)&&h.pending_count>=0))
    &&(h.alerts===undefined||(Array.isArray(h.alerts)&&h.alerts.every(validAlert)));
  const badge=$("pipeline-health");
  badge.textContent=disabled?"隐私检查已关闭":!fresh?"流水线状态待刷新":h.state==="blocked"?"隐私检查暂不可用，采集正在加密排队":q.count?"隐私检查已连接，正在处理积压":"隐私检查已连接";
  badge.className=disabled||!fresh?"badge":`badge ${h.state==="ready"&&!q.count?"good":"warning"}`;
}
function renderSummary(data){
  const s=data.statistics||{};const p=data.pipeline||{};state.pipeline=p;
  if(data.csrf)state.csrf=data.csrf;
  if(s.available){$("stat-requests").textContent=number(s.requests);$("stat-rule-checks").textContent=`本机规则检查 ${number(s.rule_checks)} 次`;$("stat-blocked").textContent=number(s.blocked);$("stat-p95").textContent=duration(s.p95_ms);$("stat-p50").textContent=`成功请求 P50 ${duration(s.p50_ms)}`;$("stat-chars").textContent=s.characters>=10000?`${(s.characters/10000).toFixed(1)} 万`:number(s.characters);$("stat-cache").textContent=`缓存命中 ${number(s.cache_hits)} 次`;chart(s);labelBars(s.labels);}
  else notice("请求统计暂不可用；检测保护仍按当前配置运行。");
  const q=p.capture_queue||{};$("queue-count").textContent=q.unavailable?"—":number(q.count);$("queue-size").textContent=q.unavailable?"历史队列状态暂不可用":`加密队列 ${q.bytes<1048576?`${((q.bytes||0)/1024).toFixed(1)} KiB`:`${((q.bytes||0)/1048576).toFixed(1)} MiB`}`;$("summary-count").textContent=number(p.summaries_pending);$("classifier-count").textContent=number(p.classifications_pending);
  $("capture-state").textContent=p.capture_paused?"采集已暂停":"采集已开启";$("capture-state").className=`badge ${p.capture_paused?"warning":"good"}`;$("capture-toggle").textContent=p.capture_paused?"恢复采集":"暂停采集";$("capture-toggle").dataset.action=p.capture_paused?"capture_resume":"capture_pause";
  const retention=`保留 ${number(q.retention_hours??24)} 小时`;
  $("queue-note").textContent=q.unavailable?retention+" · 历史队列状态暂不可用":retention+` · 最早记录 ${dateTime(q.oldest)} · 下次过期 ${dateTime(q.next_expiry)} · 6 小时内到期 ${number(q.expiring_within_6h)} 条 · 累计过期 ${number(q.expired)} 条 · 容量淘汰 ${number(q.evicted)} 条`;
  renderPipelineHealth(p);
  $("pipeline-freshness").textContent=`最新采集 ${p.capture_latest||"—"} · 时间线 ${p.timeline_latest||"—"} · 记忆写入 ${p.memory_latest||"—"}`;
  const lossLines=(q.loss_ranges||[]).map(r=>`${dateTime(r.start)} 至 ${dateTime(r.end)}：区间内记录丢失 ${number(r.count)} 条`);
  if(q.unlocated_losses)lossLines.push(`另有 ${number(q.unlocated_losses)} 条历史丢失未记录精确区间。`);
  if(q.historical_loss_window)lossLines.push(`曾发生丢失的服务中断范围：${dateTime(q.historical_loss_window.start)} 至 ${dateTime(q.historical_loss_window.end)}，缺口在此范围内的精确位置未知`);
  $("loss-ranges").textContent=q.unavailable?"历史缺口暂不可用":lossLines.length?`${lossLines.join("；")}。缺失记录不能作为没有活动的依据。`:"尚无已记录的采集缺口。";
  $("updated").textContent=`更新于 ${clock(data.time)} · 统计自 ${dateTime(s.since)}`;$("connection").className="status ready";$("connection").lastChild.textContent=" 本机已连接";
}
function detailPairs(target,pairs){target.replaceChildren();for(const[label,value]of pairs)target.append(node("dt",label),node("dd",value??"—"));}
function renderService(data){
  state.remote=data;const worker=data.worker||{},host=data.host||{},sup=data.supervisor||{},gpu=host.gpu||{};
  const status=worker.state||"unavailable";const names={ready:"模型就绪",starting:"加载中",stopping:"正在暂停",stopped:"已暂停",retrying:"等待重启",unavailable:"不可用"};$("node-state").textContent=names[status]||"不可用";$("node-state").className=`badge ${status==="ready"?"good":status==="stopped"?"neutral":"warning"}`;
  $("node-subtitle").textContent="Privacy Filter · 私有连接";$("node-gpu").textContent=gpu.name||"GPU 信息暂不可用";$("node-version").textContent=`模型版本 ${(worker.revision||"").slice(0,12)||"—"}`;$("gpu-memory").textContent=`${mib(gpu.memory_used_mib)} / ${mib(gpu.memory_total_mib)}`;$("gpu-bar").value=gpu.memory_total_mib?Math.min(100,gpu.memory_used_mib/gpu.memory_total_mib*100):0;
  $("node-cpu").textContent=percent(host.cpu_percent);$("node-ram").textContent=`${mib(host.memory_used_mib)} / ${mib(host.memory_total_mib)}`;$("node-temperature").textContent=typeof gpu.temperature_c==="number"?`${gpu.temperature_c}°C`:"—";
  $("service-description").textContent=status==="stopped"?"模型已暂停。新的采集在 Mac 加密排队，启动后继续检查。":status==="starting"?"正在加载模型和检查就绪状态，期间保持外发保护。":status==="ready"?"模型已就绪，监督进程持续检查状态并在异常退出后恢复。":"正在等待模型恢复，未检查内容继续保留在加密队列。";
  const metrics=worker.metrics||{};
  detailPairs($("service-details"),[["模型",worker.model||"openai/privacy-filter"],["运行设备",worker.device||"cuda"],["模型状态",names[status]||status],["期望状态",sup.desired_running?"运行":"暂停"],["监督进程",sup.state==="running"?"运行中":"—"],["已运行",typeof sup.uptime_seconds==="number"?`${Math.floor(sup.uptime_seconds/3600)} 小时 ${Math.floor(sup.uptime_seconds%3600/60)} 分钟`:"—"],["自动恢复次数",number(sup.restarts)],["本次模型请求",number(metrics.requests)],["缓存命中",number(metrics.cache_hits)],["繁忙 / 超时",`${number(metrics.busy)} / ${number(metrics.timeouts)}`],["模型修订",worker.revision||"—"]]);
}
function requestDetail(row){const labels=Object.entries(row.labels||{}).map(([k,v])=>`${labelNames[k]||k} × ${v}`).join("、")||"无";detailPairs($("request-detail"),[["请求编号",row.id],["关联检查",row.trace_id],["时间",dateTime(row.started)],["来源",`${sourceNames[row.source]||"其他"} / ${stageNames[row.stage]||"通用检查"}`],["检查位置",row.component==="rules"?"Mac 规则":"ITX 模型"],["字符数",number(row.chars)],["总耗时",duration(row.duration_ms)],["服务端耗时",duration(row.server_ms)],["缓存",row.cache_hit===1?"命中":row.cache_hit===0?"未命中":"未提供"],["结果",resultNames[row.result]||"检查受阻"],["命中类别",labels]]);$("detail-dialog").showModal();}
function renderRecent(rows){const target=$("recent");if(!rows.length){empty(target,"尚无请求，继续使用 OpenChronicle 后会自动记录");return;}target.replaceChildren();for(const row of rows.slice(0,5)){const el=node("div",undefined,"recent-row");const left=node("div");left.append(node("strong",`${sourceNames[row.source]||"其他"} · ${stageNames[row.stage]||"通用检查"}`),node("small",`${row.component==="rules"?"Mac 规则":"ITX 模型"} · ${number(row.chars)} 字符`));const right=node("div");right.append(badge(row.result),node("time",`${clock(row.started)} · ${duration(row.duration_ms)}`));el.append(left,right);target.append(el);}}
function renderRows(data){state.total=data.total||0;state.rows=data.items||[];$("request-total").textContent=`${number(data.total)} 条记录`;const target=$("request-rows");target.replaceChildren();if(!state.rows.length){const tr=node("tr"),td=node("td","当前筛选条件下暂无记录","empty");td.colSpan=8;tr.append(td);target.append(tr);}for(const row of state.rows){const tr=node("tr");const at=node("td",clock(row.started));at.append(node("small",new Date(row.started*1000).toLocaleDateString("zh-CN")));const source=node("td",sourceNames[row.source]||"其他");source.append(node("small",stageNames[row.stage]||"通用检查"));const result=node("td");result.append(badge(row.result));const labels=Object.keys(row.labels||{}).map(k=>labelNames[k]||k).join("、");const details=node("td"),button=node("button","详情","text-button");button.addEventListener("click",()=>requestDetail(row));details.append(button);tr.append(at,source,node("td",row.component==="rules"?"Mac 规则":"ITX 模型"),node("td",number(row.chars),"numeric"),result,node("td",duration(row.duration_ms),"numeric"),node("td",labels||"—"),details);target.append(tr);}$("page-number").textContent=`第 ${Math.floor(state.offset/50)+1} / ${Math.max(1,Math.ceil(state.total/50))} 页`;$("previous").disabled=state.offset===0;$("next").disabled=state.offset+50>=state.total;}
async function loadRequests(){if(!state.loggedIn)return;try{const query=new URLSearchParams({hours:state.hours,source:$("source-filter").value,result:$("result-filter").value,offset:state.offset,limit:50});renderRows(await api(`requests?${query}`));}catch(error){notice(error.message);}}
async function loadLocal(){if(state.localBusy)return;state.localBusy=true;try{const data=await api(`summary?hours=${state.hours}`);showConsole();renderSummary(data);const recent=await api(`requests?hours=${state.hours}&limit=5`);renderRecent(recent.items||[]);if(state.page==="requests")await loadRequests();}catch(error){if(error.code!=="login_required"){notice(error.message);$("connection").className="status";$("connection").lastChild.textContent=" 正在重新连接";}}finally{state.localBusy=false;}}
async function loadService(){if(!state.loggedIn||state.remoteBusy)return;state.remoteBusy=true;try{renderService(await api("service"));}catch(error){$("node-state").textContent="暂不可达";$("node-state").className="badge warning";$("node-subtitle").textContent=error.message;$("service-description").textContent=error.message;}finally{state.remoteBusy=false;}}
async function loadOperations(){if(!state.loggedIn||state.opsBusy)return;state.opsBusy=true;try{const data=await api("operations");const target=$("operations");if(!data.items.length){empty(target,"尚无管理操作");return;}target.replaceChildren();for(const op of data.items){const el=node("div",undefined,"recent-row"),left=node("div"),right=node("div");left.append(node("strong",actionNames[op.action]||"管理操作"),node("small",dateTime(op.created)));const labels={running:"执行中",complete:"已执行",failed:"未完成",interrupted:"后台已重启"};right.append(node("span",labels[op.state]||op.state,`badge ${op.state==="complete"?"good":op.state==="running"?"neutral":"warning"}`));el.append(left,right);target.append(el);}}catch{}finally{state.opsBusy=false;}}
async function execute(name){notice("");const id=crypto.randomUUID().replaceAll("-","");try{await api("actions",{method:"POST",body:{action:name,id}});notice(`${actionNames[name]}已提交，状态将自动更新。`);loadOperations();setTimeout(()=>{loadLocal();loadService();loadOperations();},1200);}catch(error){notice(error.message);}}
let confirmation=null;
function action(name){if(name==="worker_stop"){confirmation=name;$("confirm-title").textContent="暂停 ITX 模型？";$("confirm-description").textContent="暂停推理会释放模型占用的显存。新采集将在 Mac 加密排队，超过保留上限的记录会过期；再次启动后恢复处理。";$("confirm-action").textContent="暂停模型";$("confirm-dialog").showModal();}else execute(name);}
document.querySelectorAll("[data-page]").forEach(el=>el.addEventListener("click",()=>page(el.dataset.page)));
document.querySelectorAll("[data-nav]").forEach(el=>el.addEventListener("click",()=>page(el.dataset.nav)));
document.querySelectorAll("[data-action]").forEach(el=>el.addEventListener("click",()=>action(el.dataset.action)));
$("confirm-action").addEventListener("click",()=>{$("confirm-dialog").close();if(confirmation)execute(confirmation);confirmation=null;});$("cancel-action").addEventListener("click",()=>{$("confirm-dialog").close();confirmation=null;});$("close-detail").addEventListener("click",()=>$("detail-dialog").close());
$("period").addEventListener("change",()=>{state.hours=Number($("period").value);state.offset=0;loadLocal();});$("source-filter").addEventListener("change",()=>{state.offset=0;loadRequests();});$("result-filter").addEventListener("change",()=>{state.offset=0;loadRequests();});$("previous").addEventListener("click",()=>{state.offset=Math.max(0,state.offset-50);loadRequests();});$("next").addEventListener("click",()=>{state.offset+=50;loadRequests();});$("refresh").addEventListener("click",()=>{loadLocal();loadService();loadOperations();if(state.page==="reader")globalThis.privacyReader?.refresh();if(state.page==="scope")globalThis.privacyScope?.refresh();});
(async()=>{const grant=new URLSearchParams(location.hash.slice(1)).get("grant");if(location.hash)history.replaceState(null,"",location.pathname+location.search);if(grant){try{const data=await api("login",{method:"POST",body:{grant}});state.csrf=data.csrf;showConsole();}catch(error){showLogin(error.message);return;}}await loadLocal();if(state.loggedIn){loadService();loadOperations();const view=new URLSearchParams(location.search).get("view");if(["overview","requests","reader","scope","service"].includes(view))page(view);}})();
function refreshHealth(){
  if(!state.loggedIn||document.hidden)return;
  if(state.pipeline)renderPipelineHealth(state.pipeline);
  loadLocal();
}
setInterval(()=>{if(state.loggedIn&&!document.hidden){refreshHealth();loadService();if(state.page==="service")loadOperations();}},5000);
document.addEventListener("visibilitychange", refreshHealth);
