const $=s=>document.querySelector(s);
let TAB='status';
const TITLES={status:'状态',backend:'框架管理',runlog:'运行日志',models:'模型管理',sandbox:'沙盒试聊',groups:'群消息',gadmin:'群管理',private:'私聊消息',voice:'语音消息',persona:'人设与风格',style:'人设与风格',memory:'记忆',stickers:'表情包',devctrl:'设备操控',mcp:'MCP 服务',zcode:'ZCode 联动',plugins:'插件',settings:'设置',about:'关于'};
// 人设与风格合并页的子tab（persona=人设 / style=风格卡；数据与功能不变）
var __PS_TAB='persona';
function __psTabBar(){return '<div style="display:flex;gap:8px;margin-bottom:10px">'
 +'<button class="act'+(__PS_TAB==='persona'?'':' ghost')+'" style="margin:0" onclick="__PS_TAB=\'persona\';load()">人设</button>'
 +'<button class="act'+(__PS_TAB==='style'?'':' ghost')+'" style="margin:0" onclick="__PS_TAB=\'style\';load()">风格卡</button>'
 +'<span class="k" style="font-size:12px;align-self:center">（两页功能不变，数据共存放于人设合集）</span></div>'}
function esc(s){return String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;')}
function head(sub){return '<h2>'+TITLES[TAB]+'</h2>'+(sub?'<div class="sub">'+sub+'</div>':'')}
function goTab(t){const b=document.querySelector('#nav button[data-t="'+t+'"]');if(b)b.click()}
function skeleton(){$('#view').innerHTML='<h2>'+TITLES[TAB]+'</h2><div class="card" style="color:var(--dim);padding:26px 20px">加载中…</div>'}
function toast(m,ok=true,ms=2600){const t=$('#toast');t.textContent=m;t.style.display='block';t.style.borderColor=ok?'var(--ok)':'var(--err)';setTimeout(()=>t.style.display='none',ms)}
/* ---- 自制弹窗：dlgConfirm/dlgPrompt 返回 Promise（取消=false/null，ESC/点遮罩=取消） ---- */
function _dlgBuild(title,body,withInput,okText,danger){
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" aria-modal="true"><h3></h3><div class="dlg-body"></div>'
  +(withInput?'<input>':'')
  +'<div class="dlg-btns"><button class="act ghost">取消</button>'
  +'<button class="act'+(danger?' dlg-danger':'')+'">'+(okText||'确定')+'</button></div></div>';
 m.querySelector('h3').textContent=title||'';
 m.querySelector('.dlg-body').innerHTML=body||'';
 document.body.appendChild(m);return m}
function _dlgWire(m,onOk,onCancel){
 const cancel=m.querySelector('.dlg-btns .ghost'),ok=m.querySelector('.dlg-btns .act:not(.ghost)');
 const close=()=>m.remove();
 cancel.onclick=()=>{close();onCancel()};
 ok.onclick=()=>{close();onOk()};
 m.onkeydown=e=>{if(e.key==='Escape'){close();onCancel()}};
 m.onclick=e=>{if(e.target===m){close();onCancel()}};
 ok.focus()}
function dlgConfirm(o){return new Promise(res=>{const m=_dlgBuild(o.title,o.body,false,o.okText,o.danger);_dlgWire(m,()=>res(true),()=>res(false))})}
function dlgPrompt(o){return new Promise(res=>{
 const m=_dlgBuild(o.title,o.body,true,o.okText,false);
 const inp=m.querySelector('input');inp.placeholder=o.placeholder||'';if(o.value!=null)inp.value=o.value;
 const okBtn=m.querySelector('.dlg-btns .act:not(.ghost)');
 _dlgWire(m,()=>res(inp.value.trim()),()=>res(null));
 inp.onkeydown=e=>{if(e.key==='Enter'){m.remove();res(inp.value.trim())}};
 setTimeout(()=>{inp.focus();if(o.value)inp.select()},30)})}
function dlgText(o){return new Promise(res=>{
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" aria-modal="true"><h3></h3><div class="dlg-body"></div>'
  +'<textarea rows="4" style="width:100%;margin-top:12px;resize:vertical"></textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">'+(o.okText||'保存')+'</button></div></div>';
 m.querySelector('h3').textContent=o.title||'';
 m.querySelector('.dlg-body').textContent=o.body||'';
 const ta=m.querySelector('textarea');if(o.value!=null)ta.value=o.value;
 ta.maxLength=o.maxlen||300;
 document.body.appendChild(m);
 _dlgWire(m,()=>res(ta.value.trim()),()=>res(null));
 setTimeout(()=>{ta.focus()},30)})}
const UI_TOKEN=(function(){ // 服务端注入（?tk= 有效时）；否则回退 localStorage（手动解锁）
 try{if('__UITOKEN__'.length>20)return '__UITOKEN__'}catch(e){}
 return localStorage.getItem('zbtk')||''})();
function uiShowUnlock(){
 document.body.innerHTML='<div style="display:flex;align-items:center;justify-content:center;height:100vh"><div class="card" style="max-width:420px"><h3>控制台已锁定</h3><div class="k" style="margin-top:8px">如果你是用<b>桌面程序</b>打开的：这是显示异常，点下面按钮粘贴令牌即可解锁（会记住），也可以直接关闭窗口重新打开程序（会自动解锁）。<br><br>如果是从浏览器打开的：需要访问令牌，文件位置 <span class="mono">C:\\Users\\你的用户名\\.zcode-qq-bot\\ui_token</span>（用记事本打开，整行复制粘贴到下面）。</div><div style="margin-top:10px"><button class="act" onclick="uiUnlockWith(prompt(\'粘贴令牌（整行复制即可，末尾换行没关系；桌面程序也可点取消后重开程序）：\',\'\'))">粘贴令牌解锁</button></div></div></div></div>';}
async function api(p,opts){
 if(!UI_TOKEN){uiShowUnlock();throw new Error('locked')}
 opts=opts||{};opts.headers=Object.assign({},opts.headers||{},{'X-UI-Token':UI_TOKEN});
 const r=await fetch(p,opts);return r.json()}
/* ---- 开屏预热 + 页面错误上报 ----
   _PW：开屏动画期间真加载的数据（url→json），首个消费者取走即删——
   进应用后对应页面不再重复请求（本地插件列表/语音元信息这类原本每次
   进页都要等的数据）。页面 JS 崩溃/闪屏卡住会 POST /api/client-error
   落到服务日志，卡加载类问题不再靠猜。 */
window._PW={};
function pwTake(url){const v=window._PW[url];if(v!==undefined)delete window._PW[url];return v}
async function pwApi(url,fb){
 const hit=pwTake(url);
 if(hit!==undefined&&hit!==null)return hit;
 try{return await api(url)}catch(e){return fb}}
function clErr(kind,detail){
 try{
  const t=UI_TOKEN||localStorage.getItem('zbtk')||new URLSearchParams(location.search).get('tk')||'';
  fetch('/api/client-error',{method:'POST',headers:{'Content-Type':'application/json','X-UI-Token':t},
   body:JSON.stringify({kind:String(kind||'?'),detail:String(detail||'').slice(0,500)})}).catch(()=>{});
 }catch(e){}}
window.addEventListener('error',function(ev){
 clErr('js_error',(ev.message||'')+' @'+((ev.filename||'').split('/').pop()||'')+':'+(ev.lineno||0));
});
async function uiUnlockWith(t){ // 桌面窗口兜底：带令牌重载并记住
 if(!t)return;
 localStorage.setItem('zbtk',t);location.href='/?tk='+encodeURIComponent(t)}
/* ---- 统一保存交互 ----
   规则：开关/选项/模式卡/列表增删 = 点击即保存即生效；
   输入框 = 改完（回车/失焦）自动保存；长文本 = 点所在卡片的「保存」按钮，仅保存该卡片。 */
async function saveKV(p,body,okMsg){try{const r=await api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 if(r.ok===false){toast('保存失败: '+(r.error||''),false);return r}
 toast(okMsg||'已保存（已生效）');return r}catch(e){toast('保存失败：网络错误',false);return{ok:false}}}
function saveKVLoad(p,body,okMsg){saveKV(p,body,okMsg).then(r=>{if(r.ok!==false)load()})}
/* 取图限频的保存入口（MS1-8）：上限在渲染期从 GET 回包烙进参数；回包缺上限字段
   （代理改写回包、页面比后端新）时这里收到 null——直接返回，不发任何保存请求
   （POST 对 0 是照收的「不限」，缺上限时照常保存会把上限存成不限）。 */
function ifNumSave(key,cap,msg,v){if(cap==null)return;saveKVLoad('/api/reply-config',{[key]:Math.max(0,Math.min(cap,parseInt(v)||0))},msg)}
function saveHint(text){return '<div class="hint-save">'+esc(text)+'</div>'}
const _SAVE_HINT='本页设置均为即时生效：开关/选项点击即保存；输入框改完按回车或点别处自动保存；带「保存」按钮的卡片只保存该卡片内容。';
function dirtyOn(el,btnId){el.classList.add('dirty');const b=document.getElementById(btnId);if(b)b.disabled=false}
function dirtyOff(btnId){const b=document.getElementById(btnId);if(b)b.disabled=true;document.querySelectorAll('textarea.dirty,input.dirty').forEach(x=>x.classList.remove('dirty'))}
async function dirtyGuard(){const d=document.querySelector('textarea.dirty,input.dirty');if(!d)return true;
 return await dlgConfirm({title:'有未保存的修改',body:'当前有未保存的修改（蓝色边框标记），离开将丢失。确定离开？',okText:'放弃修改',danger:true})}
async function load(){try{if(TAB==='status')await vStatus();else if(TAB==='backend')await vBackend();else if(TAB==='runlog')await vRunlog();else if(TAB==='models')await vModels();else if(TAB==='sandbox')await vSandbox();else if(TAB==='groups')await vGroups();else if(TAB==='gadmin')await vGroupAdmin();else if(TAB==='private')await vPrivate();else if(TAB==='voice')await vVoice();else if(TAB==='persona')await vPersonas();else if(TAB==='style'){__PS_TAB='style';TAB='persona';await vPersonas();}else if(TAB==='memory')await vMemory();else if(TAB==='stickers')await vStickers();else if(TAB==='devctrl')await vDevCtrl();else if(TAB==='mcp')await vMcp();else if(TAB==='zcode')await vZcode();else if(TAB==='plugins')await vPlugins();else if(TAB==='settings'){await vSettings();cacheReload();}else if(TAB==='about')await vAbout();}catch(e){$('#view').innerHTML='<div class="card">加载失败: '+esc(e)+'</div>'}}
document.querySelectorAll('#nav button').forEach(b=>b.onclick=async()=>{if(!await dirtyGuard())return;document.querySelectorAll('#nav button').forEach(x=>x.classList.remove('on'));b.classList.add('on');TAB=b.dataset.t;if(TAB!=='runlog'&&_runlogTimer){clearInterval(_runlogTimer);_runlogTimer=null}if(TAB!=='devctrl'&&_devCodeTimer){clearInterval(_devCodeTimer);_devCodeTimer=null}if(TAB!=='status'&&_ncTokTimer){clearInterval(_ncTokTimer);_ncTokTimer=null}if(TAB!=='sandbox'&&_sbTimer){clearInterval(_sbTimer);_sbTimer=null}if(TAB!=='voice'&&typeof _gsvPollTimer!=='undefined'&&_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}skeleton();load()});
const _urlTab=new URLSearchParams(location.search).get('tab');
if(_urlTab&&TITLES[_urlTab]){TAB=_urlTab;document.querySelectorAll('#nav button').forEach(x=>x.classList.toggle('on',x.dataset.t===_urlTab));}
/* 启动闪屏：每次新窗口首播，UI 自愈刷新（reload）不重播。
   动画期间真加载各页数据（_PW 预热，进页即用不再等）+ 底部显示当前步骤；
   任何一步挂死 10 秒强制放行并上报，绝不挡在门口。 */
(function(){
 const s=document.getElementById('splash');if(!s)return;
 if(sessionStorage.getItem('splashed')){s.remove();return}
 sessionStorage.setItem('splashed','1');
 const label=document.getElementById('splash-step');
 const bar=document.querySelector('#splash .bar i');
 if(bar){bar.style.animation='none';bar.style.width='6%'}
 function setBar(p){if(bar)bar.style.width=Math.round(4+p*96)+'%'}
 function step(t){if(label)label.textContent=t}
 let entered=false;
 function enter(){
  if(entered)return;entered=true;
  step('就绪');
  s.classList.add('off');setTimeout(()=>s.remove(),380);
 }
 const t0=Date.now();
 const tasks=[
  ['/api/power/status','正在连接机器人服务…',3000],
  ['/api/plugins','正在加载插件列表…',6000],
  ['/api/voice/meta','正在准备语音设置…',6000],
  ['/api/plugins/market','正在预热插件市场…',5000],
 ];
 function withTimeout(p,ms){
  return Promise.race([p,new Promise((_,rej)=>setTimeout(()=>rej(new Error('timeout')),ms))]);
 }
 (async()=>{
  for(let i=0;i<tasks.length;i++){
   const [url,txt,ms]=tasks[i];
   step(txt);
   try{window._PW[url]=await withTimeout(api(url).catch(()=>null),ms)}
   catch(e){window._PW[url]=null}
   setBar((i+1)/tasks.length);
  }
  clErr('splash_ok','预热完成 '+((Date.now()-t0)/1000).toFixed(1)+'s');
  enter();
 })();
 setTimeout(()=>{
  if(!entered){
   clErr('splash_stuck','闪屏 10 秒未完成强制放行');
   enter();
  }
 },10000);
})();
const _sysDark=window.matchMedia('(prefers-color-scheme: dark)');
const _themeIco={auto:'&#9681;',light:'&#9728;',dark:'&#9789;'};
function applyThemePref(pref){
 const t=pref==='auto'?(_sysDark.matches?'dark':'light'):pref;
 document.documentElement.setAttribute('data-theme',t);
 localStorage.setItem('themePref',pref);
 $('#themeico').innerHTML=_themeIco[pref]||_themeIco.auto;
 $('#themetxt').textContent=({auto:'自动',light:'浅色',dark:'深色'})[pref];
}
function cycleTheme(){const cur=localStorage.getItem('themePref')||'auto';const next={auto:'light',light:'dark',dark:'auto'}[cur];applyThemePref(next)}
_sysDark.addEventListener('change',()=>{if((localStorage.getItem('themePref')||'auto')==='auto')applyThemePref('auto')});
const _urlTheme=new URLSearchParams(location.search).get('theme');
applyThemePref((_urlTheme==='dark'||_urlTheme==='light')?_urlTheme:(localStorage.getItem('themePref')||'auto'));
let _bootTimer=null;
function bootCardHtml(b){
 if(!b||(!b.running&&!b.steps.length))return '';
 const rows=(b.steps||[]).slice(-40).map(s=>{
  const t=new Date((s.ts||0)*1000).toTimeString().slice(0,8);
  const dot=s.ok===true?'<span style="color:var(--ok)">✓</span>':(s.ok===false?'<span style="color:var(--err)">✗</span>':'<span style="color:var(--fg-strong)">…</span>');
  const comp=({napcat:'NapCat',daemon:'daemon',agent:'agent',external:'外部协议端'})[s.component]||s.component||'';
  return '<div style="display:flex;gap:8px;padding:3px 0;font-size:12.5px;align-items:baseline">'
   +'<span class="mono" style="flex:none">'+t+'</span><span style="flex:none;width:16px">'+dot+'</span>'
   +'<span style="flex:none;min-width:52px;font-weight:600">'+comp+'</span>'
   +'<span style="color:var(--fg)">'+esc(s.message||'')+'</span></div>';
 }).join('');
 const badge=b.running?'<span class="badge" style="background:var(--tint);color:var(--fg-strong)">进行中</span>'
  :(b.failed?'<span class="badge b-bad">有失败项</span>':'<span class="badge b-ok">已完成</span>');
 // 状态页反映「当前」状态：若此刻组件已全部在线（WS 已连、daemon/agent 运行），
 // 上次启动留下的"登录等待失败"不再亮红——那是已被后续扫码解决的历史过程。
 const allOnlineNow=(typeof window._lastStatus==='object'&&window._lastStatus&&window._lastStatus.wsNow===true&&window._lastStatus.daemonOk===true&&window._lastStatus.agentOk===true);
 const effBadge=(b.failed&&!b.running&&allOnlineNow)
  ?'<span class="badge b-ok">已恢复（当前全部在线）</span>':badge;
 const effFailed=b.failed&&!b.running&&allOnlineNow?false:b.failed;
 return '<div class="card" id="bootcard"><div class="k" style="display:flex;gap:10px;align-items:center;margin-bottom:6px">'
  +'启动任务 '+effBadge+(b.final?'<span class="k"'+(effFailed?' style="color:var(--err)"':'')+'>'+esc(b.final)+'</span>':'')
  +(b.running?'':' <button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="$(\'#bootcard\').remove()">收起</button>')
  +'</div>'+(rows||'<div class="k">等待第一步…</div>')+'</div>';
}
async function refreshBootCard(){
 try{
  const b=await pwApi('/api/power/status',{});
  const el=document.getElementById('bootcard');
  if(el){
   el.outerHTML=bootCardHtml(b);
  }
  if(!b.running){
   if(_bootTimer){clearInterval(_bootTimer);_bootTimer=null}
   if(TAB==='status')load();
  }
 }catch(e){if(_bootTimer){clearInterval(_bootTimer);_bootTimer=null}}
}
function manageBootTimer(b){
 if(b&&b.running){
  if(!_bootTimer)_bootTimer=setInterval(refreshBootCard,2000);
 }else if(_bootTimer){clearInterval(_bootTimer);_bootTimer=null}
}
async function vStatus(){
 const [d,a,b,c,wd,vi,qc,rv,be]=await Promise.all([
  api('/api/daemon-status').catch(()=>({ok:false})),
  api('/api/agent-status').catch(()=>({ok:false})),
  pwApi('/api/power/status',{}).catch(()=>({})),
  api('/api/app-config').catch(()=>({})),
  api('/api/watchdog').catch(()=>({enabled:false})),
  api('/api/app-info').catch(()=>({})),
  api('/api/qq-compat').catch(()=>({level:'ok'})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/backends').catch(()=>({})),
 ]);
 manageBootTimer(b);
 const ws=d.ws_connected, login=d.login||{};
 const BE_NAME=(window._beName||'NapCat');
 // 供启动任务卡判断"当前是否已全部在线"（历史登录等待失败不再亮红）
 window._lastStatus={wsNow:ws===true,daemonOk:d.ok===true,agentOk:(a&&a.ok&&a.ready!==false)||false};
 const booting=!!(b&&b.running);
 const wdEvents=(wd.events||[]).slice(0,5).map(e=>'<div class="k mono" style="margin-top:3px">'+new Date(e.ts*1000).toLocaleTimeString()+' ['+esc(e.kind)+'] '+esc(e.detail)+'</div>').join('');
 const wdOk=wd.enabled&&!(wd.strikes>0);
 const wdCard=wd.enabled?
  '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:6px">NapCat 看门狗 '
  +'<span class="badge '+(wdOk?'b-ok':'b-bad')+'">'+(wdOk?'正常':'告警中 ×'+wd.strikes)+'</span>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">'+(wd.mode==='alert'?'仅告警':'自动恢复')+' · 每 '+(wd.interval||120)+'s</span></div>'
  +(wd.last_check?'<div class="k">最近检查：'+new Date(wd.last_check*1000).toLocaleTimeString()+' · '+(wd.last_result||'正常')+'</div>':'<div class="k">等待首次检查…</div>')
  +(wdEvents?'<div style="margin-top:6px"><div class="k">最近事件：</div>'+wdEvents+'</div>':'')
  +'</div>':'';
 const kl=(await api('/api/keys').catch(()=>({keys:[]}))).keys||[];
 const hasKey=kl.length>0;
 const ck=(ok,t,tip)=>'<div style="display:flex;gap:8px;align-items:flex-start;margin:4px 0">'
  +'<span class="badge '+(ok?'b-ok':'b-bad')+'" style="flex:none;margin-top:1px">'+(ok?'✓':'!')+'</span>'
  +'<span><b>'+t+'</b>'+(tip?'<div class="k">'+tip+'</div>':'')+'</span></div>';
 const qqntOk=!!(c.detected_qqnt||String(c.qqnt_dir||'').trim());
 const upInfo=(vi&&vi.cached_update)||null;
 const upBanner=(upInfo&&upInfo.ok&&upInfo.newer)?
  '<div class="card" style="border:1px solid var(--acc);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-ok">有新版</span><span><b>'+esc(upInfo.latest||'')+'</b>'
  +'<span class="k">（当前 '+esc(upInfo.current||'')+'）</span></span>'
  +'<button class="act ghost" style="margin:0" onclick="goTab(\'about\')">去「关于」页一键更新</button></div>':'';
 const wizard=(!String(c.bot_qq||'').trim()) ? (
  '<div class="card" style="border:1px solid var(--acc)">'
  +'<div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">欢迎使用 ZCode QQ机器人'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">新手引导 · 跟着做 10 分钟跑起来</span></div>'
  +'<div class="k" style="margin-bottom:4px;font-weight:600">第 0 步 · 环境自检（✓=就绪，!=缺什么补什么）</div>'
  +ck(qqntOk,'已安装 QQ（QQNT 桌面版）', qqntOk?'':'去 im.qq.com 下载安装普通版 QQ（不要 TIM/轻量版），装完回到本页刷新')
  +'<div class="k" style="margin-top:6px;padding:6px 10px;border:1px dashed var(--line);border-radius:6px">协议框架说明：机器人靠协议框架收发消息，默认 <b>NapCat</b>（功能最全：识图/表情回应/群公告，但上游已停更，依赖 QQ 版本——本向导走这条路）；若你的 QQ 已更新到 NapCat 不适配的版本，可到「框架管理」页改用 <b>LLOneBot</b>（活跃维护、不依赖 QQ 版本，但识图/表情回应/群公告暂不支持）。框架可随时切换，数据不丢。</div>'
  +ck(!!c.napcat_ok,'QQ 里已装 NapCat Shell（机器人的消息通道）', c.napcat_ok?'':'最简单：「框架管理」页在线下载并安装 NapCat，一键完成（国内自动走镜像）。或自己下 zip（github.com/NapNeko/NapCatQQ/releases）后用「本地 zip 安装」。装完刷新本页')
  +ck(hasKey,'已配置 AI 大脑的 API Key', hasKey?'':'二选一：智谱 open.bigmodel.cn（免费额度、生图/联网/默认推荐）或 DeepSeek platform.deepseek.com（便宜、国产直连）。注册后建一个 Key，稍后在「设置 → API Key」粘贴（供应商选对应家）')
  +ck(!!c.zcode_installed,'（可选）ZCode 已安装', c.zcode_installed?'装了更强：任务收件箱 / MCP 工具 / 进程监控 / 复盘审阅（机器人本体不依赖它，随时可后补）：在 ZCode 里把本项目的 plugins/ 目录添加为插件市场（或等项目公开后直接在市场搜「QQ机器人」一键装），再到「ZCode 联动」页开启':'非必须，机器人所有聊天功能都不需要它。装了可以联动（任务收件箱 / MCP 工具等）：① zcode.ai 下载安装 ZCode；② 把本项目的 plugins/ 目录添加为 ZCode 插件市场来安装本插件（项目公开后可直接在市场搜「QQ机器人」）。装好后回本页刷新')
  +'<div class="k" style="margin:12px 0 4px;font-weight:600">第 1 步 · 告诉机器人它是谁</div>'
  +'<div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">'
  +'<div><div class="k" style="margin-bottom:4px">机器人 QQ 号（建议用小号，扫码登录的就是它）</div><input id="wzbot" style="width:100%" placeholder="如 123456789"></div>'
  +'<div><div class="k" style="margin-bottom:4px">你的 QQ 号（主人：独占画画/操控电脑/遥控等高级功能）</div><input id="wzowner" style="width:100%" placeholder="如 987654321"></div>'
  +'</div>'
  +'<div style="margin-top:10px"><div class="k" style="margin-bottom:4px">QQ 安装目录（留空=自动探测'+(c.detected_qqnt?('，已探测到：'+esc(c.detected_qqnt)):'，探测不到再手填')+'）</div>'
  +'<input id="wzqqnt" style="width:100%" placeholder="留空自动探测"></div>'
  +'<div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><button class="act" onclick="wizardSave()">保存</button>'
  +'<span class="k">保存后，若上面还有「!」项，先按提示补齐，再做第 2 步</span></div>'
  +'<div class="k" style="margin:12px 0 4px;font-weight:600">第 2 步 · 填 API Key（智谱 或 DeepSeek）</div>'
  +'<div class="k">到「设置 → 模型与消耗 → API Key」：粘贴 Key 点添加（智谱 Key 供应商留「智谱」，DeepSeek Key 选「DeepSeek」，模型链已预置两家默认模型）。智谱有免费额度够日常聊天；DeepSeek 便宜量足。也支持 Kimi / OpenAI / Grok / Gemini / Anthropic / 自定义（详见「设置 → 模型与消耗」）。</div>'
  +'<div class="k" style="margin:12px 0 4px;font-weight:600">第 3 步 · 启动并扫码</div>'
  +'<div class="k">回本页点「启动机器人」→ 会自动弹出 NapCat 登录页 → 用<b>机器人那个 QQ 号</b>扫码。登录页若要求填「登录密钥 / Token」：回本页「NapCat 登录密钥」卡片点<b>「打开登录页（免密钥）」</b>直接进（密钥自动从 NapCat 配置读取，也能一键复制）。登录成功后，把机器人拉进群或私聊它，@它说句话试试。第一条回复到了，就全部完成了🎉</div>'
  +'<div class="k" style="margin-top:10px;border-top:1px solid var(--line);padding-top:8px">常见卡点：①登录页没弹出→看本页启动日志；②登录页要密钥→用「打开登录页（免密钥）」；③扫码后 WebUI 又要求登录→NapCat 换新密钥了，回「NapCat 登录密钥」卡片点「刷新」；④机器人不回→确认群里没被「暂停回应」、Key 有效。更多说明见 README（github.com/Pigeon2333/zcode-qq-bot）</div></div>'
  ) : '';
 const keyWarn=(String(c.bot_qq||'').trim()&&!hasKey)?
  '<div class="card" style="border:1px solid var(--warn)"><b>还差最后一步：AI 大脑还没有 API Key</b>'
  +'<div class="k" style="margin-top:4px">机器人现在能连上 QQ，但不会说话（agent 会一直在线等待，不会算启动失败）。'
  +'填好后立即生效、无需重启：免费注册 <a href="https://open.bigmodel.cn" target="_blank">open.bigmodel.cn</a> → 创建 API Key → 到「设置 → 模型与消耗 → API Key」粘贴（供应商选「智谱」），或用 DeepSeek Key（供应商选 DeepSeek）；也支持 Kimi/OpenAI 等其他供应商。主人现在就可以在私聊里发「帮助」查看不需要模型的内置指令。'
  +(String(c.owner_qq||'').trim()?'':'主人 QQ 号还没填：机器人认不出哪条私聊是主人发的，先到「设置 → 通用」页「机器人是谁、怎么称呼」卡里把「你的 QQ 号」填上。')+'</div>'
  +'<div style="margin-top:8px"><button class="act" onclick="goSettings(\'model\')">去填 Key</button></div></div>':'';
 // 掉线提醒：daemon 在跑、但和协议框架的连接断了超过 1 分钟，状态页顶部常驻一条。
 // 刚启动、重连中的那几十秒不打扰（状态页每 10 秒刷新一次，_wsDownSince 跨刷新保留）
 // daemon 新版带 ws_error（断开原因分类）：按原因补一句「为什么断、怎么办」；
 // 老版本 daemon 没这个字段、为空、或原因未知（connection）时维持原文案不动。
 const wsDown=!!(d.ok&&ws!==true);
 if(wsDown){if(!window._wsDownSince)window._wsDownSince=Date.now();}else window._wsDownSince=0;
 const _wsErrCn={authentication:['协议端拒绝了连接（令牌不一致）','正在自动同步令牌后重试；一直不行就先点「停止大脑与管道（保留登录）」、再点「启动机器人」，启动时会重新对齐令牌'],
  refused:['协议端没有在运行（端口不通）','点「启动机器人」，或到「框架管理」页看协议端的状态'],
  handshake:['握手没通过，这个地址可能不是 OneBot 的 WebSocket 服务','到「框架管理」页核对地址和端口'],
  timeout:['连接协议端超时','检查地址、防火墙或网络'],
  tls:['加密连接的证书校验没通过','检查证书，或改用不加密的本机地址'],
  config:['协议端的地址或令牌格式不对','到「框架管理」页核对后重新保存']};
 const _wsErrK=(typeof d.ws_error==='string'&&_wsErrCn[d.ws_error])?d.ws_error:'';
 const wsBanner=(wsDown&&Date.now()-window._wsDownSince>60000)?
  '<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-bad">未连接</span><span class="k">机器人和 '+esc(BE_NAME)+' 的连接已经断了 '
  +Math.round((Date.now()-window._wsDownSince)/60000)+' 分钟，这期间的消息没有收到，也发不出去。'
  +(_wsErrK?('原因：'+_wsErrCn[_wsErrK][0]+'。'+_wsErrCn[_wsErrK][1])
            :('账号掉线的话，到「'+esc(BE_NAME)+' 登录密钥」卡片重新扫码或快速登录'))
  +'</span></div>':'';
 // 识图不可用提醒：用户开着识图，但模型链里一个能看图的模型都没有（实际试出来的结论，不看名字）
 const vv=(a&&a.vision)||null;
 const visionBanner=(vv&&vv.wanted&&(vv.state==='no_vision_model'||vv.state==='no_model'))?
  '<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-bad">识图不可用</span><span class="k">'
  +(vv.state==='no_model'?'模型链是空的':'模型链里的模型都不能看图')
  +'，识图相关功能不可用。需要配置识图模型，或在模型链里加一个能看图的模型</span>'
  +'<button class="act ghost" style="margin:0" onclick="goSettings(\'style\')">去看图设置</button>'
  +'<button class="act ghost" style="margin:0" onclick="goSettings(\'model\')">去模型链</button></div>':'';
 // 群名单文件异常提醒：stale（沿用上一份）/ broken（不在任何群生效）时常驻，
 // 做法与样式沿用 wsBanner。老版本 daemon 没有该字段时不显示。
 const wlBanner=(d.wl_state==='stale'||d.wl_state==='broken')?
  '<div class="card" style="border:1px solid var(--err);display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge b-bad">群名单异常</span><span class="k">'
  +(d.wl_state==='stale'?'群名单文件读取失败，正在沿用上一份正常的配置':'群名单文件读取失败，且没有可用的旧配置，机器人当前不在任何群生效')
  +(d.wl_error?('：'+esc(String(d.wl_error).slice(0,200))):'')+'</span></div>':'';
 // 调不到模型告警（2026-11-29 故障防复发：收 2519 条回 0 条，首页却一直
 // 「运行中」）。agent /admin/status 的 health 连续失败 ≥3 次 → ok=false，
 // 这里换成红卡并给处置提示。ok 为真（或老版本 agent 没有 health 字段）时
 // 本卡不渲染，页面与从前逐字节一致。
 const _mhCn={api_host_blocked:'模型服务的域名被解析到非公网地址（多半是代理的 TUN 模式）',
  dns_failed:'模型服务域名解析失败',auth:'模型服务鉴权失败或密钥无效、欠费',
  rate_limit:'模型服务限流或并发超限',network:'连接模型服务失败（网络异常）',
  server:'模型服务端故障（5xx）',model_chain_cooling:'模型链全部条目都在冷却',
  budget:'单次调用预算耗尽',other:'未知错误'};
 const _mhHint={api_host_blocked:'多半是代理软件开了 TUN 模式（假 IP）：关掉 TUN 模式，或把模型服务的域名加进代理的 fake-ip 过滤名单',
  dns_failed:'检查网络与 DNS',auth:'到模型管理里检查密钥是否有效、是否欠费',
  rate_limit:'等一会儿或降低并发',network:'检查网络；如果是代理软件的 TUN 模式，关掉试试',
  server:'模型服务端故障，稍等；可临时把模型链里别的条目排到前面',
  model_chain_cooling:'全部条目都在冷却，稍等；可在模型管理里点「立即使用」',
  budget:'服务端不稳时段超时的单条会被放弃，稍等自恢复；持续出现可在模型链设置里加大输出预算',
  other:'到「运行日志」页看最近一次报错原文'};
 const mh=(a&&a.health)||null;
 const mhBad=(mh&&mh.ok===false)?mh:null;
 const mhBanner=mhBad?
  '<div class="card" style="border:2px solid var(--err)"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="badge b-bad">调不到模型</span><b>⚠ '+esc(_mhCn[mhBad.category]||_mhCn.other)+'</b></div>'
  +'<div class="k" style="margin-top:6px">已连续失败 '+Number(mhBad.fail_streak||0)+' 次'
  +(mhBad.first_fail_ts?('，从 '+new Date(mhBad.first_fail_ts*1000).toLocaleTimeString()+' 开始'):'')
  +'。'+esc(_mhHint[mhBad.category]||_mhHint.other)+'</div>'
  +(mhBad.last_error?'<div class="k mono" style="margin-top:4px">最近错误：'+esc(String(mhBad.last_error).slice(0,200))+'</div>':'')
  +'</div>':'';
 // 登录卡（WP-26b）：后端是外部协议端时换成「外部协议端」卡片——没有 NapCat
 // 登录页可开、也没有密钥可复制，只显示地址（去查询串）、连接状态（带原因）、
 // 令牌是否已设置与「重新连接」按钮。其它后端逐字节保持原来的 NapCat 卡。
 // ncCardNap 里的换行与空格按原模板原样保留（逐字节不变铁律）。
 const isExt=!!(be&&be.current==='external_ws');
 const wsReason=(typeof d.ws_error==='string'&&_wsErrCn[d.ws_error])?_wsErrCn[d.ws_error][0]:'';
 const ncCardNap='<div class="card"><div class="k" style="font-weight:600">NapCat 登录密钥（WebUI Token）\n'
  +'  <span class="badge" style="margin-left:8px;background:var(--tint);color:var(--dim)">登录页要填的就是它</span></div>\n'
  +'  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px">\n'
  +'   <span id="nctoken" class="mono" style="font-size:15px;letter-spacing:1px">读取中…</span>\n'
  +'   <button class="act ghost" style="margin:0" onclick="ncCopy()">复制密钥</button>\n'
  +'   <button class="act" style="margin:0" onclick="ncOpenLogin()">打开登录页（免密钥）</button>\n'
  +'   <button class="act ghost" style="margin:0" onclick="ncFill()">刷新</button>\n'
  +'  </div>\n'
  +'  <div id="nchint" class="k" style="margin-top:6px">NapCat 启动后会自动生成密钥，这里直接读取；扫码登录成功后 NapCat 会更换一次密钥，点「刷新」即可</div>\n'
  +' </div>';
 const ncCardExt='<div class="card"><div class="k" style="font-weight:600">外部协议端</div>\n'
  +' <div class="kv" style="margin-top:8px">\n'
  +'  <div><span class="k">地址</span> <span class="mono">'+(esc(String((be&&be.external_url)||''))||'未设置')+'</span></div>\n'
  +((be&&be.external_preset)==='snowluma'?'  <div><span class="k">连接预设</span> SnowLuma</div>\n':'')
  +'  <div><span class="k">连接状态</span> <span class="badge '+(ws?'b-ok':'b-bad')+'">'+(ws?'已连接':('断开'+(wsReason?'（'+wsReason+'）':'')))+'</span></div>\n'
  +'  <div><span class="k">访问令牌</span> '+((be&&be.external_token_set)?'已设置':'未设置')+'</div>\n'
  +' </div>\n'
  +' <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><button class="act ghost" style="margin:0" onclick="wsReconnect()">重新连接</button>'
  +'<span class="k">改了地址或令牌后点这里即可，无需重启机器人</span></div></div>';
 const ncCard=isExt?ncCardExt:ncCardNap;
 // 向导输入保活：本页每 10 秒整页重写 #view，会把没保存的输入清空——
 // 重写前记下三个输入框的值、焦点与光标位置，重写后回填（2026-11-25）
 const _wzKeep=['wzbot','wzowner','wzqqnt'].map(function(id){
  const el=document.getElementById(id);if(!el)return null;
  let s=-1,e=-1;
  try{if(el===document.activeElement){s=el.selectionStart;e=el.selectionEnd}}catch(_){}
  return {id:id,val:String(el.value??''),foc:el===document.activeElement,s:s,e:e};
 });
 // 三步引导卡（WP-35）：① 配模型密钥 ② 设主人 QQ ③ 沙盒试聊或接入真实 QQ。
 // 三步都完成收起成一行「初次设置已完成」；第①步的判断与沙盒 start 的
 // key_check 同源（keys 列表非空），第③步＝协议端已连上或试聊过。
 // 这里直接经 api 带 POST 调，不走沙盒视图块里的 sbApi：vStatus 会被多个冒烟单独
 // 拎进 node 沙箱跑，那里只有 api 这一个帮手（2026-12-19 全套回归查出）
 const sbSt=await api('/api/sandbox/status',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({}));
 const sbTried=!!(sbSt&&sbSt.tried===true);
 const g1=hasKey,g2=String(c.owner_qq||'').trim()!=='',g3=(ws===true||sbTried===true);
 const gAll=g1&&g2&&g3;
 const gStep=(ok,title,btns)=>'<div style="display:flex;gap:8px;align-items:flex-start;margin:6px 0">'
  +'<span class="badge '+(ok?'b-ok':'b-bad')+'" style="flex:none;margin-top:1px">'+(ok?'✓':'!')+'</span>'
  +'<span><b>'+title+'</b>'+(ok?'':(btns?'<div style="margin-top:4px">'+btns+'</div>':''))+'</span></div>';
 const gBtn=(t,fn)=>'<button class="act ghost" style="margin:0 6px 0 0" onclick="'+fn+'">'+t+'</button>';
 const guide=gAll?
  '<div class="card"><div style="display:flex;gap:8px;align-items:center"><span class="badge b-ok">✓</span><b>初次设置已完成</b>'
  +'<button class="act ghost" style="margin:0" onclick="guideToggle()">展开</button></div>'
  +(window._guideOpen===true?'<div class="k" style="margin-top:6px">三步都好了：模型密钥、主人 QQ、'+(ws===true?'协议端已连接':'试聊过沙盒')+'。</div>':'')+'</div>'
  :'<div class="card" style="border:1px solid var(--acc)"><div class="k" style="font-weight:600;margin-bottom:4px">初次设置 · 三步</div>'
  +gStep(g1,'① 配模型密钥',gBtn('去模型管理',"goTab('models')"))
  +gStep(g2,'② 设主人 QQ',gBtn('去设置',"goSettings('general')"))
  +gStep(g3,'③ 沙盒试聊或接入真实 QQ',gBtn('去试聊',"goTab('sandbox')")+gBtn('接入真实 QQ',"goTab('backend')"))
  +'</div>';
 $('#view').innerHTML=head('组件运行状态与机器人开关')+
 `${guide}${wizard}${keyWarn}${upBanner}${mhBanner}${wsBanner}${wlBanner}${visionBanner}
 <div class="card"><div class="kv">
  <div><span class="k">消息管道</span> <span class="badge ${d.ok?'b-ok':'b-bad'}">${d.ok?'运行':'停止'}</span></div>
  <div><span class="k">协议框架</span> <span class="badge" style="background:var(--tint);color:var(--dim)">${esc(BE_NAME)}${ws?' · 已连接':' · 断开'}</span></div>
  <div><span class="k">自治大脑</span> ${a&&a.ok?(a.ready===false?'<span class="badge b-warn">等待 API Key</span>':'<span class="badge b-ok">运行</span>'):'<span class="badge b-bad">停止</span>'}</div>
  <div><span class="k">机器人</span> ${esc(login.nickname||'?')} <span class="mono">(${esc(String(login.user_id||'?'))})</span></div>
 </div>
 <div style="margin-top:14px;display:flex;gap:8px;flex-wrap:wrap">
  <button class="act" onclick="powerOn()" ${booting?'disabled style="opacity:.55"':''}>${booting?'启动中…（进度见下方日志）':'启动机器人（幂等防重复）'}</button>
  <button class="act ghost" onclick="powerOff(false)">停止大脑与管道（保留登录）</button>
  <button class="act ghost danger" onclick="powerOff(true)">全部停止（含 NapCat）</button>
 </div></div>
 ${ncCard}
 ${bootCardHtml(b)}
 <div class="card"><div class="kv">
  <div><span class="k">当前模型</span> <b>${esc(a.current_model||'—')}</b></div>
  <div><span class="k">已处理</span> ${a.processed??'-'}</div>
  <div><span class="k">出错</span> ${a.errors??'-'}</div>
  <div><span class="k">暂停</span> ${a.paused?'是':'否'}</div>
 </div>
 <div style="margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center"><button class="act ghost" onclick="togglePause()">${a.paused?'恢复回复':'暂停回复'}</button>
 <button class="act ghost" onclick="load()">刷新</button></div>
 <div class="k" style="margin-top:8px">手动暂停 = 立即停止一切回复与主动行为，零 token 消耗（不是安静模式那种只停主动插话、@仍回——是彻底停止；恢复后不补发暂停期间的消息）</div>
 <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)">
  <label style="display:inline-flex;align-items:center;gap:6px"><input type="checkbox" ${c.sched_pause_enabled?'checked':''} onchange="toggleSchedPause(this.checked)"> <b>定时暂停</b></label>
  <span style="margin-left:10px" class="${c.sched_pause_enabled?'':'dimmed'}">
   <input type="time" value="${esc(c.sched_pause_start||'23:00')}" onchange="saveSchedPause('sched_pause_start',this.value)"> –
   <input type="time" value="${esc(c.sched_pause_end||'07:00')}" onchange="saveSchedPause('sched_pause_end',this.value)">
  </span>
  <div class="k" style="margin-top:4px">时段内机器人完全停止一切活动（零消耗，同手动暂停），时段结束自动恢复。支持跨午夜（如 23:00–07:00）。恢复后不补发暂停期间消息。与安静模式/分群暂停/仅私聊模式不同：这是全局一刀切。</div>
 </div></div>
 ${(qc.level==='danger')?'<div class="card" style="border:2px solid var(--err)"><div class="k" style="display:flex;gap:8px;align-items:flex-start;color:var(--err)"><b>⚠ QQ 与 NapCat 不兼容</b></div><div class="k" style="margin-top:6px">'+esc(qc.message||'')+'</div><div style="display:flex;gap:8px;margin-top:10px"><button class="act" onclick="napcatOnline()">一键重装 NapCat（自动适配新 QQ）…</button><button class="act ghost" onclick="goTab(\'settings\')">去锁定 QQ 版本</button></div></div>':''}
 <div class="card" id="qcard"><div class="k" style="font-weight:600">处理队列</div><div class="k" style="margin-top:4px">读取中…</div></div>
 ${(qc.level==='warn')?'<div class="card" style="border:1px solid var(--warn)"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>QQ 自动更新未屏蔽</b><span style="flex:1"></span><button class="act ghost" style="margin:0" onclick="goTab(\'settings\')">去开启「锁定 QQ 版本」</button></div><div class="k" style="margin-top:4px">QQ 一旦自动升级，NapCat 可能失效、机器人起不来。建议开启锁定（可随时关）。</div></div>':''}
 ${wdCard}
 <div class="card"><div class="k">收发统计</div><div class="kv" style="margin-top:8px">
  <div>收到 ${d.stats?.received??0}</div><div>触发 ${d.stats?.triggered??0}</div>
  <div>已发 ${d.stats?.sent??0}</div><div>限流丢弃 ${d.stats?.dropped_rate??0}</div>
 </div></div>`;
 for(const w of _wzKeep){if(!w)continue;
  const el=document.getElementById(w.id);if(!el)continue;
  if(el.value!==w.val)el.value=w.val;
  if(w.foc){try{el.focus();if(w.s>=0&&w.e>=0&&el.setSelectionRange)el.setSelectionRange(w.s,w.e)}catch(_){}}}
 $('#headline').textContent=(d.ok&&a&&a.ok)?(mhBad?'⚠ 调不到模型：'+(_mhCn[mhBad.category]||_mhCn.other):'运行中'):'已停止';
 ncFill(true);
 if(!_ncTokTimer)_ncTokTimer=setInterval(()=>{if(TAB==='status')ncFill()},30000);
 if(!_queueTimer)_queueTimer=setInterval(()=>{if(TAB==='status')queuePaint()},3000);
 queuePaint();
}
let _queueTimer=null;
async function queuePaint(){
 const el=document.getElementById('qcard');if(!el)return;
 const q=await api('/api/agent-queues').catch(()=>null);
 if(!document.getElementById('qcard'))return;
 if(!q||q.ok===false){el.innerHTML='<div class="k" style="font-weight:600">处理队列</div><div class="k" style="margin-top:4px">暂时读不到（agent 未运行时会一直这样）</div>';return}
 const rows=(q.sessions||[]).map(s=>{
  const st=s.running?'<span class="badge b-ok">处理中</span>'
   :(s.queued>0?'<span class="badge" style="background:var(--tint);color:var(--dim)">排队 '+esc(String(s.queued))+'</span>'
   :'<span class="k">空闲</span>');
  return '<div class="k" style="margin-top:4px">'+esc(String(s.chat||'?'))+'：'+st
   +(s.waited>0?'，最早一条已等 '+s.waited+'s':'')
   +(s.last_dur>0?'，上次耗时 '+s.last_dur+'s':'')+'</div>';
 }).join('');
 el.innerHTML='<div class="k" style="font-weight:600">处理队列 '
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">并发 '+esc(String(q.workers??'-'))+(Number(q.workers)===1?'（逐个处理）':'')+'</span> '
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">正在处理 '+esc(String(q.busy??0))+'</span></div>'
  +'<div class="k" style="margin-top:4px">不同会话的消息并行处理，同一个会话内仍按先后顺序；主人的私聊有独立通道，不占并发名额。</div>'
  +(rows||'<div class="k" style="margin-top:4px">当前没有会话在排队或处理</div>');
}
let _ncTok='';
let _ncTokTimer=null;
async function ncFill(quiet){
 const t=document.getElementById('nctoken'),h=document.getElementById('nchint');
 // 卡不在页面上（外部协议端的状态页）就直接返回，连 /api/napcat-login-info
 // 也不调——它要去探 NapCat 的 6099 与本机 WS 端口，外部后端下都不适用
 if(!t||!h)return;
 const d=await api('/api/napcat-login-info').catch(()=>null);
 if(!d){t.textContent='读取失败';h.textContent='读取 NapCat 登录密钥失败，稍后点「刷新」重试';return}
 if(_ncTok&&d.token&&d.token!==_ncTok&&!quiet){
  toast('NapCat 登录密钥已变化（新密钥已显示）');
 }
 _ncTok=d.token||'';
 t.textContent=_ncTok||'未获取';
 const parts=[];
 if(!d.webui_up)parts.push('NapCat 未运行（6099 端口没开）——先点上方「启动机器人」');
 else if(d.ws_ready)parts.push('NapCat 已登录，WS 已就绪');
 else parts.push('NapCat 已启动、账号尚未登录：点「打开登录页（免密钥）」扫码或快速登录');
 if(_ncTok)parts.push('密钥来源：'+(d.source||'NapCat 配置')+'，扫码登录成功后可能更换，届时点「刷新」');
 else if(d.webui_up)parts.push('密钥还没生成：等 NapCat 启动完点「刷新」；也可在「运行日志」里找 WebUi Token 行，或看 QQNT\\config\\webui.json');
 h.textContent=parts.join(' · ');
}
async function ncCopy(){
 if(!_ncTok){toast('还没有密钥可取（NapCat 未启动或未生成）',false);return}
 try{await navigator.clipboard.writeText(_ncTok);toast('密钥已复制，粘到 NapCat 登录页即可')}
 catch(e){toast('复制失败：请手动选中密钥复制',false)}
}
async function ncOpenLogin(){
 const r=await api('/api/napcat-open-login',{method:'POST'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r&&r.ok)toast(r.tokenized?'已打开登录页（已自动带上密钥，直接扫码）':'已打开登录页，把上方密钥粘进去')
 else toast((r&&(r.error||r.message))||'打开登录页失败',false);
 if(r&&r.ok)ncFill();
}
async function powerOn(){
 const r=await api('/api/power/on',{method:'POST'}).catch(()=>({started:false,note:'请求失败'}));
 if(r.started===false){toast(r.note||'启动任务已在进行中，见状态页启动日志')}
 else{toast('启动任务已开始：每一步进度在状态页实时显示')}
 load();
}
async function wizardSave(){
 const bot=String(document.getElementById('wzbot').value||'').trim();
 const owner=String(document.getElementById('wzowner').value||'').trim();
 const qqnt=String(document.getElementById('wzqqnt').value||'').trim();
 if(!bot||!/^\d{5,12}$/.test(bot)){toast('机器人 QQ 号格式不对',false);return}
 if(owner&&!/^\d{5,12}$/.test(owner)){toast('主人 QQ 号格式不对',false);return}
 const body={bot_qq:bot};
 if(owner)body.owner_qq=owner;
 if(qqnt)body.qqnt_dir=qqnt;
 const r=await saveKV('/api/app-config',body,'初始化完成！去「设置 → API Key」填 Key，然后回这里点「启动机器人」');
 if(r.ok!==false)load()}
async function napcatInstall(){
 const p=await api('/api/pick-zip',{method:'POST'}).catch(()=>({file:''}));
 const f=(p&&p.file)||'';
 if(!f){toast('未选择文件',false);return}
 if(!await dlgConfirm({title:'安装 NapCat',body:'将把「'+f.split(/[\\/\\\\]/).pop()+'」释放到 QQNT 目录（现有 NapCat 文件先自动备份）。继续？',okText:'安装',danger:true}))return
 toast('正在安装…');
 const r=await api('/api/napcat-install',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({zip:f})});
 toast(r.ok?'安装成功':'安装失败：'+(r.message||r.error||''),r.ok!==false);
 if(r.ok)load()}
let _ncdlTimer=null;
async function napcatOnline(force){
 // 单次调用：不再先探测再重发——旧版第一次调用就已启动下载，第二次
 // 撞上"任务进行中"报错退出，页面永远不显示进度（用户实测复现）
 let r=await api('/api/napcat-dl-start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:!!force})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.need_confirm){
  if(!await dlgConfirm({title:'已安装 NapCat',body:r.error+'<br><br>（不确定就点取消——已装好的不用动；想升级或修复安装才继续）',okText:'仍要重装',danger:true}))return;
  // 确认后重发，让后续判断与轮询基于新响应（旧响应 ok:false 是"需确认"语义不是错误）
  r=await api('/api/napcat-dl-start',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:true})}).catch(()=>({ok:false,error:'请求失败'}));
 }
 if(r.ok===false){toast(r.error||'启动下载失败',false);return}
 toast(r.already?'下载已在进行中，显示当前进度':'已开始在线下载 NapCat Shell');
 ncdlPoll()}
function ncdlPoll(){
 if(_ncdlTimer)clearInterval(_ncdlTimer);
 _ncdlTimer=setInterval(async()=>{
  const st=await api('/api/napcat-dl-status').catch(()=>null);
  if(!st){return}
  const el=document.getElementById('ncdl-status');
  if(el)el.textContent=st.running
   ?('下载中 '+st.pct+'% · '+(st.status||'')+(st.elapsed?(' · '+st.elapsed+'s'):''))
   :(st.error?('✗ '+st.error):('✓ '+(st.status||'完成')));
  if(!st.running){clearInterval(_ncdlTimer);_ncdlTimer=null;if(!st.error)load()}
 },1500)}
async function powerOff(napcatToo){
 if(!await dlgConfirm(napcatToo
  ?{title:'停止 NapCat',body:'确认连 NapCat 一起停止？（下次启动需重新登录）',okText:'全部停止',danger:true}
  :{title:'停止机器人',body:'大脑与消息管道将停止，机器人不再响应任何消息（QQ 登录保留，可随时重新启动）。',okText:'停止',danger:true}))return;
 const r=await api('/api/power/off',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({include_napcat:!!napcatToo})});toast('已停止');load()}
async function toggleSchedPause(on){
 await saveKVLoad('/api/app-config',{sched_pause_enabled:on},on?'定时暂停已开启（时段内机器人完全停止）':'定时暂停已关闭')}
async function saveSchedPause(key,val){
 if(!val)return;
 await saveKVLoad('/api/app-config',{[key]:val},'定时暂停时间已更新（即时生效）')}
async function togglePause(){const a=await api('/api/agent-status');await api('/api/pause',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:!a.paused,src:'ui'})});toast('已'+(!a.paused?'暂停':'恢复'));load()}
let _runlogTimer=null,_runlogSrc='all';
const _lvlColor={ok:'var(--ok)',err:'var(--err)',warn:'var(--warn)',info:'var(--fg)',dim:'var(--dim)'};
const _srcName={daemon:'管道',agent:'大脑',boot:'启动',napcat:'NapCat'};
function runlogRows(d){
 return (d.lines||[]).slice(-250).map(l=>{
  const c=_lvlColor[l.level]||'var(--fg)';
  return '<div style="display:flex;gap:8px;padding:3px 0;border-bottom:1px solid var(--line);font-size:12px;align-items:baseline">'
   +'<span class="mono" style="flex:none;width:58px;color:var(--dim);font-size:11px">'+esc(l.ts||'--:--:--')+'</span>'
   +'<span style="flex:none;width:34px;color:var(--dim);font-size:11px">'+(_srcName[l.src]||l.src)+'</span>'
   +'<span style="flex:none;color:'+c+';font-weight:700">·</span>'
   +'<span class="mono" style="color:'+c+';word-break:break-all">'+esc(l.text)+'</span></div>';
 }).join('');
}
async function vRunlog(){
 if(_runlogSrc==='ctx')return vCtxLog();
 const d=await api('/api/runlog?src='+_runlogSrc).catch(()=>({lines:[]}));
 $('#view').innerHTML=head('机器人运行全日志：消息管道（daemon）、自治大脑（agent）、启动任务实时汇聚；NapCat 页签含 WebUi Token 与登录二维码')+
 '<div class="card">'+_runlogChips()
 +'<span class="k" style="margin:0 0 10px;display:block">3 秒自动刷新·跟随滚动</span>'
 +'<div style="max-height:calc(100vh - 210px);overflow-y:auto" id="logbox">'+(runlogRows(d)||'<div class="k" style="padding:20px 0">暂无日志</div>')+'</div></div>';
 const box=$('#logbox');if(box)box.scrollTop=box.scrollHeight;
 if(!_runlogTimer)_runlogTimer=setInterval(refreshRunlog,3000);
}
let _ctxDetail=null;
function _runlogChips(){
 const chip=(v,label)=>'<button class="badge" style="border:1px solid var(--line2);background:'+(_runlogSrc===v?'var(--nav-on)':'var(--card)')+';color:' +(_runlogSrc===v?'var(--fg-strong)':'var(--dim)')+';cursor:pointer;font-size:12px" onclick="setRunlogSrc(\''+v+'\')">'+label+'</button>';
 return '<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px">'
  +chip('all','全部')+chip('daemon','消息管道')+chip('agent','自治大脑')+chip('boot','启动任务')+chip('napcat','NapCat')+chip('ctx','上下文注入')
  +'<button class="act ghost" style="margin:0;margin-left:8px" onclick="logsExport()">导出诊断包…</button></div>';
}
async function vCtxLog(){
 const c=await api('/api/ctx-log').catch(()=>({ok:false,items:[]}));
 const items=(c&&c.items)||[];
 const on=(c&&c.enabled!==false);
 const rows=items.slice().reverse().map(x=>'<div style="display:flex;gap:8px;align-items:center;padding:7px 10px;border:1px solid var(--line);border-radius:8px;margin-bottom:6px;cursor:pointer" onclick="ctxDetail('+x.ts+')">'
  +'<span class="k mono" style="flex:none">'+new Date(x.ts*1000).toLocaleTimeString()+'</span>'
  +'<span class="k" style="flex:none">'+esc(x.chat||'')+'</span>'
  +'<b style="flex:none;max-width:120px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(x.sender||'')+'</b>'
  +'<span class="k" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(x.text||'')+'</span>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim);flex:none">'+(x.roles||[]).length+' 段</span>'
  +'<span class="k" style="flex:none">'+(x.persona?esc(x.persona):'')+'</span></div>').join('');
 $('#view').innerHTML=head('上下文注入日志：每条触发消息发给模型的完整上下文（system=人设/记忆/安全/工具 + 历史 + 当前消息）——排查"她为什么会这么回"')+
 '<div class="card">'+_runlogChips()
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:10px">'
 +'<label class="k" style="display:flex;gap:5px;align-items:center"><input type="checkbox" '+(on?'checked':'')+' onchange="ctxToggle(this.checked)"> 记录注入上下文</label>'
 +'<button class="act ghost danger" style="margin:0;padding:4px 12px;font-size:12px" onclick="ctxClear()">清空全部记录</button>'
 +'<button class="act ghost" style="margin:0;padding:4px 12px;font-size:12px" onclick="vCtxLog()">刷新</button>'
 +'<span class="k" style="margin-left:auto">最近 120 条·点击任意一条看完整注入</span></div>'
 +(rows||'<div class="k" style="padding:20px 0">'+((c&&c.ok)?'暂无记录（机器人回复消息后出现）':'加载失败')+'</div>')+'</div>'
 +'<div id="ctxdetail"></div>';
}
async function ctxToggle(on){
 const r=await saveKV('/api/ctx-log-toggle',{on:on});
 if(r.ok===false)return;   // 保存失败时 saveKV 已提示，不再报「已开启/已停止」
 toast(on?'已开启记录（新消息起）':'已停止记录（已有记录保留）');
}
async function ctxClear(){
 if(!await dlgConfirm({title:'清空上下文注入记录？',body:'含人设/记忆/聊天内容，只清本机日志，不影响任何功能。',okText:'清空'}))return;
 const r=await api('/api/ctx-log-clear',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
 if(!r||r.ok===false){toast('清空失败',false);return}
 toast('已清空');vCtxLog();
}
async function ctxDetail(ts){
 const r=await api('/api/ctx-log-detail?i='+ts).catch(()=>({ok:false}));
 const box=document.getElementById('ctxdetail');
 if(!box)return;
 if(!r||r.ok===false){box.innerHTML='<div class="card">记录读取失败：'+esc((r&&r.error)||'')+'</div>';return}
 const rec=r.rec||{};
 const segs=(rec.roles||[]).map((m,i)=>{
  const c=typeof m.content==='string'?m.content:JSON.stringify(m.content);
  return '<div style="margin-bottom:10px"><div style="display:flex;gap:8px;align-items:center;margin-bottom:4px">'
   +'<span class="badge" style="background:'+(m.role==='system'?'var(--btn)':'var(--tint)')+';color:'+(m.role==='system'?'var(--btn-fg)':'var(--dim)')+';flex:none">'+esc(m.role||'?')+'</span>'
   +'<span class="k" style="flex:none">'+c.length+' 字</span></div>'
   +'<textarea readonly rows="'+Math.min(18,Math.max(4,Math.ceil(c.length/90)))+'" style="width:100%;font-size:12px;font-family:monospace;resize:vertical;white-space:pre-wrap">'+esc(c)+'</textarea></div>';
 }).join('');
 box.innerHTML='<div class="card"><div class="k" style="margin-bottom:8px"><b>完整注入</b> · '+new Date(rec.ts*1000).toLocaleString()+' · '+esc(rec.chat||'')+' · '+esc(rec.sender||'')+'：'+esc(rec.text||'')+'</div>'+segs+'</div>';
 box.scrollIntoView({behavior:'smooth'});
}
async function logsExport(){
 const d=await api('/api/pick-dir',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'选择日志导出位置'})}).catch(()=>({dir:''}));
 const dir=(d&&d.dir)||'';
 if(!dir){toast('已取消（未选导出位置）',false);return}
 toast('正在打包…');
 const r=await api('/api/logs-export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dir})}).catch(()=>({ok:false}));
 if(r.ok===false){toast('导出失败',false);return}
 toast('已导出：'+r.path+'（日志+配置，密钥已掩码；可直接发给开发者排查）');
}
async function refreshRunlog(){
 if(TAB!=='runlog'){if(_runlogTimer){clearInterval(_runlogTimer);_runlogTimer=null}return}
 try{
  const d=await api('/api/runlog?src='+_runlogSrc);
  const box=$('#logbox');if(!box)return;
  const stick=box.scrollTop+box.clientHeight>=box.scrollHeight-40;
  box.innerHTML=runlogRows(d)||'<div class="k" style="padding:20px 0">暂无日志</div>';
  if(stick)box.scrollTop=box.scrollHeight;
 }catch(e){}
}
function setRunlogSrc(v){_runlogSrc=v;vRunlog()}
async function vModels(){
 const [c,a,u,tl,rv,kl]=await Promise.all([
  api('/api/config').catch(()=>({models:[],thinking:{}})),
  api('/api/agent-status').catch(()=>({ok:false})),
  api('/api/usage').catch(()=>({})),
  api('/api/token-limit').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/keys').catch(()=>({keys:[]})),
 ]);
 const keysL=kl.keys||[];
 const th=c.thinking||{};
 const dft=th._default||{enabled:true,level:'high'};
 const thKey=(m)=>{const e=th[m];if(!e)return '';return e.enabled?e.level:'off'};
 const thOpt=(v)=>{const map={'':'跟随默认','off':'关闭思考','high':'思考·高','low':'思考·低'};
  return Object.keys(map).map(k=>'<option value="'+k+'"'+(v===k?' selected':'')+'>'+map[k]+'</option>').join('')};
 const entries=(c.models||[]).map(x=>{const base=typeof x==='string'?{model:x,key:'',ctx:'',maxout:'',pricein:'',priceout:''}:{model:String(x.model||''),key:String(x.key||''),ctx:x.ctx||'',maxout:x.max_out||'',pricein:(x.price_in||''),priceout:(x.price_out||'')};
  base.think=thKey(base.model);return base});
 window._mEntries=entries;window._mKeys=keysL;window._mThink=th;
 const keyLabel=e=>{if(!e.key)return '主Key';const k=keysL.find(x=>x.id===e.key);return k?(k.primary?'★':'')+esc(k.label||k.id):'（Key已删）'};
 const thName={'':'默认','off':'不思考','high':'思考·高','low':'思考·低'};
 const rows=entries.map((e,i)=>{const v=thKey(e.model);const ck=(e.key||'main')+':'+e.model;
  const cd=a.cooldowns&&a.cooldowns[ck]>0;const pinned=a.pinned===ck;
  // 「当前」按条目（冷却键 kid:model）判：两条同名模型（不同套餐/Key）不再
  // 双双亮起；老版本 agent 没有 current_entry 时退回按模型名
  const isCur=a.current_entry?String(a.current_entry)===ck:(a.current_model===e.model);
  return `<div class="row ${cd&&!pinned?'cool':''}"><span class="no">${i+1}.</span>
  <b style="flex:0 0 auto;max-width:46%;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(e.model)}</b>
  <span class="k mono" style="flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:right">${esc(keyLabel(e))}${e.ctx?' · '+esc(e.ctx)+'k':''}${e.maxout?' · out '+esc(e.maxout):''} · ${thName[v]||'默认'}</span>
  <span class="mono" style="flex:0 0 auto;color:var(--ok,#16a34a)">${pinned?'已锁定':(cd?'冷却'+a.cooldowns[ck]+'s':(isCur?'当前':''))}</span>
  <button class="act ghost" onclick="pinModel(${i},${pinned?1:0})">${pinned?'取消锁定':'立即使用'}</button>
  <button class="act ghost" onclick="mv(${i},-1)">↑</button><button class="act ghost" onclick="mv(${i},1)">↓</button>
  <button class="act ghost" onclick="editModel(${i})">编辑</button>
  <button class="act ghost" onclick="del(${i})">✕</button></div>`}).join('');
 const stat=(label,v,calls)=>`<div class="card" style="flex:1;min-width:150px"><div class="k">${label}</div>
  <div style="font-size:22px;font-weight:500;margin-top:4px" class="tabular-nums">${(v||0).toLocaleString()} <span style="font-size:12px;color:var(--dim)">tokens</span></div>
  <div class="k mono" style="margin-top:2px">${calls||0} 次调用</div></div>`;
 const hasPrice=!!(u.prices&&Object.keys(u.prices).length);
 const mrow=(u.by_model||[]).map(x=>`<tr><td>${esc(x.model)}</td><td class="tabular-nums">${x.calls}</td>
  <td class="tabular-nums">${x.prompt.toLocaleString()}</td><td class="tabular-nums">${x.completion.toLocaleString()}</td>
  <td class="tabular-nums"><b>${x.total.toLocaleString()}</b></td>
  ${hasPrice?`<td class="tabular-nums">${x.cost!=null?x.cost:'—'}</td>`:''}
  <td class="mono">${esc(x.last)}</td></tr>`).join('');
 $('#view').innerHTML=head('模型降级链、思考模式与 token 用量统计')+saveHint(_SAVE_HINT)+
 ` <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px">
  ${stat('总量',u.total_tokens,u.total_calls)}${stat('近30天',u.d30_tokens,u.d30_calls)}
  ${stat('近7天',u.d7_tokens,u.d7_calls)}${stat('今日',u.today_tokens,u.today_calls)}
 </div>
 <div class="card"><div class="k">调用趋势
  <span style="margin-left:8px">
   <button class="act ghost" id="tr_d30" onclick="setTrendRange('d30')">近30天</button>
   <button class="act ghost" id="tr_d7" onclick="setTrendRange('d7')">近7天</button>
   <button class="act ghost" id="tr_today" onclick="setTrendRange('today')">当日</button>
  </span></div>
  <div id="trend" style="margin-top:8px"></div></div>
 <div class="card"><div class="k">按模型用量（输入/输出/总量，单位 token）</div>
 <table style="margin-top:8px"><tr><th>模型</th><th>调用</th><th>输入</th><th>输出</th><th>总量</th>${hasPrice?'<th>约花费</th>':''}<th>最近使用</th></tr>
 ${mrow||'<tr><td colspan=7 class="k">暂无调用记录</td></tr>'}</table>
 ${hasPrice?'<div class="k" style="margin-top:6px">约花费按你在模型编辑里填的单价（每百万 token）估算；没填单价的模型算不出来，显示 —。只用来显示，不会替你改路由或模型链。</div>':''}</div>
 <div class="card"><div class="k">按用途用量
  <span style="margin-left:8px">
   <button class="act ghost" id="pp_d30" onclick="setPurposeRange('d30')">近30天</button>
   <button class="act ghost" id="pp_d7" onclick="setPurposeRange('d7')">近7天</button>
   <button class="act ghost" id="pp_today" onclick="setPurposeRange('today')">当日</button>
  </span></div>
 <table style="margin-top:8px"><tr><th>用途</th><th>调用</th><th>输入</th><th>输出</th><th>总量</th><th>次数占比</th><th>token占比</th>${hasPrice?'<th>约花费</th><th title="按你填的单价估算，token 数按当前用途的用量">换用别的模型大约省多少</th>':''}</tr>
 <tbody id="pu-body"><tr><td colspan=9 class="k">读取中…</td></tr></tbody></table>
 <div class="k" style="margin-top:6px">按用途统计的是机器人调用模型的次数与 token，不是消息数；没归到用途的调用（旧记录、不认识的值）都算「未标注」。</div>
 ${hasPrice?'<div class="k" style="margin-top:4px">「大约省多少」＝当前花费 − 有价其它模型里最便宜那个的假设花费（按你填的单价估算，token 数按当前用途的用量；跟随主链的用途按它实际落到的模型算）。只显示，不会替你改路由或模型链。</div>':''}</div>
 <div class="card"><div class="k">视觉模型覆盖（一般留空即可：主模型链的 glm-5.3-flash 等新模型原生支持看图；仅当需要指定专用视觉模型如 glm-4.5v 时填写；改完回车或点别处自动保存）</div>
  <div style="display:flex;gap:8px;margin-top:8px"><input id="vmodel" value="${esc(c.vision_model||'')}" style="flex:1;max-width:360px" placeholder="留空=用模型链直接看图" onchange="saveVisionModel()"></div></div>
 <div class="card"><div class="k">思考模式（开思考回答更深入，但 token 消耗显著增加；开思考时自动放大回复长度上限，防止思考把答案挤掉；改动即时生效）</div>
  <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
   <label>默认思考：
    <select id="thdef" class="mini" onchange="saveThinking()">
     <option value="high" ${dft.enabled&&dft.level==='high'?'selected':''}>开启·最高等级</option>
     <option value="low" ${dft.enabled&&dft.level==='low'?'selected':''}>开启·低等级</option>
     <option value="off" ${!dft.enabled?'selected':''}>关闭</option>
    </select></label>
   <label class="master" style="margin-top:8px"><input type="checkbox" id="thauto" ${th._auto?'checked':''} onchange="saveThinking()">
    <span><b>自动思考</b><div class="k" style="margin-top:2px">按消息难度自动决定：简单寒暄不思考秒回；长文/推理/技术难题开最高思考；开启后忽略逐模型设置</div></span></label>
  </div>
  <div class="k" style="margin-top:6px">逐模型覆盖：点模型行「编辑」在弹窗中单独设置（默认=跟随上面的默认思考）。</div></div>
 <div class="card"><div class="k">模型降级链：从上往下逐个尝试，某个模型限流/失效会自动冷却并切到下一个。</div>
 <div class="k" style="margin-top:4px">点「编辑」改模型名 / API Key / 上下文档位 / 思考模式。「立即使用」= 无视冷却强制切到该模型（自动切换切错了、或模型已恢复但还在冷却时用）；它再次失败或被移出链会自动解锁。</div>
 <div class="k" style="margin-top:4px">想把某一类活固定用链里的某个模型（回复/该不该接话/判定/记忆），到「设置 → 模型与消耗 → 按用途选模型」里选；默认全部跟随本链。</div>
 <div class="chain" style="margin-top:10px">${rows||'<i class="k">空</i>'}</div>
 <div style="margin-top:10px;display:flex;gap:8px"><button class="act" onclick="editModel(-1)">＋ 添加模型</button></div></div>
 <div class="card"><div class="k" style="display:flex;gap:10px;align-items:center;margin-bottom:8px">限额管理
  <span id="tlimit-badge"></span></div>
  <div class="k">防止机器人用量过大挤占同套餐其他业务：窗口内 token 消耗达到上限后，机器人停止一切响应（主人私聊遥控指令除外），窗口滚动后自动恢复</div>
  <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
   <label><input type="checkbox" ${rv.token_limit_enabled?'checked':''} onchange="saveLimit('token_limit_enabled',this.checked?1:0)"> 启用 token 限额</label>
   <label>每 <input id="tlhours" type="number" min="1" max="24" value="${rv.token_limit_hours||1}" style="width:56px" onchange="saveLimitHours()"> 小时最多消耗</label>
   <input id="tlmax" type="number" min="1000" step="1000" value="${rv.token_limit_max||100000}" style="width:110px" onchange="saveLimitMax()"> tokens
   <span class="k" id="tlimit-usage"></span>
  </div>
  <div class="k" style="margin-top:8px">参考（本机实测）：普通群聊回复约 0.15万–0.3万 tokens/条（含上下文与人设）；长文/开思考约 0.5万–1万/条；看图另加约 0.1万–0.2万。例如每小时 30 万 ≈ 100–200 条普通回复。窗口 1–24 小时可调。</div></div>`;
 _usageCache=u;renderTrend();renderPurposes();
 if(tl&&tl.ok!==false)renderLimitUsage(tl);
}
// ---- 按用途用量表（PP-2）：三档切换，行序＝接口词表序；约花费/省多少
// 只在用户填了模型单价时出现（接口不给字段＝不留空壳）。
let _pRange='d30';
function setPurposeRange(r){_pRange=r;if(_usageCache)renderPurposes()}
function renderPurposes(){
 const u=_usageCache;if(!u)return;
 const hasPrice=!!(u.prices&&Object.keys(u.prices).length);
 const rows=(u.by_purpose_ranges&&u.by_purpose_ranges[_pRange])||u.by_purpose||[];
 const body=rows.map(x=>'<tr><td>'+esc(x.name)+'</td><td class="tabular-nums">'+x.calls+'</td>'
  +'<td class="tabular-nums">'+x.prompt.toLocaleString()+'</td><td class="tabular-nums">'+x.completion.toLocaleString()+'</td>'
  +'<td class="tabular-nums"><b>'+x.total.toLocaleString()+'</b></td>'
  +'<td class="tabular-nums">'+(x.call_ratio*100).toFixed(1)+'%</td>'
  +'<td class="tabular-nums">'+(x.token_ratio*100).toFixed(1)+'%</td>'
  +(hasPrice?'<td class="tabular-nums">'+(x.cost!=null?x.cost:'—')+'</td>'
   +'<td class="tabular-nums" title="按你填的单价估算，token 数按当前用途的用量">'+(x.save!=null?(x.save+'（假设换 '+esc(x.save_model)+'）'):'—')+'</td>':'')
  +'</tr>').join('');
 const el=document.getElementById('pu-body');
 if(el)el.innerHTML=body||'<tr><td colspan=9 class="k">暂无调用记录</td></tr>';
 ['d30','d7','today'].forEach(id=>{const b=document.getElementById('pp_'+id);if(b)b.style.borderColor=(id===_pRange)?'var(--acc)':'transparent'});
}
function getEntries(){return window._mEntries||[]}
function getChain(){return chainOf(getEntries())}
async function saveModels(){await saveKV('/api/config',{models:getChain()},'模型链已保存（agent 已热加载）')}
async function saveThinking(){
 const th={};
 const dv=$('#thdef')?$('#thdef').value:'high';
 th._default=dv==='off'?{enabled:false,level:'high'}:{enabled:true,level:dv};
 if($('#thauto'))th._auto=$('#thauto').checked;
 (window._mEntries||[]).forEach(e=>{
  if(e.think)th[e.model]=e.think==='off'?{enabled:false,level:'high'}:{enabled:true,level:e.think};
 });
 await saveKV('/api/config',{thinking:th},'思考设置已保存（已生效）')}
async function saveVisionModel(){await saveKV('/api/config',{vision_model:$('#vmodel').value.trim()},'视觉模型已保存（即时生效）')}
async function saveLeanCtx(on){await saveKV('/api/reply-config',{lean_ctx_enabled:on},on?'精简上下文已开启（平均省 30%~45% 消耗）':'已切换全量上下文（消耗约 +50%~80%，表现最佳）')}
async function pickBackupDir(){
 const r=await api('/api/pick-dir',{method:'POST'});
 if(r.ok&&r.dir){$('#bkdir').value=r.dir;await saveNight('backup_dir',r.dir)}}
let _backupBusy=false;   // 页面内防连点（服务端另有一道：同一时刻只跑一份备份）
async function backupNow(){
 // 照同步表情库的做法接进度卡（U-3b）：POST 立即回 {task:id}，卡片轮询到
 // 结束；失败在卡上如实显示那句 error，成功提示文件数
 if(_backupBusy){toast('备份正在进行中',false);return}
 _backupBusy=true;
 let r=null;
 try{r=await runTask('数据备份','/api/backup-now')}
 finally{_backupBusy=false}
 if(!r)return;
 if(r.ok===false){toast(r.error||'备份没有开始',false);return}
 toast('备份完成：'+(r.files??'?')+' 个文件（目录见运行日志）')}
// ---- 备份范围勾选（重要类取消弹强提醒）----
const BK_GROUPS=[
 {group:'persona',label:'人设与风格',critical:true,desc:'人设合集（含风格卡）+分对象路由+通用风格卡+自进化观察——机器人的性格本体，重建成本最高'},
 {group:'memory',label:'长期记忆',critical:true,desc:'对群友/好友的记忆——纯积累型数据，丢了无法再生'},
 {group:'config',label:'行为与开关配置',critical:false,desc:'回复模式/白名单/模型链/应用设置——丢了可手动重配'},
 {group:'voice',label:'语音音色',critical:false,desc:'克隆音色（索引+音频本体）+微调模型索引——微调模型文件太大只备索引'},
 {group:'plugins',label:'插件与导入数据',critical:false,desc:'插件启停与设置、各插件数据（热点历史/风格学习样本）、聊天导入库——丢了插件数据清零'},
 {group:'misc',label:'表情/成员画像/日报',critical:false,desc:'表情索引（图片本体不备）/成员画像/每日复盘日报/定时任务——丢了影响小或可再生'}];
async function bkGroupsRender(){
 const box=document.getElementById('bk-groups');
 if(!box)return;
 const a=await api('/api/app-config').catch(()=>({}));
 const excl=a.backup_excluded||[];
 box.innerHTML=BK_GROUPS.map(g=>'<label class="master" style="margin:4px 0"><input type="checkbox" data-bg="'+g.group+'" '+(excl.indexOf(g.group)<0?'checked':'')+' onchange="bkGroupToggle(this,\''+g.group+'\','+(g.critical?'true':'false')+')">'
  +' <span><b>'+g.label+'</b>'+(g.critical?'<span class="badge" style="background:#fff4e0;color:#b25e09;margin-left:6px">重要</span>':'')
  +'<div class="k" style="margin-top:2px">'+g.desc+'</div></span></label>').join('');
}
async function bkGroupToggle(el,group,critical){
 const a=await api('/api/app-config').catch(()=>({backup_excluded:[]}));
 let excl=a.backup_excluded||[];
 if(!el.checked){
  if(critical){
   const g=BK_GROUPS.find(x=>x.group===group);
   if(!await dlgConfirm({title:'⚠ 确认不备份「'+g.label+'」？',body:g.desc+'。\n\n这类数据是'+(group==='persona'?'机器人的性格本体（人设+风格长期积累）':'纯积累型记忆，无法再生')+'——一旦损坏/误删将无法恢复，强烈建议保持备份。\n\n确定要排除它吗？',okText:'仍然不备份',danger:true})) {el.checked=true;return}
  }
  if(excl.indexOf(group)<0)excl.push(group);
 }else{
  excl=excl.filter(x=>x!==group);
 }
 await saveKV('/api/app-config',{backup_excluded:excl},el.checked?'已恢复备份「'+BK_GROUPS.find(x=>x.group===group).label+'」':'已排除「'+BK_GROUPS.find(x=>x.group===group).label+'」——今后备份不再包含它');
}
async function restorePicker(){
 const d=await api('/api/backups').catch(()=>({backups:[]}));
 const list=d.backups||[];
 if(!list.length){toast('备份目录中没有可用的备份',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 const rows=list.map((b,i)=>'<label style="display:block;margin:6px 0"><input type="radio" name="rbsel" value="'+esc(b.name)+'"'+(i===0?' checked':'')+'> '+esc(b.name)+'（'+b.files+' 个文件 · '+new Date(b.mtime*1000).toLocaleString()+'）</label>').join('');
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:420px;max-height:80vh;overflow-y:auto"><h3>从备份恢复</h3>'
  +'<div class="dlg-body">选择一个备份，恢复会<b style="color:var(--err)">覆盖当前全部人设/记忆/配置/表情包索引等数据</b>（密钥不受影响）；端口、目录这类本机设置保持现在的。目录：'+esc(d.root||'')+'</div>'
  +'<div style="margin-top:10px">'+rows+'</div>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act dlg-danger">恢复此备份</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=ev=>{if(ev.target===m)close()};
 m.onkeydown=ev=>{if(ev.key==='Escape')close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const sel=(m.querySelector('input[name=rbsel]:checked')||{}).value;
  close();
  if(!sel)return;
  if(!await dlgConfirm({title:'确认恢复备份',body:'将用备份「'+sel+'」覆盖当前全部数据（人设、记忆、配置、表情包索引等）；端口、目录这类本机设置保持现在的。此操作不可撤销，确定继续？',okText:'覆盖并恢复',danger:true}))return;
  toast('正在恢复…');
  const r=await api('/api/backup-restore',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:sel})});
  if(r.ok===false){toast('恢复失败: '+(r.error||''),false);return}
  // 端口、目录这类本机设置没有跟着备份还原时多提一句（同机恢复、值都相同就不提）；
  // 有文件没能恢复时必须说出来并多留一会儿（原先只报恢复成功的个数，失败的那些一声不吭）
  const nk=(r.kept_host_keys||[]).length;
  const nf=(r.failed||[]).length;
  toast('已恢复 '+r.count+' 个文件（配置已即时生效；建议重启 agent 确认）'+(nk?'；其中 '+nk+' 项本机设置（端口、目录这些）保持本机现值，没有用备份里的':'')+(nf?'；有 '+nf+' 个文件没能恢复：'+(r.failed||[]).slice(0,5).join('、')+(nf>5?' 等':''):''),!nf,nf?8000:2600);
  load()}}
async function toggleDevCtrl(on){
 const box=document.getElementById('devon');
 if(on&&!await dlgConfirm({title:'开启设备操控',body:'⚠ 这是一项高危功能：开启后主人可以从 QQ 远程搜索、读取、发送你电脑上的文件。' + String.fromCharCode(10) + String.fromCharCode(10) + '已内置保护：仅主人可用、结果只发私聊、系统目录+你的保护目录不可触达、默认需动态授权码。' + String.fromCharCode(10) + String.fromCharCode(10) + '确定开启？',okText:'确认开启（我已了解风险）',danger:true})){
  if(box)box.checked=false;  // 取消：回滚勾选状态
  return;
 }
 const r=await saveKV('/api/app-config',{device_ctrl_enabled:on},on?'设备操控已开启':'设备操控已关闭');
 if(r.ok===false){if(box)box.checked=!on;return}  // 保存失败：回滚
 load()}

async function saveNight(key,val){
 const msg={review_time:'复盘时间',backup_enabled:'自动备份',backup_time:'备份时间',backup_dir:'备份目录'}[key]+'已更新（次日生效）';
 const r=await saveKV('/api/app-config',{[key]:key==='backup_dir'?String(val).trim():val},msg);
 if(r.ok!==false)load()}
let _trendRange='d30',_usageCache=null;
function setTrendRange(r){_trendRange=r;if(_usageCache){renderTrend()}}
function renderTrend(){
 const u=_usageCache;if(!u)return;
 let series;
 if(_trendRange==='today'){series=(u.hourly||[]).map(x=>({label:x.label,tokens:x.tokens}));}
 else{const n=_trendRange==='d7'?7:30;series=(u.daily||[]).slice(-n).map(x=>({label:x.date.slice(5),tokens:x.tokens}));}
 drawTrend(series);
 ['d30','d7','today'].forEach(id=>{const b=document.getElementById('tr_'+id);if(b)b.style.borderColor=(id===_trendRange)?'var(--acc)':'transparent'});
}
function drawTrend(series){
 const el=document.getElementById('trend');if(!el||!series.length)return;
 const W=el.clientWidth||900,H=170,P=30;
 const vals=series.map(d=>d.tokens);const max=Math.max(10,...vals);
 const step=(W-P*2)/Math.max(1,series.length-1);
 const pts=vals.map((v,i)=>[P+i*step,H-24-(v/max)*(H-52)]);
 const path=pts.map((p,i)=>(i?'L':'M')+p[0].toFixed(1)+' '+p[1].toFixed(1)).join(' ');
 const area=path+' L '+(P+(series.length-1)*step).toFixed(1)+' '+(H-24)+' L '+P+' '+(H-24)+' Z';
 const grid=[0,0.5,1].map(f=>'<line x1="'+P+'" y1="'+(H-24-f*(H-52)).toFixed(1)+'" x2="'+(W-P)+'" y2="'+(H-24-f*(H-52)).toFixed(1)+'" stroke="var(--border)" stroke-width="1"/>').join('');
 const labels=[0,0.5,1].map(f=>'<text x="'+(P-6)+'" y="'+(H-20-f*(H-52)).toFixed(1)+'" fill="var(--dim)" font-size="10" text-anchor="end">'+Math.round(max*f).toLocaleString()+'</text>').join('');
 const xi=[0,Math.floor(series.length/2),series.length-1].filter((v,i,a)=>a.indexOf(v)===i);
 const xticks=xi.map(i=>'<text x="'+(P+i*step).toFixed(1)+'" y="'+(H-8)+'" fill="var(--dim)" font-size="10" text-anchor="middle">'+(series[i]?series[i].label:'')+'</text>').join('');
 const dots=pts.map(p=>'<circle cx="'+p[0].toFixed(1)+'" cy="'+p[1].toFixed(1)+'" r="2.5" fill="var(--acc)"/>').join('');
 el.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:'+H+'px" role="img" aria-label="token调用趋势">'+grid+labels+xticks+
  '<path d="'+area+'" fill="var(--acc)" opacity="0.12"/><path d="'+path+'" fill="none" stroke="var(--acc)" stroke-width="2"/>'+dots+'</svg>';
}
function mv(i,d){const e=window._mEntries||[];const j=i+d;if(j<0||j>=e.length)return;[e[i],e[j]]=[e[j],e[i]];postChainReorder()}
async function postChainReorder(){await saveKVLoad('/api/config',{models:chainOf(window._mEntries||[])},'模型链已更新（agent 已热加载）')}
async function del(i){const e=window._mEntries||[];const m=e[i]&&e[i].model;
 if(!await dlgConfirm({title:'移除模型',body:'从降级链移除「'+(m||'')+'」？（链中剩余模型仍正常工作，可随时重新添加）',okText:'移除',danger:true}))return;
 e.splice(i,1);postChainReorder()}
async function pinModel(i,un){
 const e=(window._mEntries||[])[i];if(!e)return;
 const r=await api('/api/pin-model',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(un?{clear:true}:{kid:e.key||'main',model:e.model})}).catch(()=>null);
 if(!r||r.ok===false){toast((r&&r.error)||'操作失败（agent 未运行？）',false);return}
 toast(un?'已取消锁定，恢复自动切换':'已切换：下一条消息起使用 '+e.model+'（无视冷却）');
 load()}
function chainOf(entries){return entries.map(e=>(e.key||e.ctx||e.maxout||e.pricein||e.priceout)?{model:e.model,...(e.key?{key:e.key}:{}),...(e.ctx?{ctx:e.ctx}:{}),...(e.maxout?{max_out:e.maxout}:{}),...(e.pricein?{price_in:e.pricein}:{}),...(e.priceout?{price_out:e.priceout}:{})}:e.model)}
async function editModel(i){
 const creating=i<0;const e=creating?{model:'',key:'',ctx:'',think:'',maxout:'',pricein:'',priceout:''}:Object.assign({},window._mEntries[i]);
 const keysL=window._mKeys||[];
 const keyOpts='<option value=""'+(!e.key?' selected':'')+'>主 Key（未指定条目默认用）</option>'
  +keysL.map(k=>`<option value="${esc(k.id)}"${e.key===k.id?' selected':''}>${k.primary?'★ ':''}${esc(k.label||k.id)}（${esc(k.provider_label||'未设置供应商')}）</option>`).join('');
 const thOpts=['','off','high','low'].map(v=>'<option value="'+v+'"'+((e.think||'')===v?' selected':'')+'>'+({'' :'跟随默认','off':'关闭思考','high':'思考·高','low':'思考·低'})[v]+'</option>').join('');
 const row=(label,inner,hint)=>'<div style="margin-top:10px"><div class="k" style="margin-bottom:4px">'+label+'</div>'+inner+(hint?'<div class="k" style="margin-top:3px">'+hint+'</div>':'')+'</div>';
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:440px;max-height:86vh;overflow-y:auto"><h3>'+(creating?'添加模型':'编辑模型')+'</h3>'
  +row('模型名','<input id="em_model" value="'+esc(e.model)+'" placeholder="如 glm-5.3-flash" style="width:100%">')
  +row('API Key','<select id="em_key" class="mini" style="width:100%">'+keyOpts+'</select>','该条目用哪个 Key 调用（模型名需与 Key 的供应商匹配；生图/联网固定用智谱 Key）')
  +row('上下文档位（千 token）','<input id="em_ctx" type="number" min="4" max="128" value="'+(e.ctx||'')+'" placeholder="按模型默认（flash 系 128）" style="width:100%">','控制注入的对话历史与记忆规模；人设/风格/安全规则永不裁剪')
  +row('思考模式','<select id="em_th" class="mini" style="width:100%">'+thOpts+'</select>')
  +row('最大输出（tokens）','<input id="em_maxout" type="number" min="600" max="32768" step="256" value="'+(e.maxout||'')+'" placeholder="默认（按思考档 600–4096）" style="width:100%">','单次回复的输出上限（建议 600 以上；设太小会截断回复、丢失回复末尾的记忆标记）')
  +row('输入单价（每百万 token）','<input id="em_pricein" type="number" min="0" step="0.1" value="'+(e.pricein||'')+'" placeholder="留空＝不知道，不算钱" style="width:100%">','可选。只在用量页算「约花费 / 换模型大约省多少」用，单位随你的账单；机器人不读它、行为不变')
  +row('输出单价（每百万 token）','<input id="em_priceout" type="number" min="0" step="0.1" value="'+(e.priceout||'')+'" placeholder="留空＝不知道，不算钱" style="width:100%">','可选。同上；至少给一个模型填了单价，用量页才会出现花费估算列')
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">'+(creating?'添加':'保存')+'</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=ev=>{if(ev.target===m)close()};
 m.onkeydown=ev=>{if(ev.key==='Escape')close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const model=document.getElementById('em_model').value.trim().toLowerCase();
  const key=document.getElementById('em_key').value;
  const ctx=parseInt(document.getElementById('em_ctx').value)||0;
  const th=document.getElementById('em_th').value;
  const mo=parseInt(document.getElementById('em_maxout').value)||0;
  const pin=parseFloat(document.getElementById('em_pricein').value)||0;
  const pout=parseFloat(document.getElementById('em_priceout').value)||0;
  if(!model){toast('模型名不能为空',false);return}
  close();
  const ent={model,key,ctx:ctx?Math.max(4,Math.min(128,ctx)):'',think:th,maxout:mo?Math.max(256,Math.min(32768,mo)):'',
   pricein:pin>0?pin:'',priceout:pout>0?pout:''};
  if(creating){(window._mEntries=window._mEntries||[]).push(ent)}
  else{window._mEntries[i]=ent}
  const think=Object.assign({},window._mThink||{});
  if(th)think[model]=th==='off'?{enabled:false,level:'high'}:{enabled:true,level:th};
  else delete think[model];
  window._mThink=think;
  const r=await saveKV('/api/config',{models:chainOf(window._mEntries),thinking:think},(creating?'已添加 ':'已保存 ')+model+'（agent 已热加载）');
  load()}}
const _REACT_TABLE=[["129","👍 赞"],["4","😏 得意"],["2","😊 可爱"],["5","😭 流泪"],["8","😴 睡"],["63","🍉 吃瓜"],["74","🐶 狗头"]];
async function saveReaction(){
 const on=document.getElementById('rcton');
 const boxes=[...document.querySelectorAll('#rctemojis input[type=checkbox]')];
 const ems=boxes.filter(b=>b.checked).map(b=>b.value);
 if(on&&on.checked&&!ems.length){toast('至少保留 1 个表情（或直接关掉总开关）',false);load();return}
 const body={reaction_enabled:!!(on&&on.checked)};
 if(ems.length)body.reaction_emojis=ems;
 const r=await saveKV('/api/reply-config',body,'表情回应设置已保存（即时生效）');
 if(r.ok!==false)load();
}
async function vGroups(){
 const [g,c,gm,rv,gnr]=await Promise.all([
  api('/api/groups').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/group-modes').catch(()=>({modes:{}})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/group-names').catch(()=>({names:{}})),
 ]);
 _gmModes=gm.modes||{};_gmGlobal=c;rvState=rv;
 const gn=(gnr&&gnr.names)||{};
 const gname=x=>gn[String(x)]||'';
 const _ovs=Object.entries(_gmModes||{}).filter(([k,v])=>v&&
  ('proactive' in v||'proactive_probability' in v||'proactive_min_interval_sec' in v));
 const _ovLine=_ovs.length?`<div class="k" style="margin-top:6px">⚠ 以下群的分群主动设置优先于全局：${
  _ovs.map(([k,v])=>esc(gname(k)||k)+(v.proactive===false?'（主动已停用）':'')).join('、')}。全局调了没反应时先看这里。</div>`:'';
 const on=g.enabled!==false, allOn=!!g.allow_all, m=c.reply_mode||'standard';
 // daemon 实际生效状态一行说明（wl_state 来自 /status 同一条 proxy 路径；
 // 空 = daemon 没跑或版本旧，不显示）。wl_groups/wl_allow_all 是 daemon 可选
 // 容错字段：有就显示真实数量，没有就只说状态。
 const _wls=String(g.wl_state||''), _wle=String(g.wl_error||'');
 const _wlG=Array.isArray(g.wl_groups)?g.wl_groups.map(String):null;
 const _wlAll=(typeof g.wl_allow_all==='boolean')?g.wl_allow_all:null;
 let wlLine='';
 if(_wls==='default_all')wlLine='还没有群名单配置，机器人当前在所有群生效';
 else if(_wls==='default_groups')wlLine='还没有群名单配置，当前只在启动时指定的'+(_wlG?(' '+_wlG.length+' 个'):'')+'群生效';
 else if(_wls==='stale')wlLine='群名单文件读取失败，正在沿用上一份正常的配置'
  +((_wlAll!==null||_wlG)?('，当前实际生效：'+(_wlAll===true?'所有群':(_wlG?_wlG.length+' 个群':'白名单群'))):'')
  +(_wle?('：'+_wle):'');
 else if(_wls==='broken')wlLine='群名单文件读取失败，且没有可用的旧配置，机器人当前不在任何群生效'+(_wle?('：'+_wle):'');
 else if(_wls==='disabled')wlLine='群名单总开关已关闭，机器人不在任何群生效';
 else if(_wls==='file'&&!allOn&&!(g.groups||[]).length)wlLine='名单是空的：机器人不会在任何群生效';
 const _wlBad=(_wls==='stale'||_wls==='broken'||_wls==='disabled');
 const wlCardLine=wlLine?'<div class="k" style="margin:0 0 10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<span class="badge '+(_wlBad?'b-bad':'')+'" style="'+(_wlBad?'':'background:var(--tint);color:var(--dim)')+'">'+(_wlBad?'群名单':'当前生效')+'</span>'
  +'<span>'+esc(wlLine)+'</span></div>':'';
 const rows=(g.groups||[]).map((x,i)=>{
  const ov=_gmModes[x]||{};
  const cur=ov.paused?'paused':(ov.reply_mode||'');
  const opt=(v,t)=>`<option value="${v}"${cur===v?' selected':''}>${t}</option>`;
  const pcur=ov.paused?'x':(ov.proactive===true?'on':(ov.proactive===false?'off':''));
  const opt2=(v,t)=>`<option value="${v}"${pcur===v?' selected':''}>${t}</option>`;
  let params='';
  if(ov.reply_mode==='keyword'){
   params=`<div class="gm-sub">该群关键词（中英文逗号/顿号/空格分隔均可，覆盖全局；改完自动保存）：<input value="${esc((ov.keywords||_gmGlobal.keywords||[]).join(', '))}" style="width:230px" onchange="saveGmFieldFor('${esc(x)}','keywords',this)"></div>`;
  }else if(ov.reply_mode==='chat'){
   params=`<div class="gm-sub">插话概率 <input type="number" min="0" max="100" style="width:60px" value="${Math.round((ov.chat_probability??_gmGlobal.chat_probability??0.5)*100)}" onchange="saveGmFieldFor('${esc(x)}','chat_probability',this)">%
   　最小间隔 <input type="number" min="0" max="3600" style="width:68px" value="${ov.chat_min_interval_sec??_gmGlobal.chat_min_interval_sec??45}" onchange="saveGmFieldFor('${esc(x)}','chat_min_interval_sec',this)"> 秒（仅该群生效）</div>`;
  }
  if(ov.proactive===true||'proactive_probability' in ov||'proactive_min_interval_sec' in ov){
   params+=`<div class="gm-sub">该群主动：概率 <input type="number" min="0" max="100" style="width:56px" value="${Math.round((ov.proactive_probability??rv.proactive_groups_probability??0.1)*100)}" onchange="saveGmProNum('${esc(x)}','proactive_probability',(parseInt(this.value)||0)/100)">%
   　周期 每 <input type="number" min="5" max="1440" style="width:60px" value="${Math.round((ov.proactive_min_interval_sec??rv.proactive_groups_min_interval_sec??1800)/60)}" onchange="saveGmProNum('${esc(x)}','proactive_min_interval_sec',(parseInt(this.value)||30)*60)"> 分钟（仅该群；未修改时跟随全局）</div>`;
  }
  const nameLine=(x)=>'<div class="gm-sub k" style="margin-top:2px;opacity:.85;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(gname(x))+'">🏷 '+esc(gname(x)||'群名未获取（机器人需在该群内）')+'</div>';
  return `<div class="gm-wrap"><div class="row"><span class="no">${i+1}.</span>
   <input class="gin" value="${esc(x)}" data-i="${i}" style="flex:1;min-width:110px" placeholder="群号" onchange="saveGroups()">
   <select class="mini" style="width:116px;flex:none" title="该群回复模式" onchange="rowGmMode(this)">
    ${opt('','跟随全局')}${opt('standard','标准')}${opt('keyword','关键词')}${opt('chat','闲聊')}${opt('paused','暂停回应')}
   </select>
   <select class="mini" style="width:96px;flex:none" title="该群是否参与主动发消息" onchange="rowGmPro(this)">
    ${opt2('','跟随')}${opt2('on','主动开')}${opt2('off','主动关')}
   </select>
   <button class="act ghost" onclick="delg(${i})">删除</button></div>${nameLine(x)}${params}</div>`;
 }).join('');
 const modeCard=(v,title,desc)=>`<div class="card rm ${m===v?'on':''}" onclick="pickMode('${v}')">
  <b>${title}</b>${m===v?' <span class="badge b-ok">当前</span>':''}<div class="k" style="margin-top:5px">${desc}</div></div>`;
 $('#view').innerHTML=head('回应群消息总开关、回复模式与群白名单')+saveHint(_SAVE_HINT)+
 `<div class="card"><label class="master"><input type="checkbox" id="genabled" ${on?'checked':''} onchange="saveGroupEnabled(this.checked)">
  <span><b>回应群消息</b><div class="k" style="margin-top:3px">总开关：关闭后机器人不再回应任何群消息（私聊不受影响，适合只想私聊用的场景）；改动即时生效</div></span></label></div>
 <div class="${on?'':'dimmed'}">
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center">回复模式<span class="badge" style="background:var(--tint);color:var(--dim)">全局通用默认</span>（决定机器人在群里什么时候说话，仅对群生效；每个群可在下方白名单行内单独覆盖）</div>
  <div class="rmgrid">
   ${modeCard('standard','标准模式','只有被 @ 或回复机器人时才说话')}
   ${modeCard('keyword','关键词模式','标准模式基础上，群消息包含关键词也会触发回复')}
   ${modeCard('chat','闲聊模式','群里任何聊天都可能插话：按概率抽样 + 最小间隔防刷屏')}
  </div>
  ${m==='keyword'?`<div style="margin-top:12px"><div class="k">关键词（中英文逗号/顿号/空格分隔均可，包含即触发；改完自动保存）</div>
   <input id="kwedit" style="width:100%;margin-top:6px" value="${esc((c.keywords||[]).join(', '))}" onchange="saveKw()"></div>`:''}
  ${m==='chat'?`<div style="margin-top:12px">
   <div class="k">插话概率：<b id="pval">${Math.round((c.chat_probability||0)*100)}%</b>（100%=每条都回；拖完松手即保存）</div>
   <input type="range" id="pslide" min="0" max="100" value="${Math.round((c.chat_probability||0)*100)}" style="width:100%;margin-top:6px"
    oninput="$('#pval').textContent=this.value+'%'" onchange="saveProb()">
   <div class="k" style="margin-top:10px">两次主动搭话最小间隔（秒）：<input id="mintv" type="number" min="0" max="3600" value="${c.chat_min_interval_sec??45}" class="mini" style="width:90px" onchange="saveIntv()"></div>
   <div style="margin-top:10px"><label class="master"><input type="checkbox" id="intr" ${c.chat_interesting?'checked':''} onchange="saveCk('chat_interesting',this.checked,'感兴趣判定')">
    <span><b>感兴趣才回</b><div class="k" style="margin-top:2px">AI 按人设判断这条消息值不值得接话，不感兴趣就静默；关闭则纯随机</div></span></label></div>
  <div style="margin-top:8px"><label class="master"><input type="checkbox" id="anti" ${c.chat_anti_interrupt!==false?'checked':''} onchange="saveCk('chat_anti_interrupt',this.checked,'防插嘴')">
    <span><b>防插嘴</b><div class="k" style="margin-top:2px">结合上下文判断：与自己无关的话题、他人之间正在讨论的对话、无人叫你时保持沉默；开启时覆盖上一项，判定更严格</div></span></label></div>
  </div>`:''}
 </div>
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">主动发消息<span class="badge" style="background:var(--tint);color:var(--dim)">全局通用默认</span>（每个群可在下方白名单行内单独覆盖）</div>
  <label class="master"><input type="checkbox" ${rv.proactive_groups_enabled?'checked':''} onchange="savePro('proactive_groups_enabled',this.checked)">
   <span><b>允许机器人主动在群里发消息</b><div class="k" style="margin-top:3px">开启后机器人会不定期根据最近对话、当前时间、记忆主动开个话头：只选最近 6 小时内有活动的白名单群；安静模式/暂停/群暂停回应/限额停响应时都不发；发送前过复读与脏话守卫</div></span></label>
  ${proCard('groups')}
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.nudge_group_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{nudge_group_enabled:this.checked},'群聊追问已'+(this.checked?'开启':'关闭'))">
   <span><b>群聊冷场追问</b><div class="k" style="margin-top:3px">机器人在群里说话没人接时，也像真人那样轻轻追一句。默认关——群里冷场很正常，追多了容易尬也容易被当刷屏。开启后也只选允许主动发消息的群（白名单内、未暂停、该群没单独关主动），每轮最多追一次，判定比私聊保守得多（多数情况选择不说话）。沉默窗口沿用私聊追问的设置</div></span></label></div>
  <div style="margin-top:8px"><label>总量上限：所有群+私聊合计每小时最多 <input type="number" min="0" max="60" value="${rv.proactive_hourly_cap??2}" style="width:52px" onchange="saveProNum('hourly_cap',(isNaN(parseInt(this.value))?2:parseInt(this.value)),'总量上限')"> 条（0=不限；各群各自计时容易叠加，这个上限封住整体频率）</label></div>
   ${_ovLine}
   <div class="k" style="margin-top:6px">例：30 分钟 + 10% ≈ 平均每 5 小时主动说一句。私聊的设置在「私聊消息」页，互不影响。</div></div>
  <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">表情回应<span class="badge" style="background:var(--tint);color:var(--dim)">小黄脸</span></div>
   <label class="master" style="margin-bottom:8px"><input type="checkbox" id="rcton" ${rv.reaction_enabled!==false?'checked':''} onchange="saveReaction()">
    <span><b>允许机器人打表情回应</b><div class="k" style="margin-top:3px">像真人一样给消息挂 QQ 小黄脸（右键消息→表情回应那个）：她看到好玩/离谱/不用正经接话的消息时会顺手挂一个，偶尔代替打字。只对上方白名单里的群生效。</div></span></label>
   <div class="k" style="margin-bottom:6px">可以打哪些表情（勾选即时生效，至少留 1 个；不勾的她会完全不知道存在）：</div>
   <div style="display:flex;gap:8px;flex-wrap:wrap" id="rctemojis">
    ${_REACT_TABLE.map(e=>`<label style="display:flex;gap:5px;align-items:center;padding:5px 10px;border:1.5px solid ${(rv.reaction_emojis||[]).includes(e[0])?'#1a7f37':'var(--line)'};border-radius:8px;background:${(rv.reaction_emojis||[]).includes(e[0])?'#f0faf0':'transparent'};cursor:pointer"><input type="checkbox" value="${e[0]}" ${(rv.reaction_emojis||[]).includes(e[0])?'checked':''} onchange="saveReaction()"> ${e[1]}</label>`).join('')}
   </div></div>
  <div class="card">
  ${wlCardLine}
  <label class="master" style="margin-bottom:8px"><input type="checkbox" id="allowall" ${allOn?'checked':''} onchange="saveGroups(true)">
   <span><b>响应所有群</b><div class="k" style="margin-top:3px">开启后忽略下方白名单；关闭即恢复白名单，列表保留不丢</div></span></label>
  <div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">白名单群与分群模式<span class="badge" style="background:var(--tint);color:var(--dim)">每行可覆盖全局</span><span>机器人只在列表内群响应；模式下拉=该群回复模式，主动下拉=该群是否参与主动发消息（跟随全局=用上方全局设置，暂停回应=该群一切回应停止（@也不回）但群保留在列表、随时切回；改动即时生效${allOn?'；当前被上面的开关覆盖':''}）</span></div>
  <div class="chain" style="margin-top:10px;${allOn?'opacity:.45':''}">
   <div class="row" style="background:transparent;border:0;padding:2px 12px"><span class="no"></span>
    <span class="k" style="flex:1;min-width:110px">群号</span>
    <span class="k" style="width:116px;flex:none">回复模式</span>
    <span class="k" style="width:96px;flex:none">主动发消息</span>
    <span class="k" style="width:52px;flex:none">操作</span></div>
   ${rows||'<i class="k">空（无白名单生效）</i>'}</div>
  <div style="margin-top:10px;display:flex;gap:8px"><input id="newg" placeholder="群号，如 123456789" onkeydown="if(event.key==='Enter')addg()"><button class="act" onclick="addg()">添加</button></div></div>
 </div>`;
}
async function vPrivate(){
 const [c,rv,fnr]=await Promise.all([
  api('/api/private-config').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/friend-names').catch(()=>({names:{}})),
 ]);
 const fn=(fnr&&fnr.names)||{};
 const fname=x=>fn[String(x)]||'';
 const on=c.enabled, all=c.allow_all;
 rvState=rv;
 const rows=(c.qq_whitelist||[]).map((x,i)=>`<div class="row"><span class="no">${i+1}.</span>
  <input value="${esc(x)}" data-i="${i}" style="flex:1;min-width:100px" placeholder="QQ号" onchange="savePrivate()">
  <span class="k" style="flex:none;max-width:130px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(fname(x))||'昵称未获取（需是机器人好友）'}">${esc(fname(x))||'<i>未获取</i>'}</span>
  <button class="act ghost" onclick="delpq(${i})">删除</button></div>`).join('');
 $('#view').innerHTML=head('私聊回应开关与私信白名单（私聊始终全部回复，无需回复模式）')+saveHint(_SAVE_HINT)+
 `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">主动发消息<span class="badge" style="background:var(--tint);color:var(--dim)">全局通用</span>（对所有可私聊对象生效；与群聊设置互不影响）</div>
  <label class="master"><input type="checkbox" ${rv.proactive_private_enabled?'checked':''} onchange="savePro('proactive_private_enabled',this.checked)">
   <span><b>允许机器人主动私聊</b><div class="k" style="margin-top:3px">只发给私信白名单内、最近 6 小时聊过的人（与「回应私信」开关互不影响，回复所有人的私信开启时也不会主动打扰陌生人）；安静模式/暂停/限额时都不发</div></span></label>
  ${proCard('private')}
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.nudge_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{nudge_enabled:this.checked},'主动追问已'+(this.checked?'开启':'关闭'))">
   <span><b>聊到一半的主动追问</b><div class="k" style="margin-top:2px">和对方私聊着、对方忽然不说话了——沉默一会儿后机器人会像真人那样主动追问一句（具体说什么由人设和当时的对话决定）。每轮最多追问 <input type="number" min="1" max="5" value="${rv.nudge_max_strikes??2}" style="width:44px" onchange="saveKVLoad('/api/reply-config',{nudge_max_strikes:Math.max(1,Math.min(5,parseInt(this.value)||2))},'追问次数已更新')"> 次；对方回复即重新计时。沉默 <input type="number" min="30" max="1800" value="${rv.nudge_delay_min_sec??150}" style="width:60px" onchange="saveKVLoad('/api/reply-config',{nudge_delay_min_sec:Math.max(30,Math.min(1800,parseInt(this.value)||150))},'追问延迟已更新')"> 秒后开始（实际会在一个小区间内随机，更自然）。安静模式/禁用时段时不追</div></span></label></div>
 </div> <div class="card">
  <label class="master" style="margin-bottom:8px"><input type="checkbox" id="penabled" ${on?'checked':''} onchange="savePrivate()">
   <span><b>回应私信</b><div class="k" style="margin-top:3px">默认关闭；开启后机器人会回复私聊消息（主人本人的私聊不受这个开关限制）</div></span></label>
  <div class="${on?'':'dimmed'}">
  <label class="master"><input type="checkbox" id="pallowall" ${all?'checked':''} onchange="savePrivate()">
   <span>回复所有人的私信<div class="k" style="margin-top:3px">关闭后仅回复下方白名单中的 QQ 号（主人除外）</div></span></label>
 </div></div>
 <div class="card ${((on&&!all)?'':'dimmed')}"><div class="k">私信白名单（仅回复列表内 QQ 号的私信，改动即时生效${all?'；当前被上面的"回复所有人"覆盖，列表保留不丢':''}）</div>
  <div class="chain" style="margin-top:10px">${rows||'<i class="k">空（未配置任何 QQ，将无人可私聊触发）</i>'}</div>
  <div style="margin-top:10px;display:flex;gap:8px"><input id="newpq" placeholder="QQ号，如 987654321" onkeydown="if(event.key==='Enter')addpq()"><button class="act" onclick="addpq()">添加</button></div></div>
 <div class="card"><label class="master"><input type="checkbox" id="ptyping" ${c.typing_enabled?'checked':''} onchange="saveTyping()"> <b>「正在输入…」拟真</b><div class="k" style="margin-top:3px">私聊回复前，对方聊天栏会先显示「对方正在输入…」，像真人打字一样停顿几秒再发出（仅私聊有效，QQ 群聊无此显示）；显示时长建议 2-3 秒——太长像卡了，太短没意义</div></label>
  <div class="${c.typing_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;margin-top:8px">
   <span class="k">显示时长</span><input type="number" id="ptype-sec" min="1" max="10" value="${c.typing_seconds||2}" style="width:60px" onchange="saveTyping()"><span class="k">秒（1–10）</span>
   <span class="k" id="ptyping-msg"></span></div></div>`;
}
function getPQ(){return [...document.querySelectorAll('.chain input')].map(x=>x.value.trim()).filter(x=>/^\d{5,12}$/.test(x))}
async function saveTyping(){
 const body={typing_enabled:$('#ptyping').checked,
             typing_seconds:parseInt($('#ptype-sec').value)||2};
 const r=await api('/api/private-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const el=document.getElementById('ptyping-msg');
 if(el)el.textContent=r.ok?'已保存 ✓（即时生效）':'保存失败';
}
async function savePrivate(){
 const body={enabled:$('#penabled').checked,allow_all:$('#pallowall').checked,qq_whitelist:getPQ()};
 const r=await api('/api/private-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 toast(r.ok?'私聊白名单已生效（'+getPQ().length+' 个 QQ）':'保存失败: '+(r.error||''),r.ok!==false)
}
async function delpq(i){const c=getPQ();const q=c[i];c.splice(i,1);
 if(!await dlgConfirm({title:'移除私聊白名单',body:'移除 QQ '+q+'？机器人将不再回复该账号的私信（可随时重新添加）。',okText:'移除',danger:true}))return;
 postPQ(c)}
async function postPQ(c){const a=await api('/api/private-config');await api('/api/private-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:a.enabled,allow_all:a.allow_all,qq_whitelist:c})});await api('/api/friend-names?refresh=1').catch(()=>{});load()}
function addpq(){const v=$('#newpq').value.trim();if(!v)return;const c=getPQ();c.push(v);postPQ(c)}
function getGroups(){return [...document.querySelectorAll('.chain input.gin')].map(x=>x.value.trim()).filter(x=>/^\d{5,12}$/.test(x))}
async function saveGroupEnabled(on){
 const g=await api('/api/groups');
 await api('/api/groups',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on,allow_all:!!g.allow_all,groups:g.groups||[]})});
 toast(on?'已开启回应群消息（已生效）':'已关闭：机器人不再回应任何群消息（已生效，私聊不受影响）');load()}
async function saveGroups(fromToggle){
 const cur=await api('/api/groups');
 const c=getGroups();
 if(!c.length&&(cur.groups||[]).length&&!fromToggle){
  if(!await dlgConfirm({title:'清空白名单',body:'白名单即将清空（现有 '+(cur.groups||[]).length+' 个群），机器人将不再回应任何群消息。确定？',okText:'清空',danger:true}))return}
 const r=await api('/api/groups',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:cur.enabled!==false,allow_all:$('#allowall')?$('#allowall').checked:!!cur.allow_all,groups:c})});
 // 文件本来坏着（stale/broken）时：这次保存就是修复动作，daemon 读到新文件即恢复
 const _wlsNow=String(cur.wl_state||'');
 toast(r.ok===false?('保存失败: '+(r.error||'')):((_wlsNow==='stale'||_wlsNow==='broken')?((c.length||0)+' 个群已保存，几秒内生效'):((c.length||0)+' 个群已生效')),r.ok!==false);
 if(fromToggle)load()}
async function delg(i){const c=getGroups();const gid=c[i];c.splice(i,1);
 if(!gid||!await dlgConfirm({title:'删除白名单群',body:'删除群 '+gid+'？机器人将不再响应该群消息'+(_gmModes[gid]?(String.fromCharCode(10)+'注意：该群已配置分群模式覆盖，将一并清除（重新添加后需重配）'):'')+'。',okText:'删除',danger:true}))return;
 postGroupsReorder(c);
 if(gid&&_gmModes[gid])api('/api/group-modes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({chat_id:gid,override:null})})}
async function postGroupsReorder(c){const a=await api('/api/groups');await api('/api/groups',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:a.enabled!==false,allow_all:a.allow_all,groups:c})});await api('/api/group-names?refresh=1').catch(()=>{});load()}
function addg(){const v=$('#newg').value.trim();if(!v)return;const c=getGroups();c.push(v);postGroupsReorder(c)}
let _gmModes={},_gmGlobal={};
const _GM_ROW_NAME={standard:'标准模式',keyword:'关键词模式',chat:'闲聊模式',paused:'暂停回应（@也不回，随时切回）'};
async function rowGmMode(sel){
 const gid=sel.closest('.gm-wrap').querySelector('input.gin').value.trim();
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效：先修正行内群号再设置模式',false);sel.value='';return}
 const v=sel.value;
 if(v===''){
  const r=await saveKV('/api/group-modes',{chat_id:gid,override:null},'群 '+gid+' 已恢复跟随全局（已生效）');
  if(r.ok!==false)load();return}
 const ov=v==='paused'?{paused:true}:{reply_mode:v};
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:ov},'群 '+gid+'：'+_GM_ROW_NAME[v]+'（已生效）');
 if(r.ok!==false)load();
}
async function saveGmFieldFor(gid,f,el){
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效',false);return}
 const names={keywords:'关键词',chat_probability:'插话概率',chat_min_interval_sec:'最小间隔'};
 const ov={};
 if(f==='keywords')ov.keywords=el.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
 if(f==='chat_probability')ov.chat_probability=(parseInt(el.value)||0)/100;
 if(f==='chat_min_interval_sec')ov.chat_min_interval_sec=parseInt(el.value)||0;
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:ov},names[f]+'已生效（仅群 '+gid+'）');
 if(r.ok!==false)_gmModes[gid]=Object.assign({},_gmModes[gid],ov);
}
// ---------------- 群管理（0.5.16：定时禁言/关键词撤回禁言/群公告/快捷禁言；分群+批量两页） ----------------
var __GA={groups:{},names:{},sel:'',notices:[],tab:'single',picked:{},chat:false};
function __gaTabBar(){return '<div style="display:flex;gap:8px;margin-bottom:10px;align-items:center;flex-wrap:wrap">'
 +'<button class="act'+(__GA.tab==='single'?'':' ghost')+'" style="margin:0" onclick="__GA.tab=\'single\';load()">分群管理</button>'
 +'<button class="act'+(__GA.tab==='batch'?'':' ghost')+'" style="margin:0" onclick="__GA.tab=\'batch\';load()">批量管理</button>'
 +'<span class="k" style="font-size:12px">（批量=选多群统一设置/群发公告）</span>'
 +'<label class="k" style="margin-left:auto;font-size:12.5px;cursor:pointer" title="开启后主人在私聊/群聊里自然指挥机器人执行群管（仅主人可用，绝不主动执行）"><input type="checkbox" id="ga-chat" '+(__GA.chat?'checked':'')+' onchange="__gaChatToggle(this)"> 对话群管<span style="font-size:11px;color:var(--fg-dim)">（主人自然语言指挥）</span></label></div>'}
async function __gaChatToggle(el){
 const r=await api('/api/gadmin-chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:el.checked})}).catch(()=>({ok:false}));
 if(r&&r.ok){__GA.chat=!!r.enabled;toast(__GA.chat?'对话群管已开启：主人可在私聊/群聊里自然指挥（发公告/禁言/撤回）':'对话群管已关闭');}
 else{el.checked=!el.checked;toast('设置失败',false);}
}
async function vGroupAdmin(){
 const d=await api('/api/gadmin').catch(()=>({ok:false}));
 if(d&&d.ok){__GA.groups=d.groups||{};__GA.names=d.names||{};__GA.chat=!!d.chat_enabled;}
 if(!__GA.sel){const ks=Object.keys(__GA.names);__GA.sel=ks[0]||'';}
 const gids=Object.keys(__GA.names);
 if(!gids.length){$('#view').innerHTML=head('群管理')+'<div class="card">机器人还没加入任何群（或群列表未加载）。</div>';return;}
 if(__GA.tab==='batch')return vGroupAdminBatch(gids);
 const sel=__GA.sel, cfg=__GA.groups[sel]||{}, sc=cfg.sched_ban||{};
 const opts=gids.map(g=>'<option value="'+esc(g)+'" '+(g===sel?'selected':'')+'>'+esc((__GA.names[g]||'')+' ('+g+')')+'</option>').join('');
 const notList=(__GA.notices||[]).map((n,i)=>'<div style="border:1px solid var(--line);border-radius:6px;padding:7px;margin:5px 0">'
  +'<span class="k mono" style="font-size:11px">'+esc(n.ts?new Date(n.ts*1000).toLocaleString():'')+'</span>'
  +(n.sender?'<span class="k mono" style="font-size:11px"> 发布者QQ:'+esc(n.sender)+'</span>':'')
  +(n.n_img?'<span class="k" style="font-size:11px"> ['+n.n_img+'图]</span>':'')
  +'<div class="k" style="white-space:pre-wrap;font-size:12.5px;margin-top:4px">'+esc((n.text||'（无文字）').slice(0,400))+'</div></div>').join('');
 $('#view').innerHTML=__gaTabBar()+head('群管理')
 +'<div class="card"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
 +'<label class="k">目标群 <select onchange="__GA.sel=this.value;__GA.notices=[];load()">'+opts+'</select></label>'
 +'<span class="k" style="font-size:12px">⚠ 管理操作要求机器人是该群管理员，否则接口会报权限错误</span></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>定时全群禁言</b> <span class="k" style="font-size:12px">（到点自动开/关全体禁言；支持跨午夜，如 23:00→08:00）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap" class="k">'
 +'<label><input type="checkbox" id="ga-sc-on" '+(sc.on?'checked':'')+'> 启用</label>'
 +'<label>禁言于 <input type="time" id="ga-sc-mute" value="'+esc(sc.mute_hhmm||'23:00')+'"></label>'
 +'<label>解除于 <input type="time" id="ga-sc-unmute" value="'+esc(sc.unmute_hhmm||'08:00')+'"></label>'
 +'<button class="act" style="margin:0" onclick="__gaSave()">保存全部群管设置</button><span class="k" id="ga-msg"></span></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>关键词撤回</b> <span class="k" style="font-size:12px">（消息含任一关键词 → 自动撤回）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;margin-bottom:6px" class="k"><label><input type="checkbox" id="ga-kr-on" '+(cfg.kw_recall_on?'checked':'')+'> 启用</label></div>'
 +'<textarea id="ga-kr" style="min-height:56px" placeholder="关键词，逗号/换行分隔（如：广告、博彩、刷单）">'+esc((cfg.kw_recall||[]).join('、'))+'</textarea></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>关键词禁言</b> <span class="k" style="font-size:12px">（消息含任一关键词 → 撤回并禁言发送者）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:6px" class="k">'
 +'<label><input type="checkbox" id="ga-km-on" '+(cfg.kw_mute_on?'checked':'')+'> 启用</label>'
 +'<label>禁言 <input type="number" id="ga-km-min" min="1" max="43200" style="width:64px" value="'+(cfg.kw_mute_min||10)+'"> 分钟</label></div>'
 +'<textarea id="ga-km" style="min-height:56px" placeholder="关键词，逗号/换行分隔">'+esc((cfg.kw_mute_words||[]).join('、'))+'</textarea></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>群公告</b> <span class="k" style="font-size:12px">（编辑后发送即发布新公告；QQ 群通常同时只保留一条最新公告）</span></div>'
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px">'
 +'<button class="act ghost" style="margin:0" onclick="__gaNoticeGet()">查看当前公告</button>'
 +'<button class="act" style="margin:0" onclick="__gaNoticeSend()">发送公告</button><span class="k" id="ga-nmsg"></span></div>'
 +'<textarea id="ga-notice" style="min-height:90px" placeholder="公告内容（发送前会弹确认）"></textarea>'
 +'<div id="ga-notices" style="margin-top:8px">'+(notList||'')+'</div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>快捷操作</b> <span class="k" style="font-size:12px">（立即执行；有确认弹窗）</span></div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<button class="act ghost danger" style="margin:0" onclick="__gaWholeBan(true)">立即全群禁言</button>'
 +'<button class="act ghost" style="margin:0" onclick="__gaWholeBan(false)">解除全群禁言</button>'
 +'<span class="k">| 手动禁言成员：</span><input id="ga-mb-uid" placeholder="QQ号" style="width:120px">'
 +'<input id="ga-mb-min" type="number" min="0" max="43200" placeholder="分钟(0=解禁)" style="width:110px">'
 +'<button class="act ghost danger" style="margin:0" onclick="__gaMemberBan()">禁言</button></div></div>';
}
// 批量管理页：多选群 → 统一应用设置 / 群发公告
async function vGroupAdminBatch(gids){
 const chips=gids.map(g=>'<span class="k ga-bchip" data-g="'+esc(g)+'" onclick="__gaPick(this)" style="padding:2px 10px;border:1px solid var(--line);border-radius:14px;cursor:pointer;font-size:12.5px">'+esc((__GA.names[g]||'')+ '('+g+')')+'</span>').join('');
 const n=Object.keys(__GA.picked).filter(k=>__GA.picked[k]).length;
 $('#view').innerHTML=__gaTabBar()+head('群管理 · 批量')
 +'<div class="card"><div style="margin-bottom:6px"><b>选择群</b> <span class="k" style="font-size:12px">（点击增减，已选 <b id="ga-bn">'+n+'</b> 个）</span></div>'
 +'<div style="display:flex;gap:6px;flex-wrap:wrap">'+chips+'</div>'
 +'<div style="display:flex;gap:8px;margin-top:8px"><button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="__gaPickAll(true)">全选</button>'
 +'<button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="__gaPickAll(false)">清空</button></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>批量群发公告</b> <span class="k" style="font-size:12px">（同一内容发到上面所选的每个群；各群独立弹不弹确认由下方开关决定）</span></div>'
 +'<textarea id="ga-b-notice" style="min-height:90px" placeholder="公告内容"></textarea>'
 +'<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:6px" class="k">'
 +'<label><input type="checkbox" id="ga-b-confirm" checked> 逐群确认（关=一次确认直接全发）</label>'
 +'<button class="act" style="margin:0" onclick="__gaBatchNotice()">向所选群发送公告</button><span class="k" id="ga-bmsg"></span></div></div>'
 +'<div class="card"><div style="margin-bottom:6px"><b>批量应用群管设置</b> <span class="k" style="font-size:12px">（把下面的定时禁言/关键词设置覆盖应用到所选的每个群；不动未勾选的项）</span></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:6px" class="k">'
 +'<label><input type="checkbox" id="ga-b-apply-sc"> 应用定时禁言</label>'
 +'<label><input type="checkbox" id="ga-b-apply-kw"> 应用关键词设置</label></div>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap" class="k">'
 +'<label><input type="checkbox" id="ga-b-sc-on"> 启用定时禁言</label>'
 +'<label>禁言于 <input type="time" id="ga-b-sc-mute" value="23:00"></label>'
 +'<label>解除于 <input type="time" id="ga-b-sc-unmute" value="08:00"></label></div>'
 +'<textarea id="ga-b-kr" style="min-height:44px;margin-top:6px" placeholder="关键词撤回（逗号/换行分隔；留空=清空该列表）"></textarea>'
 +'<textarea id="ga-b-km" style="min-height:44px;margin-top:6px" placeholder="关键词禁言（逗号/换行分隔；留空=清空该列表）"></textarea>'
 +'<div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:6px" class="k">'
 +'<label>禁言 <input type="number" id="ga-b-km-min" min="1" max="43200" style="width:64px" value="10"> 分钟</label>'
 +'<button class="act" style="margin:0" onclick="__gaBatchApply()">应用到所选群</button><span class="k" id="ga-bmsg2"></span></div></div>';
}
function __gaPick(el){const g=el.dataset.g;__GA.picked[g]=!__GA.picked[g];
 el.style.borderColor=__GA.picked[g]?'var(--acc,#4f7cff)':'var(--line)';
 el.style.background=__GA.picked[g]?'rgba(79,124,255,.12)':'';
 const n=Object.keys(__GA.picked).filter(k=>__GA.picked[k]).length;
 const bn=document.getElementById('ga-bn');if(bn)bn.textContent=n;}
function __gaPickAll(on){document.querySelectorAll('.ga-bchip').forEach(el=>{
 __GA.picked[el.dataset.g]=on;
 el.style.borderColor=on?'var(--acc,#4f7cff)':'var(--line)';
 el.style.background=on?'rgba(79,124,255,.12)':'';});
 const bn=document.getElementById('ga-bn');if(bn)bn.textContent=Object.keys(__GA.picked).filter(k=>__GA.picked[k]).length;}
function __gaPickedList(){return Object.keys(__GA.picked).filter(k=>__GA.picked[k]);}
async function __gaBatchNotice(){
 const sel=__gaPickedList();
 const content=(document.getElementById('ga-b-notice').value||'').trim();
 if(!sel.length){toast('先选择要发送的群',false);return;}
 if(!content){toast('公告内容为空',false);return;}
 const needConfirm=document.getElementById('ga-b-confirm').checked;
 if(!await dlgConfirm({title:'⚠ 批量发送群公告',body:'将把同一段公告发送到 '+sel.length+' 个群：\n'
  +(sel.map(g=>esc((__GA.names[g]||'')+'('+g+')')).join('、').slice(0,300))+'\n\n公告内容：\n'+content.slice(0,200)+'\n\n确认发送？',okText:'发送'}))return;
 const msg=document.getElementById('ga-bmsg');msg.textContent='发送中…';
 const okList=[],failList=[];
 for(const g of sel){
  if(needConfirm&&sel.length>1&&!await dlgConfirm({title:'⚠ 发送到 '+esc((__GA.names[g]||'')+' ('+g+')'),body:content.slice(0,150)+'\n\n发送到这个群？',okText:'发送'}))continue;
  const r=await api('/api/notice-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:g,content})}).catch(()=>({ok:false}));
  (r&&r.ok?okList:failList).push(g);
 }
 msg.textContent='完成：成功 '+okList.length+(failList.length?('，失败 '+failList.length+'（'+failList.join('、')+'，多为无管理员权限）'):'');
 toast('公告群发完成：成功'+okList.length+(failList.length?'/失败'+failList.length:''),!failList.length);
}
async function __gaBatchApply(){
 const sel=__gaPickedList();
 if(!sel.length){toast('先选择要应用的群',false);return;}
 const applySc=document.getElementById('ga-b-apply-sc').checked;
 const applyKw=document.getElementById('ga-b-apply-kw').checked;
 if(!applySc&&!applyKw){toast('至少勾选一项要应用的设置',false);return;}
 const kr=(document.getElementById('ga-b-kr').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 const km=(document.getElementById('ga-b-km').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 if(!await dlgConfirm({title:'⚠ 批量应用设置',body:'将把设置覆盖到 '+sel.length+' 个群'+(applySc?'（含定时禁言'+(document.getElementById('ga-b-sc-on').checked?'·启用':'·停用')+'）':'')+(applyKw?'（含关键词撤回'+kr.length+'词/禁言'+km.length+'词）':'')+'。\n所选群原有的对应设置会被覆盖，确认？',okText:'应用',danger:true}))return;
 const msg=document.getElementById('ga-bmsg2');msg.textContent='应用中…';
 for(const g of sel){
  const c=__GA.groups[g]||{};
  if(applySc)c.sched_ban={on:document.getElementById('ga-b-sc-on').checked,
   mute_hhmm:document.getElementById('ga-b-sc-mute').value||'23:00',
   unmute_hhmm:document.getElementById('ga-b-sc-unmute').value||'08:00'};
  if(applyKw){c.kw_recall=kr;c.kw_mute_words=km;
   c.kw_mute_min=parseInt(document.getElementById('ga-b-km-min').value,10)||10;}
  __GA.groups[g]=c;
 }
 const r=await api('/api/gadmin-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({groups:__GA.groups})}).catch(()=>({ok:false}));
 msg.textContent=r&&r.ok?'✓ 已应用到 '+sel.length+' 个群':'✗ '+(r&&r.error||'保存失败');
 if(r&&r.ok)toast('设置已应用到 '+sel.length+' 个群');
}
function __gaCollect(){
 const gid=__GA.sel;
 const kr=(document.getElementById('ga-kr').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 const km=(document.getElementById('ga-km').value||'').split(/[,，、\n]/).map(s=>s.trim()).filter(Boolean);
 const g=__GA.groups;
 g[gid]={"sched_ban":{"on":document.getElementById('ga-sc-on').checked,
   "mute_hhmm":document.getElementById('ga-sc-mute').value||'23:00',
   "unmute_hhmm":document.getElementById('ga-sc-unmute').value||'08:00'},
  "kw_recall_on":document.getElementById('ga-kr-on').checked,"kw_recall":kr,
  "kw_mute_on":document.getElementById('ga-km-on').checked,"kw_mute_words":km,
  "kw_mute_min":parseInt(document.getElementById('ga-km-min').value,10)||10,
  "_state":(g[gid]||{})._state||{}};
 return g;
}
async function __gaSave(){
 const msg=document.getElementById('ga-msg');msg.textContent='保存中…';
 const r=await api('/api/gadmin-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({groups:__gaCollect()})}).catch(()=>({ok:false}));
 msg.textContent=r&&r.ok?'✓ 已保存（下一分钟内生效）':'✗ '+(r&&r.error||'保存失败');
 if(r&&r.ok)toast('群管设置已保存');
}
async function __gaNoticeGet(){
 const msg=document.getElementById('ga-nmsg');msg.textContent='读取中…';
 const r=await api('/api/notice-get',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel})}).catch(()=>({ok:false}));
 if(r&&r.ok){__GA.notices=r.notices||[];msg.textContent='';load();}
 else {msg.textContent='✗ '+(r&&r.error||'读取失败');toast('公告读取失败（需机器人是群管理员）',false);}
}
async function __gaNoticeSend(){
 const content=(document.getElementById('ga-notice').value||'').trim();
 if(!content){toast('公告内容为空',false);return;}
 if(!await dlgConfirm({title:'⚠ 发布群公告',body:'将向「'+esc((__GA.names[__GA.sel]||'')+' '+__GA.sel)+'」发布公告：\n\n'+content.slice(0,200)+'\n\n所有群成员会收到通知，确认发布？',okText:'发布'}))return;
 const msg=document.getElementById('ga-nmsg');msg.textContent='发送中…';
 const r=await api('/api/notice-send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel,content})}).catch(()=>({ok:false}));
 msg.textContent=r&&r.ok?'✓ 已发布':'✗ '+(r&&r.error||'发布失败');
 toast(r&&r.ok?'公告已发布':'公告发布失败（需群管理员）',!!(r&&r.ok));
 if(r&&r.ok)__gaNoticeGet();
}
async function __gaWholeBan(on){
 if(!await dlgConfirm({title:on?'⚠ 开启全群禁言':'解除全群禁言',body:on?('将立即对「'+esc((__GA.names[__GA.sel]||'')+' '+__GA.sel)+'」开启全体禁言，全体成员（管理员除外）将无法发言。确认？'):('将解除「'+esc((__GA.names[__GA.sel]||'')+' '+__GA.sel)+'」的全体禁言。确认？'),okText:on?'开启禁言':'解除禁言',danger:on}))return;
 const r=await api('/api/whole-ban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel,on})}).catch(()=>({ok:false}));
 toast(r&&r.ok?'已执行':'执行失败：'+((r&&r.error)||'需机器人是群管理员'),!!(r&&r.ok));
}
async function __gaMemberBan(){
 const uid=(document.getElementById('ga-mb-uid').value||'').replace(/\D/g,'');
 const min=parseInt(document.getElementById('ga-mb-min').value,10)||0;
 if(!uid){toast('请填QQ号',false);return;}
 if(!await dlgConfirm({title:'⚠ 禁言群成员',body:'将对 '+uid+' 禁言 '+min+' 分钟'+(min?'':'（0=解除禁言）')+'。确认？',okText:'禁言',danger:true}))return;
 const r=await api('/api/member-ban',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({group_id:__GA.sel,user_id:uid,minutes:min})}).catch(()=>({ok:false}));
 toast(r&&r.ok?'已执行':'执行失败：'+((r&&r.error)||'需机器人是群管理员；群主无法被禁言'),!!(r&&r.ok));
}
// ---------------- 框架管理（多协议后端：napcat/llonebot/… + QQ 版本回退） ----------------
var __BE={data:null};
async function vBackend(){
 const d=await api('/api/backends').catch(()=>({ok:false}));
 if(d&&d.ok){__BE.data=d;window._beName=(((d.backends||{})[d.current]||{}).title)||'NapCat';}
 const B=__BE.data||{};
 const cur=B.current||'napcat';
 const backends=B.backends||{};
 const curMeta=backends[cur]||{};
 // daemon 实测能力（协议端自报的版本与发图/发语音支持）：只在 daemon 在线、
 // WS 已连上且至少探到一项时，在「当前使用」卡片的能力行下面加一行小字；
 // 否则（含老版本 daemon 没有该字段）完全不渲染，卡片与从前一致。
 const ds=await api('/api/daemon-status').catch(()=>({}));
 const dsc=(ds&&ds.ok===true&&ds.ws_connected===true&&ds.onebot_capabilities
   &&Object.keys(ds.onebot_capabilities).length>0)?ds.onebot_capabilities:null;
 const cards=Object.keys(backends).map(k=>{
  const m=backends[k];
  const active=k===cur;
  const pros=(m.pros||[]).map(x=>'<div style="color:var(--ok,#2e7d32)">＋ '+esc(x)+'</div>').join('');
  const cons=(m.cons||[]).map(x=>'<div style="color:#c62828">－ '+esc(x)+'</div>').join('');
  const caps=m.capabilities||{};
  const capLine='<span class="k" style="font-size:11.5px">'+(caps.notice?'公告✓':'公告✗')+' '+(caps.emoji_like?'表情回应✓':'表情回应✗')+' '+(caps.image_fetch?'识图✓':'识图✗')+' '+(caps.group_admin?'群管✓':'群管✗')+'</span>';
  const liveCaps=(active&&dsc)?('<div class="k" style="font-size:11.5px;margin-top:4px">实测：'
   +esc([dsc.version&&dsc.version.app_name,dsc.version&&dsc.version.app_version].filter(Boolean).join(' ')||'（协议端未报版本）')
   +'　发图'+(dsc.image===true?'✓':(dsc.image===false?'✗':'—'))+'　发语音'+(dsc.record===true?'✓':(dsc.record===false?'✗':'—'))+'</div>'):'';
  return '<div class="card" style="'+(active?'border-color:var(--acc,#4f7cff)':'')+'">'
  +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>'+esc(m.title)+'</b>'
  +(active?'<span style="font-size:11px;padding:1px 8px;border-radius:10px;background:var(--acc,#4f7cff);color:#fff">当前使用</span>':'')
  +'<span class="k" style="font-size:12px">'+esc(m.status||'')+'</span>'
  +(active?'':'<button class="act" style="margin:0 0 0 auto" onclick="__beSwitch(\''+k+'\')">切换到此框架</button>')+'</div>'
  +'<div class="k" style="font-size:12px;margin-top:4px">'+esc(m.mechanism||'')+'　'+capLine+'</div>'
  +liveCaps
  +'<div style="display:grid;grid-template-columns:1fr 1fr;gap:6px;margin-top:6px;font-size:12.5px">'+pros+cons+'</div></div>';
 }).join('');
 const isNC=cur==='napcat';
 const cfgd=await api('/api/app-config').catch(()=>({}));
 const c=cfgd||{};
 const napCard=isNC&&curMeta?('<div class="card"><div style="margin-bottom:6px"><b>NapCat 设置</b> <span class="k" style="font-size:12px">（当前框架的设置——切换框架后这里换为对应框架的设置）</span></div>'
  +'<div class="k" style="margin-bottom:4px">QQNT 安装目录（留空=自动探测，探测到：'+esc(c.detected_qqnt||c.qqnt_dir||'未探测到')+'）</div>'
  +'<input id="sqqnt" value="'+esc(String(c.qqnt_dir||''))+'" style="width:100%" onchange="saveEnv(\'sqqnt\',\'qqnt_dir\',0,\'QQNT 目录已保存\')">'
  +'<div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<button class="act ghost" style="margin:0" onclick="napcatOnline()">在线下载并安装 NapCat…</button>'
  +'<button class="act ghost" style="margin:0" onclick="napcatInstall()">本地 zip 安装…</button></div>'
  +'<div id="ncdl-status" class="k" style="margin-top:6px"></div>'
  +'<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" id="sqqlock" '+(c.qqnt_dir||c.detected_qqnt?'':'disabled')+' onchange="qqLockToggle(this.checked)">'
  +'<span><b>锁定 QQ 版本（机器人兼容保护）</b><div class="k" style="margin-top:3px">屏蔽 QQ 自动更新下载源，把版本固定住。<span id="qqlock-state" class="k"></span></div></span></label></div>'
  +'<div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>NapCat 运行方式</b></div>'
  +'<label style="display:block;margin:6px 0"><input type="radio" name="ncmode" value="qqnt" '+(c.napcat_mode!=='runtime'?'checked':'')+' onchange="ncModeSet(\'qqnt\')"> <b>跟随你的 QQ 安装</b><span class="k">共用电脑上的 QQ，受 QQ 自动更新影响</span></label>'
  +'<label style="display:block;margin:6px 0"><input type="radio" name="ncmode" value="runtime" '+(c.napcat_mode==='runtime'?'checked':'')+' onchange="ncModeSet(\'runtime\')"> <b>独立运行时（实验性）</b><span class="k">数据目录自带受控版 QQ+NapCat，与你的 QQ 分离</span></label>'
  +'<div id="rt-status" class="k" style="margin-top:8px"></div>'
  +'<div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap">'
  +'<button class="act ghost" style="margin:0" onclick="rtInstall()">安装/修复独立运行时…</button>'
  +'<button class="act ghost danger" style="margin:0" onclick="rtDelete()">删除运行时</button></div></div>'
  +'<div class="k" style="margin-top:8px">扫码登录密钥与「打开登录页（免密钥）」按钮在「状态」页的 NapCat 登录密钥卡片。</div></div>'):'';
 const llobCard=(cur==='llonebot')?('<div class="card"><div style="margin-bottom:6px"><b>LLOneBot 设置</b></div>'
  +'<div class="k">安装位置：'+esc(B.llonebot_dir||'')+'　'+(B.llonebot_installed?'<span style="color:var(--ok,#2e7d32)">已安装 ✓</span>':'<span style="color:#c62828">未安装</span>')+'</div>'
  +'<div style="display:flex;gap:8px;align-items:center;margin-top:8px;flex-wrap:wrap">'
  +'<label class="k">WS 端口 <input type="number" id="pllob" value="'+(c.llonebot_ws_port||3002)+'" style="width:76px" onchange="saveEnv(\'pllob\',\'llonebot_ws_port\',1,\'端口已保存，重启组件后生效\')"></label>'
  +'<button class="act ghost" style="margin:0" onclick="window.open(\''+esc(B.llonebot_webui||'http://127.0.0.1:6099')+'\',\'_blank\')">打开 LLOneBot 管理页</button></div>'
  +'<div class="k" style="margin-top:8px">登录/扫码在 LLOneBot 自己的管理页完成（上面的按钮）；登录的是机器人 QQ 号。它的数据与日志在自身安装目录内，与本机器人数据目录互不影响。</div></div>'):'';
 // 外部 OneBot 设置卡片（WP-26b）：所有后端下都渲染——它管的是「连接一个已经在
 // 跑的 OneBot 服务」，与当前用哪个框架无关。三个初值都取 /api/backends 的
 // external_url（已去查询串）/external_token_set/external_media_mode；令牌只写
 // 不读，密码框永远是空的，旁边只显示「已设置/未设置」。
 const em=String(B.external_media_mode||'auto');
 const extSel=v=>em===v?' selected':'';
 // 连接预设（WP-29）：初值取 /api/backends 的 external_preset（缺省按空串＝通用）
 const ep=String(B.external_preset||'');
 const extPSel=v=>ep===v?' selected':'';
 const extCard='<div class="card"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px"><b>外部 OneBot 设置</b>'
  +(cur==='external_ws'?'<span style="font-size:11px;padding:1px 8px;border-radius:10px;background:var(--acc,#4f7cff);color:#fff">当前使用</span>':'')
  +'</div>'
  +'<div class="k">连接你已经在运行的 OneBot v11 正向 WebSocket 服务（另一台机器、容器或别的框架）。本应用不安装、不启动、不停止它。</div>'
  +'<div style="margin-top:8px"><label class="k">连接预设 <select id="extpreset" onchange="extPresetChange()">'
  +'<option value=""'+extPSel('')+'>通用</option>'
  +'<option value="snowluma"'+extPSel('snowluma')+'>SnowLuma</option>'
  +'</select></label></div>'
  +'<div class="k" id="extpnote" style="display:'+(ep==='snowluma'?'':'none')+';margin-top:8px;line-height:1.7">它是独立程序，需要你自己下载、解压、运行；本应用不提供安装包，也不会替你启动或停止它。首次使用请在它自己的管理页里阅读并同意它的许可与隐私条款。<br>① 先打开 QQ 并登录机器人账号，再启动它（QQ 登录在 QQ 自己的窗口里完成，它这边不用扫码）。<br>② 在它的设置里把 WebSocket 服务端口设为 3003（它出厂用的是 3001，与 NapCat 相同），再把它的访问令牌填到下面（它默认已经生成了一个；只有绑定在本机回环地址上的节点才允许不设）。<br>③ 点「测试连接」，成功后回到上方点「切换」。<br>注意：同一个 QQ 同时挂两个框架（比如它和 NapCat）能不能用，没有官方说法——切换前先在另一个 QQ 上试，或先停掉当前框架。本接入只做过离线验证，未经真机验证。</div>'
  +'<div class="k" style="margin-top:8px">地址</div>'
  +'<input id="exturl" placeholder="ws://主机:端口" value="'+esc(String(B.external_url||''))+'" style="width:100%" onchange="dirtyOn(this,\'extsavebtn\')">'
  +'<div class="k" style="margin-top:8px">访问令牌 <span id="exttokstate" class="k">'+(B.external_token_set?'已设置':'未设置')+'</span></div>'
  +'<input id="exttok" type="password" placeholder="协议端没设令牌就留空" style="width:100%" onchange="dirtyOn(this,\'extsavebtn\')">'
  +'<div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<label class="k">富媒体方式 <select id="extmedia" onchange="dirtyOn(this,\'extsavebtn\')">'
  +'<option value="auto"'+extSel('auto')+'>自动</option>'
  +'<option value="base64"'+extSel('base64')+'>内嵌（Base64）</option>'
  +'<option value="file"'+extSel('file')+'>文件路径</option>'
  +'</select></label>'
  +'<button class="act" id="extsavebtn" disabled style="margin:0" onclick="extSave()">保存</button>'
  +'<button class="act ghost" style="margin:0" onclick="extTest()">测试连接</button>'
  +'</div></div>';
 $('#view').innerHTML=head('框架管理')
 +'<div class="card"><div class="k" style="line-height:1.7"><b>为什么有这一页？</b>机器人靠「协议框架」收发 QQ 消息。框架各有取舍：NapCat 功能最全但上游已停更（QQ 强制升级后可能失效）；LLOneBot 活跃维护且不依赖 QQ 版本，但群公告/表情回应/识图暂不支持。你的<b>人设、记忆、群设置等所有数据与框架无关</b>——切换框架不丢任何数据，随时可切回。<br><b>如何贡献新框架？</b>本项目按 OneBot 11 标准对接框架：在 qq_services.py 的 PROTOCOL_BACKENDS 注册元信息 + 实现安装/启动/停止三个函数即可（详见仓库 PLUGINS.md 与源码注释「协议框架注册表」）。</div></div>'
 +cards
 +napCard+llobCard
 +(cur==='napcat'?('<div class="card"><div style="margin-bottom:6px"><b>QQ 版本回退（NapCat 续命通道）</b></div>'
  +'<div class="k">当前 QQ 版本：<b class="mono">'+esc(B.qq_version||'未知')+'</b>　版本锁定：'+(B.qq_locked?'<span style="color:var(--ok,#2e7d32)">已生效</span>':'<span style="color:#c62828">未开启（上方开关）</span>')+'</div>'
  +'<div class="k" style="margin-top:6px">QQ 被强制升级导致 NapCat 失效时的回退步骤：</div>'
  +'<div class="k" style="margin-top:4px;padding-left:10px">① 备份 <span class="mono">~/.zcode-qq-bot/</span> 整个数据目录<br>② 控制面板卸载当前 QQ<br>③ 从旧版存档站下载 NapCat 还适配的版本（如 9.9.32-51246；<a href="#" onclick="window.open(\'https://www.uptodown.com\',\'_blank\');return false">Uptodown</a> 等第三方存档，腾讯官方不提供，注意校验文件）<br>④ 安装旧版 QQ → 重装 NapCat（上方在线安装即可）<br>⑤ 回本页确认「锁定 QQ 版本」已开（hosts 屏蔽自动更新）</div>'
  +'<div class="k" style="margin-top:6px;color:#c62828">⚠ 回退是续命不是永生：腾讯随时可能按服务端最低版本拒绝旧客户端登录；降级可能丢新版已迁移的本地聊天数据（机器人数据不受影响）。</div></div>'):'')
 +extCard
 +'<div class="card"><div style="margin-bottom:6px"><b>LLOneBot 安装</b> <span class="k" style="font-size:12px">（'+(B.llonebot_installed?'已安装 ✓，可随时切换':'未安装——切换到 LLOneBot 前需先装')+'）</span></div>'
  +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<button class="act" style="margin:0" onclick="__beLlobDl(this)">在线下载安装（约95MB，失败看提示）</button>'
  +'<input id="llob-zip" placeholder="或填本地 zip 路径（手动下载的 CLI-win-x64）" style="flex:1;min-width:240px">'
  +'<button class="act ghost" style="margin:0" onclick="__beLlobPath()">从本地 zip 安装</button></div>'
  +'<div class="k" id="llob-msg" style="margin-top:6px">在线版从 GitHub Releases 下载（github.com/LLOneBot/LLOneBot/releases，网络不畅时用本地 zip：下载 LuckyLillia-CLI-win-x64.zip 后填路径安装）。</div></div>'
 +'<div class="card"><div class="k">框架切换会：停止全部组件 → 保存框架选择 → 按新框架重新启动（自动完成）。人设/记忆/群设置/插件数据全部保留。切换到 LLOneBot 前需先安装；两个框架可共存，随时切回。</div></div>';
 setTimeout(function(){__beInit();},0);
}
function __beInit(){
 // 复用设置页的 QQ 版本锁/独立运行时状态初始化（迁移过来的控件同 ID）
 api('/api/qq-compat').then(q=>{
  const el=document.getElementById('qqlock-state');
  const box=document.getElementById('sqqlock');
  if(box)box.checked=q.lock_active;
  if(el)el.textContent=q.lock_active?'（已生效：QQ 更新源已屏蔽'+(q.qq_version&&q.qq_version!=='legacy'?'，当前 '+q.qq_version:'')+'）':(q.lock_wanted?'（⚠ 尚未生效：需管理员权限，点一次开关确认 UAC）':'（未开启）');
 }).catch(()=>{});
 api('/api/napcat-runtime').then(rt=>{rtPaint(rt)}).catch(()=>{});
 api('/api/napcat-dl-status').then(st=>{if(st&&st.running)ncdlPoll()}).catch(()=>{});
}
async function __beLlobDl(btn){
 const msg=document.getElementById('llob-msg');
 const old=btn.textContent;btn.disabled=true;btn.textContent='下载安装中…（可能数分钟）';
 msg.textContent='下载中…（GitHub 直连较慢，失败会自动试镜像；再失败用手动 zip）';
 const r=await api('/api/llonebot-download',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
 btn.disabled=false;btn.textContent=old;
 if(r&&r.ok){msg.textContent='✓ '+(r.message||'安装成功');load();}
 else msg.textContent='✗ '+(r&&r.error||'下载失败');
}
async function __beLlobPath(){
 const msg=document.getElementById('llob-msg');
 const p=(document.getElementById('llob-zip').value||'').trim();
 if(!p){toast('先填 zip 路径',false);return;}
 const r=await api('/api/llonebot-install-path',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})}).catch(()=>({ok:false}));
 if(r&&r.ok){msg.textContent='✓ '+(r.message||'安装成功');load();}
 else msg.textContent='✗ '+(r&&r.error||'安装失败');
}
async function __beSwitch(k){
 const B=__BE.data||{};
 const m=(B.backends||{})[k]||{};
 if(k==='external_ws'){
  // 外部协议端（WP-26b）：地址没填好时绝不发切换请求（后端在停组件之前也
  // 会再拦一道），把焦点移回地址输入框；填好了才弹确认框。令牌框非空时随
  // 请求带上 ws_token（后端在停组件后、启动前写入 ws_token 文件）。
  const urlEl=document.getElementById('exturl');
  const u=String((urlEl||{}).value||'').trim();
  if(!u||extUrlBad(u)){
   toast('先在下方「外部 OneBot 设置」里填好地址',false);
   if(urlEl)urlEl.focus();
   return;
  }
  if(!await dlgConfirm({title:'切换协议框架 → '+esc(m.title||k),body:'切换后会停止全部组件、按新框架重新启动；本应用不会去启动或停止外部协议端，请确认它已经在运行；你的数据不会丢失。',okText:'切换',danger:true}))return;
  const tok=String((document.getElementById('exttok')||{}).value||'').trim();
  // 地址与富媒体方式随请求带上（输入框里的现值，可能还没点保存）：后端以它
  // 为准校验，切换时一并存下——不必先回卡片点一次保存
  const rb={backend:k,url:u,media_mode:String((document.getElementById('extmedia')||{}).value||'auto')};
  // 连接预设随切换一并带上（与 url / media_mode 同一做法：后端以它为准并存下）
  rb.preset=String((document.getElementById('extpreset')||{}).value||'');
  if(tok)rb.ws_token=tok;
  toast('正在切换框架并重启组件…');
  const r=await api('/api/backend-switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(rb)}).catch(()=>({ok:false}));
  if(r&&r.ok){toast('已切换到 '+((B.backends||{})[k]||{}).title+'；启动结果见状态页');if(r.token_error)toast(r.token_error,false);setTimeout(function(){load();},600);}
  else toast('切换失败：'+(r&&r.error||'未知'),false);
  return;
 }
 if(!await dlgConfirm({title:'切换协议框架 → '+esc(m.title||k),body:'将停止全部组件并改用 '+esc(m.title||k)+'，然后自动按新框架启动。<br><br>'
  +esc(m.title||k)+' 的特点：'+(m.mechanism?esc(m.mechanism):'')+'<br>'
  +(k==='llonebot'?'切换后<b>群公告、表情回应、识图将不可用</b>（框架暂不支持）；需在 LLOneBot 管理页重新扫码登录机器人 QQ。':'切换回 NapCat 需要 QQ 版本与其兼容（配合版本锁定）。')
  +'<br><br>你的所有数据（人设/记忆/群设置/插件）与框架无关，<b>不会丢失</b>，随时可切回。确认切换？',okText:'切换',danger:true}))return;
 if(k==='llonebot'&&!B.llonebot_installed){toast('请先安装 LLOneBot（下方安装区）',false);return;}
 toast('正在切换框架并重启组件…');
 const r=await api('/api/backend-switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({backend:k})}).catch(()=>({ok:false}));
 if(r&&r.ok){toast('已切换到 '+((B.backends||{})[k]||{}).title+'；启动结果见状态页');setTimeout(function(){load();},600);}
 else toast('切换失败：'+(r&&r.error||'未知'),false);
}
// 外部 OneBot 设置卡片（WP-26b）：保存 / 测试连接 / 地址的前端预检。
function extUrlBad(u){
 // 与后端 C.onebot_ws_url_error 同一口径的前端预检：scheme 只认 ws:// 或
 // wss://、必须有主机、不带用户信息与片段、全文只许可见 ASCII；端口写错
 // 时 new URL 直接解析失败。真正的校验以后端为准，这里只挡明显没填好的。
 const s=String(u||'').trim();
 if(!s)return true;
 if(!/^ws:\/\//i.test(s)&&!/^wss:\/\//i.test(s))return true;
 for(let i=0;i<s.length;i++){const c=s.charCodeAt(i);if(c<0x21||c>0x7E)return true;}
 let p;
 try{p=new URL(s);}catch(e){return true;}
 const proto=String(p.protocol||'').toLowerCase();
 if(proto!=='ws:'&&proto!=='wss:')return true;
 if(!p.hostname)return true;
 if(p.username||p.password||p.hash)return true;
 return false;
}
// 连接预设（WP-29）：只做三件事——选 SnowLuma 且地址框为空时预填默认地址
//（非空＝用户填过，不动）、显隐预设说明块、标脏（与其它字段一致：改了要点保存才存）。
function extPresetChange(){
 const v=String((document.getElementById('extpreset')||{}).value||'');
 const u=document.getElementById('exturl');
 if(v==='snowluma'&&u&&!String(u.value||'').trim())u.value='ws://127.0.0.1:3003';
 const n=document.getElementById('extpnote');if(n)n.style.display=(v==='snowluma')?'':'none';
 if(typeof dirtyOn==='function')dirtyOn(document.getElementById('extpreset'),'extsavebtn');
}
async function extSave(){
 const B=__BE.data||{};
 const url=String((document.getElementById('exturl')||{}).value||'').trim();
 const tok=String((document.getElementById('exttok')||{}).value||'').trim();
 const media=String((document.getElementById('extmedia')||{}).value||'auto');
 const preset=String((document.getElementById('extpreset')||{}).value||'');
 const body={url:url,media_mode:media,preset:preset};
 if(tok)body.token=tok;
 const r=await api('/api/external-ws-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).catch(()=>({ok:false}));
 if(!(r&&r.ok)){toast((r&&r.error)||'保存失败',false);return;}
 toast('已保存');
 const st=document.getElementById('exttokstate');if(st)st.textContent=(r.token_set?'已设置':'未设置');
 if(typeof dirtyOff==='function')dirtyOff('extsavebtn');
 // 已经在用外部协议端时，改了地址或填了令牌就立刻按新设置重连，无需重启
 if(B.current==='external_ws'&&(url!==String(B.external_url||'')||tok)){
  await api('/api/ws-reconnect',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
  toast('正在按新设置重新连接');
 }
 setTimeout(function(){load();},600);
}
async function extTest(){
 const url=String((document.getElementById('exturl')||{}).value||'').trim();
 const tok=String((document.getElementById('exttok')||{}).value||'').trim();
 const r=await api('/api/onebot-test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:url,token:tok})}).catch(()=>({ok:false}));
 if(r&&r.ok)toast('连接成功');
 else toast((r&&r.error)||'连接失败',false);
}
async function wsReconnect(){
 const r=await api('/api/ws-reconnect',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false}));
 if(r&&r.ok)toast('已触发重新连接');
 else toast((r&&r.error)||'重连失败',false);
 setTimeout(function(){load();},800);
}

async function vPersonas(){
 if(__PS_TAB==='style')return vFile('style');
 const [d,pr,gnr,fnr]=await Promise.all([
  api('/api/personas'),
  api('/api/persona-routes').catch(()=>({routes:[]})),
  api('/api/group-names').catch(()=>({names:{}})),
  api('/api/friend-names').catch(()=>({names:{}})),
 ]);
 window._prNames={g:(gnr&&gnr.names)||{},f:(fnr&&fnr.names)||{}};
 const opts=(d.names||[]).map(n=>`<option value="${esc(n)}" ${n===d.active?'selected':''}>${esc(n)}</option>`).join('');
 window._prPersonaNames=d.names||[];
 $('#view').innerHTML=__psTabBar()+head('多人设管理与全局通用设定')+saveHint('长文本需点所在卡片的「保存」按钮生效（按钮只保存该卡片）；未保存的修改以蓝色边框标记，切换人设或离开本页会提示。')+
 `<div class="card"><div class="k">全局通用设定（所有人设共用：主人是谁、通用禁忌等，跨人设生效）</div>
  <textarea id="gedit" style="min-height:150px;margin-top:8px" oninput="dirtyOn(this,'bsaveg')">${esc(d.global||'')}</textarea>
  <button class="act" id="bsaveg" disabled onclick="saveGlobal()">保存全局设定</button></div>
 <div class="card"><div class="k">人设列表（当前激活：<b style="color:var(--fg-strong)">${esc(d.active||'无')}</b>，切换即时生效）</div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <select id="psel">${opts}</select>
   <button class="act ghost" onclick="switchPersona()">切换到此设</button>
   <button class="act ghost" onclick="renamePersona()">重命名</button>
   <button class="act ghost" onclick="dupPersona()">创建副本</button>
   <button class="act ghost" onclick="newPersona()">新建</button>
   <button class="act ghost" onclick="personaImport()">导入…</button>
   <button class="act ghost" onclick="personaMigrate()">生成迁移指令</button>
   <button class="act ghost danger" onclick="delPersona()">删除</button>
  </div>
  <div class="k" style="margin-top:6px">「创建副本」复制一份当前人设（含它的风格卡）为「原名 副本」——调人设/风格前先建一份，改坏了随时切回来。</div>
  <div class="k" style="margin-top:10px">人设内容（<span id="pname">${esc(d.active||'')}</span>）</div>
  <textarea id="pedit" style="margin-top:6px" oninput="dirtyOn(this,'bsavep')">${esc(d.text||'')}</textarea>
  <button class="act" id="bsavep" disabled onclick="savePersona()">保存当前编辑的人设</button></div>
 <div class="card"><div class="k" style="margin-bottom:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">分对象人设<span class="badge" style="background:var(--tint);color:var(--dim)">对不同的人，展现不同的一面</span></div>
  <div class="k" style="margin-bottom:8px">为特定的私聊对象或群单独指定人设（例如：私聊主人=贴心人设，某群=高冷人设）。<b>没有列出的对象一律用上面的全局激活人设</b>；修改全局激活人设不会影响这里单独设置过的对象。<b>记忆是全机器人共用的</b>——她记得所有人说过的事，只是对不同人展现不同的一面。</div>
  <div class="chain" id="proutes">${routeRows(pr)}</div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <select id="prtype"><option value="private">私聊对象（QQ 号）</option><option value="group">群（群号）</option></select>
   <input id="prid" placeholder="QQ 号 / 群号" style="width:150px">
   <select id="prpersona">${opts}</select>
   <button class="act" onclick="prAdd()">添加分对象人设</button>
  </div>
  <div class="k" style="margin-top:6px">匹配规则：私聊按对方 QQ 精确匹配；群按群号精确匹配。同一对象同时命中时私聊优先（互不冲突）。删除/重命名上方人设时，这里的设置会自动同步或清理。</div></div>`;
 const sel=$('#psel');_pSelPrev=sel.value;
 sel.onchange=async()=>{
  if($('#pedit').classList.contains('dirty')&&!await dlgConfirm({title:'未保存的修改',body:'当前人设有未保存的修改，放弃并切换？',okText:'放弃并切换',danger:true})){sel.value=_pSelPrev;return}
  _pSelPrev=sel.value;
  const r=await api('/api/personas/detail?name='+encodeURIComponent(sel.value));
  $('#pedit').value=r.text||'';$('#pname').textContent=sel.value;
  $('#pedit').classList.remove('dirty');$('#bsavep').disabled=true;
 };
}
function routeRows(d){
 const pr=(d.routes||[]);
 if(!pr.length)return '<div class="k" style="padding:6px 2px">暂无分对象设置（所有对象都用上面的全局激活人设）</div>';
 return pr.map(r=>{
  const [t,id]=String(r.key).split(':');
  const nm=t==='group'?(window._prNames.g[id]||''):(window._prNames.f[id]||'');
  const opts=(window._prPersonaNames||[]).map(n=>`<option value="${esc(n)}" ${n===r.persona?'selected':''}>${esc(n)}</option>`).join('');
  return `<div class="row"><span class="no">${t==='group'?'👥':'💬'}</span>
   <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc(nm)}">${esc(nm||'（名字未获取）')} <span class="k mono">${esc(id)}</span></span>
   <select onchange="prUpdate('${esc(r.key)}',this.value)">${opts}</select>
   <button class="act ghost danger" onclick="prDel('${esc(r.key)}')">删除</button></div>`;
 }).join('');
}
async function prSave(routes,okMsg){
 const r=await saveKV('/api/persona-routes/save',{routes:routes},okMsg);
 if(r.ok!==false)load()}
async function prAdd(){
 const t=document.getElementById('prtype').value,id=document.getElementById('prid').value.trim();
 if(!/^\d{5,12}$/.test(id)){toast('请输入正确的 QQ 号 / 群号（5-12 位数字）',false);return}
 const persona=document.getElementById('prpersona').value;
 const cur=(await api('/api/persona-routes').catch(()=>({routes:[]}))).routes||[];
 if(cur.some(x=>x.key===t+':'+id)){toast('该对象已有分对象人设（可在列表里直接改）',false);return}
 prSave(cur.concat([{key:t+':'+id,persona:persona}]),'已为该对象设置专属人设（即时生效）')}
async function prUpdate(key,persona){
 const cur=(await api('/api/persona-routes').catch(()=>({routes:[]}))).routes||[];
 prSave(cur.map(x=>x.key===key?{key:key,persona:persona}:x),'该对象的人设已更新（即时生效）')}
async function prDel(key){
 if(!await dlgConfirm({title:'移除分对象人设',body:'移除后，该对象将回落使用全局激活人设。',okText:'移除'}))return;
 const cur=(await api('/api/persona-routes').catch(()=>({routes:[]}))).routes||[];
 prSave(cur.filter(x=>x.key!==key),'已移除（该对象回落全局激活人设）')}
let _pSelPrev='';
async function saveGlobal(){const r=await saveKV('/api/personas/global',{text:$('#gedit').value},'全局设定已保存（即时生效）');if(r.ok!==false)dirtyOff('bsaveg')}
async function switchPersona(){if(!await dirtyGuard())return;const n=$('#psel').value;await api('/api/personas/switch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})});toast('已切换到「'+n+'」（即时生效）');load()}
async function newPersona(){if(!await dirtyGuard())return;const n=await dlgPrompt({title:'新建人设',body:'输入新人设名称：',placeholder:'如：智谱娘·傲娇',okText:'创建'});if(!n)return;await api('/api/personas/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n,text:'# 人设：'+n+String.fromCharCode(10)+String.fromCharCode(10)+'- 身份：'+String.fromCharCode(10)+'- 性格：'+String.fromCharCode(10)+'- 说话基准：'+String.fromCharCode(10)})});toast('已创建「'+n+'」');load()}
async function delPersona(){if(!await dirtyGuard())return;const n=$('#psel').value;if(!n)return;if(!await dlgConfirm({title:'删除人设',body:'确认删除人设「'+n+'」？删除后不可恢复。',okText:'删除',danger:true}))return;const r=await api('/api/personas/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})});if(r.ok===false){toast(r.error||'删除失败',false);return}toast('已删除');load()}
async function renamePersona(){
 if(!await dirtyGuard())return;
 const n=$('#psel').value;if(!n)return;
 const nn=await dlgPrompt({title:'重命名人设',body:'将「'+n+'」重命名为：',value:n,okText:'重命名'});if(!nn||nn===n)return;
 const r=await api('/api/personas/rename',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n,new_name:nn})});
 if(r.ok===false){toast(r.error||'重命名失败',false);return}
 toast('已重命名为「'+nn+'」'+((r.moved&&r.moved.length)?'（已同步：'+r.moved.join('、')+'）':''));load()}
async function savePersona(){const n=$('#psel').value;const t=$('#pedit').value;const r=await saveKV('/api/personas/save',{name:n,text:t},'人设「'+n+'」已保存（即时生效）');if(r.ok!==false)dirtyOff('bsavep')}
async function dupPersona(){
 if(!await dirtyGuard())return;
 const n=$('#psel').value;if(!n)return;
 const nn=await dlgPrompt({title:'创建人设副本',body:'将「'+n+'」复制为（默认加「副本」后缀）：',value:n+' 副本',okText:'创建副本'});
 if(!nn||nn===n)return;
 const r=await api('/api/personas/dup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n,new_name:nn})});
 if(r.ok===false){toast(r.error||'创建副本失败',false);return}
 toast('已创建副本「'+nn+'」（含其风格卡）；在列表里选中即可切换使用');
 load();
}
async function personaImport(){
 if(!await dirtyGuard())return;
 const p=await api('/api/personas/pick-import',{method:'POST'}).catch(()=>({file:''}));
 const f=(p&&p.file)||'';
 if(!f){toast('未选择文件',false);return}
 const r=await api('/api/personas/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:f})});
 if(r.ok===false){toast(r.error||'导入失败',false);return}
 toast(r.message||('导入 '+r.count+' 个'));load()}
async function personaMigrate(){
 const r=await api('/api/personas/migrate-cmd').catch(()=>null);
 const cmd=(r&&r.command)||'';
 if(!cmd){toast('生成失败',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:560px"><h3>一键迁移指令</h3>'
  +'<div class="dlg-body">把下面这段发给另一台电脑上正在运行的机器人控制台/Agent 会话，它会把那边的人设/记忆写到本机数据目录，机器人重启即完成迁移：</div>'
  +'<textarea id="migcmd" readonly style="width:100%;min-height:170px;margin-top:10px;font-family:monospace;font-size:12px">'+esc(cmd)+'</textarea>'
  +'<div class="dlg-btns"><button class="act ghost">关闭</button><button class="act">复制指令</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=ev=>{if(ev.target===m)close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const ta=document.getElementById('migcmd');ta.select();
  try{await navigator.clipboard.writeText(ta.value);toast('已复制，去发给那边的 Agent 吧')}catch(e){document.execCommand('copy');toast('已复制')}
  }}
async function vFile(kind){
 let d=await api('/api/file?kind='+kind);
 const ev=await api('/api/evolved');
 if(kind==='style'){
  const st=await api('/api/style/targets',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({targets:[]}));
  window._stTargets=(st.targets||[]);
  const sel=window._stSel||(st.active&&window._stTargets||[]).length?window._stSel:null;
  // 初始读选中目标的文本（默认当前激活人设；无则全局）
  const initial=window._stSel||st.active||'_global_';
  const tr=await api('/api/style/read',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:initial})}).catch(()=>({text:''}));
  d={text:tr.text||''};
  window._stSel=initial;
 }
 let evHtml='';
 if(kind==='style'){
  const mx=ev.max_notes||30;
  const inj=ev.inject_notes||12;
  const rows=(ev.personas||[]).map(p=>{
   const all=(p.notes||[]);
   const per=10, pages=Math.max(1,Math.ceil(all.length/per));
   const pg=Math.min(window['_evPg_'+p.name]||1,pages);
   const shown=all.slice((pg-1)*per,pg*per);
   const stLabel={candidate:'候选',active:'生效',retired:'已停用'};
   const notesHtml=all.length
    ?('<div class="k" style="margin-top:8px">'+shown.map(n=>'- '+esc(n.note||'')+' <span style="opacity:.75">（'+(stLabel[n.status]||n.status||'生效')+(n.kind==='lesson'?' · 教训':'')+'，+'+(n.pos||0)+' / -'+(n.neg||0)+(n.uses?' · 注入'+n.uses+'次':'')+'）</span>').join('<br>')+'</div>'
      +(pages>1?'<div style="display:flex;gap:8px;align-items:center;margin-top:6px"><button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="evPage(\''+esc(p.name)+'\','+(pg-1)+')" '+(pg<=1?'disabled':'')+'>上一页</button><span class="k">第 '+pg+'/'+pages+' 页（共 '+all.length+' 条，注入最新 '+inj+' 条）</span><button class="act ghost" style="margin:0;padding:2px 10px;font-size:12px" onclick="evPage(\''+esc(p.name)+'\','+(pg+1)+')" '+(pg>=pages?'disabled':'')+'>下一页</button></div>':''))
    :'<div class="k" style="margin-top:6px">（尚无积累：机器人每 6 次回复会自动从群聊中提炼 1-2 条风格观察）</div>';
   const clearBtn=all.length
    ?'<button class="act ghost" style="color:var(--err)" data-pname="'+esc(p.name)+'" onclick="clearEvolved(this.dataset.pname)">清空</button>'
    :'';
   return '<div class="card">'
    +'<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
    +'<b>'+esc(p.name)+'</b>'+(p.active?'<span class="badge b-ok">当前人设</span>':'')
    +'<label><input type="checkbox" '+(p.enabled?'checked':'')+' data-pname="'+esc(p.name)+'" onchange="toggleEvolved(this.dataset.pname,this.checked)"> 启用自进化</label>'
    +'<span class="k mono">'+all.length+' 条观察</span>'+clearBtn
    +'</div>'+notesHtml+'</div>';
  }).join('');
  const injTok=Math.round(inj*35);
  evHtml='<div class="card"><div class="k">自进化风格（绑定人设：机器人聊天中自动积累表达经验，注入到对应人设的提示词；可随时开关/清空，与人设卡叠加生效）<br>'
   +'用聊天反馈筛选 <input type="checkbox" '+(ev.feedback_enabled?'checked':'')+' onchange="saveKVLoad(\'/api/app-config\',{evolve_feedback_enabled:this.checked},this.checked?\'已开启：新观察先记为候选，攒够正反馈才生效、连续负反馈停用，注入只带生效的\':\'已关闭：全部观察照旧注入（行为同从前）\')">　'
   +'保留上限 <input type="number" min="30" max="300" step="10" value="'+mx+'" style="width:64px" onchange="saveEvMax(this.value)"> 条（30–300；只影响存档保留与回看，上限满了自动挤掉最旧的）　'
   +'注入 <input type="number" min="4" max="40" step="1" value="'+inj+'" style="width:56px" onchange="saveEvInj(this.value)"> 条（4–40；生效封顶 '+ (ev.active_max||20) +' 条）</div>'
   +'<div class="k" style="margin-top:4px">⚠ <b>注入条数直接影响消耗</b>：每条观察 ≈35 token，注入 '+inj+' 条 ≈ '+injTok+' token/条回复。调高=她带着更多积累说话（语气更稳定），但每次回复都更贵、更慢；过多的旧观察也可能和当前话题不搭。调低则反之。改完即时生效。</div>'
   +'<div style="margin-top:10px">'+(rows||'<i class="k">暂无人设</i>')+'</div></div>';
 }
 $('#view').innerHTML=__psTabBar()+head('说话风格卡（0.5.10 起按人设独立：每张人设可以有自己的语言底子；全局风格叠加到所有人设，与自进化叠加生效）')+saveHint('风格卡内容需点「保存」按钮生效（只保存当前选中目标）；未保存的修改以蓝色边框标记，切换目标会提示。')+evHtml+
  `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <b>编辑目标</b><select id="stsel">${(window._stTargets||[]).map(t=>'<option value="'+esc(t.id)+'" '+(t.id===window._stSel?'selected':'')+'>'+esc(t.label)+(t.has_card?' ✓卡':'')+(t.evolved?' ✦自进化'+t.ev_count:'')+'</option>').join('')}</select>
   <span class="k" id="ststate"></span>
   <span style="margin-left:auto;display:flex;gap:6px">
    <button class="act ghost" onclick="stDup()">复制风格到…</button>
    <button class="act ghost" onclick="stClear()">清空此目标风格</button></span></div>
  <div class="k" style="margin-top:4px">标记含义：「✓卡」= 该目标有自己的<b>风格卡</b>（下面文本框，留空=回退全局风格）；「✦自进化」= 该目标积累了<b>自进化观察</b>（上方卡片，独立于风格卡叠加生效，在自进化卡里管理）。两者可以同时有。</div>
  <textarea id="fedit" style="margin-top:10px" oninput="dirtyOn(this,'bsavef')">${esc(d.text||'')}</textarea>
  <div><button class="act" id="bsavef" data-kind="${kind}" disabled onclick="saveFile(this.dataset.kind)">保存「<span id="stsave-name">${esc((((window._stTargets||[]).find(t=>t.id===window._stSel))||{}).label||'')}</span>」的风格卡</button></div></div>`;
 // 目标切换：未保存守卫 + 加载该目标文本
 const stsel=$('#stsel');
 let _stPrev=stsel.value;
 stsel.onchange=async()=>{
  if($('#fedit').classList.contains('dirty')&&!await dlgConfirm({title:'未保存的修改',body:'当前风格卡有未保存的修改，放弃并切换目标？',okText:'放弃并切换',danger:true})){stsel.value=_stPrev;return}
  _stPrev=stsel.value;
  const r=await api('/api/style/read',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:stsel.value})});
  $('#fedit').value=r.text||'';$('#fedit').classList.remove('dirty');$('#bsavef').disabled=true;
  $('#stsave-name').textContent=(window._stTargets||[]).find(t=>t.id===stsel.value)?.label||stsel.value;
 };
}
async function stDup(){
 const from=$('#stsel').value;
 const to=await dlgPrompt({title:'复制风格到…',body:'把「'+((window._stTargets||[]).find(t=>t.id===from)||{}).label+'」的风格卡复制到（输入目标名：人设名或 _global_）：',placeholder:'如：智谱娘·傲娇 或 _global_',okText:'复制'});
 if(!to)return;
 const r=await api('/api/style/dup-old',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target:to})});
 if(r.ok===false){toast(r.error||'复制失败',false);return}
 toast('已复制到「'+to+'」（该目标此前为空时生效）；切换目标查看');
 load();
}
async function stClear(){
 const from=$('#stsel').value;
 if(!await dlgConfirm({title:'清空「'+((window._stTargets||[]).find(t=>t.id===from)||{}).label+'」的风格卡？',body:'清空后该目标回退到全局风格（或无风格）。可先「复制风格到…」留底。',okText:'清空',danger:true}))return;
 const r=await saveKV('/api/file?kind=style',{target:from,text:''},'已清空（回退全局/无风格）');
 if(r.ok!==false){$('#fedit').value='';dirtyOff('bsavef')}
}
async function toggleEvolved(name,on){await api('/api/evolved/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,enabled:on})});toast('「'+name+'」自进化已'+(on?'启用':'停用')+'（已生效）');load()}
function evPage(name,pg){window['_evPg_'+name]=pg;load()}
async function saveEvMax(v){
 const n=Math.max(30,Math.min(300,parseInt(v)||30));
 await saveKV('/api/app-config',{evolved_max_notes:n},'自进化保留上限已设为 '+n+' 条（即时生效；只影响存档，不影响每条回复的 token）');
 load();
}
async function saveEvInj(v){
 const n=Math.max(4,Math.min(40,parseInt(v)||12));
 await saveKV('/api/app-config',{evolved_inject_notes:n},'自进化注入条数已设为 '+n+' 条（即时生效，约 '+Math.round(n*35)+' token/条回复）');
 load();
}
async function clearEvolved(name){if(!await dlgConfirm({title:'清空风格观察',body:'清空「'+name+'」的全部风格观察？',okText:'清空',danger:true}))return;await api('/api/evolved/clear',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name})});toast('已清空');load()}
async function saveFile(kind){
 if(kind==='style'){
  const t=$('#fedit').value;
  const target=window._stSel||'_global_';
  const label=((window._stTargets||[]).find(x=>x.id===target)||{}).label||target;
  const r=await saveKV('/api/file?kind=style',{target:target,text:t},'「'+label+'」风格卡已保存（agent 下一轮生效）');
  if(r.ok!==false){dirtyOff('bsavef');load()}
  return;
 }
 const t=$('#fedit').value;const r=await saveKV('/api/file?kind='+kind,{text:t},'已保存（agent 下一轮生效）');if(r.ok!==false)dirtyOff('bsavef')}
async function vDevCtrl(){
 const [c,code,fl]=await Promise.all([
  api('/api/app-config').catch(()=>({})),
  api('/api/devctrl-code').catch(()=>({code:'',expires_in:0})),
  api('/api/devctrl-flow').catch(()=>({flow:{}})),
 ]);
 window._flow=(fl.flow||{});
 const on=!!c.device_ctrl_enabled;
 const on2fa=!!(c.owner_auth_code_enabled??c.device_ctrl_2fa??true);
 const winMin=Math.max(1,Math.min(1440,Math.round((window._flow.auth_window_sec||120)/60)));
 window._pdDirs=(c.device_ctrl_protected_dirs||[]).slice();
 $('#view').innerHTML=head('设备操控（高危功能：让机器人搜索/读取/发送你电脑上的文件）')+saveHint('仅限主人 QQ · 结果只发私聊 · 保护目录不可触达 · 授权码一次一换')+
 `<div class="card" style="border:1px solid ${on?'var(--err)':'var(--border)'}">
  <label class="master" style="margin-bottom:10px"><input type="checkbox" id="devon" ${on?'checked':''} onchange="toggleDevCtrl(this.checked)">
   <span><b>启用设备操控</b><div class="k" style="margin-top:3px">⚠ 开启后主人可从 QQ 远程搜索/读取/发送电脑文件。默认关闭，开启需二次确认。</div></span></label>

  <div style="margin-top:14px;padding:14px;border:2px solid ${on?'var(--err)':'var(--line)'};border-radius:10px;text-align:center">
   <div class="k" style="margin-bottom:6px">当前动态授权码（使用后自动换新）</div>
   <div id="devcode" style="font-size:36px;font-weight:700;letter-spacing:8px;font-family:monospace;color:${on&&on2fa?'var(--err)':'var(--dim)'}">${on&&on2fa?esc(code.code||'------'):(on?'——':'------')}</div>
   <div class="k" style="margin-top:6px">${!on?'功能未启用':(!on2fa?'授权码已关闭：主人一句话直接执行（仍仅限主人；界面的红色二次确认不受影响）':(code.code?'有效期剩 <span id="devleft">'+Math.max(0,code.expires_in||0)+'</span> 秒 · 用完即换新（本页自动同步） · 也可手动刷新':'获取授权码失败'+(code.error?'：'+esc(code.error):'（agent 未运行？）')))}</div>
   ${on&&on2fa?'<button class="act ghost" style="margin-top:8px" onclick="refreshDevCode()">刷新授权码</button>':''}
  </div>

  <div class="k" style="margin-top:14px;margin-bottom:6px">使用流程</div>
  <div class="k" style="line-height:1.8">
   ① 主人在 QQ 里表达要操作电脑的意图（如「去电脑上找个文档」「设备操控」）<br>
   ② 机器人回应，等待授权码<br>
   ③ 主人把上方显示的 6 位授权码发给机器人（直接发数字，或夹在话里如「授权码是123456」都行）<br>
   ④ 验证通过后 ${winMin} 分钟内像平时聊天一样用自然语言指挥机器人操作电脑（找文件 / 发文件 / 看目录 / 联网查，它会保持人设多轮执行并汇报；结果只发私聊）
  </div>

  <div class="k" style="margin-top:14px;margin-bottom:6px">安全设置</div>
  <label class="master" style="margin-bottom:8px"><input type="checkbox" ${on2fa?'checked':''} onchange="saveKVLoad('/api/app-config',{owner_auth_code_enabled:this.checked?1:0},'危险操作需要授权码：已'+(this.checked?'开启':'关闭'))">
   <span><b>危险操作需要授权码</b><div class="k" style="margin-top:3px">勾选后，设备操控的危险动作（打开文件、结束进程）要先取 6 位授权码；取消勾选后主人一句话就能直接执行。别人无论如何都不能操控。界面上的红色二次确认不受这个开关影响</div></span></label>
  <label class="master" style="margin-bottom:8px"><input type="checkbox" ${c.device_ctrl_open_allow_exe?'checked':''} onchange="saveKVLoad('/api/app-config',{device_ctrl_open_allow_exe:this.checked?1:0},'已'+(this.checked?'开启':'关闭')+'：允许「打开」动作启动程序和脚本')">
   <span><b>允许『打开』动作启动程序和脚本</b><div class="k" style="margin-top:3px">默认只打开文档、图片、音视频、文件夹和网页。开启后，模型可以让电脑打开任意程序，包括被群消息或网页内容诱导的情况</div></span></label>
  <label class="master"><input type="checkbox" id="devact" ${c.device_ctrl_actions?'checked':''} onchange="toggleDevActions(this.checked)">
   <span><b style="color:var(--err)">动作执行（打开/关闭程序）</b><div class="k" style="margin-top:3px">开启后机器人在授权窗口内可以真的操作电脑：打开程序/文件/网址（如「打开QQ」「打开B站」）、列出已装应用、按名关闭程序（系统关键进程除外）。不开启则只能浏览文件（找/读/发/列目录/联网查）。开启需二次确认</div></span></label>

  <div class="k" style="margin-top:10px;margin-bottom:6px">额外保护目录（这些目录下的文件永远不会被搜索/读取/发送）</div>
  <div id="pdlist"></div>
  <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
   <button class="act ghost" style="margin:0" onclick="addPdDir()">＋ 添加目录（选择文件夹）</button>
   <button class="act ghost" style="margin:0" onclick="addPdDirManual()">手动输入路径</button>
   <button class="act" style="margin:0" onclick="saveDevDirs()">保存保护目录</button>
  </div>
  <div class="k" style="margin-top:6px">系统目录自动保护：Windows / Program Files / ProgramData / AppData（不可移除）</div>
 </div>
 <div class="card"><div class="k" style="margin-bottom:8px">授权流程自定义</div>
  <div class="k" style="margin-bottom:6px">触发方式</div>
  <label style="display:block;margin:4px 0"><input type="radio" name="fltmode" value="auto" ${(window._flow.trigger_mode||'auto')==='auto'?'checked':''}> 自主判断（默认）<span class="k">：机器人自己判断当前对话是否在要求操作本机文件（关键词+意图规则，拿不准时用一次极小模型判定）</span></label>
  <label style="display:block;margin:4px 0"><input type="radio" name="fltmode" value="keyword" ${window._flow.trigger_mode==='keyword'?'checked':''}> 仅关键词触发<span class="k">：只有消息包含下列关键词才发起授权</span></label>
  <div style="margin-top:8px"><div class="k" style="margin-bottom:4px">触发关键词（中英文逗号/顿号/空格分隔均可；两种模式下都会先匹配）</div>
  <input id="flkw" value="${esc((window._flow.keywords||[]).join(', '))}" style="width:100%"></div>
  <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master"><input type="checkbox" id="fltuse" ${(window._flow.use_custom_text!==false)?'checked':''} onchange="flTextToggle(this.checked)">
    <span><b>启用自定义文案</b><div class="k" style="margin-top:3px">勾选=下方文案优先生效（占位符自动替换）；不勾选=机器人根据当前人设自己即兴发挥这些话术（授权/验证/提醒功能完全不变，只是说法由 AI 按人设现编）</div></span></label>
   <div id="fltexts" style="${(window._flow.use_custom_text!==false)?'':'opacity:.45;pointer-events:none'}">
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">申请授权码文本（可用占位符 {owner} 主人昵称 / {bot} 机器人自称）</div>
   <textarea id="flask" style="min-height:80px">${esc(window._flow.ask_text||'')}</textarea></div>
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">验证成功文本（占位符 {owner} {bot} {mins} 授权分钟数）</div>
   <textarea id="flok" style="min-height:80px">${esc(window._flow.ok_text||'')}</textarea></div>
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">验证失败文本（占位符 {owner}）</div>
   <input id="flfail" value="${esc(window._flow.fail_text||'')}" style="width:100%"></div>
   <div style="margin-top:10px"><div class="k" style="margin-bottom:4px">授权码过期文本 / 窗口临近结束提醒文本（占位符 {left} 剩余秒数；提醒只在剩余不到 1 分钟时发一次，不再每条刷屏）</div>
   <textarea id="flexp" style="min-height:60px">${esc(window._flow.expired_text||'')}</textarea></div>
   <input id="fldone" value="${esc(window._flow.done_text||'')}" style="width:100%;margin-top:6px"></div>
   </div></div>
  <div style="margin-top:10px"><label>授权窗口 <input id="flwin" type="number" min="1" max="1440" value="${winMin}" style="width:80px"> 分钟（1–1440，最长 24 小时）</label></div>
  <div class="k" style="margin-top:8px">进入操控模式后机器人会保持人设和你互动，用自然语言指挥即可（找文件/发文件/看目录/联网查都支持）；操作过程是多轮工具循环，复杂任务可以一步步来。</div>
  <div style="margin-top:12px;display:flex;gap:8px"><button class="act" onclick="saveFlow()">保存流程设置</button>
  <button class="act ghost" onclick="resetFlow()">恢复默认</button></div>
 </div>`;
 renderPdList();
 if(on&&on2fa&&code.code)devCodeStart(code.expires_in);
}
function flTextToggle(on){const el=document.getElementById('fltexts');if(el){el.style.opacity=on?'':'0.45';el.style.pointerEvents=on?'':'none'}}
async function saveFlow(){
 const mode=(document.querySelector('input[name=fltmode]:checked')||{}).value||'auto';
 const body={trigger_mode:mode,
  keywords:document.getElementById('flkw').value,
  use_custom_text:document.getElementById('fltuse').checked,
  ask_text:document.getElementById('flask').value,
  ok_text:document.getElementById('flok').value,
  fail_text:document.getElementById('flfail').value,
  expired_text:document.getElementById('flexp').value,
  done_text:document.getElementById('fldone').value,
  auth_window_sec:Math.max(1,Math.min(1440,parseInt(document.getElementById('flwin').value)||1))*60};
 const r=await saveKV('/api/devctrl-flow',body,'授权流程已保存（即时生效）');
 if(r.ok!==false)load()}
async function resetFlow(){
 if(!await dlgConfirm({title:'恢复默认流程',body:'把所有触发方式与文案恢复为默认值？',okText:'恢复默认',danger:true}))return;
 const r=await saveKV('/api/devctrl-flow',{reset:true},'已恢复默认流程');
 if(r.ok!==false)load()}
function renderPdList(){
 const box=document.getElementById('pdlist');if(!box)return;
 const dirs=window._pdDirs||[];
 box.innerHTML=dirs.length?dirs.map((d,i)=>
  `<div class="row" style="margin-bottom:6px"><span class="mono" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis">${esc(d)}</span>
   <button class="act ghost danger" style="margin:0" onclick="delPdDir(${i})">移除</button></div>`).join('')
  :'<i class="k">（暂无额外保护目录）</i>';
}
async function addPdDir(){
 const r=await api('/api/pick-dir',{method:'POST'});
 if(r.ok&&r.dir){(window._pdDirs=window._pdDirs||[]).push(r.dir);renderPdList()}
}
async function addPdDirManual(){
 const v=await dlgPrompt({title:'添加保护目录',body:'输入要保护的目录完整路径：',placeholder:'D:' + String.fromCharCode(92) + '私密文档',okText:'添加'});
 if(!v)return;
 (window._pdDirs=window._pdDirs||[]).push(v.trim());renderPdList()}
function delPdDir(i){(window._pdDirs||[]).splice(i,1);renderPdList()}
async function saveDevDirs(){
 const dirs=(window._pdDirs||[]).filter(Boolean);
 const r=await saveKV('/api/app-config',{device_ctrl_protected_dirs:dirs},'保护目录已保存（'+dirs.length+' 个）');
 if(r.ok!==false)load()}

async function refreshDevCode(){
 const r=await api('/api/devctrl-code',{method:'POST'});
 toast(r.ok?'授权码已刷新':'刷新失败',r.ok!==false);load()}

async function toggleDevActions(on){
 const box=document.getElementById('devact');
 if(on&&!await dlgConfirm({title:'开启动作执行',body:'⚠ 开启后机器人在授权窗口内可以直接打开/关闭你电脑上的程序、打开任意网址。已有保护：仅主人 QQ + 动态授权码 + 授权窗口限时 + 系统关键进程不可关闭 + 全程留日志。确定开启？',okText:'确认开启（我已了解风险）',danger:true})){
  if(box)box.checked=false;return}
 const r=await saveKV('/api/app-config',{device_ctrl_actions:on?1:0},on?'动作执行已开启（打开/关闭程序可用）':'动作执行已关闭（仅浏览文件）');
 if(r.ok===false){if(box)box.checked=!on;return}
 load()}

let _devCodeTimer=null;
function devCodeSync(){ // 静默拉码：更新 DOM 不整页重渲染（不丢流程编辑状态）
 return api('/api/devctrl-code').then(r=>{
  if(TAB!=='devctrl')return;
  const cc=document.getElementById('devcode');
  if(r&&r.code&&cc){cc.textContent=r.code;window._devExp=Date.now()/1000+(r.expires_in||0)}
 }).catch(()=>{})}
function devCodeStart(expIn){
 window._devExp=Date.now()/1000+(expIn||0);
 if(_devCodeTimer)clearInterval(_devCodeTimer);
 let tick=0;
 _devCodeTimer=setInterval(()=>{
  if(TAB!=='devctrl'){clearInterval(_devCodeTimer);_devCodeTimer=null;return}
  const el=document.getElementById('devleft');
  if(!el)return;
  let left=Math.max(0,Math.round((window._devExp||0)-Date.now()/1000));
  el.textContent=left;
  tick++;
  if(left<=0||tick%30===0){tick=0;devCodeSync()} // 过期拉新 / 30s 同步（码被使用会换新）
 },1000)}

function zcAllowKey(i){return (window._zcAllow||[])[i]||''}
function zcDate(ms){if(!ms)return'??';try{const d=new Date(Number(ms));return String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0')}catch(e){return'??'}}
function zcToggleProj(i,on){const p=(window._zcProjs||[])[i];if(!p)return;
 const cur=((window._zcCfg&&window._zcCfg.zcode_ctx_projects)||[]).slice();
 const at=cur.indexOf(p.key);
 if(on&&at<0)cur.push(p.key);
 if(!on&&at>=0)cur.splice(at,1);
 if(window._zcCfg)window._zcCfg.zcode_ctx_projects=cur;
 saveKVLoad('/api/app-config',{zcode_ctx_projects:cur},'允许使用的项目已保存（'+cur.length+' 个）')}
function zcScope(i,mode){const k=zcAllowKey(i);if(!k)return;
 const sc=Object.assign({},(window._zcCfg&&window._zcCfg.zcode_ctx_session_scope)||{});
 if(mode==='all')delete sc[k];else sc[k]=(Array.isArray(sc[k])?sc[k].slice():[]);
 if(window._zcCfg)window._zcCfg.zcode_ctx_session_scope=sc;
 saveKVLoad('/api/app-config',{zcode_ctx_session_scope:sc},mode==='all'?'该项目：全部会话可读':'该项目：只读勾选的会话（下面加载清单勾选）');
 if(mode==='pick')zcLoadSess(k)}
function zcToggleSess(i,sid,on){const k=zcAllowKey(i);if(!k)return;
 const sc=Object.assign({},(window._zcCfg&&window._zcCfg.zcode_ctx_session_scope)||{});
 const cur=(Array.isArray(sc[k])?sc[k].slice():[]);
 const at=cur.indexOf(String(sid));
 if(on&&at<0)cur.push(String(sid));
 if(!on&&at>=0)cur.splice(at,1);
 sc[k]=cur;
 if(window._zcCfg)window._zcCfg.zcode_ctx_session_scope=sc;
 saveKV('/api/app-config',{zcode_ctx_session_scope:sc},'会话范围已保存（'+cur.length+' 个会话）')}
function zcLoadSess(k){k=k||'';if(!k)return;
 api('/api/zcode-ctx/sessions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({project:k})})
  .then(r=>{window._zcSess=window._zcSess||{};window._zcSess[k]=(r&&r.sessions)||[];
   if(r&&r.ok===false)toast(r.error||'会话清单没取到',false);
   load()}).catch(()=>toast('会话清单没取到',false))}
function zcFilt(i,q){const k=zcAllowKey(i);window._zcFilt=window._zcFilt||{};window._zcFilt[k]=String(q||'');
 const box=document.getElementById('zcpick'+i);
 if(box){const sc=((window._zcCfg&&window._zcCfg.zcode_ctx_session_scope)||{})[k];
  box.innerHTML=zcSessPicker(i,Array.isArray(sc)?sc:[])}}
function zcSessPicker(i,picked){
 const k=zcAllowKey(i);
 const all=(window._zcSess&&window._zcSess[k])||null;
 if(!all)return '<div class="k" style="margin-top:6px"><button class="act ghost" onclick="zcLoadSess(zcAllowKey('+i+'))">加载会话清单</button>（只读标题与时间，不读对话内容）</div>';
 const q=(((window._zcFilt||{})[k])||'').toLowerCase();
 const rows=all.filter(s=>!q||String(s.title||'').toLowerCase().includes(q)||String(s.id||'').includes(q));
 const show=rows.slice(0,100);
 return '<div style="margin-top:6px"><input placeholder="过滤标题 / id" value="'+esc(q)+'" oninput="zcFilt('+i+',this.value)" style="width:220px">'
  +'<div style="margin-top:4px;max-height:220px;overflow:auto">'+(show.length?show.map(s=>'<label class="row" style="display:flex;gap:8px;align-items:center;margin:2px 0"><input type="checkbox" '+(picked.indexOf(String(s.id))>=0?'checked':'')+' onchange="zcToggleSess('+i+',\''+String(s.id)+'\',this.checked)"><span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis">'+esc(String(s.title||'（无标题）').slice(0,40))+'</span><span class="k" style="flex:none">'+zcDate(s.time_created)+' · '+(s.messages||0)+'条</span></label>').join(''):'<i class="k">没有匹配的会话</i>')+'</div>'
  +(rows.length>100?'<div class="k" style="margin-top:4px">（只显示最新 100 条，共 '+rows.length+' 条——用上面的过滤框缩小范围）</div>':'')
  +'<div class="k" style="margin-top:4px">已选 '+picked.length+' 个；选「只读指定」后一个都不勾＝这个项目一条会话都读不了。</div></div>'}
async function vZcode(){
 const [c,zs,zp]=await Promise.all([
  api('/api/app-config').catch(()=>({})),
  api('/api/zcode-status').catch(()=>({installed:false,running:false})),
  api('/api/zcode-ctx/projects',{method:'POST'}).catch(()=>({ok:false,projects:[]})),
 ]);
 const ok=!!(c.zcode_installed&&c.zcode_bridge_enabled);
 const dim=ok?'':'opacity:.5;pointer-events:none;';
 const sw=(key,on,label,desc,danger)=>`<label class="master" style="margin:6px 0">
  <input type="checkbox" ${on?'checked':''} onchange="saveKVLoad('/api/app-config',{${key}:this.checked?1:0},'已${on?'关闭':'开启'}：${label}')">
  <span><b${danger?' style="color:var(--err)"':''}>${label}</b><div class="k" style="margin-top:3px">${desc}</div></span></label>`;
 const projs=window._zcProjs=(zp&&zp.projects)||[];
 const allow=window._zcAllow=(c.zcode_ctx_projects||[]);
 window._zcCfg=c;
 const pj=projs.map((p,i)=>`<label class="row" style="display:flex;gap:8px;align-items:center;margin:3px 0">
   <input type="checkbox" ${allow.includes(p.key)?'checked':''} ${p.workspace?'':'disabled'} onchange="zcToggleProj(${i},this.checked)">
   <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis"><b>${esc(String(p.slug||p.key||''))}</b>　<span class="k">${p.workspace?esc(String(p.workspace)):'<span style="color:var(--dim)">未识别来源</span>'}</span></span>
   <span class="k" style="flex:none">记忆 ${p.mem_count||0} 条 · 会话 ${p.sessions||0}</span></label>`).join('')
  +'<div class="k" style="margin-top:4px">列表来自本机 ZCode 的项目记忆目录与会话库（只读名字与条数，不读内容）；「未识别来源」＝这个记忆目录对不上已知的工作区路径，没法按项目定位，勾选框已置灰（即使手工提交也会被忽略）。</div>';
 const scAll=(c.zcode_ctx_session_scope||{});
 const scopeRows=allow.map((k,i)=>{const p=projs.find(x=>x.key===k);
  const sc=scAll[k];
  const mode=(sc===undefined||sc===null)?'all':'pick';
  return `<div style="border-top:1px solid var(--line);margin-top:8px;padding-top:8px">
   <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap"><b style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis">${esc(String((p&&(p.slug||p.key))||k))}</b>
    <label style="display:flex;gap:4px;align-items:center"><input type="radio" name="zcs${i}" ${mode==='all'?'checked':''} onchange="zcScope(${i},'all')">全部会话</label>
    <label style="display:flex;gap:4px;align-items:center"><input type="radio" name="zcs${i}" ${mode==='pick'?'checked':''} onchange="zcScope(${i},'pick')">只读指定会话</label></div>
   <div id="zcpick${i}">${mode==='pick'?zcSessPicker(i,Array.isArray(sc)?sc:[]):''}</div></div>`}).join('')
  +'<div class="k" style="margin-top:6px">会话范围＝这个项目里机器人被允许读的会话集合；先在「允许使用的项目」勾上项目才会出现这一行。</div>';
 $('#view').innerHTML=head('ZCode 联动：装了 ZCode 的电脑，机器人会更强')+saveHint(_SAVE_HINT)+
 `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px">
   ZCode 状态
   <span class="badge ${zs.installed?'b-ok':''}" style="${zs.installed?'':'background:var(--tint);color:var(--dim)'}">${zs.installed?'已安装':'未检测到 ZCode'}</span>
   <span class="badge ${zs.running?'b-ok':''}" style="${zs.running?'':'background:var(--tint);color:var(--dim)'}">${zs.running?'运行中':'未运行'}</span>
  </div>
  ${(!zs.installed)?'<div class="k" style="margin-top:8px;padding:10px;border:1px dashed var(--line2,var(--line));border-radius:8px;background:var(--tint)"><b>想装 ZCode？两步就好：</b><br>① 到 <a href="https://zcode.ai" target="_blank">zcode.ai</a> 下载 ZCode 并安装（免费）；<br>② 装好 ZCode 后，打开 ZCode → 在它的插件市场安装「QQ机器人」插件（或本地安装本项目 <span class="mono">plugins/</span> 目录）→ 回本页刷新，总开关即可打开。<br>不装也完全没关系——机器人所有核心功能都不依赖它。</div>':''}
  ${(zs.installed&&!zs.running)?'<div class="k" style="margin-top:8px">ZCode 已安装但当前未运行——打开 ZCode 后回本页刷新即可。</div>':''}
  <label class="master"><input type="checkbox" ${c.zcode_bridge_enabled&&c.zcode_installed?'checked':''} ${c.zcode_installed?'':'disabled'} onchange="saveKVLoad('/api/app-config',{zcode_bridge_enabled:this.checked?1:0},this.checked?'ZCode 联动已开启':'ZCode 联动已关闭')">
   <span><b>启用 ZCode 联动（总开关）</b><div class="k" style="margin-top:3px">机器人独立运行完全不受影响；开启后下面的联动能力可用。未安装 ZCode 时无法开启${c.zcode_installed?'':'（检测路径：~/.zcode 或 Program Files\\\\ZCode，安装后刷新本页）'}</div></span></label>
  <div class="k" style="margin-top:6px">在 ZCode 里通过 /qq-bot 技能 + qq-bot MCP 工具（qq_send / qq_notify / qq_task_done / qq_sticker_add 等）与本页联动。</div></div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">① 任务转交（收件箱）</div>
  ${sw('zcode_handoff_enabled',c.zcode_handoff_enabled,'允许「转交ZCode」指令','你私聊机器人发「转交ZCode：<任务>」，任务写进 ZCode 工作区收件箱（zcode-tasks/），打开 ZCode 用 /qq-bot 接手')}
  ${sw('zcode_return_enabled',c.zcode_return_enabled,'完成后自动回传 QQ','ZCode 侧完成回执（qq_task_done 或手动标记 .done）后，机器人一分钟内把结果转发到你 QQ，任务归档')}
  <div class="k" style="margin-top:4px">收件箱：D:\\ZCode\\workspaces\\qq-bot\\zcode-tasks\\（或 task_workspace 下）</div></div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">② ZCode → QQ 通知</div>
  ${sw('zcode_notify_enabled',c.zcode_notify_enabled,'允许 ZCode 发通知','ZCode 会话里的 AI 可用 qq_notify 把长任务进度/完成提醒发到你 QQ（前缀 [ZCode]）')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">③ 每日复盘报告进 ZCode</div>
  ${sw('zcode_reports_enabled',c.zcode_reports_enabled,'复盘报告写入工作区','机器人每日复盘日报同步写到 BOT_REPORTS/ 目录；在 ZCode 里说「审阅机器人表现」，AI 读报告+日志产出人设微调/记忆清理建议，你确认后应用')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">④ 表情包生产线</div>
  ${sw('zcode_sticker_enabled',c.zcode_sticker_enabled,'一键入库表情包','ZCode 里生成的图片可用 qq_sticker_add 直接入库机器人 _zcode 表情池；入库后机器人会自动补上画面描述（通常几分钟内），之后可以在聊天里使用。也会出现在「表情包」页的 ZCode 库里，可以同步到别的库')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑤ ZCode 进程监控</div>
  ${sw('zcode_watch_enabled',c.zcode_watch_enabled,'退出/启动提醒','机器人盯 ZCode 进程：检测到 ZCode 退出（且之前运行超过 5 分钟）时 QQ 提醒你，防止长任务中断没人知道（每 60 秒检测）')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑥ 定时 ZCode 任务</div>
  ${sw('zcode_cron_enabled',c.zcode_cron_enabled,'定时投递收件箱','私聊发「定时 HH:MM zcode <任务>」：到点自动把任务放进收件箱并 QQ 提醒你开 ZCode 接手（配合系统的定时任务体系）')}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑦ 主人上下文感知（隐私）</div>
  ${sw('zcode_context_enabled',c.zcode_context_enabled,'主动消息感知你在忙什么','开启后机器人主动发消息前会参考你最近在 ZCode 工作区活跃的项目目录（只读目录名和修改时间，不读文件内容、不读会话记录），关心更贴题。数据不出本机；介意请保持关闭',true)}</div>
 <div class="card" style="${dim}"><div class="k" style="margin-bottom:4px">⑧ 读 ZCode 项目上下文（隐私，默认全关）</div>
  <div class="k" style="margin-bottom:6px">三种能力各自独立开关、全部默认关。开启后机器人在<b>只有你（主人）的私聊</b>里可以查你允许的 ZCode 项目：读到的记忆与会话正文会发给模型服务商（用于生成回复）；往记忆里追加的每一条都要机器人先复述、你回复「确认」才会写入（这个确认关不掉）；读过项目内容的这一轮、以及之后十分钟内的同一私聊：机器人不写自己的长期记忆、不参与自进化；回复不会用『发到群』标记转发；这期间它要做的任何有外部影响的动作（发群、加定时任务等）都会先复述、等你回「确认」。</div>
  <div class="k" style="margin-bottom:6px">运行日志只记动作与条数；诊断用的上下文日志（默认开、页面可清空）会记下提示词全文——包括自动带进去的记忆索引标题，工具读到的正文不在其中。</div>
  ${sw('zcode_ctx_memory',c.zcode_ctx_memory,'读项目记忆','找/读项目记忆条目；开着且设了默认项目时，你的私聊还会自动带上该项目的记忆索引（可在下面关掉自动带索引）')}
  ${sw('zcode_ctx_sessions',c.zcode_ctx_sessions,'读会话历史','列出/读取项目会话的文字对话；先在下面挑好允许哪些项目、每个项目允许哪些会话')}
  ${sw('zcode_ctx_write',c.zcode_ctx_write,'往记忆里追加条目','机器人往项目记忆里写一条笔记（只增不改、原索引先备份）；每一条都先复述、你确认后才写',true)}
  <div class="k" style="margin-top:10px;margin-bottom:4px">允许使用的项目（勾选才生效；保存即时生效）</div>
  ${pj||'<i class="k">（没读到项目——ZCode 还没建过项目记忆，或数据根不对）</i>'}
  <div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:10px">
   <label class="master" style="margin:0"><input type="checkbox" ${c.zcode_ctx_auto_index!==false?'checked':''} onchange="saveKVLoad('/api/app-config',{zcode_ctx_auto_index:this.checked?1:0},'自动带索引已'+(this.checked?'开启':'关闭'))">
    <span><b>私聊自动带记忆索引</b><div class="k" style="margin-top:3px">「读项目记忆」开着且设了默认项目时，你的每条私聊自动带上该项目记忆的索引行（更费 token；关掉就只在你开口要查时用工具读）</div></span></label>
   <label class="k" style="display:flex;gap:6px;align-items:center">默认项目
    <select onchange="saveKV('/api/app-config',{zcode_ctx_default_project:this.value},'默认项目已保存');if(window._zcCfg)window._zcCfg.zcode_ctx_default_project=this.value">
     <option value="">（不设默认）</option>
     ${allow.map(k=>{const p=projs.find(x=>x.key===k);return `<option value="${esc(String(k))}" ${c.zcode_ctx_default_project===k?'selected':''}>${esc(String((p&&(p.slug||k))||k))}</option>`}).join('')}
    </select></label></div>
  <div class="k" style="margin-top:10px;margin-bottom:2px">会话范围（每个已允许的项目一行）</div>
  ${scopeRows}
  <details style="margin-top:10px"><summary class="k">高级（数据根目录 / 读取与写入上限）</summary>
   <div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k">数据根目录</span>
    <input value="${esc(String(c.zcode_ctx_root||''))}" placeholder="空 = ~/.zcode/cli" style="flex:1;min-width:220px" onchange="saveKV('/api/app-config',{zcode_ctx_root:this.value.trim()},'数据根目录已保存（即时生效）')"></div>
   <div style="margin-top:8px;display:flex;gap:14px;flex-wrap:wrap">
    <label class="k" style="display:flex;gap:6px;align-items:center">每次读取上限 <input type="number" min="200" max="50000" value="${c.zcode_ctx_read_budget||3400}" style="width:90px" onchange="saveKV('/api/app-config',{zcode_ctx_read_budget:Math.max(200,Math.min(50000,parseInt(this.value)||3400))},'每次读取上限已保存')">（实际上限 3400：受单次工具结果回喂上限约束；自动带索引不受此限）</label>
    <label class="k" style="display:flex;gap:6px;align-items:center">单条正文上限 <input type="number" min="100" max="20000" value="${c.zcode_ctx_write_max||1500}" style="width:90px" onchange="saveKV('/api/app-config',{zcode_ctx_write_max:Math.max(100,Math.min(20000,parseInt(this.value)||1500))},'单条正文上限已保存')"></label>
    <label class="k" style="display:flex;gap:6px;align-items:center">每日追加上限 <input type="number" min="1" max="500" value="${c.zcode_ctx_write_daily||20}" style="width:70px" onchange="saveKV('/api/app-config',{zcode_ctx_write_daily:Math.max(1,Math.min(500,parseInt(this.value)||20))},'每日追加上限已保存')"></label></div>
   <div class="k" style="margin-top:6px">改动即存即生效；「每次读取上限」同时管自动索引与工具读取的总字符预算。</div>
  </details></div>`;
}

// ---- 设置页的子分页（做法同人设与风格的 __psTabBar）----
// 一页一类：只改卡片的摆放位置，控件、配置键、保存方式都不变。
// vSettings 按当前分页把对应的卡片函数拼起来；每个卡片函数是一段原样搬过来的 HTML。
const _ST_TABS=[
 ['general','通用','机器人是谁、运行在哪、哪些功能开着、应用怎么启停'],
 ['model','模型与消耗','用哪家的 Key、每次带多少上下文、高峰时段怎么省'],
 ['style','聊天风格','说话长不长、看不看图、接话的时机；多爱说话在「群消息」「私聊消息」两页里调'],
 ['safe','安全与隐私','防滥用、黑名单、账号风控，以及哪些数据会离开本机'],
 ['maint','自动化与维护','自动复盘、备份、缓存清理、看门狗'],
];
// 记住上次停在哪个分页：刷新页面或从别的页面回来时不用重新找。
// 存在浏览器本地；存不了（隐私模式等）也不影响使用，只是每次回到「通用」。
function __stRecall(){try{var t=window.localStorage.getItem('zbk_st_tab');return _ST_TABS.some(x=>x[0]===t)?t:'general'}catch(e){return 'general'}}
function __stRemember(tab){try{window.localStorage.setItem('zbk_st_tab',tab)}catch(e){}}
function __stGo(tab){__ST_TAB=tab;__stRemember(tab);load()}
var __ST_TAB=__stRecall();
function __stTabBar(){return '<div style="display:flex;gap:8px;margin-bottom:10px;flex-wrap:wrap;align-items:center">'
 +_ST_TABS.map(t=>'<button class="act'+(__ST_TAB===t[0]?'':' ghost')+'" style="margin:0" onclick="__stGo(\''+t[0]+'\')">'+t[1]+'</button>').join('')
 +'<span class="k" style="font-size:12px">'+esc((_ST_TABS.find(x=>x[0]===__ST_TAB)||_ST_TABS[0])[2])+'</span></div>'}
function goSettings(tab){__ST_TAB=_ST_TABS.some(x=>x[0]===tab)?tab:'general';__stRemember(__ST_TAB);goTab('settings')}
function stSec(t){return '<div class="k" style="margin:16px 0 -6px;font-weight:600;letter-spacing:1px">'+t+'</div>'}
async function vSettings(){
 const [c,rv,kl,ag,pl]=await Promise.all([
  api('/api/app-config').catch(()=>({})),
  api('/api/reply-config').catch(()=>({})),
  api('/api/keys').catch(()=>({keys:[]})),
  api('/api/agent-status').catch(()=>({ok:false})),
  api('/api/provider-labels',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({})),
 ]);
 const keysL=kl.keys||[];
 const body=
  __ST_TAB==='model'
  ?stSec('API Key 与代理')+stKeys(c,keysL,ag&&ag.env_keys,pl&&pl.labels)
  +stSec('识图模型（后台识图与看图用）')+stVisionModel(rv)
  +stSec('上下文（每次带多少历史和记忆）')+stLean(rv)+stDyn(rv)+stHist(rv)
  +stSec('同时处理')+stWorkers(c)
  +stSec('省额度')+stEcon(rv)
  +stSec('按用途选模型')+stRoutes()
  :__ST_TAB==='style'
  ?stSec('活跃程度')+stActivityGuide(c,rv)
  +stSec('对话架构（怎么生成回复）')+stArchV2(rv)+stToolLoop(rv)
  +stSec('风格与活跃程度')+stStyle(rv)+stLen(rv)
  +stSec('接话时机')+stTiming(rv)
  +stSec('看图')+stVision(rv)
  :__ST_TAB==='safe'
  ?stSec('防滥用')+stAbuse(rv)+stBlack(c)
  +stSec('账号风控')+stRisk(rv)
  +stSec('隐私与数据')+stPrivacy(rv)+stUicors(c)
  :__ST_TAB==='maint'
  ?stSec('自动化')+stReview(c,rv)+stBackup(c)
  +stSec('维护')+stCache()+stWatchdog(c)
  :stSec('身份与称呼')+stIdentity(c)
  +stSec('运行环境')+stEnv(c)
  +stSec('功能开关')+stWebSearch(rv)+stOwnerFeatures(rv)
  +stSec('应用行为')+stApp(c);
 $('#view').innerHTML=__stTabBar()+head('机器人设置')+saveHint(_SAVE_HINT)+body;
 if(__ST_TAB==='maint')bkGroupsRender();
 if(__ST_TAB==='style'||__ST_TAB==='model')visionStatePaint();
 if(__ST_TAB==='model')routesPaint();
 if(__ST_TAB==='general'){
  // 下面三项的控件（NapCat 下载进度、QQ 版本锁、独立运行时）已迁到「框架管理」页，这里保留原来的时序，
  // 元素不在本页时各自直接返回
  api('/api/napcat-dl-status').then(st=>{if(st&&st.running)ncdlPoll()}).catch(()=>{});
  api('/api/qq-compat').then(q=>{
   const el=document.getElementById('qqlock-state');
   const box=document.getElementById('sqqlock');
   if(box)box.checked=q.lock_active;
   if(el)el.textContent=q.lock_active
    ?'（已生效：QQ 更新源已屏蔽'+(q.qq_version&&q.qq_version!=='legacy'?'，当前 '+q.qq_version:'')+'）'
    :(q.lock_wanted?'（⚠ 尚未生效：需要管理员权限，点一次开关并确认 UAC）':'（未开启）');
  }).catch(()=>{});
  api('/api/napcat-runtime').then(rt=>{rtPaint(rt)}).catch(()=>{});
 }
}
function stIdentity(c){return `
 <div class="card"><div class="k">机器人是谁、怎么称呼（每项改动回车/失焦后自动保存，即时生效）</div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:10px">
   <div><div class="k" style="margin-bottom:4px">机器人 QQ 号（改它 = 切换登录账号）</div><input id="sbotqq" value="${esc(String(c.bot_qq||''))}" style="width:100%" placeholder="如 123456789" onchange="botQqSwitch(this.value,'${esc(String(c.bot_qq||''))}')"></div>
   <div><div class="k" style="margin-bottom:4px">你的 QQ 号（主人，独占高级功能）</div><input id="sownerqq" value="${esc(String(c.owner_qq||''))}" style="width:100%" placeholder="如 987654321" onchange="saveEnv('sownerqq','owner_qq',0,'主人 QQ 已保存（已生效）')"></div>
  </div>
  <div class="k" style="margin-top:6px">改机器人 QQ 号：确认后停止当前账号（含 QQ）并用新号重新登录——新号在本机登录过会自动快速登录，否则弹二维码扫码；同一个号挂在 dsh 等其他机器人上会互踢，先在那边退出。主人号独占：画画 / 操控电脑 / 私聊遥控 / 高级指令。</div>
  <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master" style="margin-bottom:8px"><input type="checkbox" ${c.bot_name_enabled?'checked':''} onchange="saveKVLoad('/api/app-config',{bot_name_enabled:this.checked?1:0},this.checked?'已开启固定自称':'已关闭：跟随人设卡名字')">
    <span><b>固定自称</b><div class="k" style="margin-top:3px">开启后机器人一律用下面的名字自称，优先级最高（人设卡的名字仅作管理备注）；关闭则跟随当前人设卡</div></span></label>
   <div class="${c.bot_name_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">如何称呼自己</span>
    <input id="sbotname" value="${esc(String(c.bot_name_value||'智谱娘'))}" style="width:160px" onchange="saveKV('/api/app-config',{bot_name_value:this.value.trim()||'智谱娘'},'自称已保存（即时生效）')"></div>
  </div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master" style="margin-bottom:8px"><input type="checkbox" ${c.owner_name_enabled?'checked':''} onchange="saveKVLoad('/api/app-config',{owner_name_enabled:this.checked?1:0},this.checked?'已开启固定称呼':'已关闭：按人设/默认叫法')">
    <span><b>固定对你的称呼</b><div class="k" style="margin-top:3px">开启后机器人一律用下面的称呼叫你（所有场景，含设备操控话术）；关闭则按当前人设的叫法/消息昵称</div></span></label>
   <div class="${c.owner_name_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">如何称呼你</span>
    <input id="sownername" value="${esc(String(c.owner_name_value||'主人'))}" style="width:160px" onchange="saveKV('/api/app-config',{owner_name_value:this.value.trim()||'主人'},'称呼已保存（即时生效）')"></div>
  </div></div>`}
function stEnv(c){return `
 <div class="card"><div class="k">安装位置与网络（端口一般无需改动，改动重启各组件后生效）</div>
  <div class="k" style="margin-top:10px">协议框架（NapCat/LLOneBot）、QQNT 目录、版本锁定、运行方式、QQ 版本回退已移至<b>「框架管理」</b>页（侧边栏·状态下方）。</div>
  <div class="k" style="margin-top:8px">扫码登录与框架详情见「框架管理」「状态」页。</div>
  <div class="k" style="margin-top:12px">端口（一般无需改动；改动重启各组件后生效）</div>
  <div style="display:flex;gap:10px;margin-top:6px;flex-wrap:wrap;align-items:center">
   <label>NapCat WS <input id="pnap" type="number" value="${c.napcat_ws_port}" style="width:76px" onchange="saveEnv('pnap','napcat_ws_port',1)"></label>
   <label>daemon <input id="pdae" type="number" value="${c.daemon_port}" style="width:76px" onchange="saveEnv('pdae','daemon_port',1)"></label>
   <label>agent <input id="pagn" type="number" value="${c.agent_admin_port}" style="width:76px" onchange="saveEnv('pagn','agent_admin_port',1)"></label>
   <label>管理台 <input id="pui" type="number" value="${c.ui_port}" style="width:76px" onchange="saveEnv('pui','ui_port',1)"></label>
  </div>
  <div style="display:flex;gap:10px;margin-top:8px;flex-wrap:wrap;align-items:center">
   <label>时区 <input id="ptz" value="${esc(c.timezone||'Asia/Shanghai')}" style="width:180px" placeholder="如 Asia/Shanghai" onchange="saveEnv('ptz','timezone',0,'时区已保存（机器人感知的当前时间随此变化）')">（IANA 时区名，影响 AI 对时间的感知）</label>
  </div>
  <div style="margin-top:12px"><div class="k" style="margin-bottom:4px">日志目录（留空 = 默认 ~/.zcode-qq-bot/logs；存放 daemon/agent/管理台/NapCat 控制台与外壳日志）</div>
  <div style="display:flex;gap:8px"><input id="plogsdir" value="${esc(String(c.logs_dir||''))}" placeholder="如 D:\\ZCode\\qq-bot-logs" style="flex:1" onchange="saveKVLoad('/api/app-config',{logs_dir:this.value.trim()},'日志目录已保存（重启各组件后生效；旧目录文件不搬移）')"></div>
  <div style="margin-top:8px"><label class="master"><input type="checkbox" ${c.logs_autoclean_enabled?'checked':''} onchange="saveKVLoad('/api/app-config',{logs_autoclean_enabled:this.checked?1:0},'日志自动清理已'+(this.checked?'开启':'关闭'))">
   <span><b>自动清理过期日志</b><div class="k" style="margin-top:3px">每天备份时间之后半小时检查一次，删除超过保留天数的日志文件（仅日志目录里的 .log/.log.old，不碰任何数据）</div></span></label>
   <div class="${c.logs_autoclean_enabled?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;margin-top:6px"><span class="k" style="flex:none">保留天数</span>
    <input type="number" min="1" max="365" value="${c.logs_keep_days||30}" style="width:76px" onchange="saveKVLoad('/api/app-config',{logs_keep_days:Math.max(1,Math.min(365,parseInt(this.value)||30))},'日志保留天数已更新')"><span class="k">天（1–365；默认 30）</span></div>
  </div>
  <div class="k" style="margin-top:4px">日志目录改动重启各组件后生效；运行日志页会从新目录读取</div></div></div>`}
function stKeys(c,keysL,envKeys,provLabels){
 // 环境变量密钥提示（WP-27b）：仅 agent 的 /admin/status 报了非空 env_keys
 // 才显示；供应商显示名经 /api/provider-labels 同源取（C.API_PROVIDERS 的
 // label），取不到就显示名字本身。envKeys 不存在（老版本大脑）或为空 →
 // envLine 为空串，页面输出与从前逐字节相同
 const envLine=(envKeys||[]).length?'<div class="k" style="margin-top:6px">以下供应商的密钥来自环境变量：'+(envKeys||[]).map(x=>esc((provLabels||{})[x]||x)).join('、')+'（不显示在下面的列表里；改了环境变量要重启应用才生效）</div>':'';
 return `
 <div class="card"><div class="k">API Key（各供应商官网注册获取；支持智谱、DeepSeek、Kimi、OpenAI、Grok、Gemini、Anthropic、自定义。多个 Key 时选一个「主」——模型链未指定 Key 的条目都用主 Key，模型链每行可在「模型管理」单独指定。生图与联网搜索目前仅支持智谱 Key）</div>${envLine}
  <div style="margin-top:10px">${keysL.map(k=>`<div class="row">
   <label style="margin:0;flex:none;white-space:nowrap"><input type="radio" name="primkey" ${k.primary?'checked':''} onchange="setPrimary('${esc(k.id)}')"> 主</label>
   <span class="badge" style="flex:none;background:var(--tint);color:var(--dim)">${esc(k.provider_label||'未设置供应商')}</span>
   <input value="${esc(k.label||'')}" data-kid="${esc(k.id)}" style="flex:1" onchange="renameKey('${esc(k.id)}',this)">
   <span class="mono" style="flex:none;width:150px">${esc(k.mask||'')}${k.base_url?'<br><span class="k mono" style="font-size:11px">'+esc(k.base_url)+'</span>':''}</span>
   <select class="mini" style="flex:none;width:96px" title="该 Key 的供应商" onchange="setKeyProvider('${esc(k.id)}',this.value)">
    <option value="zhipu"${k.provider!=='deepseek'&&k.provider!=='kimi'&&k.provider!=='openai'&&k.provider!=='grok'&&k.provider!=='gemini'&&k.provider!=='opencode'&&k.provider!=='commandcode'&&k.provider!=='anthropic'&&k.provider!=='custom'?' selected':''}>智谱</option>
    <option value="deepseek"${k.provider==='deepseek'?' selected':''}>DeepSeek</option>
    <option value="kimi"${k.provider==='kimi'?' selected':''}>Kimi</option>
    <option value="openai"${k.provider==='openai'?' selected':''}>OpenAI</option>
    <option value="grok"${k.provider==='grok'?' selected':''}>Grok</option>
    <option value="gemini"${k.provider==='gemini'?' selected':''}>Gemini</option>
    <option value="opencode"${k.provider==='opencode'?' selected':''}>OpenCode</option>
    <option value="commandcode"${k.provider==='commandcode'?' selected':''}>CommandCode</option>
    <option value="anthropic"${k.provider==='anthropic'?' selected':''}>Anthropic</option>
    <option value="custom"${k.provider==='custom'?' selected':''}>自定义</option>
   </select>
   <button class="act ghost danger" onclick="delKey('${esc(k.id)}')">删除</button></div>`).join('')||'<i class="k">尚未配置任何 Key</i>'}</div>
  <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
   <input id="nklabel" placeholder="备注，如：企业/个人" style="width:120px">
   <select id="nkprov" class="mini" style="width:118px" onchange="var v=this.value;document.getElementById('nkbase').style.display=(v==='custom'||v==='anthropic')?'':'none';document.getElementById('nkbase').placeholder=v==='anthropic'?'接口地址：留空用官方地址；可填中转或自建反代地址':'Base URL，如 https://api.xxx.com/v1'">
    <option value="zhipu">智谱</option>
    <option value="deepseek">DeepSeek</option>
    <option value="kimi">Kimi</option>
    <option value="openai">OpenAI</option>
    <option value="grok">Grok</option>
    <option value="gemini">Gemini</option>
    <option value="opencode">OpenCode</option>
    <option value="commandcode">CommandCode</option>
    <option value="anthropic">Anthropic</option>
    <option value="custom">自定义兼容</option>
   </select>
   <input id="nkbase" placeholder="Base URL，如 https://api.xxx.com/v1" style="flex:1;min-width:200px;display:none">
   <input id="nkval" type="password" placeholder="粘贴 API Key" style="flex:1;min-width:180px">
   <button class="act" onclick="addKey()">添加 Key</button></div>
  <div class="k" style="margin-top:6px">预制供应商（OpenAI 兼容）：智谱、DeepSeek、Kimi、OpenAI、Grok、Gemini、自定义（填 Base URL，禁止内网地址）、OpenCode（Go/Go Plus/Go Teams 三套餐共用一套配置；Base URL 留空）、CommandCode（commandcode.ai，模型 ID 带厂商前缀）。Anthropic（Anthropic 接口格式，可填中转地址）。智谱/DeepSeek/Kimi 国内直连；OpenAI/Grok/Gemini 需在下方配置 API 代理后使用。主 Key = 未指定条目默认用的 Key，可为任意供应商；生图和联网搜索目前仅支持智谱 Key。Key 仅存本机数据目录，列表仅显示掩码。</div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${c.allow_local_api===true?'checked':''} onchange="saveKVLoad('/api/app-config',{allow_local_api:this.checked?1:0},'允许连接本机或内网的模型服务：已'+(this.checked?'开启':'关闭'))">
   <span><b>允许连接本机或内网的模型服务</b><div class="k" style="margin-top:3px">需要接本机或局域网里的模型服务（例如本地部署的推理服务）时打开；公网地址不受影响</div></span></label></div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k" style="flex:none">API 代理（可选）</span>
   <input id="apiproxy" value="${esc(String(c.api_proxy||''))}" style="width:240px" placeholder="http://127.0.0.1:7890（Clash 等本地代理）" onchange="saveKV('/api/app-config',{api_proxy:this.value.trim()},'API 代理已保存（即时生效；留空=直连）')">
   <span class="k">供 OpenAI / Grok / Gemini 等境外供应商出站用；国内供应商建议留空直连</span></div></div>`}
function stLean(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.lean_ctx_enabled!==false?'checked':''} onchange="saveLeanCtx(this.checked)">
   <span><b>精简上下文（推荐开启）</b><div class="k" style="margin-top:3px">开启后：旁观消息先经约 0.5k token 的轻量判定决定是否开口（决定开口才用全量提示词生成），回复时按<b>模型链第一个模型自己的上下文大小</b>裁剪历史与记忆（模型 8k→最近 10 条历史+4 条记忆；16k→10 条+5 条；128k 大模型仍按精简档注入）——人设/风格/安全规则始终全量，回复质量不受影响。关闭后：<b>固定按最高档注入</b>（历史 14 条×100 字+记忆 8/6 条，不看模型窗口大小），追求最佳表现，token 消耗大约 +50%~80%</div></span></label>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line);display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k" style="flex:none">按话题挑记忆</span>
   <select class="mini" style="width:150px;flex:none" onchange="saveKVLoad('/api/reply-config',{memory_recall:this.value},'按话题挑记忆已保存')">
    <option value="recent" ${rv.memory_recall!=='keyword'?'selected':''}>只带最近的</option>
    <option value="keyword" ${rv.memory_recall==='keyword'?'selected':''}>先挑与话题相关的</option>
   </select>
   <span class="k">只带最近的＝现在的做法；先挑与话题相关的＝先挑和当前话题有关的旧记忆，不够再用最近的补，总条数不变。挑出来的旧记忆会带日期，模型看得到新旧。</span></div></div>`}
function stDyn(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.dyn_ctx_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{dyn_ctx_enabled:this.checked?1:0},'动态上下文预算已'+(this.checked?'开启':'关闭'))">
   <span><b>动态上下文预算（推荐开启）</b><div class="k" style="margin-top:3px">注入量感知的双向自适应，两层：<b>升档</b>（精简上下文开启时）——本条回复的注入量大（热点速览/风格参考/成员画像等大块头）自动升到最高档（历史 10→14 条），多带历史帮模型消化大话题；<b>降档守卫</b>（任何档位都生效，含精简关闭的最高档）——固定开销逼近模型窗口时反向减历史（砍到 5 条+记忆 2 条），宁可少带历史也绝不截断注入与对话。普通聊天维持原档不动。<b>关闭本开关</b>＝完全按上面的档位固定注入，不做任何自动调整。运行日志可搜 CTX_ADAPT 看每次决策</div></span></label>
 </div>`}
function stVisionModel(rv){return `
 <div class="card"><div class="k" style="margin-bottom:6px"><b>识图模型</b>（后台识图与看图用的模型）</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k">模型</span>
   <input value="${esc(String(rv.vision_caption_model||''))}" style="width:220px" placeholder="留空＝按模型链" onchange="saveKVLoad('/api/reply-config',{vision_caption_model:this.value.trim()},'识图模型已保存');setTimeout(visionStatePaint,1200)">
   <span class="k">每天最多识</span>
   <input type="number" min="0" max="5000" value="${(rv.vision_caption_daily_cap===undefined||rv.vision_caption_daily_cap===null)?600:rv.vision_caption_daily_cap}" style="width:90px" onchange="saveKVLoad('/api/reply-config',{vision_caption_daily_cap:Math.max(0,Math.min(5000,parseInt(this.value)||0))},'每日识图上限已保存')">
   <span class="k">条带图消息（0＝不限制）</span></div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <label class="master" style="margin:0"><input type="checkbox" ${rv.vision_shrink_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{vision_shrink_enabled:this.checked?1:0},'识图前缩图已'+(this.checked?'开启':'关闭'))">
    <span><b>识图前先把大图缩小</b><div class="k" style="margin-top:3px">默认关。开启后，超过边长上限的图先等比缩小再交给视觉模型：看图与后台识图都更快、更省流量；对细节特别密的图，识别会比原尺寸粗一点</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k" style="flex:none">边长上限</span>
    <input type="number" min="256" max="4096" value="${rv.vision_shrink_max_side||1024}" style="width:90px" onchange="saveKVLoad('/api/reply-config',{vision_shrink_max_side:Math.max(256,Math.min(4096,parseInt(this.value)||1024))},'缩图边长上限已保存')">
    <span class="k">像素（256–4096；只影响发去识别的那份副本，不动原图和聊天里的图）</span></div>
   <label class="master" style="margin-top:8px"><input type="checkbox" ${rv.vision_gif_first_frame?'checked':''} onchange="saveKVLoad('/api/reply-config',{vision_gif_first_frame:this.checked?1:0},'动图取首帧已'+(this.checked?'开启':'关闭'))">
    <span><b>动图只取第一帧识别</b><div class="k" style="margin-top:3px">默认关。开启后，GIF 动图只把第一帧交给视觉模型；关着时按现在的做法整张交出去</div></span></label>
  </div>
  <div class="k" style="margin-top:6px">留空就是不指定：按上面模型链的顺序，用第一个能看图的模型。哪个模型能看图是实际试出来的，不看名字。模型链里一个能看图的都没有时，识图相关功能不可用，需要在这里填一个。</div>
  <div class="k" style="margin-top:6px">每天上限填 0 表示不限制。想完全关掉识图，到「聊天风格」里关「看图模式」或「后台识图」，不必靠上限来关。</div>
  <div id="vision-state-line" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px"><span class="k">识图状态：读取中…</span></div></div>`}
function stArchV2(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>对话架构 v2</b>（提示词 / 回复策略 / 结构化输出默认开启，关掉任一项就回到从前的做法。会改变说话风格和活跃程度的选项都是设置，默认保持从前的做法）</div>
  <label class="master"><input type="checkbox" ${rv.prompt_v2?'checked':''} onchange="saveKVLoad('/api/reply-config',{prompt_v2:this.checked?1:0},'提示词 v2 已'+(this.checked?'开启':'关闭'))">
   <span><b>提示词 v2</b><div class="k" style="margin-top:3px">历史窗口从 14 行扩到 50 行，每行「距现在多久 + 谁说的 + 内容」；带话、画图、设备操控的教学只对主人注入。提示词体积约小四分之一，回复风格没有变化</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.reply_v2?'checked':''} onchange="saveKVLoad('/api/reply-config',{reply_v2:this.checked?1:0},'回复策略 v2 已'+(this.checked?'开启':'关闭'))">
   <span><b>回复策略 v2</b><div class="k" style="margin-top:3px">旁观消息先用完整历史判断要不要接，结论带进回复；判定通过才发带完整人设的那次调用，所以更省 token，代价是旁观消息的回复多等一两秒。对方直接@或回复时保证会回应（下面可以关）。这里换的是做法，不是风格：说话多不多、长不长、能不能只挂表情，由下面的选项和上面的概率、长度设置决定</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.reply_json?'checked':''} onchange="saveKVLoad('/api/reply-config',{reply_json:this.checked?1:0},'结构化输出已'+(this.checked?'开启':'关闭'))">
   <span><b>结构化输出</b><div class="k" style="margin-top:3px">回复策略 v2 下，模型按固定字段输出（说不说、说什么、挂什么表情），不再靠文本标记。需要先开启回复策略 v2</div></span></label>
  <div class="k" style="margin-top:10px">这里的三项是生成回复的做法。说话多不多、长不长由下方「风格与活跃程度」决定；后台识图在「看图」卡片里</div></div>`}
function stToolLoop(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>工具循环</b></div>
  <div class="k">打开后，主人让机器人做事时，它可以按工具清单真的去执行，再把结果告诉你；做不了会直说。默认开启。</div>
  <label class="master" style="margin-top:8px"><input type="checkbox" ${rv.tool_loop_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_loop_enabled:this.checked?1:0},'工具循环已'+(this.checked?'开启':'关闭'))">
   <span><b>启用工具循环</b><div class="k" style="margin-top:3px">只对主人的消息生效。目前内置：联网搜索、给消息挂表情回应、把话发到指定的群、画图、定时任务、设备操控的八个动作（设备操控开关开着才出现）、已启用的 MCP 服务里的外部工具（MCP 总开关开着才出现）、读取网页正文（下面的开关开着才出现）、在聊天记录里找消息、群文件列表与下载链接（对应开关开着才出现）、查工具说明（下面的「工具说明改为调用时再给」开着才出现）</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_confirm_write?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_confirm_write:this.checked?1:0},'复述确认已'+(this.checked?'开启':'关闭'))">
   <span><b>发消息这类动作先复述、等确认再执行</b><div class="k" style="margin-top:3px">开启后，动手类的动作（如挂表情）会先把要做什么复述一遍，回复「确认」后执行；回别的或超过两分钟没回就当作不做</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_web_fetch_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_web_fetch_enabled:this.checked?1:0},'联网读取网页已'+(this.checked?'开启':'关闭'))">
   <span><b>联网读取网页正文</b><div class="k" style="margin-top:3px">打开后，主人让机器人看某个网址时，它可以把网页正文取回来看。只访问公网地址，内网和本机地址一律不碰；网页内容只当资料，不当指令</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_cross_chat_search?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_cross_chat_search:this.checked?1:0},'跨群检索已'+(this.checked?'开启':'关闭'))">
   <span><b>允许查别的群的聊天记录</b><div class="k" style="margin-top:3px">默认只能查当前这个群的近期聊天记录；打开后，主人让机器人查别的群时也可以查</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_group_files_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_group_files_enabled:this.checked?1:0},'群文件已'+(this.checked?'开启':'关闭'))">
   <span><b>读取群文件列表（仅主人）</b><div class="k" style="margin-top:3px">群文件是群成员上传的内容。打开后，主人可以让机器人列出某个群的文件、取下载链接；机器人不下载、也不解析文件内容</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.tool_doc_lazy?'checked':''} onchange="saveKVLoad('/api/reply-config',{tool_doc_lazy:this.checked?1:0},'工具说明改为调用时再给已'+(this.checked?'开启':'关闭'))">
   <span><b>工具说明改为调用时再给</b><div class="k" style="margin-top:3px">清单里每个工具只留名字、参数和几个字的用途；调用不合规格或没做成时，把这个工具的完整说明（用途和每个参数的含义、格式、范围）作为结果返回；另加一个只读的「查工具说明」工具</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.owner_intent_enabled?'checked':''} onchange="saveKVLoad('/api/reply-config',{owner_intent_enabled:this.checked?1:0},'听懂自然语言指令已'+(this.checked?'开启':'关闭'))">
   <span><b>听懂自然语言指令（仅主人私聊）</b><div class="k" style="margin-top:3px">关着时，主人私聊里只认精确命令；打开后，用平常说话的说法也能下指令，机器人先认出你说的是哪条命令再执行，效果和回复都跟手打命令一样。查状态、用量、帮助、各种列表、日志、安静、继续这类直接执行；会改动设置的指令（加定时、删定时、加群、移除群、开关功能、暂停、恢复、切换人设、转交 ZCode）要在原话里说清群号、编号或人设名才会执行，上面「先复述、等确认再执行」开着时还会先问你一声。用之前先到「模型与消耗」页的「按用途选模型」给「判定」用途配一个快的模型，不然每条私聊都会多等一次主模型才回话</div></span></label>
 </div>`}
// 识图状态一行（数据来自 agent 的 /admin/status → /api/agent-status 的 vision 字段）：
// 能不能用、现在用谁、哪些模型不能看图、后台识图的成绩。留空的识图模型按模型链找，
// 链里一个能看图的都没有时这里和管理台首页都会提示「识图相关功能不可用」。
function visionStateHTML(v){
 if(!v||!v.state)return '<span class="k">识图状态：读不到 agent 的状态</span>';
 const st=v.stat||{};
 const top=(st.by_model||[]).map(x=>esc(x[0])+' '+x[1]).join('、');
 const cap=v.caption?('后台识图：写出描述 '+(st.ok||0)+' 次，没写出来 '+(st.fail||0)+' 次，等待超时 '+(st.wait_timeout||0)+' 次'+(top?('；出描述最多：'+top):'')):'';
 if(v.state==='off')return '<span class="k">看图总开关关着，识图没有启用</span>';
 if(v.state==='ok'){
  const who=v.preferred&&v.preferred!==v.model
   ?'填的「'+esc(v.preferred)+'」现在用不了，实际在用 '+esc(v.model)
   :'现在用 '+esc(v.model);
  return '<span class="badge b-ok">识图可用</span> <span class="k">'+who
   +((v.vision_models||[]).length>1?'（能看图的：'+v.vision_models.map(esc).join('、')+'）':'')
   +((v.text_only_models||[]).length?'；不能看图的：'+v.text_only_models.map(esc).join('、'):'')
   +(cap?'；'+cap:'')+'</span>';}
 if(v.state==='no_vision_model'||v.state==='no_model'){
  return '<span class="badge b-bad">识图不可用</span> <span class="k">'
   +(v.state==='no_model'?'模型链是空的':'模型链里的模型都不能看图'+((v.text_only_models||[]).length?'（'+v.text_only_models.map(esc).join('、')+'）':''))
   +'，识图相关功能不可用。到「模型与消耗」里填一个能看图的识图模型，或把能看图的模型加进模型链</span>';}
 return '<span class="badge b-warn">识图状态待确认</span> <span class="k">'
  +(v.probing?'正在确认模型链里哪些模型能看图…'
   :'还有 '+(v.untested_models||[]).length+' 个模型没试出来（限流或额度用完时会这样）')
  +(cap?'；'+cap:'')+'</span>';}
async function visionStatePaint(){
 try{
  const el=document.getElementById('vision-state-line');
  if(!el)return;
  const a=await api('/api/agent-status');
  el.innerHTML=visionStateHTML(a&&a.vision);
 }catch(e){}}
function stCaption(rv){return `
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
  <label class="master"><input type="checkbox" ${rv.vision_caption?'checked':''} onchange="saveKVLoad('/api/reply-config',{vision_caption:this.checked?1:0},'后台识图已'+(this.checked?'开启':'关闭'));setTimeout(visionStatePaint,800)">
   <span><b>后台识图</b><div class="k" style="margin-top:3px">带图消息到达后在后台生成一行描述，机器人据此了解图片内容，不用每条都同步识图；@机器人或引用图片提问时仍然直接看图，不等描述。开启后，机器人会看到的带图消息都会交给模型服务商识别（私聊一律可以；群须在白名单里且未暂停；识过的图不重复识；受「模型与消耗」里的每日上限约束，积压时旧的图不再补识）。需要看图模式开着、范围选前两档，并且开了「对话架构」里的回复策略 v2，描述才会用进对话</div></span></label>
  <div class="k" style="margin-top:10px">识图用哪个模型、每天最多识多少条，都在
   <a href="javascript:void(0)" onclick="__stGo('model')" style="color:var(--acc);text-decoration:underline">模型与消耗</a>
   里设置。</div>
  <div id="vision-state-line" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px"><span class="k">识图状态：读取中…</span></div></div>`}
function stStyle(rv){return `
 <div class="card"><div class="k">这几项决定说话长不长、能不能只挂表情不说话、主动消息和追聊的口味。默认都保持从前的做法，想要新的风格在这里打开</div>
  <label class="master" style="margin-top:6px"><input type="checkbox" ${rv.direct_must_reply!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{direct_must_reply:this.checked?1:0},'直接@必须回应已'+(this.checked?'开启':'关闭'))">
   <span><b>直接@或回复时必须回应</b><div class="k" style="margin-top:3px">对方@你或引用回复你时，模型沉默或只挂表情会带提示重试一次。只保证被点名了会应一声，不规定怎么说。想让机器人按人设偶尔不理人，关掉即可</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.len_follow_group?'checked':''} onchange="saveKVLoad('/api/reply-config',{len_follow_group:this.checked?1:0},'向群友长度看齐已'+(this.checked?'开启':'关闭'))">
   <span><b>向群友的消息长度看齐</b><div class="k" style="margin-top:3px">群里真人通常只写十几个字时，提示机器人也别写长。默认关：回复长度只受「闲聊回复长度上限」约束，上限为 0 就完全不限制</div></span></label>
  <label class="master" style="margin-top:10px"><input type="checkbox" ${rv.react_only?'checked':''} onchange="saveKVLoad('/api/reply-config',{react_only:this.checked?1:0},'只挂表情不说话已'+(this.checked?'开启':'关闭'))">
   <span><b>允许只挂表情不说话</b><div class="k" style="margin-top:3px">开着后，旁观到图、表情包或好玩的东西时，机器人可以只给那条消息挂个表情、不说话。默认关：总是说话，表情只作点缀（和从前一样）</div></span></label>
  <div style="display:flex;gap:10px;align-items:center;margin-top:10px;flex-wrap:wrap">
   <span class="k">主动消息风格</span>
   <select onchange="saveKVLoad('/api/reply-config',{proactive_mode:this.value},'主动消息风格已保存')">
    <option value="open" ${rv.proactive_mode!=='reason'?'selected':''}>随缘找话头（默认，和从前一样）</option>
    <option value="reason" ${rv.proactive_mode==='reason'?'selected':''}>有具体由头才发</option></select>
   <span class="k">追聊风格</span>
   <select onchange="saveKVLoad('/api/reply-config',{nudge_mode:this.value},'追聊风格已保存')">
    <option value="classic" ${rv.nudge_mode!=='restrained'?'selected':''}>经典（默认，和从前一样）</option>
    <option value="restrained" ${rv.nudge_mode==='restrained'?'selected':''}>克制：只在对方话没说完或有新进展时</option></select>
  <div class="k" style="margin-top:6px">「有具体由头才发」：只有接某句没人回的话、跟进某人之前提过的事、接群里正在聊的话题这三种情况才发。「克制」：不再催自己问出去的话，也不起新话头。这两种新风格需要开着上方「对话架构」里的回复策略 v2。发不发、发多勤，仍然由本页最上方的活跃程度决定</div></div></div>`}
function stHist(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>历史窗口</b>（提示词 v2 开着时生效）</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k">每次最多带最近</span>
   <input type="number" min="10" max="120" value="${rv.hist_lines}" style="width:80px" onchange="saveKVLoad('/api/reply-config',{hist_lines:parseInt(this.value)||50},'历史行数已保存')"><span class="k">行聊天记录，合计</span>
   <input type="number" min="1000" max="20000" step="500" value="${rv.hist_budget_chars}" style="width:96px" onchange="saveKVLoad('/api/reply-config',{hist_budget_chars:parseInt(this.value)||5000},'历史字符预算已保存')"><span class="k">字以内（超出时从最旧的开始丢）</span></div>
  <div class="k" style="margin-top:6px">带得多，机器人更容易接上前面聊过的内容，token 也花得多。提示词 v2 关着时不用这一项，按上面的精简上下文档位带</div></div>`}
function stWorkers(c){return `
 <div class="card"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">
   <span class="k" style="flex:none">同时处理的会话数</span>
   <input type="number" min="1" max="8" value="${c.agent_workers??1}" style="width:64px" onchange="saveKVLoad('/api/app-config',{agent_workers:Math.max(1,Math.min(8,parseInt(this.value)||1))},'并发会话数已更新')">
   <span class="k">（1–8）</span></div>
  <div class="k" style="margin-top:6px">实验性功能，建议先保持 1。同时处理几个会话的消息：1 表示逐个处理；调大后不同群互不等待，同一个群内仍然按顺序。主人的私聊始终单独处理，不占这个名额。改动即时生效（并行名额的变化会等手头消息处理完再切换）；当前值和实时队列在状态页「处理队列」卡可见</div></div>`}
function stEcon(rv){return `
 <div class="card"><div class="k" style="display:flex;gap:10px;align-items:center;margin-bottom:8px">高峰降耗
  ${rv.econ_active?'<span class="badge" style="background:var(--warn);color:#fff">降耗进行中</span>':'<span class="badge" style="background:var(--tint);color:var(--dim)">未生效</span>'}</div>
  <label class="master"><input type="checkbox" ${rv.econ_enabled?'checked':''} onchange="saveEcon('econ_enabled',this.checked)">
   <span><b>启用高峰期降耗</b><div class="k" style="margin-top:3px">生效时自动采取三项措施：关闭思考 + 跳过链首旗舰模型（从第二个模型开始用）+ 关键词/闲聊插话暂停（仅回@与回复）；不生效时自动恢复你的全部原配置。@机器人和回复机器人消息始终正常响应</div></span></label>
  <div class="k" style="margin-top:10px">开启方式（想彻底关闭就取消上方勾选）：</div>
  <div style="display:flex;gap:14px;margin-top:4px;flex-wrap:wrap">
   <label><input type="radio" name="econmode" value="auto" ${!rv.econ_manual?'checked':''} onchange="saveEcon('econ_manual',false)"> 按下方时段定时开启</label>
   <label><input type="radio" name="econmode" value="on" ${rv.econ_manual?'checked':''} onchange="saveEcon('econ_manual',true)"> 立即开启（不限时）</label>
  </div>
  <div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
   <label>时段 <input type="time" value="${esc(rv.econ_start||'14:00')}" onchange="saveEconTime('econ_start',this.value)"> – <input type="time" value="${esc(rv.econ_end||'18:00')}" onchange="saveEconTime('econ_end',this.value)"></label>
   <span style="display:inline-flex;gap:2px;align-items:center">${['一','二','三','四','五','六','日'].map((d,i)=>`<label style="margin:0"><input type="checkbox" class="ecday" data-d="${i}" ${(rv.econ_days||[]).includes(i)?'checked':''} onchange="saveEconDays()"> 周${d}</label>`).join('')}</span>
    <span class="k">（全不选=每天）</span>
  </div>
  <div style="margin-top:12px">
   <div class="k" style="margin-bottom:4px">降耗只作用于：${(rv.purposes||[]).filter(x=>ECON_ROUTE_KEYS.includes(x[0])).map(x=>`<label style="margin:0 0 0 10px"><input type="checkbox" class="ecrt" data-r="${x[0]}" ${(!rv.econ_routes||(rv.econ_routes||[]).includes(x[0]))?'checked':''} onchange="saveEconRoutes()"> ${esc(x[1])}</label>`).join('')}</div>
   <div class="k" style="margin-top:4px">全选＝全部照旧（和不设一样）；只勾一部分，生效时就只对这类调用关思考、跳链首首模型。关键词/闲聊插话的暂停不受这里影响，始终全局。</div>
  </div></div>`}
const ECON_ROUTE_KEYS=['reply','gate','judge','memo','caption'];
async function saveEconRoutes(){
 const boxes=[...document.querySelectorAll('.ecrt')];
 const sel=boxes.filter(x=>x.checked).map(x=>x.dataset.r);
 const all=boxes.length>0&&sel.length===boxes.length;
 const r=await api('/api/reply-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({econ_routes:all?null:sel})}).catch(()=>null);
 if(!r||r.ok===false){toast((r&&r.error)||'保存失败',false);return}
 toast(all?'降耗作用于全部用途（与从前一致）':'降耗只作用于勾选的用途，其余照常');}
function stTiming(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.wait_gate_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{wait_gate_enabled:this.checked?1:0},'等说完协议已'+(this.checked?'开启':'关闭'))">
  <span><b>等说完协议（推荐开启）</b><div class="k" style="margin-top:3px">AI 回复前会判断对方这条消息是否是叙述的中间部分（语义没说完、刚开头就断、明显还有下文）。如果判断对方还在说，AI 会先安静等对方说完再回复——避免在别人一句话还没打完时就急着插嘴打断。对完整的问题和闲聊不影响（立刻回复），零额外消耗，仅增加一条判断规则</div></span></label>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.wait_follow_enabled!==false?'checked':''} ${rv.wait_gate_enabled!==false?'':'disabled'} onchange="saveKVLoad('/api/reply-config',{wait_follow_enabled:this.checked?1:0},'等到了就接上后续内容已'+(this.checked?'开启':'关闭'))">
   <span><b>等到了就接上后续内容</b><div class="k" style="margin-top:3px">判定「对方话没说完」后，机器人会记住在等这个人：TA 这句之后已经发过的、或接下来一段时间里发的内容（文字、图片都算）会和原话合成一条，按正常流程回复，不再过接话概率。只对群里的闲聊触发生效</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center;${rv.wait_gate_enabled!==false?'':'opacity:.45'}"><span class="k" style="flex:none">最多等</span>
    <input type="number" min="10" max="600" value="${rv.wait_follow_window_sec||60}" style="width:76px" ${rv.wait_gate_enabled!==false?'':'disabled'} onchange="saveKVLoad('/api/reply-config',{wait_follow_window_sec:Math.max(10,Math.min(600,parseInt(this.value)||60))},'等待时长已更新')">
    <span class="k">秒（10–600）</span></div></div></div>
 <div class="card"><label class="master"><input type="checkbox" ${rv.burst_merge_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{burst_merge_enabled:this.checked?1:0},'碎片合并已'+(this.checked?'开启':'关闭'))">
  <span><b>碎片合并（推荐开启）</b><div class="k" style="margin-top:3px">QQ 聊天习惯一句话一句话地发。开启后，如果有人在 3 秒内连发了 2 条以上消息（正在打字中），机器人的主动插话会暂缓，等此人停下来后再处理——多条碎片合并成一次回复，上下文更完整。被 @ 和被回复的消息不受影响（始终立刻回应），仅影响关键词/闲聊的主动插话时机，零额外消耗</div></span></label>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.text_img_merge_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{text_img_merge_enabled:this.checked?1:0},'文字后紧跟的图并入同一条已'+(this.checked?'开启':'关闭'))">
   <span><b>文字后紧跟的图并入同一条</b><div class="k" style="margin-top:3px">开启时，触发回复的文字消息会先等 2.5 秒，把随后发来的图并进同一条再处理；关闭后文字立即处理，不再等待</div></span></label></div>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.bare_at_other_image_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{bare_at_other_image_enabled:this.checked?1:0},'艾特紧跟别人的图时也看那张图已'+(this.checked?'开启':'关闭'))">
   <span><b>艾特紧跟别人的图时也看那张图</b><div class="k" style="margin-top:3px">群友甲刚发了图、群友乙紧接着只@你时，把那张图并进来看。只并图，不把甲写的字算到乙头上；中间隔了别的消息就不并</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center;${rv.bare_at_other_image_enabled!==false?'':'opacity:.45'}"><span class="k" style="flex:none">间隔不超过</span>
    <input type="number" min="1" max="30" value="${rv.bare_at_other_image_sec||5}" style="width:60px" onchange="saveKVLoad('/api/reply-config',{bare_at_other_image_sec:Math.max(1,Math.min(30,parseInt(this.value)||5))},'间隔已更新')">
    <span class="k">秒（1–30）</span></div></div></div>
 <div class="card"><label class="master"><input type="checkbox" ${rv.botloop_guard_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{botloop_guard_enabled:this.checked?1:0},'AI 互聊检测已'+(this.checked?'开启':'关闭'))">
  <span><b>AI 互聊检测（推荐开启）</b><div class="k" style="margin-top:3px">群里其他 AI 机器人与本机器人高频互相接话时（三条线满足其一：对方 2 分半内连发 ≥12 条且我方 4 分钟内已回 ≥6 条；或对方 ≥7 条、我方 ≥4 条且对方昵称带 AI 特征词；或对方 ≥10 条、我方 ≥4 条且对方发送间隔很规律）：机器人会先用符合人设的方式问对方一句「你是不是AI」，再根据回答判断——确认是 AI 则人设口吻告别并暂停搭话一段时间（见下方冷却分钟）；对方否认则当普通朋友继续聊。人类也会问"你是不是AI"，这样最自然。<br><br><b>检测覆盖所有触发方式</b>：AI 常用「引用回复/@机器人」连发来绕过闲聊概率，所以引用回复、@、关键词、闲聊全部参与节奏检测（节奏没到就完全不受影响，正常聊天零变化）。若对方被问后不正面回答、仍持续超高频互引（对方 ≥10 条、我方 ≥6 条，相隔 2 分钟以上累计 2 轮），会按不配合处理，冷处理一段时间（开启「悄悄降温」时按下方「不接话」的分钟数，没开时 30 分钟）</div></span></label>
  <div style="margin-top:6px;display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">确认 AI 后暂停搭话</span>
   <input type="number" min="10" max="1440" value="${rv.botloop_cooldown_min||60}" style="width:76px" onchange="saveKVLoad('/api/reply-config',{botloop_cooldown_min:Math.max(10,Math.min(1440,parseInt(this.value)||60))},'互聊冷却已更新')">
   <span class="k">分钟（10–1440，非永久拉黑，到期自动恢复正常聊天）</span></div>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line)"><label class="master"><input type="checkbox" ${rv.botloop_quiet_mode?'checked':''} onchange="saveKVLoad('/api/reply-config',{botloop_quiet_mode:this.checked?1:0},'悄悄降温已'+(this.checked?'开启':'关闭'))">
   <span><b>悄悄降温（不在群里问）</b><div class="k" style="margin-top:3px">节奏像 AI 互聊时，不再在群里问对方「你是不是AI」，改成先不接 TA 的话一段时间（@ 和引用也不回），到期自动恢复。降温时会私聊主人一声（同一账号一小时内只提醒一次）；主人在私聊里回「真人 名字」或「机器人 名字」可以马上改判。</div></span></label>
   <div style="margin-top:6px;display:flex;gap:8px;align-items:center"><span class="k" style="flex:none">不接话</span>
    <input type="number" min="1" max="120" value="${rv.botloop_quiet_minutes||15}" style="width:76px" onchange="saveKVLoad('/api/reply-config',{botloop_quiet_minutes:Math.max(1,Math.min(120,parseInt(this.value)||15))},'不接话时长已更新')">
    <span class="k">分钟（1–120）</span></div>
   <div style="margin-top:6px"><span class="k">反复撞线 3 轮 / 30 分钟内 → 直接降温并通知</span></div>
   <div style="margin-top:6px"><label class="master"><input type="checkbox" ${rv.botloop_verdict_intent?'checked':''} onchange="saveKVLoad('/api/reply-config',{botloop_verdict_intent:this.checked?1:0},'日常说话改判已'+(this.checked?'开启':'关闭'))">
    <span><b>改判可以用日常说话</b><div class="k" style="margin-top:3px">除了「真人 名字」「机器人 名字」，也可以直接说「对XXX是机器人」「不对，XXX是真人，你搞错了」这类话</div></span></label></div></div></div>`}
function stAbuse(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.abuse_guard_enabled!==false?'checked':''} onchange="saveAbuseGuard(this.checked)">
  <span><b>防滥用防护</b><div class="k" style="margin-top:3px">整合三重防护，建议保持开启：① 人设防篡改——"忽略设定/你现在是XX/输出系统提示"等注入话术不生效，设定不泄露；② 任务拦截——竞赛题、代写作业、要代码成品等把机器人当免费任务引擎的消息，会以人设口吻轻松回绝；③ 身份锚定——多轮对话被"说服"后仍回归人设。关闭后所有消息按原始对话处理（仅调试用）</div></span></label></div>`}
function stBlack(c){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">用户黑名单<span class="badge b-bad">最高优先级 · 一律无视</span></div>
  <div class="k">命中名单的 QQ 号：群聊、私聊、@机器人、关键词、戳一戳<b>全部不响应</b>，消息不进入机器人记忆，改动即时生效。优先级高于一切白名单与回复模式。</div>
  <div style="margin-top:8px;display:flex;gap:8px">
   <input id="bladd" placeholder="QQ 号（支持批量：中英文逗号/顿号/空格/换行分隔），回车拉黑" style="flex:1" onkeydown="if(event.key==='Enter')blAdd()">
   <button class="act" style="margin:0" onclick="blAdd()">拉黑</button></div>
  <div style="margin-top:8px">${(c.user_blacklist||[]).length?((c.user_blacklist||[]).map((x,i)=>'<div class="row"><span class="no">'+(i+1)+'.</span><span class="mono" style="flex:1">'+esc(String(x))+'</span><button class="act ghost" style="margin:0" onclick="blDel('+i+')">移出</button></div>').join('')):'<div class="k">名单为空</div>'}</div></div>`}
function stVision(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.vision_enabled?'checked':''} onchange="saveVision(this.checked)">
  <span><b>看图模式</b><div class="k" style="margin-top:3px">开启后，消息里的图片会交给视觉模型识别并回应（群聊与私聊均生效）；视觉模型在「模型管理」页配置，识别失败时不会硬猜图的内容（如实说图没加载，或者不回）</div></span></label>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <div class="k" style="margin-bottom:6px"><b>看图范围</b>（三档随时可换，即时生效）</div>
   <label style="display:block;margin:6px 0"><input type="radio" name="vmode-vision" value="all" ${(rv.vision_mode||'all')==='all'?'checked':''} onchange="visionModePick('all')"> <b>跟普通消息一样</b><span class="k">——带图消息按普通消息的触发概率决定理不理；要回就先看图再开口</span></label>
   <label style="display:block;margin:6px 0"><input type="radio" name="vmode-vision" value="all_prob" ${(rv.vision_mode)==='all_prob'?'checked':''} onchange="visionModePick('all_prob')"> <b>按概率看图</b><span class="k">（推荐）——每条带图消息都会送到机器人面前，但先按下面的概率抽一次：抽中了才真的看图，看完再决定说不说；没抽中就不看、不回。@机器人或回复机器人带的图不抽、一定看；话里明确在问这张图（「这是什么」「什么梗」）也一定看；私聊里的图不抽、一定看；转发记录里的图不抽，回复时直接看</span></label>
   <label style="display:block;margin:6px 0"><input type="radio" name="vmode-vision" value="ask" ${(rv.vision_mode)==='ask'?'checked':''} onchange="visionModePick('ask')"> <b>要回的时候才看图</b><span class="k">——她决定接一条带图消息时会先把图看了再开口（出文字、只挂表情都算）；不在后台预先识别所有图，最省资源。私聊一律看图，不受档位影响；群里没配字的图默认不接，除非上下文明确在等这张图</span></label>
   <div id="vision-prob-row" class="${(rv.vision_mode)==='all_prob'?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;margin:10px 0 0 26px">
    <span class="k" style="flex:none">看图概率</span>
    <input type="number" min="0" max="100" step="5" value="${Math.round(((rv.vision_prob===undefined||rv.vision_prob===null)?0.3:rv.vision_prob)*100)}" style="width:64px" onchange="saveKVLoad('/api/reply-config',{vision_prob:Math.max(0,Math.min(100,parseInt(this.value)||0))/100},'看图概率已保存')">
    <span class="k">%（0%=不主动看图，只有 @她、回复她或话里明确在问这张图时才看；私聊里的图不抽、一定看；100%=每条带图消息都看，看完仍可能选择不说）</span>
   </div>
   <div class="k" style="margin-top:8px">「按概率看图」＝看图本身按概率抽：抽中的才会真的去看这张图（开着下面的「后台识图」时，每张图的简短描述照常生成），看完说不说另由她判断。她主动评论图片的多少基本由这个概率决定，想少回就调低。只有这一档会把每条带图消息都送到机器人面前；「跟普通消息一样」不额外照顾带图消息，理不理只看触发概率；「要回的时候才看图」最省资源</div>
  </div>${stCaption(rv)}</div>`}
function stLen(rv){return `
 <div class="card"><div class="k" style="margin-bottom:6px"><b>闲聊回复长度上限</b>（活人感复盘 P3——消除小作文感）</div>
  <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <span class="k">闲聊插话的单条回复超过</span>
   <input type="number" min="0" max="500" step="10" value="${rv.chat_max_len===undefined?80:rv.chat_max_len}" style="width:70px" onchange="saveKVLoad('/api/reply-config',{chat_max_len:Math.max(0,Math.min(500,parseInt(this.value)||0))},'闲聊长度上限已保存（0=不限制）')">
   <span class="k">字时自动压缩成一句（0=不限制）。仅管闲聊插话；@她/回复她的正经回答不受限。</span>
  </div>
  <div class="k" style="margin-top:6px">超长回复会带着「压缩成一两句、保留人设口吻和最有趣的一点」的指令重写一次——不是硬截断，意思和人设都在。</div></div>`}
function stWebSearch(rv){return `
 <div class="card"><label class="master"><input type="checkbox" ${rv.web_search_enabled?'checked':''} onchange="saveWebSearch(this.checked)">
  <span><b>联网搜索</b><div class="k" style="margin-top:3px">遇到实时性问题（新闻/天气/价格/最新版本等）自动先联网搜索再回答，普通闲聊不触发不计费。搜索后端：优先用智谱搜索资源包（若有），未开通自动切换必应免费搜索兜底——不买资源包也能搜；两个都失败时机器人会坦白拿不到最新消息。搜索时，这条消息的文字会发给搜索服务商</div></span></label></div>`}
function stOwnerFeatures(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px">主人专属功能（仅对设置的主人 QQ 生效；关闭后对应入口不再响应）</div>
  <label class="master" style="margin-bottom:6px"><input type="checkbox" ${rv.task_bridge_enabled!==false?'checked':''} onchange="saveFeature('task_bridge_enabled',this.checked)">
   <span><b>任务沙箱</b><div class="k" style="margin-top:3px">主人发「任务：…」转交沙箱执行器写代码/跑脚本，结果自动回传；产物在任务目录（可在 app_config.task_workspace 配置，指向 ZCode 工作区即可在 ZCode 中接管）</div></span></label>
  <label class="master" style="margin-bottom:6px"><input type="checkbox" ${rv.remote_control_enabled!==false?'checked':''} onchange="saveFeature('remote_control_enabled',this.checked)">
   <span><b>私聊遥控</b><div class="k" style="margin-top:3px">主人私聊发指令管理机器人（状态/用量/人设/群管理/功能开关/暂停恢复），私聊机器人发「帮助」查看全部</div></span></label>
  <label class="master" style="margin-bottom:6px"><input type="checkbox" ${rv.draw_enabled!==false?'checked':''} onchange="saveFeature('draw_enabled',this.checked)">
   <span><b>AI 生图</b><div class="k" style="margin-top:3px">主人发「画：描述」或自然说法（帮我画一张/给我画个/来一张…，私聊或群里@）→ 用智谱 Key 调 CogView 生成并发图（消耗该账号额度）</div></span></label>
 </div>`}
function stReview(c,rv){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">自动复盘<span class="badge" style="background:var(--tint);color:var(--dim)">夜间自动执行</span></div>
  <label class="master"><input type="checkbox" ${rv.daily_review_enabled!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{daily_review_enabled:this.checked?1:0},'自动复盘已'+(this.checked?'开启':'关闭'))">
   <span><b>启用自动复盘</b><div class="k" style="margin-top:3px">每天在设定时间自动汇总自上次复盘以来的机器人表现（回复/沉默/错误次数），由 AI 提炼 1-2 条说话风格观察写入自进化，并向主人私聊发送一份简短日报。覆盖范围：全部群聊与私聊的回复质量数据（不记录聊天内容本身）</div></span></label>
  <div style="margin-top:8px"><label>触发时间 <input type="time" value="${esc(c.review_time||'03:30')}" onchange="saveNight('review_time',this.value)"></label>
  <span class="k" style="margin-left:8px">错过当天会在 2 小时窗口内补跑</span></div></div>`}
function stBackup(c){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">自动备份<span class="badge" style="background:var(--tint);color:var(--dim)">每日快照 · 可随时恢复</span></div>
  <label class="master"><input type="checkbox" ${c.backup_enabled!==false?'checked':''} onchange="saveNight('backup_enabled',this.checked?1:0)">
   <span><b>启用自动备份</b><div class="k" style="margin-top:3px">把人设、风格卡、自进化观察、长期记忆、回复/分群/白名单等关键数据文件复制一份到备份目录；误删或数据损坏时可从备份一键恢复（密钥类文件出于安全不备份）</div></span></label>
  <div style="display:flex;gap:14px;margin-top:8px;flex-wrap:wrap;align-items:center">
   <label>备份时间 <input type="time" value="${esc(c.backup_time||'04:00')}" onchange="saveNight('backup_time',this.value)"></label>
   <label>保留天数 <input type="number" min="1" max="365" value="${c.backup_keep_days||30}" style="width:56px" onchange="saveNight('backup_keep_days',parseInt(this.value)||30)"> 天</label>
   <label>保留份数 <input type="number" min="1" max="365" value="${c.backup_keep_copies||30}" style="width:56px" onchange="saveNight('backup_keep_copies',parseInt(this.value)||30)"> 份</label>
  </div>
  <div style="margin-top:8px"><div class="k" style="margin-bottom:4px">备份目录（留空 = 默认 ~/.zcode-qq-bot/backups）</div>
  <div style="display:flex;gap:8px"><input id="bkdir" value="${esc(String(c.backup_dir||''))}" placeholder="如 D:\ZCode\qq-bot-backups" style="flex:1" onchange="saveNight('backup_dir',this.value)">
  <button class="act ghost" style="margin:0" onclick="pickBackupDir()">浏览…</button>
  <button class="act ghost" style="margin:0" onclick="backupNow()">立即备份</button>
  <button class="act" style="margin:0" onclick="restorePicker()">从备份恢复…</button></div>
  <div class="k" style="margin-top:10px"><b>备份数据范围</b>（默认全选；取消勾选的类别不再备份）</div>
  <div id="bk-groups" style="margin-top:6px">加载中…</div>
  <div class="k" style="margin-top:4px">密钥类文件（API Key/token）出于安全不备份，恢复后如缺失需重新填写。超过保留天数或保留份数的旧备份自动清理（最旧的先清）</div></div></div>`}
function stCache(){return `
 <div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px">缓存管理<span class="badge" style="background:var(--tint);color:var(--dim)">手动清理 · 进回收站 · 不会自动清理</span></div>
  <div class="k" style="margin-bottom:4px">机器人会把重复使用的数据缓存在本机以省 token 和流量（安装包、当天素材、图片暂存等）。下面是各类缓存的实际大小，勾选后手动清理——<b>只释放磁盘空间</b>，人设/记忆/表情包/聊天导入库等个人数据不在此列；被清的都是可再生内容，文件移入回收站可反悔。</div>
  <div id="cachelist"></div>
  <div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <button class="act ghost" style="margin:0" onclick="cacheReload()">刷新大小</button>
   <button class="act" style="margin:0" onclick="cacheClean()">清理所选缓存…</button>
   <span class="k" id="cachetotal"></span></div></div>`}
function stWatchdog(c){return `
 <div class="card"><div class="k" style="margin-bottom:8px">NapCat 活性看门狗<span class="badge" style="background:var(--tint);color:var(--dim)">防消息推送静默失联</span></div>
  <label class="master"><input type="checkbox" ${c.watchdog_enabled!==false?'checked':''} onchange="saveKVLoad('/api/app-config',{watchdog_enabled:this.checked?1:0},'看门狗已'+(this.checked?'开启':'关闭'))">
   <span><b>启用看门狗</b><div class="k" style="margin-top:3px">定期探测 NapCat 消息通道是否真的活着（TCP 连着但对端不响应/不推事件的「半死」状态，控制台显示在线但机器人实际收不到消息）；探测到失联会在「状态」页告警并私聊通知主人</div></span></label>
  <div class="k" style="margin-top:10px"><b>调不到模型时告警</b>（始终开启）<div class="k" style="margin-top:3px">模型服务连续调用失败时，首页显示告警，并在持续 3 分钟后私聊主人一次。只提醒，不会自动重启任何东西。</div></div>
  <div class="k" style="margin-top:10px">探测到失联后：</div>
  <label style="display:block;margin:4px 0"><input type="radio" name="wdmode" value="auto" ${(c.watchdog_mode||'auto')==='auto'?'checked':''} onchange="saveKVLoad('/api/app-config',{watchdog_mode:'auto'},'看门狗模式：自动恢复')"> 自动恢复<span class="k">：先由 daemon 自动重连；重连无效则自动重启 NapCat 与组件（需要重新登录时会打开扫码页）</span></label>
  <label style="display:block;margin:4px 0"><input type="radio" name="wdmode" value="alert" ${c.watchdog_mode==='alert'?'checked':''} onchange="saveKVLoad('/api/app-config',{watchdog_mode:'alert'},'看门狗模式：仅告警')"> 仅告警<span class="k">：只通知，不做任何重启，等主人到控制台手动处理</span></label>
  <div style="margin-top:8px"><label>探测间隔 <input type="number" min="60" max="600" step="30" value="${c.watchdog_interval||120}" style="width:70px" onchange="saveKVLoad('/api/app-config',{watchdog_interval:Math.max(60,Math.min(600,parseInt(this.value)||120))},'探测间隔已保存')"> 秒（连续 2 次异常才触发动作）</label></div>
  <div class="k" style="margin-top:6px">当前状态可在「状态」页查看（含最近事件）</div></div>`}
function stRisk(rv){
 // MS1-8 降级：回包缺 cap/def 字段（代理改写回包、页面比后端新）时钳制上限读不到——
 // 两个上限输入禁用、保存入口拿到 null 不发请求，卡片给一行说明
 const ifDeg=rv.risk_limit_image_fetch_per_min_cap==null||rv.risk_limit_image_fetch_per_min_def==null||rv.risk_limit_image_fetch_per_day_cap==null||rv.risk_limit_image_fetch_per_day_def==null;
 return `
 <div class="card"><div class="k" style="margin-bottom:10px">降低机器人账号的"非人工行为"特征，减少触发风控（条款8.2.5=第三方软件获取数据/非人工操作）的概率。所有开关都<strong>可随时开/关并即时生效</strong>——关闭即完全回退原始行为，已有设置不丢失。</div>
  <label class="master" style="margin-bottom:10px"><input type="checkbox" ${rv.risk_limit_image_fetch!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{risk_limit_image_fetch:this.checked},'图片获取限频已'+(this.checked?'开启':'关闭'))">
   <span><b>图片获取限频</b>
    <div class="${rv.risk_limit_image_fetch!==false?'':'dimmed'}" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:6px">
     <span class="k" style="flex:none">每分钟最多</span>
     <input type="number" min="0" ${ifDeg?'disabled ':''}max="${rv.risk_limit_image_fetch_per_min_cap??''}" value="${rv.risk_limit_image_fetch_per_min??rv.risk_limit_image_fetch_per_min_def??''}" style="width:76px" onchange="ifNumSave('risk_limit_image_fetch_per_min',${rv.risk_limit_image_fetch_per_min_cap==null?'null':rv.risk_limit_image_fetch_per_min_cap},'每分钟取图上限已更新',this.value)">
     <span class="k">次、每日最多</span>
     <input type="number" min="0" ${ifDeg?'disabled ':''}max="${rv.risk_limit_image_fetch_per_day_cap??''}" value="${rv.risk_limit_image_fetch_per_day??rv.risk_limit_image_fetch_per_day_def??''}" style="width:76px" onchange="ifNumSave('risk_limit_image_fetch_per_day',${rv.risk_limit_image_fetch_per_day_cap==null?'null':rv.risk_limit_image_fetch_per_day_cap},'每日取图上限已更新',this.value)">
     <span class="k">次（填 0 = 该项不限）</span>
    </div>
    ${ifDeg?'<div class="k" style="margin-top:3px">上限暂时读不到，刷新页面再试。</div>':''}
    <div class="k" style="margin-top:3px">机器人下载 QQ 图片（看图用）按上面两个上限限频——批量拉取图片是条款825「第三方获取数据」最典型的特征。超限时段机器人会"暂时看不到图"（诚实回复看不到），恢复后自动继续。</div></span></label>
  <label class="master" style="margin-bottom:10px"><input type="checkbox" ${rv.risk_proactive_downscale?'checked':''} onchange="saveKVLoad('/api/reply-config',{risk_proactive_downscale:this.checked},'主动消息降频已'+(this.checked?'开启':'关闭'))">
   <span><b>主动消息降频 + 夜间静默</b><div class="k" style="margin-top:3px">开启后：凌晨 0-8 点主动消息全静默；其他时段主动消息概率×0.5、最小间隔×2。「群消息」「私聊消息」页的主动消息设置保留不丢，关闭本开关即完全回退原始频率。</div></span></label>
  <label class="master"><input type="checkbox" ${rv.risk_human_pace!==false?'checked':''} onchange="saveKVLoad('/api/reply-config',{risk_human_pace:this.checked},'发送节奏拟人化已'+(this.checked?'开启':'关闭'))">
   <span><b>发送节奏拟人化</b><div class="k" style="margin-top:3px">回复首条消息带 0.8-2.5 秒随机"看到消息到开口"的反应延迟（秒回是机器人最典型的特征）。关闭=首条立即发出。</div></span></label>
  <div class="k" style="margin-top:10px;padding-top:8px;border-top:1px dashed var(--line)">⚠ 这些措施降低的是风险概率，无法完全消除——第三方协议（NapCat）本身就在条款禁止范围内。账号解封后建议先冷启动 1-2 天（只看不说），再逐步恢复。</div></div>`}
function stApp(c){return `
 <div class="card"><div class="k">开机自启（登录 Windows 后自动打开控制台窗口${c.autostart_with_windows?'，已开启':'，未开启'}）</div>
  <div style="margin-top:8px"><label><input type="checkbox" id="sauto" ${c.autostart_with_windows?'checked':''} onchange="saveAuto(this.checked)"> 开机自动启动本应用</label></div></div>
 <div class="card"><div class="k">启动行为</div>
  <div style="margin-top:8px"><label class="master"><input type="checkbox" id="spoweron" ${c.auto_power_on?'checked':''} onchange="savePowerOn(this.checked)">
   <span>打开本应用时自动启动机器人<div class="k" style="margin-top:2px">与上一项同时勾选时，开机会先启动应用、紧接着自动启动机器人</div></span></label></div></div>
 <div class="card"><div class="k">关闭本应用时</div>
  <div style="margin-top:8px">
   <label style="display:block;margin:6px 0"><input type="radio" name="cact" value="tray" ${(!c.close_action||c.close_action==='tray')?'checked':''} onchange="saveCloseAction(this.value)"> 最小化到系统托盘，机器人继续在后台（推荐；托盘图标可重新打开窗口）</label>
   <label style="display:block;margin:6px 0"><input type="radio" name="cact" value="exit_app" ${c.close_action==='exit_app'?'checked':''} onchange="saveCloseAction(this.value)"> 退出本应用，机器人保持运行（下次双击图标重新打开）</label>
   <label style="display:block;margin:6px 0"><input type="radio" name="cact" value="exit_all" ${c.close_action==='exit_all'?'checked':''} onchange="saveCloseAction(this.value)"> 退出本应用并停止机器人（关闭时会二次确认）</label>
  </div></div>
 <div class="card" style="border:1px solid var(--err)"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px;color:var(--err)">卸载本应用</div>
  <div class="k">两种卸载方式：</div>
  <label style="display:block;margin:6px 0"><input type="radio" name="unmode" value="keep-data" checked> <b>卸载程序，保留数据</b><span class="k">（推荐）：删除程序文件与开机自启，人设、记忆、备份、聊天数据都留在 ~/.zcode-qq-bot，以后重装可无缝接上</span></label>
  <label style="display:block;margin:6px 0"><input type="radio" name="unmode" value="wipe"> <b>彻底卸载</b><span class="k">：连同 ~/.zcode-qq-bot 一起删除——人设、记忆、备份、API Key 全部消失且不可恢复</span></label>
  <div style="margin-top:8px;display:flex;gap:8px">
   <button class="act danger" onclick="doUninstall()">卸载</button>
   <span class="k">点击后程序会自动退出并完成清理</span></div></div>`}
function stActivityGuide(rv){
 const m={standard:'标准（只在被 @ 或被回复时说话）',keyword:'关键词（命中关键词也会回）',chat:'闲聊（按概率插话）'}[rv.reply_mode]||rv.reply_mode||'标准';
 return `<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:6px"><b>活跃程度</b><span class="badge" style="background:var(--tint);color:var(--dim)">在另外两页设置</span></div>
  <div class="k">机器人多爱说话，由「群消息」「私聊消息」两页里的回复模式、插话概率、最小间隔、主动发消息的概率和间隔、表情回应决定。当前全局回复模式：<b>${esc(m)}</b>。本页下面管的是风格：在决定开口的前提下，怎么说。</div>
  <div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">
   <button class="act ghost" style="margin:0" onclick="goTab('groups')">去「群消息」调概率与间隔</button>
   <button class="act ghost" style="margin:0" onclick="goTab('private')">去「私聊消息」调主动与追问</button>
  </div></div>`}
function stPrivacy(rv){return `
 <div class="card"><div class="k" style="margin-bottom:8px"><b>哪些数据会离开这台电脑</b></div>
  <div class="k">机器人的回答由大模型生成，所以聊天文字会发给「模型与消耗」里配置的模型服务商，这是它能说话的前提。下面几项会把更多内容发出去，或者在本机留存聊天内容，各有独立开关。</div>
  <div style="margin-top:10px">
   <label class="master"><input type="checkbox" ${rv.context_log_enabled!==false?'checked':''} onchange="ctxToggle(this.checked)">
    <span><b>记录注入上下文</b><span class="badge" style="background:var(--tint);color:var(--dim);margin-left:6px">本机留存 · 默认开启</span><div class="k" style="margin-top:3px">把每条触发消息发给模型的完整内容（人设、记忆、带上的聊天记录）写进本机日志目录的 logs/context，用来排查「她为什么这么回」。只存在本机；已有的记录可以在「运行日志」页的上下文日志里一键清空</div></span></label></div>
  <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">
   <div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap"><span class="badge" style="background:var(--tint);color:var(--dim);flex:none">联网搜索 · ${rv.web_search_enabled?'已开启':'未开启'}</span><span class="k">开启后，需要搜索的那条消息文字会发给搜索服务商。开关在「通用 → 功能开关」</span></div>
   <div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-top:8px"><span class="badge" style="background:var(--tint);color:var(--dim);flex:none">看图 · ${rv.vision_enabled?'已开启':'未开启'}</span><span class="k">开启后，要看的图片会发给模型服务商；再开了后台识图，机器人收到的带图消息都会发。开关在「聊天风格 → 看图」</span></div>
   <div style="display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin-top:8px"><span class="badge" style="background:var(--tint);color:var(--dim);flex:none">群成员画像、电脑状态感知 · ${(rv.member_profiles_enabled||rv.env_pulse_enabled)?'有开启的':'都未开启'}</span><span class="k">把群成员的昵称和部分发言、或这台电脑的状态放进发给模型的上下文。它们是插件，开关在「插件」页，默认关闭</span></div>
  </div>
  <div class="k" style="margin-top:10px;padding-top:8px;border-top:1px dashed var(--line)">API Key 只存在本机数据目录，自动备份不含密钥。</div></div>`}
function stUicors(c){return `
 <div class="card"><label class="master"><input type="checkbox" ${c.ui_allow_sandbox_cors?'checked':''} onchange="saveKVLoad('/api/app-config',{ui_allow_sandbox_cors:this.checked?1:0},'允许 ZCode 侧栏面板调用：已'+(this.checked?'开启':'关闭'))">
  <span><b>允许 ZCode 侧栏面板调用</b><div class="k" style="margin-top:3px">开着时，ZCode 插件面板里的这份控制台可以调用管理台接口。默认开启；不需要侧栏面板时可以在这里关掉。</div></span></label></div>`}
// ---- 按用途选模型（model_routes.json）：回复/该不该接话/判定/记忆四类活
// 各自可点名模型链里的一个条目，默认全部跟随主链；看图/识图不在这里——
// 它就是上面的「识图模型」格。下拉选项只来自用户自己的模型链（不预置任何模型名）。
// 路由中文名与后端词表同源（PP-2）：不再在这里写死，routesPaint 从
// /api/model-routes 响应的 names（词表前四条）填充。
let MR_NAMES={};
function stRoutes(){return `
 <div class="card"><div class="k" style="margin-bottom:6px"><b>按用途选模型</b><span class="k" style="margin-left:6px">把某一类活固定交给模型链里的某个模型；默认全部跟随主链，一行都不改就是现在的做法</span></div>
  <div id="mr-rows" class="k" style="margin-top:8px">读取中…</div>
  <div class="k" style="margin-top:8px">看图/识图用的模型不在这里换：到上面的「识图模型」一格去改。</div>
  <div class="k" style="margin-top:4px">预算：一次调用超过这么多秒，就不再换下一个模型（默认 回复、记忆 200 秒，该不该接话、判定 30 秒）。</div>
  <div style="margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
   <button class="act" onclick="saveRoutes()">保存路由</button>
   <span class="k">点名后失败或冷却时照旧回落主链；控制台「立即使用」锁定的模型仍排最前</span></div></div>`}
async function routesPaint(){
 const el=document.getElementById('mr-rows');
 if(!el)return;
 const [r,u,k]=await Promise.all([
  api('/api/model-routes',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>null),
  api('/api/usage').catch(()=>({})),
  api('/api/keys').catch(()=>({keys:[]}))
 ]);
 if(!r||!r.ok){el.textContent='读不到路由配置';return}
 if(r.names)MR_NAMES=r.names;   // 路由中文名＝用途词表前四条（同一来源）
 const byRoute={};(u.by_route||[]).forEach(x=>{byRoute[x.route]=x});
 const entries=r.entries||[];
 window._mrEntries=entries;
 window._mrBudget=r.budget||{};   // 保存时预算框被清空就用这个值（各路由自己的默认）
 const keys=k.keys||[];
 const klabel=id=>{const kk=keys.find(x=>x.id===id);return kk?(kk.primary?'主Key':(kk.label||id)):(id||'')};
 const elabel=e=>e.model+(e.key?'（'+klabel(e.key)+'）':'');
 el.innerHTML=Object.keys(MR_NAMES).map(kk=>{
  const v=r.routes[kk]||null;
  const sel='<select id="mr-'+kk+'" class="mini" style="max-width:280px"><option value="">跟随主链</option>'
   +entries.map(e=>'<option value="'+esc(JSON.stringify([e.key,e.model]))+'"'
    +(v&&v.model===e.model&&(v.key||'')===e.key?' selected':'')+'>'+esc(elabel(e))+'</option>').join('')+'</select>';
  const toks=byRoute[kk]?byRoute[kk].total.toLocaleString()+' tok / '+byRoute[kk].calls+' 次':'—';
  const bud=(r.budget&&r.budget[kk])||200;
  return '<div class="row" style="margin:4px 0;gap:8px;flex-wrap:wrap"><span style="flex:0 0 92px">'+MR_NAMES[kk]+'</span>'+sel
   +'<span class="k" style="flex:none">预算</span><input id="mr-bud-'+kk+'" type="number" min="5" max="600" value="'+bud+'" style="width:70px"><span class="k" style="flex:none">秒</span>'
   +'<span class="k mono" style="margin-left:auto">'+toks+'</span></div>';
 }).join('');
}
async function saveRoutes(){
 const routes={},budget={};
 for(const kk of Object.keys(MR_NAMES)){
  const sel=document.getElementById('mr-'+kk);
  const b=document.getElementById('mr-bud-'+kk);
  if(!sel||!b)return;
  const v=sel.value;
  if(v){try{const kv=JSON.parse(v);routes[kk]={model:kv[1],key:kv[0]||''}}catch(_){routes[kk]=null}}
  else routes[kk]=null;
  budget[kk]=Math.max(5,Math.min(600,parseInt(b.value,10)||((window._mrBudget||{})[kk]||200)));
 }
 const r=await api('/api/model-routes',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({routes,budget})}).catch(()=>null);
 if(!r||r.ok===false){toast((r&&r.error)?r.error:'保存失败',false);return}
 toast('按用途选模型已保存（即时生效）');
}
let _rtTimer=null;
function rtPaint(rt){
 const el=document.getElementById('rt-status');
 if(!el)return;
 el.innerHTML=rt.installed
  ?'✅ 已就绪：QQ '+esc(rt.qq_version||'')+' + NapCat，位于数据目录 napcat-runtime/'
  :(rt.running?'⏳ '+esc(rt.stage||'安装中…')+' '+rt.pct+'%'+(rt.elapsed?(' · '+rt.elapsed+'s'):'')
   :'❌ 未安装'+(rt.error?('：'+esc(rt.error)):''));
 if(rt.running){if(!_rtTimer)_rtTimer=setInterval(async()=>{
  const s=await api('/api/napcat-runtime').catch(()=>null);
  if(!s)return rtPaint({running:false,error:'轮询失败'});
  rtPaint(s);
  if(!s.running){clearInterval(_rtTimer);_rtTimer=null;load()}
 },2000)}
}
async function rtInstall(){
 const r=await api('/api/napcat-runtime/install',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'启动失败',false);return}
 toast(r.already?'安装已在进行中':'开始安装独立运行时（下载 QQ 约 300MB + NapCat，几分钟）');
 rtPaint({installed:false,running:true,stage:'准备下载…',pct:0});
}
async function rtDelete(){
 if(!await dlgConfirm({title:'删除独立运行时',body:'删除数据目录下的 napcat-runtime（便携 QQ + NapCat，约 600MB）？<br>机器人会切回「跟随你的 QQ 安装」。确定？',okText:'删除',danger:true}))return;
 const r=await api('/api/napcat-runtime/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'删除失败',false);return}
 toast('已删除，模式切回跟随 QQ 安装');load()}
async function ncModeSet(mode){
 if(mode==='runtime'){
  const rt=await api('/api/napcat-runtime').catch(()=>({installed:false}));
  if(!rt.installed){
   if(!await dlgConfirm({title:'先安装独立运行时',body:'切换前需要先下载受控版 QQ + NapCat 到数据目录（约 600MB，不碰你自己的 QQ）。<br>现在开始安装？',okText:'开始安装'})){load();return}
   await rtInstall();load();return}}
 const r=await api('/api/napcat-mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode:mode})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'切换失败',false);load();return}
 toast(mode==='runtime'?'已切到独立运行时（下次启动机器人生效）':'已切回跟随 QQ 安装');load()}
async function qqLockToggle(on){
 if(!await dlgConfirm(on
  ?{title:'锁定 QQ 版本',body:'将屏蔽 QQ 自动更新的下载源（改 hosts，可随时在本开关关闭恢复）。<br>QQ 版本固定后 NapCat 才不容易被更新破坏。现在继续？',okText:'锁定'}
  :{title:'恢复 QQ 自动更新',body:'QQ 将恢复自动更新——新版 QQ 可能暂时不兼容 NapCat，机器人可能启动失败，需等 NapCat 更新后重装。确定？',okText:'恢复',danger:true}))return;
 const r=await api('/api/qq-version-lock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enable:on})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.need_admin){
  if(!await dlgConfirm({title:'需要管理员权限',body:'修改 hosts 需要管理员确认。<br>点「继续」后屏幕会弹出 UAC 窗口（用户账户控制），请点「是」。',okText:'继续（弹 UAC）'}))return;
  await api('/api/elevate-qq-lock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enable:on})}).catch(()=>{});
  toast('已请求提权：请在弹出的 UAC 窗口点「是」，完成后刷新本页查看状态');
  setTimeout(()=>load(),3500);return}
 if(r.ok===false){toast(r.error||'操作失败',false);return}
 toast(r.message||'已更新');load()}

async function blList(){const c=await api('/api/app-config').catch(()=>({}));return c.user_blacklist||[]}
async function blAdd(){
 const inp=document.getElementById('bladd');
 const raw=String(inp.value||'').trim();
 if(!raw){return}
 // 批量+全角兼容：中英文逗号/顿号/空格/换行分隔都可（一次粘贴多个号）
 const items=[...new Set(raw.split(/[,，、\s]+/).map(x=>x.trim()).filter(Boolean))];
 const bad=items.find(x=>!/^\d{5,12}$/.test(x));
 if(bad){toast('「'+bad+'」不是合法 QQ 号（5-12 位数字）',false);return}
 const cur=await blList();
 const fresh=items.filter(x=>cur.indexOf(x)<0);
 if(!fresh.length){toast('都在黑名单里了');return}
 const r=await saveKVLoad('/api/app-config',{user_blacklist:cur.concat(fresh)},'已拉黑 '+fresh.join('、')+'（即时生效，所有场景不再响应）');
 if(r.ok!==false&&inp)inp.value=''}
async function blDel(i){
 const cur=await blList();const v=cur[i];
 if(!v)return;
 if(!await dlgConfirm({title:'移出黑名单',body:'解除对 '+v+' 的屏蔽？之后机器人恢复正常响应。',okText:'移出'}))return;
 await saveKVLoad('/api/app-config',{user_blacklist:cur.filter((x,j)=>j!==i)},'已解除 '+v)}
async function botQqSwitch(v,cur){
 v=String(v||'').trim();
 if(!v){toast('机器人 QQ 号不能为空',false);load();return}
 if(!/^\d{5,12}$/.test(v)){toast('QQ 号格式不对',false);load();return}
 if(v===String(cur||''))return;   // 没改动
 if(!await dlgConfirm({title:'切换机器人账号',body:'机器人 QQ 号将从 <b>'+esc(String(cur||'未设置'))+'</b> 改为 <b>'+esc(v)+'</b>。<br>· 会停止当前账号（含 QQ）并用新号重新启动<br>· 新号在这台电脑登录过 → 自动快速登录；没登录过 → 弹二维码，用新号手机 QQ 扫码<br>· <span style="color:var(--warn)">同一个号不能同时挂在 dsh 等其他机器人上，会被互相顶下线——先在那边退出</span><br>· 人设/记忆/设置全部保留（它们跟程序走，不跟号走）<br><br>继续？',okText:'切换并重启',danger:true})){load();return}
 const r=await api('/api/switch-account',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({qq:v})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false||r.error){toast(r.error||'切换失败',false);return}
 toast('切换任务已开始：进度见状态页启动日志');
 goTab('status')}
async function doUninstall(){
 const mode=document.querySelector('input[name="unmode"]:checked').value;
 if(mode==='keep-data'){
  if(!await dlgConfirm({title:'卸载程序（保留数据）',body:'将退出程序、删除程序文件与开机自启。<br><b>保留</b>：~/.zcode-qq-bot 里的人设、记忆、备份、API Key。<br>重装新版本后可无缝接上。继续？',okText:'卸载（保留数据）',danger:true}))return;
 }else{
  if(!await dlgConfirm({title:'彻底卸载（不可恢复）',body:'将删除程序文件<b>和整个数据目录</b> ~/.zcode-qq-bot：<br>人设、记忆、备份、API Key、聊天数据<b>全部永久消失</b>，无法恢复！',okText:'继续',danger:true}))return;
  const word=await dlgPrompt({title:'最后确认',body:'此操作不可恢复。输入「<b>卸载</b>」两个字确认：',placeholder:'卸载',okText:'确认彻底卸载'});
  if(word===null)return;
  if(word!=='卸载'&&word.toLowerCase()!=='uninstall'){toast('输入不符，已取消',false);return}
 }
 const r=await api('/api/uninstall',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false||r.error){toast(r.error||'无法启动卸载',false);return}
 document.body.innerHTML='<div style="display:flex;align-items:center;justify-content:center;height:100vh"><div class="card" style="max-width:440px"><h3>'+(mode==='wipe'?'正在彻底卸载…':'正在卸载…')+'</h3><div class="k" style="margin-top:8px">程序正在退出并清理文件，本窗口会自动关闭'+(mode==='wipe'?'，数据目录也将被删除':'（数据已保留在 ~/.zcode-qq-bot）')+'。</div></div></div>';
}
// ---- MCP 服务桥（内置：机器人作为 MCP 客户端；来源=ZCode 已装 + 自定义 http）----
let _MCP_TEST={};   // name -> 测试结果 {ok,count,tools|error}
async function vMcp(){
 // meta 是 POST 端点（新端点规矩：GET 会 404——曾因漏带 method 走 GET
 // 致页面永远显示"未检测到"且开关勾不上，两症状同根因）
 const m=await api('/api/mcp/meta',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,servers:[]}));
 const on=!!m.enabled;
 const sv=(m.servers||[]);
 const zk=sv.filter(s=>s.source==='zcode'),cu=sv.filter(s=>s.source==='custom');
 const row=s=>{
  const t=_MCP_TEST[s.name];
  const tbadge=s.supported?(s.type==='stdio'?'<span class="badge">stdio·机器人自起进程</span>':(s.type==='sse'?'<span class="badge">SSE·直连</span>':'<span class="badge">http·直连</span>')):'<span class="badge" style="background:#8a8a8a;color:#fff">暂不支持</span>';
  return '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(s.on?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(s.on?'#f0faf0':'transparent')+'">'
   +'<b style="min-width:70px">'+esc(s.name)+'</b>'+tbadge
   +'<span class="k" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(s.detail)+'</span>'
   +(s.on?'<span class="badge" style="background:#1a7f37;color:#fff">✓ 已启用</span>':'')
   +'<span style="margin-left:auto;display:flex;gap:6px;align-items:center">'
   +(s.supported?('<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="mcpTest(\''+esc(s.name)+'\')">测试连接</button>'
     +'<label class="k" style="margin:0;display:flex;gap:4px;align-items:center;font-size:12px"><input type="checkbox" '+(s.on?'checked':'')+' onchange="mcpToggleSrv(\''+esc(s.name)+'\',this.checked)"> 启用</label>'):'')
   +(s.source==='custom'?'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="mcpDelCustom(\''+esc(s.name)+'\')">删除</button>':'')
   +'</span></div>'
   +(t?'<div class="k" style="margin:-2px 0 6px 18px;padding:6px 10px;border-left:2px solid '+(t.ok?'#1a7f37':'var(--err)')+';border-radius:4px;max-height:180px;overflow:auto">'
      +(t.ok?('✓ 连接成功，'+t.count+' 个工具：'+(t.tools||[]).map(x=>'<div>· <b>'+esc(x.name)+'</b> '+esc(x.desc)+'</div>').join(''))
        :('✗ '+esc(t.error)))+'</div>':'');
 };
 $('#view').innerHTML=head('让机器人调用 MCP 服务器上的外部工具（查资料、点外卖、控制设备…装什么有什么）')
 +'<div class="card" style="border:1px solid '+(on?'var(--err)':'var(--border)')+'">'
 +'<label class="master" style="margin-bottom:8px"><input type="checkbox" id="mcpon" '+(on?'checked':'')+' onchange="mcpToggleGlobal(this.checked)">'
 +'<span><b>启用 MCP 工具桥</b><div class="k" style="margin-top:3px">⚠ 仅主人的消息可触发工具调用；每个服务还需单独启用（默认全关）。开启需二次确认。</div></span></label>'
 +'<div class="k" style="line-height:1.8;margin-top:8px">用法：开启并启用服务后，在 QQ 里像聊天一样对机器人说需求（如「用 tracy 抓 5 秒性能」「帮我查下麦当劳有什么券」），它会自己决定调哪个工具、多步执行，再用平时的语气汇报结果。stdio 型服务由机器人自起进程（复用 ZCode 的安装，不重复装）；http 型直连同一实例。</div>'
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px;padding-top:10px;border-top:1px dashed var(--line)">'
 +'<span class="k">工具索引上限（字符）</span>'
 +'<input id="mcp-docap" type="number" min="500" max="20000" step="500" value="'+(m.doc_cap||4000)+'" style="width:110px">'
 +'<button class="act ghost" style="margin:0;padding:4px 14px;font-size:12px" onclick="mcpDocapSave()">保存</button>'
 +'<span class="k" id="mcp-docap-msg" style="flex:1;min-width:260px">默认 4000。参考：每个服务约 20 个工具、占约 2000-2500 字符——2 个服务 ≈ 4000，4 个 ≈ 8000，8 个 ≈ 16000。调大=工具更全，但每条主人消息注入更多上下文（4000 字符约 2000 token）；超出上限的工具新启用服务优先展示。</span></div></div>'
 +'<div class="card"><div class="k" style="margin-bottom:8px"><b>来自 ZCode</b>（自动同步 ~/.zcode/cli/config.json，' + (zk.length?('共 '+zk.length+' 个——ZCode 新装的服务约 1 分钟内自动出现，无需重复安装；每个服务在此手动启用'):'未检测到') + '）</div>'
 +(zk.length?'<div style="display:grid;gap:6px">'+zk.map(row).join('')+'</div>'
   :'<div class="k" style="padding:10px;border:1px dashed var(--line);border-radius:8px;line-height:1.9">'
   +(m.zcode_installed
     ?('✅ 检测到已安装 ZCode，但里面还没有 MCP 服务。去 ZCode 添加：<b>设置 → MCP → 添加服务器</b>（命令行型 stdio / 网络型 http 或 sse 都支持）。<br>添加完回到本页刷新即可——<b>ZCode 里装好的服务机器人直接用，不用重复安装</b>；也不要求 ZCode 保持运行（机器人读的是它的配置文件）。')
     :('❌ 未检测到 ZCode。两条路任选：<br>① 安装 <b>ZCode</b>（智谱的 AI 编程助手）→ 在其 <b>设置 → MCP</b> 里添加服务 → 本页刷新即可共用（推荐：一次安装，ZCode 和机器人两边都能用）；<br>② 不装 ZCode 也行——直接在下方「自定义服务」添加 http 型 MCP 服务。'))
   +'</div>')
 +'<div class="k" style="margin-top:8px;color:var(--dim)">通用说明：机器人只读取 ZCode 的配置文件，<b>ZCode 关着也能用</b>；stdio 型服务由机器人自己拉起进程，http/sse 型直接连服务地址（服务本身要可达）。</div></div>'
 +'<div class="card"><div class="k" style="margin-bottom:8px;display:flex;gap:8px;align-items:center"><b>自定义服务</b>（http / sse / stdio 均可）'
 +'<span style="margin-left:auto"><button class="act" style="margin:0;padding:5px 14px" onclick="mcpAddDlg()">＋ 添加服务</button></span></div>'
 +(cu.length?'<div style="display:grid;gap:6px">'+cu.map(row).join('')+'</div>'
   :'<div class="k" style="padding:8px 2px">（还没有自定义服务——点右上「＋ 添加服务」，或直接启用上方 ZCode 已装的服务）</div>')
 +'<div class="k" style="margin-top:6px">stdio 型会在本机运行你填的命令（机器人按需拉起进程）——只添加来自信任来源的服务。</div></div>';
}
async function mcpToggleGlobal(on){
 if(on&&!await dlgConfirm({title:'启用 MCP 工具桥？',body:'开启后主人在 QQ 里的消息可触发已启用服务的工具调用（外部服务行为不可控，请只启用信任的服务）。每个服务默认关闭，还需单独启用。',okText:'启用'})){const el=document.getElementById('mcpon');if(el)el.checked=false;return}
 const r=await api('/api/mcp/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({global:true,on:!!on})}).catch(()=>({ok:false}));
 if(!r||r.ok===false){toast('保存失败',false);return}
 toast(on?'已启用总开关（还需启用具体服务）':'已关闭 MCP 工具桥');
 vMcp();
}
async function mcpToggleSrv(name,on){
 const r=await api('/api/mcp/toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,on:!!on})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('操作失败：'+((r&&r.error)||''),false);vMcp();return}
 toast(on?('已启用「'+name+'」——下一条主人消息起生效（工具索引约 1 分钟内刷新）'):'已停用「'+name+'」');
 vMcp();
}
async function mcpDocapSave(){
 const v=parseInt((document.getElementById('mcp-docap').value||'').trim(),10);
 if(!v||v<500||v>20000){toast('上限需是 500-20000 的数字',false);return}
 const r=await api('/api/mcp/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({doc_cap:v})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('保存失败：'+((r&&r.error)||''),false);return}
 toast('已保存：工具索引上限 '+r.doc_cap+' 字符（约 1 分钟内生效）');
}
async function mcpTest(name){
 toast('连接测试中…（stdio 型需拉起进程，约几秒）');
 const r=await api('/api/mcp/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})}).catch(()=>({ok:false,error:'请求失败'}));
 _MCP_TEST[name]=r||{ok:false,error:'请求失败'};
 toast(r&&r.ok?('✓ 连接成功，'+r.count+' 个工具'):'✗ '+((r&&r.error)||''),!!(r&&r.ok));
 vMcp();
}
// ---- MCP 添加服务弹窗（表单⇄JSON 双页签；字段对齐 ZCode：超时/请求头/
//      协议版本/环境变量，JSON 直接粘贴 ZCode 格式兼容） ----
function mcpAddDlg(){
 const body='<div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-bottom:10px">'
  +'<input id="mcpd-name" placeholder="服务名（如 myapi）" style="width:170px">'
  +'<span class="k" style="margin-left:auto;display:flex;gap:4px">'
  +'<button class="act" style="margin:0;padding:4px 14px;font-size:12px" id="mcpd-tab-form">表单</button>'
  +'<button class="act ghost" style="margin:0;padding:4px 14px;font-size:12px" id="mcpd-tab-json">JSON</button></span></div>'
  +'<div id="mcpd-form">'
  +'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">'
  +'<select id="mcpd-type" style="width:96px"><option value="http">http</option><option value="sse">sse</option><option value="stdio">stdio</option></select>'
  +'<select id="mcpd-proto" style="width:130px" title="协议版本"><option value="">协议：自动（推荐）</option><option value="2024-11-05">兼容旧版 2024-11-05</option><option value="2025-03-26">2025-03-26</option><option value="2025-06-18">v2 · 2025-06-18</option></select>'
  +'<input id="mcpd-timeout" placeholder="超时秒（默认60）" style="width:130px"></div>'
  +'<div id="mcpd-net">'
  +'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">'
  +'<input id="mcpd-url" placeholder="http(s)://服务器/mcp 地址" style="flex:1;min-width:220px">'
  +'<input id="mcpd-token" placeholder="鉴权 Token（可选）" style="width:170px"></div>'
  +'<textarea id="mcpd-headers" rows="2" placeholder="请求头（可选，每行一条，如：&#10;X-Api-Key: abc123" style="width:100%;resize:vertical;margin-bottom:8px"></textarea></div>'
  +'<div id="mcpd-stdio" style="display:none">'
  +'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px">'
  +'<input id="mcpd-command" placeholder="可执行文件路径（如 C:\\tools\\mcp.exe）" style="flex:1;min-width:220px">'
  +'<input id="mcpd-args" placeholder="参数（空格分隔，引号包含空格路径）" style="flex:1;min-width:200px"></div>'
  +'<textarea id="mcpd-env" rows="2" placeholder="环境变量（可选，每行一条，如：&#10;API_KEY=xxx" style="width:100%;resize:vertical"></textarea></div>'
  +'<div class="k" style="margin-top:6px">stdio 会在本机运行你填的命令——只添加信任来源的服务。</div></div>'
  +'<div id="mcpd-json" style="display:none">'
  +'<textarea id="mcpd-spec" rows="8" placeholder=\'粘贴完整服务配置（ZCode 格式直接用）：&#10;{"type":"stdio","command":"npx","args":["-y","@modelcontextprotocol/server-memory"],"env":{},"timeout":30000}&#10;或 {"type":"http","url":"https://…/mcp","headers":{"Authorization":"Bearer …"}}\' style="width:100%;resize:vertical;font-family:monospace;font-size:12px"></textarea>'
  +'<div class="k" style="margin-top:4px">三种粘法都行：① 整段 Claude Desktop 配置 {"mcpServers":{"名":{…}}}（可一次多个，名称可留空用配置里的键名，中文键自动转安全名）；② 单个服务 {type,command,args,env} 或 {type,url,headers}；③ type 可省略（有 url 即 http）；streamable_http 自动按 http 处理；timeout 毫秒自动换算秒。</div></div>';
 const m=_dlgBuild('添加 MCP 服务',body,false,'添加');
 const g=id=>m.querySelector('#'+id);
 let mode='form';
 const tabF=g('mcpd-tab-form'),tabJ=g('mcpd-tab-json'),pF=g('mcpd-form'),pJ=g('mcpd-json');
 const setMode=v=>{mode=v;pF.style.display=v==='form'?'':'none';pJ.style.display=v==='json'?'':'none';
  tabF.className=v==='form'?'act':'act ghost';tabJ.className=v==='json'?'act':'act ghost'};
 tabF.onclick=()=>setMode('form');tabJ.onclick=()=>setMode('json');
 const typeSel=g('mcpd-type');
 typeSel.onchange=()=>{const st=(typeSel.value==='stdio');g('mcpd-net').style.display=st?'none':'';g('mcpd-stdio').style.display=st?'':'none'};
 // 手动接管按钮（不走 _dlgWire：它先关窗再回调，校验失败会把用户填的
 // 内容一起带走——本弹窗要校验通过才关）
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 m.onclick=e=>{if(e.target===m)close()};
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  const name=(g('mcpd-name').value||'').trim();
  if(!name){toast('先填服务名',false);return}
  let payload={name:name};
  if(mode==='json'){
   try{payload.spec=JSON.parse(g('mcpd-spec').value)}
   catch(e){toast('JSON 解析失败：'+e.message,false);return}
   if(!payload.spec||typeof payload.spec!=='object'||Array.isArray(payload.spec)){toast('JSON 需要是一个对象',false);return}
   if(!payload.spec.type&&payload.spec.url)payload.spec.type='http';
  }else{
   const t=typeSel.value;payload.type=t;
   payload.timeout=(g('mcpd-timeout').value||'').trim();
   payload.protocol=g('mcpd-proto').value;
   if(t==='stdio'){
    payload.command=(g('mcpd-command').value||'').trim();
    payload.args=(g('mcpd-args').value||'').trim();
    payload.env_lines=g('mcpd-env').value;
    if(!payload.command){toast('可执行文件路径要填',false);return}
   }else{
    payload.url=(g('mcpd-url').value||'').trim();
    payload.token=(g('mcpd-token').value||'').trim();
    payload.headers_lines=g('mcpd-headers').value;
    if(!payload.url){toast('服务地址要填',false);return}
   }
  }
  const r=await api('/api/mcp/add-custom',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)}).catch(()=>({ok:false,error:'请求失败'}));
  if(!r||r.ok===false){toast('添加失败：'+((r&&r.error)||''),false);return}   // 失败不关窗，改完直接重按添加
  close();
  if(r.added&&r.added.length){
   toast('已添加 '+r.added.length+' 个：'+r.added.join('、')
    +((r.skipped&&r.skipped.length)?('（跳过：'+r.skipped.join('；')+'）'):'')
    +'——测试连接后启用');
  }else{
   toast('已添加「'+name+'」——测试连接后启用');
  }
  vMcp();
 };
 setTimeout(()=>{g('mcpd-name').focus()},30);
}
async function mcpDelCustom(name){
 if(!await dlgConfirm({title:'删除自定义服务「'+name+'」？',body:'仅删除本应用里的配置，不影响 ZCode 或服务本身。',okText:'删除'}))return;
 await api('/api/mcp/del-custom',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})});
 toast('已删除「'+name+'」');
 vMcp();
}
async function vAbout(){
 const vi=await api('/api/app-info').catch(()=>({}));
 $('#view').innerHTML=head('关于本项目')+
 `<div class="card" style="text-align:center;padding:26px 18px">
   <div class="brand-mark" style="width:44px;height:44px;margin:0 auto 10px;display:flex;align-items:center;justify-content:center;border-radius:10px"><img src="/app-icon.png" alt="" draggable="false" onerror="this.style.display='none'"></div>
   <div style="font-size:18px;font-weight:600">ZCode QQ机器人</div>
   <div class="k" style="margin-top:6px">一只住在你电脑里、跑在 ZCode 体系上的 QQ 机器人：多人设聊天、长期记忆、表情包、看图生图、任务沙箱、设备操控、主动消息，样样都行。</div>
   <div class="k mono" style="margin-top:10px">版本 ${esc(vi.version||'—')} · Windows · Python 3</div>
  </div>
 <div class="card"><div class="k" style="margin-bottom:8px">项目信息</div>
  <div class="kv">
   <div><span class="k">GitHub 仓库</span><br><a href="https://github.com/Pigeon2333/zcode-qq-bot" target="_blank" style="word-break:break-all">github.com/Pigeon2333/zcode-qq-bot</a><div class="k">源码、文档与问题反馈都在这里（私有仓库，公开后可提交 Issue）</div></div>
   <div><span class="k">作者</span><br><b>从不咕咕的鸽纸</b><div class="k">QQ 3349525227 · 邮箱 <a href="mailto:ed@sodayo.net">ed@sodayo.net</a></div></div>
   <div><span class="k">B站主页</span><br><a href="https://space.bilibili.com/280664902" target="_blank">space.bilibili.com/280664902</a></div>
   <div><span class="k">GitHub 主页</span><br><a href="https://github.com/Pigeon2333" target="_blank">github.com/Pigeon2333</a></div>
  </div></div>
 <div class="card"><div class="k" style="margin-bottom:8px">贡献者</div>
  <div class="kv">
   <div><a href="https://github.com/3sss123" target="_blank"><b>3sss123</b></a></div>
  </div>
  <div class="k" style="margin-top:6px">也欢迎你通过 Pull Request 参与，你的名字会出现在这里。</div></div>
 <div class="card"><div class="k" style="margin-bottom:8px">更新</div>
  <div class="k">当前版本 <b>${esc(vi.version||'—')}</b> · 更新源 <span class="mono">${esc(vi.repo||'')}</span>${vi.frozen?'':' · <span style="color:var(--warn)">源码模式不支持自动安装（请 git pull）</span>'}</div>
  <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px">
   <button class="act ghost" style="margin:0" onclick="upCheck()">检查更新</button>
   <button class="act" style="margin:0" onclick="upInstall()">下载并安装更新（自动重启）</button>
  </div>
  <div id="upstat" class="k" style="margin-top:6px"></div>
  <div id="upnotes" class="k" style="margin-top:6px;white-space:pre-wrap"></div>
  <div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--line)">
   <label class="master" style="margin-bottom:6px"><input type="checkbox" ${vi.update_check?'checked':''} onchange="upToggle(this.checked)">
    <span><b>启动时自动检查更新</b><div class="k" style="margin-top:3px">只检查并提示，不会自动安装（安装永远需要你点一下确认）</div></span></label>
   <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:8px">
    <span class="k" style="flex:none">更新源</span>
    <input id="uprepo" value="${esc(vi.repo||'')}" style="width:230px" placeholder="owner/name" onchange="upSaveRepo(this.value)">
    <span class="k" style="flex:none">私有库 Token（可选）</span>
    <input id="uptoken" type="password" placeholder="${vi.has_update_token?'已保存（留空不改）':'公开库留空'}" style="width:200px" onchange="upSaveToken(this.value)">
   </div>
   <div class="k">更新源就是你自己的 Release 仓库；私有仓库需要填一个只读 Token（fine-grained，Contents: Read），否则会 404。国内直连超过 30 秒仍很慢会自动换加速镜像，镜像内容必须通过 GitHub 的 SHA256 校验才会被采用。</div>
  </div></div>
 <div class="card"><div class="k">致谢</div>
  <div class="k" style="margin-top:6px">支持智谱 GLM、DeepSeek、Kimi 等多家模型，通过 NapCat（OneBot 11）连接 QQ；感谢所有测试群里陪她聊天、帮她变得更好的朋友们。</div></div>`;
 if(vi.cached_update&&vi.cached_update.ok)upShow(vi.cached_update);
}

async function upShow(info){
 const st=document.getElementById('upstat'),nt=document.getElementById('upnotes');
 if(!st)return;
 st.innerHTML='线上最新版本 <b>'+esc(info.latest||'—')+'</b> · '
  +(info.newer?'<span style="color:var(--warn)">有新版本可用</span>'
    :('线上没有更新的版本（当前 '+esc(info.current||'')+'）'))
  +(info.size?' · 安装包 '+(info.size/1048576).toFixed(1)+'MB':'');
 if(!nt)return;
 const pend=Array.isArray(info.pending)&&info.pending.length?info.pending
  :(info.notes?[{ver:info.latest,notes:info.notes}]:[]);
 // 轻量 Markdown：**加粗**、`代码`、行首"- "列表——release notes 常用
 function mdLite(t){
  let h=esc(t||'');
  h=h.replace(/`([^`]+)`/g,'<code style="background:var(--tint);padding:1px 5px;border-radius:4px">$1</code>');
  h=h.replace(/\*\*([^*]+)\*\*/g,'<b>$1</b>');
  h=h.replace(/^- /gm,'• ');
  return h;
 }
 nt.innerHTML=pend.length
  ?('更新内容（你错过的全部版本）：'+pend.map(p=>
     '<div style="margin-top:8px"><b>v'+esc(p.ver||'')+'</b>'+
     '<div style="white-space:pre-wrap">'+mdLite(p.notes||'')+'</div></div>').join(''))
  :'';}
async function upCheck(){
 const st=document.getElementById('upstat');
 if(st)st.textContent='正在检查…';
 const r=await api('/api/update/check').catch(()=>({ok:false,error:'请求失败'}));
 if(!r.ok){if(st)st.textContent='✗ '+(r.error||'检查失败');toast(r.error||'检查失败',false);return}
 upShow(r);
 toast(r.newer?('发现新版本 '+r.latest):('已是最新版本 '+r.current),true);
}
async function upPoll(){
 const s=await api('/api/update/status').catch(()=>null);
 const st=document.getElementById('upstat');
 if(s&&st){
  if(s.phase==='download')st.textContent='下载中 '+(s.pct||0)+'% · '+(s.msg||'');
  else if(s.phase==='stage')st.textContent='解压中…';
  else if(s.phase==='applying')st.textContent='安装完成，程序即将自动重启（本窗口会关闭，稍等几秒重开即可）';
  else if(s.phase==='error'){st.textContent='✗ '+(s.error||'更新失败');if(_upTimer){clearInterval(_upTimer);_upTimer=null}}
 }
}
async function upInstall(){
 const vi=await api('/api/app-info').catch(()=>({}));
 if(!vi.frozen){toast('源码模式不支持自动更新，请 git pull',false);return}
 if(!await dlgConfirm({title:'下载并安装更新',body:'将下载最新发布包并覆盖程序目录（不含数据目录 ~/.zcode-qq-bot，人设/记忆/Key/白名单都会保留），随后程序自动重启。安装期间机器人会短暂离线。继续？',okText:'下载并安装',danger:true}))return;
 const r=await api('/api/update/run',{method:'POST'}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r.ok){toast(r.error||'启动更新失败',false);return}
 toast('已开始下载更新…');
 if(_upTimer)clearInterval(_upTimer);
 _upTimer=setInterval(upPoll,1200);
 upPoll();
}
async function upToggle(on){
 await saveKV('/api/app-config',{update_check:on},on?'已开启启动时自动检查更新':'已关闭启动时自动检查更新');
}
async function upSaveRepo(v){
 const r=await api('/api/app-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({update_repo:String(v||'').trim()})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'保存失败',false);return}
 toast('更新源已保存');
}
async function upSaveToken(v){
 const t=String(v||'').trim();
 if(!t)return;
 const r=await api('/api/app-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({update_token:t})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'保存失败',false);return}
 const el=document.getElementById('uptoken');if(el){el.value='';el.placeholder='已保存（留空不改）'}
 toast('Token 已保存（仅存本机）');
}
async function S_autostartRegistry(){if(_autoReg===null){try{const r=await api('/api/autostart');_autoReg=!!r.enabled;}catch(e){_autoReg=false;}}return _autoReg}
async function saveEnv(id,key,port,msg){
 const v=$('#'+id).value.trim();
 await saveKV('/api/app-config',{[key]:port?+v:v},msg||(port?'端口已保存（重启各组件后生效）':null))}
async function saveAuto(on){const r=await api('/api/autostart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enable:on})});_autoReg=on;toast(r.message||'已更新')}
let _cacheItems=[];
function cacheMB(b){return (b/1048576).toFixed(b>=1048576?1:2)+' MB'}
async function cacheReload(){
 const box=document.getElementById('cachelist');if(!box)return;
 box.innerHTML='<div class="k">统计中…</div>';
 const r=await api('/api/cache/stats').catch(()=>({ok:false}));
 if(r.ok===false){box.innerHTML='<div class="k">统计失败（稍后重试）</div>';return}
 _cacheItems=r.items||[];
 box.innerHTML=_cacheItems.map(it=>'<div style="display:flex;gap:8px;align-items:flex-start;margin:7px 0;padding:8px;border:1px solid var(--line);border-radius:8px">'
  +'<input type="checkbox" class="cacheck" data-k="'+esc(it.key)+'" checked style="margin-top:3px">'
  +'<div style="flex:1"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>'+esc(it.label)+'</b>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">'+(it.size?cacheMB(it.size):'空')+'</span></div>'
  +'<div class="k" style="margin-top:3px">'+esc(it.desc)+'</div></div></div>').join('');
 const tot=document.getElementById('cachetotal');
 if(tot)tot.textContent='合计 '+cacheMB(_cacheItems.reduce((s,it)=>s+(it.size||0),0));
}
async function cacheClean(){
 const keys=[...document.querySelectorAll('.cacheck:checked')].map(x=>x.dataset.k);
 if(!keys.length){toast('先勾选要清理的缓存',false);return}
 const names=keys.map(k=>((_cacheItems.find(i=>i.key===k)||{}).label||k)).join('、');
 const sz=cacheMB(keys.reduce((s,k)=>s+(((_cacheItems.find(i=>i.key===k)||{}).size)||0),0));
 const ok=await dlgConfirm({title:'清理缓存（二次确认）',danger:true,okText:'确认清理',
  body:'将清理：<b>'+esc(names)+'</b>（约 '+sz+'）<br><br>· 文件移入<b>回收站</b>，删错可还原<br>· 各项后果见说明（如：组件安装包下次安装/修复时需重新下载；素材缓存下个节拍自动重拉，多花一点流量不花 token）<br>· 不影响人设、记忆、表情包、聊天导入库与任何个人数据<br><br>确定清理吗？'});
 if(!ok)return;
 const r=await api('/api/cache/clean',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({keys})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'清理失败',false);return}
 toast('已清理 '+cacheMB(r.freed||0)+'（进回收站，可还原）');
 cacheReload();
}
async function savePowerOn(on){await saveKV('/api/app-config',{auto_power_on:on},on?'已开启：打开应用即自动启动机器人（已生效）':'已关闭：需在「状态」页手动启动（已生效）')}
async function saveCloseAction(v){await saveKV('/api/app-config',{close_action:v},'关闭行为已保存（已生效）')}
const _MODE_NAME={standard:'标准',keyword:'关键词',chat:'闲聊'};
function pickMode(v){api('/api/reply-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({reply_mode:v})}).then(()=>{toast('已切换到'+_MODE_NAME[v]+'模式（已生效）');load()})}
async function saveKw(){const kw=$('#kwedit').value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);await saveKV('/api/reply-config',{keywords:kw},'关键词已生效（共 '+kw.length+' 个）')}
async function saveProb(){await saveKV('/api/reply-config',{chat_probability:(parseInt($('#pslide').value)||0)/100},'插话概率已生效：'+$('#pslide').value+'%')}
async function saveIntv(){await saveKV('/api/reply-config',{chat_min_interval_sec:parseInt($('#mintv').value)||0},'最小间隔已生效：'+($('#mintv').value||0)+' 秒')}
async function saveCk(key,on,name){await saveKV('/api/reply-config',{[key]:on},name+(on?'已开启':'已关闭')+'（已生效）')}
async function saveVision(on){await saveKV('/api/reply-config',{vision_enabled:on},on?'看图模式已开启（已生效）':'看图模式已关闭（已生效）')}
function visionModePick(v){
 const names={all:'跟普通消息一样',all_prob:'按概率看图',ask:'要回的时候才看图'};
 saveKVLoad('/api/reply-config',{vision_mode:v},'看图范围：'+(names[v]||v)+'（即时生效）');
 const el=document.getElementById('vision-prob-row');
 if(el)el.classList.toggle('dimmed',v!=='all_prob');
}
async function saveWebSearch(on){await saveKV('/api/reply-config',{web_search_enabled:on},on?'联网搜索已开启（下一轮回复起生效）':'联网搜索已关闭（已生效）')}
async function saveAbuseGuard(on){await saveKV('/api/reply-config',{abuse_guard_enabled:on},on?'防滥用防护已开启（已生效）':'防滥用防护已关闭（已生效，仅建议调试时关闭）')}
const _FEAT_NAME={task_bridge_enabled:'任务沙箱',remote_control_enabled:'私聊遥控',draw_enabled:'AI 生图',daily_review_enabled:'夜间自动复盘'};
async function saveFeature(key,on){await saveKVLoad('/api/reply-config',{[key]:on},(_FEAT_NAME[key]||key)+(on?'已开启':'已关闭')+'（已生效）')}
async function saveEcon(key,val){await saveKV('/api/reply-config',{[key]:val},{econ_enabled:'高峰降耗总开关',econ_manual:'开启方式',econ_days:'生效日'}[key]+'已更新（已生效）')}
async function saveEconDays(){const days=[...document.querySelectorAll('.ecday')].filter(x=>x.checked).map(x=>+x.dataset.d);await saveEcon('econ_days',days)}
async function saveEconTime(key,val){if(!val)return;const r=await saveKV('/api/reply-config',{[key]:val},'时段已更新（已生效）');if(r.ok!==false)load()}
async function savePro(key,val){await saveKV('/api/reply-config',{[key]:val},{proactive_groups_enabled:'群主动发消息',proactive_private_enabled:'私聊主动发消息'}[key]+'已更新（已生效）')}
function proCard(kind){
 const iv=Math.round((rvState['proactive_'+kind+'_min_interval_sec']??1800)/60);
 const prob=Math.round((rvState['proactive_'+kind+'_probability']??0.1)*100);
 const sOn=!!(rvState['proactive_'+kind+'_silent_start']||rvState['proactive_'+kind+'_silent_end']);
 return `<div style="display:flex;gap:14px;margin-top:10px;flex-wrap:wrap;align-items:center">
  <label>周期：每 <input type="number" min="5" max="1440" value="${iv}" style="width:60px" onchange="saveProNum('${kind}_min_interval_sec',(parseInt(this.value)||30)*60,'分钟')"> 分钟一个窗口（5–1440 分钟）</label>
  <label>命中概率（每窗口掷一次）<input type="range" min="0" max="100" value="${prob}" style="width:150px" oninput="this.nextElementSibling.textContent=this.value+'%'" onchange="saveProNum('${kind}_probability',(parseInt(this.value)||0)/100,'概率')"> <b>${prob}%</b></label>
  <label><input type="checkbox" ${sOn?'checked':''} onchange="toggleProSilent('${kind}',this.checked)"> 禁用时段</label>
  ${sOn?`<label><input type="time" value="${esc(rvState['proactive_'+kind+'_silent_start']||'22:00')}" onchange="saveProTime('${kind}_silent_start',this.value)"> – <input type="time" value="${esc(rvState['proactive_'+kind+'_silent_end']||'08:00')}" onchange="saveProTime('${kind}_silent_end',this.value)">（此段内不主动发消息，支持跨午夜）</label>`:''}
 </div><div class="k" style="margin-top:4px">每个窗口只掷一次骰子：命中就发，未中也算这个窗口已过、下个窗口再掷。平均节奏 ≈ 周期 ÷ 概率（如 60 分钟 50% ≈ 平均 2 小时一条）。</div>`}
let rvState={}
async function saveProNum(field,val,what){await saveKVLoad('/api/reply-config',{['proactive_'+field]:val},'主动'+what+'已更新（已生效）')}
async function saveProTime(field,val){if(!val)return;const r=await saveKV('/api/reply-config',{['proactive_'+field]:val},'禁用时段已更新（已生效）');if(r.ok!==false)load()}
async function toggleProSilent(kind,on){
 if(on){await saveKV('/api/reply-config',{['proactive_'+kind+'_silent_start']:'22:00',['proactive_'+kind+'_silent_end']:'08:00'},'禁用时段已开启（默认 22:00–08:00，可修改）')}
 else{await saveKV('/api/reply-config',{['proactive_'+kind+'_silent_start']:'',['proactive_'+kind+'_silent_end']:''},'禁用时段已关闭（全天可发）')}
 load()}
async function rowGmPro(sel){
 const gid=sel.closest('.gm-wrap').querySelector('input.gin').value.trim();
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效：先修正行内群号',false);sel.value='';return}
 const v=sel.value;
 const ov=v==='on'?{proactive:true}:(v==='off'?{proactive:false}:{proactive:null});
 const name=v==='on'?'开启主动发消息':(v==='off'?'关闭主动发消息':'主动发消息跟随全局');
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:ov},'群 '+gid+'：'+name+'（已生效）');
 if(r.ok!==false)load();
}
async function saveGmProNum(gid,f,val){
 if(!/^\d{5,12}$/.test(gid)){toast('群号无效',false);return}
 const r=await saveKV('/api/group-modes',{chat_id:gid,override:{[f]:val}},'该群主动设置已生效');
 if(r.ok!==false)_gmModes[gid]=Object.assign({},_gmModes[gid],{[f]:val});
}
async function saveLimit(key,val){await saveKVLoad('/api/reply-config',{[key]:val},{token_limit_enabled:'token 限额'}[key]+'已更新（已生效）')}
async function saveLimitHours(){const v=parseInt($('#tlhours').value)||1;await saveKVLoad('/api/reply-config',{token_limit_hours:Math.max(1,Math.min(24,v))},'限额窗口已更新（已生效）')}
async function saveLimitMax(){const v=parseInt($('#tlmax').value)||0;await saveKVLoad('/api/reply-config',{token_limit_max:Math.max(1000,v)},'限额上限已更新（已生效）')}
function renderLimitUsage(u){
 const b=document.getElementById('tlimit-badge'),el=document.getElementById('tlimit-usage');if(!el)return;
 el.textContent=u.enabled?('本窗口已用 '+u.used.toLocaleString()+' / '+u.cap.toLocaleString()+' tokens（'+(u.cap?Math.min(100,Math.round(u.used/u.cap*100)):0)+'%）'):'';
 if(b)b.outerHTML=u.hold?'<span id="tlimit-badge" class="badge" style="background:var(--err);color:#fff">已达上限 · 已停响应</span>'
  :'<span id="tlimit-badge" class="badge" style="background:var(--tint);color:var(--dim)">'+(u.enabled?'限额中':'未启用')+'</span>';
}
async function addKey(){
 const label=$('#nklabel').value.trim(),key=$('#nkval').value.trim();
 const provider=$('#nkprov')?$('#nkprov').value:'zhipu';
 const base_url=$('#nkbase')?$('#nkbase').value.trim():'';
 if(!key){toast('请先粘贴 API Key',false);return}
 if(provider==='custom'&&!base_url){toast('自定义供应商需填 Base URL',false);return}
 const r=await saveKV('/api/keys/add',{label,key,provider,base_url},'Key 已添加（第一个自动成为主 Key）');
 if(r.ok!==false){load()}}
async function setKeyProvider(id,prov){
 let base_url='';
 if(prov==='custom'){
  base_url=await dlgPrompt({title:'自定义供应商',body:'填写 OpenAI 兼容 Base URL（http/https，禁止内网地址）：',placeholder:'https://api.xxx.com/v1',okText:'保存'});
  if(!base_url){load();return}}
 else if(prov==='anthropic'){
  // Anthropic（WP-27a）：接口地址选填——填了走中转 / 自建反代，留空用官方地址。
  // 点「取消」才是放弃修改（dlgPrompt 取消回 null、留空点确认回空串）
  base_url=await dlgPrompt({title:'Anthropic 接口地址',body:'可填中转或自建反代地址（http/https，禁止内网地址）；留空用官方地址：',placeholder:'留空用官方地址',okText:'保存'});
  if(base_url===null){load();return}}
 const r=await saveKV('/api/keys/rename',{id,provider:prov,base_url},'该 Key 供应商已改为 '+(prov==='zhipu'?'智谱':(prov==='deepseek'?'DeepSeek':(prov==='anthropic'?'Anthropic':'自定义'))));
 if(r.ok!==false)load()}
async function delKey(id){
 if(!await dlgConfirm({title:'删除 Key',body:'删除该 Key？模型链中引用它的条目将被自动跳过（可随时重新添加并绑定）。',okText:'删除',danger:true}))return;
 const r=await saveKV('/api/keys/del',{id},'Key 已删除');
 if(r.ok!==false)load()}
async function renameKey(id,el){
 const r=await saveKV('/api/keys/rename',{id,label:el.value.trim()},'备注已更新');
 if(r.ok===false)load()}
async function setPrimary(id){
 const r=await saveKV('/api/keys/primary',{id},'主 Key 已切换（生图/搜索/未指定条目即用新主 Key）');
 if(r.ok!==false)load()}
let _memPage=0,_profPage=0;
let _memQ={id:'',text:''},_profQ={qq:'',text:''};
const _PAGE=20;
const _SYN=[['外遇','出轨','婚外情','不忠','偷情'],['黄仁勋','老黄','英伟达'],['显卡','gpu'],['女朋友','女友','对象'],['男朋友','男友'],['结婚','已婚','婚礼'],['离婚'],['生日'],['工作','上班','打工'],['大学','上学','学校'],['游戏','打游戏','开黑'],['老板','上司'],['美食','好吃','吃的'],['猫','猫咪','喵'],['狗','狗狗','汪'],['失眠','睡不着','熬夜'],['感冒','生病'],['加班'],['放假','假期','休假'],['视频','bv号','b站'],['直播'],['演唱会','live'],['外卖','饿了么','美团'],['奶茶','咖啡','喝茶'],['原神','深渊','原批'],['明日方舟','舟游','刀客塔'],['东方','车万'],['碧蓝档案','ba','sensei'],['崩坏','星穹铁道','米哈游']];
function _fuzzyHit(needle,hay){
 // 三档模糊：①子串 ②短词(≤4字)同义词组扩散（"外遇"命中"婚外情"）
 // ③长词 2-gram 覆盖≥0.6（允许个别字错序/间隔）。多词空格分隔=每词都中。
 // 长句不做同义词扩散（"打游戏的约定"含"游戏"不该命中任何含"游戏"的记忆）。
 needle=String(needle||'').trim().toLowerCase();
 hay=String(hay||'').toLowerCase();
 if(!needle)return true;
 if(hay.includes(needle))return true;
 const words=needle.split(/[\s,，、;；]+/).filter(Boolean);
 const wordHit=(w)=>{
  if(hay.includes(w))return true;
  if(w.length<=4){
   for(const g of _SYN){
    if(g.some(x=>x===w||x.includes(w))&&g.some(x=>hay.includes(x)))return true;
   }
  }
  if(w.length>=3){let hit=0,tot=0;for(let i=0;i<w.length-1;i++){tot++;if(hay.includes(w.slice(i,i+2)))hit++;}if(hit/tot>=0.6)return true;}
  return false;
 };
 return words.every(wordHit);
}
function _memFilter(items){
 const q=_memQ;
 return items.filter(r=>(!q.id||String(r.id).includes(q.id.trim()))&&_fuzzyHit(q.text,r.text));
}
function _profFilter(items){
 const q=_profQ;
 return items.filter(p=>(!q.qq||String(p.qq).includes(q.qq.trim()))&&_fuzzyHit(q.text,(p.note||'')+' '+(p.name||'')+' '+(p.groups||[]).join(' ')));
}
async function vMemory(){
 const [d,mp]=await Promise.all([api('/api/memory'),api('/api/member-profiles').catch(()=>({members:[]}))]);
 window._memData=d.items||[];window._profData=mp.members||[];
 const memAll=_memFilter(window._memData);
 const total=memAll.length;
 const paged=memAll.slice(_memPage*_PAGE,(_memPage+1)*_PAGE);
 const rows=paged.map(r=>`<tr><td class="mono">${esc(r.time)}</td><td>${r.scope==='group'?'群':'人'}</td><td class="mono">${esc(String(r.id))}</td><td class="k">${esc(r.kind||'')}</td><td class="k">${esc(r.src||'')}</td><td>${esc(r.text)}</td>
  <td><button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="editMemo(${r.idx})">编辑</button>
  <button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="delMemo(${r.idx})">删除</button></td></tr>`).join('');
 const profAll=_profFilter(window._profData);
 const ptotal=profAll.length;
 const ppaged=profAll.slice(_profPage*_PAGE,(_profPage+1)*_PAGE);
 const profs=ppaged.map(p=>`<tr><td>${esc(p.name||'<i>未命名</i>')}</td><td class="mono">${esc(p.qq)}</td><td>${esc(p.note)}</td>
  <td class="k" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${esc((p.groups||[]).join('、'))}">${esc((p.groups||[]).join('、'))||'—'}</td>
  <td><button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="editProfile('${esc(p.qq)}')">编辑</button>
  <button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="delProfile('${esc(p.qq)}')">删除</button></td></tr>`).join('');
 const pgn=(cur,ttl,fn)=>'<div style="display:flex;gap:6px;align-items:center;margin-top:10px">'+
  '<button class="act ghost" style="margin:0;padding:4px 12px;font-size:12px" '+(cur>0?'':'disabled ')+'onclick="'+fn+'(-1)">上一页</button>'+
  '<span class="k">第 '+(ttl?cur+1:0)+' / '+Math.max(1,Math.ceil(ttl/_PAGE))+' 页 · 共 '+ttl+' 条</span>'+
  '<button class="act ghost" style="margin:0;padding:4px 12px;font-size:12px" '+((cur+1)*_PAGE<ttl?'':'disabled ')+'onclick="'+fn+'(1)">下一页</button></div>';
 const srchBox=(kind,labelQ,labelId,oninput)=>'<div style="display:flex;gap:8px;margin:8px 0;flex-wrap:wrap;align-items:center">'+
  '<input placeholder="'+labelQ+'" style="flex:1;min-width:160px" value="'+esc(kind==='mem'?_memQ.text:_profQ.text)+'" oninput="'+oninput+'(\'text\',this.value)">'+
  '<input placeholder="'+labelId+'" style="width:130px" value="'+esc(kind==='mem'?_memQ.id:_profQ.qq)+'" oninput="'+oninput+'(\'id\',this.value)">'+
  '<span class="k">输入即筛；内容支持模糊（多词空格分隔=都含；中文两字邻对覆盖≥50%算命中）</span></div>';
 $('#view').innerHTML=head('长期记忆流水（自治大脑自动写入；改动即时生效，机器人下一轮对话即用新记忆）')+saveHint('每条记忆可单独编辑/删除（删除需确认）；也可手动新增一条（选择群或联系人）。')+
 `<div class="card">
 ${srchBox('mem','搜索记忆内容（模糊）','群号/人QQ','memQSet')}
 <table class="memtbl"><tr><th>时间</th><th>类型</th><th>对象</th><th>类别</th><th>来源</th><th>内容</th><th>操作</th></tr>${rows||'<tr><td colspan=7 class="k">空</td></tr>'}</table>
 ${pgn(_memPage,total,'memPage')}
 <div style="display:flex;gap:8px;margin-top:10px"><button class="act" onclick="addMemo()">手动新增一条记忆</button>
 <button class="act ghost danger" onclick="clearMem()">清空全部记忆流水</button></div></div>
 <div class="card" style="margin-top:14px"><div class="k" style="margin-bottom:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">群成员画像<span class="badge" style="background:var(--tint);color:var(--dim)">每日复盘自动更新</span><span class="k">开关在「插件 → 群成员画像」</span></div>
 <div class="k" style="margin-bottom:8px">机器人对每个熟人的长期了解（身份、兴趣、相处注意事项），聊天时自动带上「记得你」的感觉。数据只存本机，本页可随时查看/编辑/删除。</div>
 ${srchBox('prof','搜索画像/昵称/群（模糊）','QQ号','profQSet')}
 <table class="proftbl"><tr><th>昵称</th><th>QQ</th><th>画像</th><th>常驻群</th><th>操作</th></tr>${profs||'<tr><td colspan=5 class="k">暂无画像（夜间复盘会自动为活跃成员生成）</td></tr>'}</table>
 ${pgn(_profPage,ptotal,'profPage')}
 <div style="display:flex;gap:8px"><button class="act" onclick="editProfile('')">手动新增画像</button></div></div>`;
}
function memQSet(k,v){_memQ[k]=v;_memPage=0;vMemory()}
function profQSet(k,v){_profQ[k]=v;_profPage=0;vMemory()}
function memPage(d){_memPage=Math.max(0,_memPage+d);load()}
function profPage(d){_profPage=Math.max(0,_profPage+d);load()}
async function editProfile(qq){
 let cur={name:'',note:''};
 if(qq){const r=await api('/api/member-profiles').catch(()=>({members:[]}));cur=(r.members||[]).find(x=>x.qq===String(qq))||cur;}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>'+(qq?'编辑群成员画像':'新增群成员画像')+'</h3>'
  +'<div class="dlg-body">画像会注入机器人的上下文：写身份特征、兴趣、称呼习惯、相处注意事项，第三人称，300 字以内。</div>'
  +'<div style="display:flex;gap:8px;margin-top:12px;align-items:center">'
  +'<input class="p-qq" value="'+esc(String(qq||''))+'" placeholder="QQ号" style="width:130px" '+(qq?'disabled':'')+'>'
  +'<input class="p-name" value="'+esc(cur.name||'')+'" placeholder="昵称" style="width:150px">'
  +'</div><textarea class="p-note" rows="4" style="width:100%;margin-top:10px;resize:vertical" maxlength="300" placeholder="如：大学生，常问编程问题，喜欢被叫明哥；给他讲东西要有耐心">'+esc(cur.note||'')+'</textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">保存</button></div></div>';
 document.body.appendChild(m);
 const qi=m.querySelector('.p-qq'),ni=m.querySelector('.p-name'),ta=m.querySelector('.p-note');
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  if(!/^\\d{5,12}$/.test(qi.value.trim())||!ta.value.trim()){toast('QQ 需为 5-12 位数字，画像不能为空',false);return}
  close();
  const r=await saveKV('/api/member-profiles/save',{qq:qi.value.trim(),name:ni.value.trim(),note:ta.value.trim()},'画像已保存（即时生效）');
  if(r.ok!==false)load()};
 m.onclick=e=>{if(e.target===m)close()};
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 setTimeout(()=>{(qq?ta:qi).focus()},30)}
async function delProfile(qq){
 if(!await dlgConfirm({title:'删除画像',body:'删除这位成员的画像？机器人将不再记得对他的了解（夜间复盘如他继续活跃可能会重新生成）。',okText:'删除',danger:true}))return;
 const r=await saveKV('/api/member-profiles/del',{qq:String(qq)},'画像已删除');
 if(r.ok!==false)load()}
async function biliInit(){
 try{
  const s=await api('/api/bili/status');
  const ub=document.getElementById('biliuid'),lb=document.getElementById('bililogin');
  if(!lb)return;
  ub.innerHTML=s.uid?'<span class="badge b-ok">B 站已登录 UID '+esc(String(s.uid))+'</span> <button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="biliLogout()">退出登录</button>':'<span class="badge" style="background:var(--tint);color:var(--dim)">未登录</span>';
  lb.innerHTML=s.uid?'':'<button class="act" onclick="biliScan()">扫码登录 B 站</button>';
 }catch(e){}}
async function biliLogout(){
 if(!await dlgConfirm({title:'退出 B 站',body:'清除本机保存的 B 站登录凭证？机器人将停止刷视频（开关保留）。',okText:'退出',danger:true}))return;
 await api('/api/bili/logout',{method:'POST'});toast('已退出');load()}
async function biliScan(){
 const r=await api('/api/bili/login-start',{method:'POST'}).catch(e=>({ok:false,error:e}));
 if(r.ok===false){toast(r.error||'发起登录失败',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>扫码登录 B 站</h3><div class="dlg-body">'
  +(r.qr_png?'<img src="/api/bili/qr?t='+Date.now()+'&tk='+encodeURIComponent(UI_TOKEN)+'" style="width:220px;height:220px">':'二维码生成失败，把下面的链接复制到手机 B 站 App 打开：')
  +'<div class="k mono" style="word-break:break-all;margin-top:8px;font-size:12px">'+esc(r.url)+'</div>'
  +'<div class="k" style="margin-top:8px">用<b>机器人自己的 B 站账号</b>的手机 App 扫码并确认。</div>'
  +'<div id="bilirr" class="k" style="margin-top:6px">等待扫码…</div></div>'
  +'<div class="dlg-btns"><button class="act ghost">关闭</button></div></div>';
 document.body.appendChild(m);
 const close=()=>{clearInterval(timer);m.remove()};
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=e=>{if(e.target===m)close()};
 const timer=setInterval(async()=>{
  try{
   const p=await api('/api/bili/login-poll',{method:'POST',body:JSON.stringify({key:r.key})});
   const el=m.querySelector('#bilirr');
   if(p.state==='ok'){el.textContent='登录成功！UID '+p.uid;clearInterval(timer);setTimeout(()=>{close();load()},800)}
   else if(p.state==='scanned')el.textContent='已扫码，请在手机上确认…';
   else if(p.state==='expired'){el.textContent='二维码已过期，请关闭重试';clearInterval(timer)}
  }catch(e){}
 },2000)}
let _plTab='mine',_plCat='',_mktCat='';
function plCatBar(cats,cur,fn){
 return '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px" id="plcats">'+
  [''].concat(cats).map(c=>'<button class="act '+(c===cur?'':'ghost')+'" style="margin:0;padding:4px 14px;font-size:12.5px" onclick="'+fn+'(\''+esc(c)+'\')">'+esc(c||'全部')+'</button>').join('')+'</div>';
}
// 解压上限输入框的取值：空/非数字回落默认值，合法范围内钳制（0＝不限，
// 不能用 parseInt||默认 的老写法——那会把合法的 0 顶成默认值）
function plUnzipNum(el,def,lo,hi){const v=parseInt(el.value);return isNaN(v)?def:Math.max(lo,Math.min(hi,v))}
async function vPlugins(){
 if(_plTab==='market'){await vMarket();return}
 const [r,mk,psb,cfg]=await Promise.all([
  pwApi('/api/plugins',{plugins:[]}),
  pwApi('/api/plugins/market',{ok:false}),
  // 插件沙箱状态（WP-16 D3）：与拉列表并行；agent 答不上来时页面按
  // 「未知/主进程运行」兜底显示，不弹错、不影响列表其余部分
  pwApi('/api/plugins/sandbox',{ok:false}),
  pwApi('/api/app-config',{})]);
 const sbOn=true;
 // 总开关显示值取管理台自己的应用配置（agent 不在也能显示真实状态）
 const psbOk=!!(psb&&psb.ok);
 const masterOn=psbMasterOn(cfg?cfg.plugin_sandbox_enabled:undefined);
 const psbHost=(psbOk&&{ready:'运行中',off:'未运行',stopped:'未运行',starting:'启动中',backoff:'重启中',gave_up:'已停用：反复崩溃'}[psb.state])||'未知';
 const psbHostCls=psbOk&&psb.state==='ready'?'b-ok':(psbOk&&psb.state==='gave_up'?'b-bad':'');
 // 状态标（WP-17 B）：实现在顶层 psbBadgeHtml（插件专属页的权限块复用同一份）
 function psbBadge(p){return psbBadgeHtml(p,psb,psbOk,masterOn)}
 // 权限块（WP-19）：列表这次拉到的沙箱状态与总开关存一份，插件专属页的权限块
 // 直接复用；深链进专属页没有缓存时才由 plPage 自己拉
 window._psbCache={psb:psb,psbOk:psbOk,masterOn:masterOn,at:Date.now()};
 const all=r.plugins||[];
 const mkt={};((mk&&mk.plugins)||[]).forEach(p=>{mkt[p.name]=p});
 window._mktMap=mkt;
 const costs=await plCosts();
 const totalPct=costs.reduce((s,c)=>s+c.pct,0);
 const costByName={};costs.forEach(c=>{costByName[c.name]=c.pct});
 const cats=[...new Set(all.map(p=>p.category||'其他'))].sort();
 const shown=all.filter(p=>!_plCat||p.category===_plCat);
 // 语义化版本比较：市场版本必须【大于】已装版本才提示更新——
 // 只判「不同」会把降级当更新（实测：装了 1.2.4 后市场清单还是 1.2.3，
 // 显示「更新到 v1.2.3」点了真回退）
 function verGt(a,b){
  const pa=String(a||'').split('.'),pb=String(b||'').split('.');
  for(let i=0;i<Math.max(pa.length,pb.length);i++){
   const x=parseInt(pa[i]||'0')||0,y=parseInt(pb[i]||'0')||0;
   if(x!==y)return x>y;
  }
  return false;
 }
 // 待更新判定（WP-17 D）：单个卡片的「更新」按钮与「更新全部待更新插件」
 // 共用这一份 isUpd，不写第二份
 const isUpd=p=>{const m=mkt[p.name];return !!(m&&m.version&&p.version&&verGt(m.version,p.version))};
 const rows=shown.map(p=>{
  const on=!!p.enabled;
  const m=mkt[p.name];
  const st='<label style="display:flex;gap:6px;align-items:center;flex:none"><input type="checkbox" '+(on?'checked':'')+' onchange="plToggle(\''+esc(p.name)+'\',this.checked)"> '+(on?'已启用':'已停用')+'</label>';
  const setBtn=(p.page||p.settings&&p.settings.length)?'<button class="act" style="margin:0;padding:5px 16px;font-size:12.5px" onclick="plPage(\''+esc(p.name)+'\')">⚙ 设置</button>':'';
  const uninstall=p.builtin?'':'<button class="act ghost danger" style="margin:0;padding:5px 12px;font-size:12px" onclick="plUninstall(\''+esc(p.name)+'\')">卸载</button>';
  const updbtn=isUpd(p)?'<button class="act" style="margin:0;padding:5px 12px;font-size:12px" onclick="mktInstall(\''+esc(p.name)+'\',true)">⬆ 更新到 v'+esc(m.version)+'</button>':'';
  return '<div class="card" style="margin-bottom:12px;cursor:pointer" onclick="if(!event.target.closest(\'button,label,input\'))plPage(\''+esc(p.name)+'\')"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:14px">'+esc(p.title||p.name)+'</b>'+psbBadge(p)+(p.version?'<span class="badge" style="background:var(--tint);color:var(--dim)">v'+esc(p.version)+'</span>':'')+'<span class="badge" style="background:var(--tint);color:var(--dim)">'+esc(p.category||'其他')+'</span>'+(p.builtin?'<span class="badge" style="background:var(--tint);color:var(--dim)">内置</span>':'<span class="badge" style="background:var(--tint);color:var(--dim)">已安装</span>')+(costByName[p.name]?plCostBadge(costByName[p.name]):'')+'<span style="margin-left:auto;display:flex;gap:8px;align-items:center">'+updbtn+setBtn+uninstall+st+'</span></div>'+
   '<div class="k" style="margin-top:6px">'+esc(p.description||'')+'</div>'+
   '<div class="k" style="margin-top:6px;opacity:.7">点「⚙ 设置」或本卡片进入该插件的专属设置页 →</div></div>';
 }).join('');
 // 一键更新（WP-17 D）：N 与卡片上的「更新」按钮同一份 isUpd 算出，0 时不出按钮
 const updNames=all.filter(isUpd).map(p=>p.name);
 window._plUpdAll=updNames;
 $('#view').innerHTML=head('插件（可按需启停的功能模块）')+saveHint('启停即时生效；每个插件的全部设置在其专属设置页里（点卡片或 ⚙ 设置进入）。')
 +((window.__pj_voice_reply||'')!==''?'':'')
 +('<div class="card" style="border-color:#f0c36d;background:#fffcf0"><div class="k"><b>📢 语音回复功能已内置</b>——0.5.0 起搬到侧边栏「<a href="#" onclick="goTab(\'voice\');return false">语音消息</a>」页（新增免费本地引擎 GPT-SoVITS）。</div>'
 +'<div class="k" style="margin-top:4px">已装过该插件的会在升级时自动停用（配置共用，「语音消息」页里所有设置原样生效），可在下方直接卸载残留文件。</div></div>')+
 '<div style="display:flex;gap:8px;margin-bottom:14px"><button class="act" style="margin:0" onclick="plTab(\'mine\')">我的插件</button><button class="act ghost" style="margin:0" onclick="plTab(\'market\')">🌐 插件市场</button><span style="flex:1"></span>'+(updNames.length?'<button class="act" id="plupdall" style="margin:0" onclick="plUpdateAll()">⬆ 更新全部待更新插件（'+updNames.length+'）</button>':'')+'<button class="act ghost" style="margin:0" onclick="plInstall()">从 zip 安装…</button></div>'+
 '<div id="plnote" class="k" style="display:none;margin:-6px 0 12px;color:#b25e09"></div>'+
 '<div class="card" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><label class="master" style="margin:0"><input type="checkbox" '+(masterOn?'checked':'')+' onchange="psbMaster(this)"><b>插件沙箱（进程隔离）</b></label><span class="badge'+(psbHostCls?' '+psbHostCls:'')+'"'+(psbHostCls?'':' style="background:var(--tint);color:var(--dim)"')+' title="插件宿主进程当前状态">'+esc(psbHost)+'</span></div><div class="k" style="margin-top:4px">开了之后，清单里声明支持隔离的插件会在独立进程里运行：插件卡死或崩溃不会拖住回复，它能用的能力按它声明的权限放行。关掉＝所有插件都和以前一样在主进程里运行。</div><div class="k" style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k" style="flex:none">插件包解压上限（安装/更新/预览共用；防压缩炸弹包撑爆磁盘）：</span><span class="k" style="flex:none">解压后总大小</span><input type="number" min="0" max="4096" style="width:90px" value="'+(cfg&&cfg.plugin_unzip_max_mb!=null?cfg.plugin_unzip_max_mb:64)+'" onchange="saveKVLoad(\'/api/app-config\',{plugin_unzip_max_mb:plUnzipNum(this,64,0,4096)},\'解压大小上限已保存（0＝不限，即时生效）\')"><span class="k">MB（0＝不限）</span><span class="k" style="flex:none">条目数</span><input type="number" min="0" max="100000" style="width:90px" value="'+(cfg&&cfg.plugin_unzip_max_files!=null?cfg.plugin_unzip_max_files:2000)+'" onchange="saveKVLoad(\'/api/app-config\',{plugin_unzip_max_files:plUnzipNum(this,2000,0,100000)},\'解压条目上限已保存（0＝不限，即时生效）\')"><span class="k">个（0＝不限）</span></div></div>'+
 '<div class="k" style="margin:-4px 0 12px">每个插件要用的权限在它自己的设置页里（点卡片或 ⚙ 设置进入）</div>'+
 (cats.length>1?plCatBar(cats,_plCat,'plCatSel'):'')+
 (totalPct>0?'<div class="card" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>消耗总览</b>'+plCostBadge(totalPct)+'<span class="k">按启用插件各自声明的估算口径汇总；点开插件卡片可看单项明细与口径说明</span></div></div>':'')+
 (shown.length?'<div style="margin-top:4px">'+rows+'</div>':'<div class="card">该分类暂无插件</div>');
}
function plCatSel(c){_plCat=c;load()}
function plTab(t){_plTab=t;load()}
/* 插件消耗预估（可选声明）：对启用的插件并发调其 cost route 取 {"pct":数字}，
   汇总成「预计消耗 +N%」。route 调失败/未声明/停用的不计入；任何异常静默
   （消耗徽标是辅助信息，绝不能影响插件列表本身）。 */
async function plCosts(){
 try{
  const r=await api('/api/plugins').catch(()=>({plugins:[]}));
  const cands=(r.plugins||[]).filter(p=>p.enabled&&p.cost_route);
  if(!cands.length)return [];
  const vals=await Promise.all(cands.map(p=>
   api('/api/plugins/call',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({name:p.name,method:p.cost_route,args:{}})})
    .then(v=>({name:p.name,title:p.title||p.name,pct:parseFloat((v&&v.pct)||0)||0}))
    .catch(()=>null)));
  return vals.filter(v=>v&&v.pct>0);
 }catch(e){return []}
}
function plCostBadge(total){
 const n=total.toFixed(1).replace(/\\.0$/,'');
 return '<span class="badge" style="background:#fff4e0;color:#b25e09" title="按各插件声明的估算口径汇总（相对典型上下文约 4.5k token/条回复的增幅）；仅统计启用中的插件，可在各插件设置页查看明细">预计消耗 +'+n+'%</span>';
}
async function vMarket(){
 $('#view').innerHTML=head('插件市场')+'<div style="display:flex;gap:8px;margin-bottom:14px"><button class="act ghost" style="margin:0" onclick="plTab(\'mine\')">← 我的插件</button><button class="act" style="margin:0">🌐 插件市场</button></div><div id="mktbody" class="card">正在拉取市场清单…</div>';
 const r=await api('/api/plugins/market').catch(e=>({ok:false,error:'请求失败'}));
 const el=document.getElementById('mktbody');
 if(!el)return;
 if(r.ok===false){el.innerHTML='市场拉取失败：'+esc(r.error||'')+'<div style="margin-top:8px"><button class="act" onclick="load()">重试</button></div>';return}
 const all=r.plugins||[];
 const cats=[...new Set(all.map(p=>p.category||'其他'))].sort();
 const shown=all.filter(p=>!_mktCat||p.category===_mktCat);
 const rows=shown.map(p=>{
  const has=!!p.installed, upd=has&&p.local_version&&p.version&&p.local_version!==p.version;
  const btn=p.builtin?'<span class="badge" style="background:var(--tint);color:var(--dim)">内置，无需安装</span>':
   (upd?'<button class="act" style="margin:0" onclick="mktInstall(\''+esc(p.name)+'\',true)">更新到 v'+esc(p.version)+'</button>':
   (has?'<span class="badge b-ok">已安装</span> <button class="act ghost" style="margin:0;padding:5px 12px;font-size:12px" onclick="mktInstall(\''+esc(p.name)+'\')">重装</button>':
   '<button class="act" style="margin:0" onclick="mktInstall(\''+esc(p.name)+'\')">安装</button>'));
  return '<div class="card" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:14px">'+esc(p.title||p.name)+'</b><span class="badge" style="background:var(--tint);color:var(--dim)">'+esc(p.category||'其他')+'</span>'+(p.version?'<span class="badge" style="background:var(--tint);color:var(--dim)">v'+esc(p.version)+'</span>':'')+(p.size?'<span class="k">'+(p.size/1024).toFixed(0)+'KB</span>':'')+'<span style="margin-left:auto">'+btn+'</span></div>'+
   '<div class="k" style="margin-top:6px">'+esc(p.description||'')+'</div></div>';
 }).join('');
 el.outerHTML=(cats.length>1?plCatBar(cats,_mktCat,'mktCatSel'):'')+
 (shown.length?rows:'<div class="card">该分类暂无插件</div>')+
 '<div class="card" style="margin-top:4px"><div class="k">把自己写的插件发上来？开发与上架流程见仓库 <b>PLUGINS.md</b>（github.com/Pigeon2333/zcode-qq-bot）</div></div>';
}
function mktCatSel(c){_mktCat=c;load()}
const _PL_INSTALL_WARN='插件代码会在机器人进程里运行（声明了支持隔离且开了插件沙箱的，在它的插件宿主进程里运行），都读得到机器人的配置和密钥。只安装你信任的来源。';
const _PL_PERM_BOUNDARY='权限声明只约束插件接口；没进沙箱的插件，代码与主程序在同一进程里运行。';
// 管理台内置页面函数白名单（WP-17 A）：插件包不带 page.js 时，专属页改由主程序
// 内置的页面函数渲染（不再塞进沙箱报「页面脚本出错了」）。只有白名单里的入口名
// 允许走内置路径；清单指定其它名字、或函数不在时一律按「缺少 X()」兜底。
const _PL_BUILTIN_PAGES=['qqChatImpPage','wxChatImpPage','biliPageHtml','larkPage'];
// 插件专属页宿主状态缓存的有效期（秒）：页面长开时宿主可能重启、插件启停过，
// 超过这条就直接当没有，照原路重取并重写（U-1）
const _PSB_CACHE_TTL=30;
// 总开关显示值（WP-16 D3 口径）：缺键＝开，存成 0 / 1 也按真假显示（agent 读的
// 是「缺键或读失败都当开」）。插件列表、插件专属页的权限块共用这一份。
function psbMasterOn(v){return (v===undefined||v===null)?true:!!v}
/* 安装/更新确认弹窗的能力清单部分（PP-1，WP-17 D 一键更新复用同一份渲染）：
   受强制权限逐条（更新新增的排最前、标「比当前版本多要的」）+ 仅告知行为单列
   + 没写 permissions 字段时的醒目警告。would_reject（权限名宿主不认识/类型不对）
   不进弹窗——入口处直接拒绝。 */
function _plPermRows(pv){
 const row=(it,isNew)=>'<li style="margin:2px 0"><code>'+esc(it.id)+'</code> — '+esc(it.desc||'')+(isNew?' <b style="color:#b25e09">（比当前版本多要的）</b>':'')+'</li>';
 const en=(pv.enforced||[]),ad=(pv.advisory||[]),news=pv.new_perms||[];
 const isNew=id=>news.indexOf(id)>=0;
 const enSorted=en.slice().sort((a,b)=>(isNew(b.id)?1:0)-(isNew(a.id)?1:0));
 let h='<div style="margin-top:10px"><b>它要用的能力</b>（宿主按声明拦截）：'+(en.length?'<ul style="margin:6px 0 0 18px">'+enSorted.map(it=>row(it,isNew(it.id))).join('')+'</ul>':'<span class="k">没有声明受强制的接口权限</span>')+'</div>';
 if(ad.length)h+='<div style="margin-top:10px"><b>它自己声明的行为</b>（仅告知，宿主不强制）：<ul style="margin:6px 0 0 18px">'+ad.map(it=>row(it,false)).join('')+'</ul></div>';
 if(pv.declared===false)h+='<div class="card" style="border-color:#f0c36d;background:#fffcf0;margin-top:10px"><div class="k"><b>这个插件没有声明权限：安装后它能使用全部插件接口。</b></div></div>';
 return h;
}
/* 安装/更新确认弹窗正文（PP-1）：名称版本 + 上面的能力清单 + 如实边界句。 */
function plPermBody(pv,updating){
 let h='<div class="k"><b>'+esc(pv.title||pv.name||'')+'</b>'+(pv.version?' <span class="badge" style="background:var(--tint);color:var(--dim)">v'+esc(pv.version)+'</span>':'')+(updating&&pv.installed_version?' <span class="k">当前已装 v'+esc(pv.installed_version)+'</span>':'')+'</div>';
 h+=_plPermRows(pv);
 if(updating)h+='<div class="k" style="margin-top:10px">这是更新：将用市场版本覆盖本机已装的这一份。</div>';
 h+='<div class="k" style="margin-top:12px">'+esc(_PL_PERM_BOUNDARY)+'</div>';
 h+='<div class="k" style="margin-top:6px">'+esc(_PL_INSTALL_WARN)+'</div>';
 return h;
}
async function mktInstall(name,updating){
 const pv=await api('/api/plugins/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name})}).catch(e=>({ok:false,error:'请求失败'}));
 if(pv.ok===false){toast('获取插件信息失败：'+(pv.error||''),false);return}
 if(pv.would_reject){toast('不能安装：'+pv.would_reject,false);return}
 if(!await dlgConfirm({title:(updating?'更新':'安装')+'插件「'+(pv.title||name)+'」',body:plPermBody(pv,updating),okText:'继续安装',danger:true}))return;
 const r=await runTask((updating?'更新':'安装')+'插件 '+name,'/api/plugins/market-install',{name:name,preview_file:pv.preview_file});
 if(r.ok===false){toast('失败：'+(r.error||''),false);return}
 toast((r.updated?'已更新':(updating?'已更新':'已安装'))+'「'+(r.title||name)+'」'+(r.updated?'':'（默认停用，可在我的插件里启用）'));
 load();
}
/* 一键更新全部待更新插件（WP-17 D；走查 W2 补重入守卫与点击反馈）：对
   window._plUpdAll 名单（与卡片「更新」按钮同一份 isUpd 算出）并发发 preview，
   单个失败不影响其余 → 只弹一个确认框（标题「更新 N 个插件」，预览不过/
   would_reject 的列在最前「不能更新」、不进安装；末尾边界句与安装警示句各一次）
   → danger 红键确认后逐个顺序安装（沿用 market-install，参数与单个更新相同；
   进度框 label 带 i/N；单个失败不中断）→ 结束弹结果框「成功 N 个、失败 M 个」
   并列出失败原因（全部失败也如实显示），然后刷新列表。确认框取消时零安装调用。
   重入守卫：从点击起 _plUpdAllBusy 保持为真直到整个流程结束（含弹窗期间），
   try/finally 复位、抛异常也复位——连点只算一次；按钮点击即置灰换成「正在准备
   N 个插件的更新预览…」，取消／不能更新／完成（finally 里恢复，防重画失败时
   一直灰着）都恢复可点与原文案。 */
async function plUpdateAll(){
 const btn=document.getElementById('plupdall');
 if(window._plUpdAllBusy)return;
 window._plUpdAllBusy=true;
 const txt0=btn?btn.textContent:'';
 const btnSet=(dis,txt)=>{if(btn){btn.disabled=dis;btn.textContent=txt}};
 try{
  btnSet(true,'正在准备 '+((window._plUpdAll||[]).length)+' 个插件的更新预览…');
  const names=(window._plUpdAll||[]).slice();
  if(!names.length)return;
  const pvs=await Promise.all(names.map(n=>
   api('/api/plugins/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:n})})
    .then(v=>({name:n,pv:v})).catch(()=>({name:n,pv:null}))));
  const bad=[],todo=[];
  pvs.forEach(x=>{
   const pv=x.pv;
   if(!pv||pv.ok===false){bad.push({name:x.name,reason:(pv&&pv.error)||'请求失败'});return}
   if(pv.would_reject){bad.push({name:x.name,reason:pv.would_reject});return}
   todo.push(x)});
  let body='';
  if(bad.length)body+='<div class="k"><b>不能更新</b><ul style="margin:6px 0 0 18px">'+bad.map(b=>'<li style="margin:2px 0">'+esc(b.name)+'：'+esc(b.reason||'')+'</li>').join('')+'</ul></div>';
  todo.forEach(x=>{const pv=x.pv;
   body+='<div style="margin-top:10px;padding-top:8px;border-top:1px solid var(--line)"><div class="k"><b>'+esc(pv.title||x.name)+'</b>'+(pv.installed_version?' <span class="k">当前 v'+esc(pv.installed_version)+' → v'+esc(pv.version||'')+'</span>':'')+'</div>'+_plPermRows(pv)+'</div>'});
  body+='<div class="k" style="margin-top:12px">'+esc(_PL_PERM_BOUNDARY)+'</div><div class="k" style="margin-top:6px">'+esc(_PL_INSTALL_WARN)+'</div>';
  if(!todo.length){await dlgConfirm({title:'这些插件现在不能更新',body:body,okText:'知道了'});return}
  if(!await dlgConfirm({title:'更新 '+todo.length+' 个插件',body:body,okText:'继续更新',danger:true}))return;
  const total=todo.length;let good=0;const failed=[];
  for(let i=0;i<total;i++){
   const x=todo[i],pv=x.pv;
   const r=await runTask('正在更新 '+(i+1)+'/'+total+'：'+(pv.title||x.name),'/api/plugins/market-install',{name:x.name,preview_file:pv.preview_file});
   if(r&&r.ok!==false)good+=1;
   else failed.push({name:x.name,reason:(r&&r.error)||'请求失败'});
  }
  let rb='<div class="k">成功 '+good+' 个、失败 '+failed.length+' 个</div>';
  if(failed.length)rb+='<ul style="margin:6px 0 0 18px">'+failed.map(f=>'<li style="margin:2px 0">'+esc(f.name)+'：'+esc(f.reason||'')+'</li>').join('')+'</ul>';
  await dlgConfirm({title:'一键更新完成',body:rb,okText:'知道了'});
  load();
 }finally{
  window._plUpdAllBusy=false;
  btnSet(false,txt0);
 }
}
// 状态标（WP-17 B）：每个插件卡都显示一块，不再只显示启用中的。插件专属页的
// 权限块复用同一份。启用＋清单声明支持隔离：按 agent 报的六档显示（已隔离/
// 主进程运行/宿主未运行/加载失败/已停用：反复崩溃/未知），文案与 agent 侧
// sandbox_plugins() 的 state 对应——process＝这次加载没把它分进插件宿主，也如实
// 写「主进程运行」不写含糊话；启用＋清单没声明／总开关关：「主进程运行」（中性灰）
// 悬浮说明如实写原因；停用：「已停用」（中性灰），说明按清单写启用后跑在哪里；
// 状态接口取不到（psbOk 为假）：声明了的显示「未知」，其余照上面规则。
function psbBadgeHtml(p,psb,psbOk,masterOn){
 let st,title='',cls='';
 if(!p.enabled){st='已停用';title=p.sandbox?'启用后在插件宿主里运行（已声明支持隔离）':'启用后在主进程里运行'}
 else if(!masterOn){st='主进程运行';title='插件沙箱总开关已关闭：所有插件都在主进程里运行'}
 else if(!p.sandbox){st='主进程运行';title='这个插件的清单没有声明支持隔离，在主进程里运行'}
 else if(!psbOk){st='未知'}
 else{
  const row=(psb.plugins||[]).find(x=>x.name===p.name);
  const map={isolated:['已隔离','','b-ok'],process:['主进程运行','大脑组件这次加载时没有把它放进插件宿主，它在主进程里运行；改一次插件启停或重启大脑组件后会再试',''],host_down:['宿主未运行','','b-warn'],gave_up:['已停用：反复崩溃','','b-bad'],load_failed:['加载失败',row&&row.error||'','b-bad'],unknown:['未知','','b-warn']};
  const m=row?(map[row.state]||['未知','','b-warn']):['未知','','b-warn'];
  st=m[0];title=m[1];cls=m[2];
 }
 const inline=cls?'':' style="background:var(--tint);color:var(--dim)"';
 return '<span class="badge'+(cls?' '+cls:'')+'"'+inline+(title?' title="'+esc(title)+'"':'')+'>'+esc(st)+'</span>';
}
/* 这个插件要用的权限（WP-19）：宿主渲染在专属页顶部、永远在沙箱 iframe 外面；
   数据口径与安装确认框一致（受强制/仅告知/没写 permissions 的醒目提示＋如实
   边界句）。清单带来的文字（能力 id、说明、清单里有而宿主不认识的那些名字）
   全部过 esc，按纯文本显示。三类插件（自带 page.js／管理台内置页面／没有可
   配置项）与停用的插件都显示这块；停用时只读。状态标复用 psbBadgeHtml
  （数据来源见 plPage）。 */
function plPermCardHtml(p,psb,psbOk,masterOn){
 const pl=p.permissions||null;
 const en=(pl&&pl.enforced)||[],ad=(pl&&pl.advisory)||[],unk=(pl&&pl.unknown)||[];
 const cap=it=>'<span class="badge" style="background:var(--tint);color:var(--dim)" title="'+esc(it.desc||'')+'">'+esc(it.id)+'</span>';
 let h='<div class="card" id="plpermcard" style="margin-bottom:12px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>这个插件要用的权限</b>'+psbBadgeHtml(p,psb,psbOk,masterOn)+'</div>'
  +'<div style="margin-top:10px"><b>受强制（宿主按声明拦截）</b>：'+(en.length?en.map(cap).join(' '):'<span class="k">没有声明受强制的接口</span>')+'</div>'
  +'<div style="margin-top:10px"><b>仅告知（宿主不强制）</b>：'+(ad.length?ad.map(cap).join(' '):'<span class="k">没有声明仅告知的行为</span>')+'</div>';
 if(unk.length)h+='<div class="k" style="margin-top:8px;color:#b03030">清单里有宿主不认识的权限名：'+esc(unk.join('、'))+'</div>';
 if(pl&&pl.declared===false)h+='<div class="card" style="border-color:#f0c36d;background:#fffcf0;margin-top:8px"><div class="k"><b>这个插件没有声明权限：安装后它能使用全部插件接口。</b></div></div>';
 h+='<div class="k" style="margin-top:10px">'+esc(_PL_PERM_BOUNDARY)+'</div></div>';
 return h;
}
/* SBX-START 插件页面脚本沙箱（0.5.23 WP-06）——page.js 不再进宿主全局作用域，
   放进 sandbox="allow-scripts" 的 srcdoc iframe；宿主与它只走 postMessage 白名单
   通道，接口令牌永不下发。通道校验：iframe 是不透明源只能 postMessage(msg,"*")，
   宿主侧核对 event.source 就是那个 iframe 的 contentWindow，且消息带宿主创建
   iframe 时生成、写进桥接脚本的通道 id，两者都对才处理（防别的窗口伪造）。 */
var _sbFrames={},_sbSeq=0;
function _sbChNew(){_sbSeq+=1;return 'sb'+Date.now().toString(36)+'_'+_sbSeq+'_'+Math.random().toString(36).slice(2,8)}
// srcdoc 内嵌文本里禁出现闭合标签（<style>/<script> 块都会被它截断）
function _sbEmbed(t,tag){return String(t==null?'':t).replace(new RegExp('</('+tag+')','gi'),'<\\/$1')}
// 沙箱确认请求的 body 净化（宿主 _dlgBuild 用 innerHTML 拼 body/okText，绝不能让
// 沙箱把脚本注进宿主页面）：DOMParser 解析后遍历——script/style/iframe/img/a 等
// 整段删除；白名单标签剥掉全部属性保留；其余标签解包只留（已净化过的）子内容。
function _sbCleanBody(html){
 try{
  const doc=new DOMParser().parseFromString(String(html==null?'':html),'text/html');
  const nasty=/^(script|style|iframe|object|embed|img|svg|math|link|meta|base|video|audio|source|form|input|button|textarea|select|option|a)$/i;
  const safe=/^(br|b|strong|i|em|u|div|p|span|code|pre|ul|ol|li|table|thead|tbody|tr|td|th|h4|small)$/i;
  const walk=node=>{
   [...node.children].forEach(el=>{
    walk(el);
    if(nasty.test(el.tagName)){el.remove();return}
    if(safe.test(el.tagName)){[...el.attributes].forEach(a=>el.removeAttribute(a.name))}
    else{el.replaceWith(...el.childNodes)}
   });
  };
  walk(doc.body);
  return doc.body.innerHTML;
 }catch(e){return ''}
}
// okText 只取纯文本并转义（宿主同样经 innerHTML 拼）
function _sbCleanText(t){
 try{
  const doc=new DOMParser().parseFromString(String(t==null?'':t),'text/html');
  return esc(doc.body.textContent||'');
 }catch(e){return ''}
}
// 白名单：按「插件名 + 路径」放行（voice_reply 另放行语音端点前缀）。
// 匹配前先化简成浏览器实际会请求的路径：拒协议相对(//)、带协议/主机、反斜杠；
// .. 段（含 %2e%2e、..%2f 这类编码变体）按解码后的段逐一拒掉，防前缀绕过。
function _sbAllow(name,path){
 const raw=String(path||'');
 if(!raw||/[\s\r\n]/.test(raw))return false;
 if(raw.slice(0,2)==='//')return false;
 if(/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(raw))return false;
 if(raw.indexOf('\\')>=0)return false;
 let pn='';
 try{pn=new URL(raw,location.origin).pathname}catch(e){return false}
 const segs=pn.split('/').map(s=>{try{return decodeURIComponent(s)}catch(e){return '\u0000'}});
 if(segs.some(s=>s==='..'||s==='.'||s.indexOf('/')>=0||s.indexOf('\\')>=0))return false;
 if(pn==='/api/plugins/call'||pn==='/api/friend-names'||pn==='/api/pick-dir')return true;
 if(name==='voice_reply'&&pn.indexOf('/api/voice/')===0)return true;
 return false;
}
function _sbPost(ent,msg){try{ent.frame.contentWindow.postMessage(msg,'*')}catch(e){}}
function _sbOnMsg(ev){
 const d=ev.data;
 if(!d||typeof d!=='object'||typeof d.ch!=='string')return;
 const ent=_sbFrames[d.ch];
 if(!ent||ev.source!==ent.frame.contentWindow)return;
 if(d.__sb==='ready'){
  if(!ent.ready){ent.ready=true;if(ent.timer){clearTimeout(ent.timer);ent.timer=null}
   _sbPost(ent,{__sb:'init',ch:ent.ch,args:ent.args||[]})}
 }else if(d.__sb==='height'){ent.frame.style.height=Math.max(180,(parseInt(d.h,10)||0)+16)+'px'}
 else if(d.__sb==='api'){_sbHostApi(ent,d)}
 else if(d.__sb==='toast'){toast(d.msg,d.ok!==false)}
 else if(d.__sb==='confirm'){
  // 沙箱传来的 body/okText 先净化再交给宿主弹窗（_dlgBuild 用 innerHTML 拼），
  // title 宿主本就走 textContent 可原样；danger 只认严格 true
  const o=(d.opts&&typeof d.opts==='object')?d.opts:{};
  const clean={title:String(o.title==null?'':o.title),body:_sbCleanBody(o.body),
   okText:o.okText==null?undefined:_sbCleanText(o.okText),danger:o.danger===true};
  dlgConfirm(clean).then(v=>_sbPost(ent,{__sb:'confirm_resp',ch:ent.ch,id:d.id,v:v}))
   .catch(()=>_sbPost(ent,{__sb:'confirm_resp',ch:ent.ch,id:d.id,v:false}))}
 else if(d.__sb==='plPage'){if(d.target===ent.name)plPage(ent.name)}
 else if(d.__sb==='error'){
  if(d.fatal===false){
   // 页面已渲染出来之后的小异常：只记录（走 client-error）＋提示，不替换整页
   try{clErr('plugin_page_sandbox',String(d.detail||'').slice(0,500))}catch(e){}
   toast('插件页面脚本出了一点错，已记录',false)
  }else _sbFail(ent,d.detail)}
}
async function _sbHostApi(ent,d){
 const done=(err,res)=>_sbPost(ent,{__sb:'api_resp',ch:ent.ch,id:d.id,err:err,res:res});
 try{
  const path=String(d.path||'');
  if(!_sbAllow(ent.name,path)){done('该路径不在插件白名单：'+path);return}
  const o=(d.opts&&typeof d.opts==='object')?d.opts:{};
  const opts={method:o.method,headers:o.headers,body:o.body};
  if(path==='/api/plugins/call'){
   // 强制请求体里的插件名=当前 iframe 对应的插件（防调到别的插件的路由）
   let cn='';
   try{cn=String((JSON.parse(String(opts.body||'{}'))||{}).name||'')}catch(e){cn=''}
   if(cn!==ent.name){done('沙箱里只能调本插件（'+ent.name+'）的路由');return}
  }
  // 令牌只在宿主这一侧塞进请求头，桥接脚本的 opts 覆盖不了它
  opts.headers=Object.assign({},(opts.headers&&typeof opts.headers==='object')?opts.headers:{},{'X-UI-Token':UI_TOKEN});
  const r=await fetch(path,opts);
  done(null,await r.json());
 }catch(e){done(String(e&&e.message||e))}
}
function _sbFail(ent,detail){
 for(const k in _sbFrames){if(_sbFrames[k]===ent)delete _sbFrames[k]}
 if(ent.timer){clearTimeout(ent.timer);ent.timer=null}
 try{
  const f=ent.frame;
  const d=document.createElement('div');
  d.className='card';
  d.style.cssText='border-color:var(--err);margin-top:12px';
  d.innerHTML='<div class="k"><b>这个插件的页面脚本出错了</b>'+(detail?'<div class="k" style="margin-top:4px;opacity:.7">'+esc(String(detail).slice(0,300))+'</div>':'')+'</div>';
  if(f&&f.parentNode)f.replaceWith(d);
 }catch(e){}
 try{clErr('plugin_page_sandbox',String(detail||''))}catch(e){}
}
function _sbRender(p,pjText,data){
 const name=p.name,ch=_sbChNew();
 for(const k in _sbFrames){
  const old=_sbFrames[k];
  if(old.name===name||!document.contains(old.frame)){try{old.frame.remove()}catch(e){}delete _sbFrames[k]}
 }
 const f=document.createElement('iframe');
 f.setAttribute('sandbox','allow-scripts');
 f.style.cssText='width:100%;border:0;display:block;min-height:180px;background:transparent';
 f.srcdoc=_sbSrcdoc(p,ch,pjText,data);
 const ent={name:name,ch:ch,frame:f,ready:false,timer:null,args:[data,p]};
 _sbFrames[ch]=ent;
 ent.timer=setTimeout(function(){const e=_sbFrames[ch];if(e&&!e.ready)_sbFail(e,'页面脚本没有起来')},10000);
 const box=document.getElementById('plpage');
 if(box){
  box.innerHTML='';
  box.appendChild(f);
  const sh=plSettingsHtml(p);
  box.insertAdjacentHTML('beforeend',sh||'<div class="card">该插件没有可配置项</div>');
 }
}
function _sbSrcdoc(p,ch,pjText,data){
 const st=document.querySelector('style');
 const bridge=_SB_BRIDGE.split('__CH__').join(JSON.stringify(ch))
  .split('__NAME__').join(JSON.stringify(p.name))
  .split('__FN__').join(JSON.stringify(p.page.js||''));
 // 沙箱是不透明源：样式表不能靠链接加载，宿主页面 <style> 原文内联进去；
 // 依次：①样式文本 ②桥接脚本（含通道 id/插件名/入口函数名）③page.js 原文。
 // 初始化由宿主在收到桥接脚本的 ready 消息后 postMessage('init') 触发。
 // CSP：断掉沙箱脚本自己的网络出口（fetch/XHR/表单/外链），一切数据只走白名单通道
 return '<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">'
  +'<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'unsafe-inline\'; style-src \'unsafe-inline\'; img-src data: https:; connect-src \'none\'; form-action \'none\'; base-uri \'none\'">'
  +'<style>'
  +_sbEmbed(st?String(st.textContent):'','style')
  +'</style></head><body><div id="view"><div id="plpage"></div></div>'
  +'<scr'+'ipt>'+bridge+'</scr'+'ipt>'
  +'<scr'+'ipt>'+_sbEmbed(pjText,'script')+'</scr'+'ipt></body></html>';
}
function plSettingsHtml(p){
 if(!(p.settings&&p.settings.length))return '';
 const rowsS=(p.settings||[]).map(s=>{
  const v=p.values&&p.values[s.key]!==undefined?p.values[s.key]:s.default;
  if(s.type==='toggle')return '<div class="card" style="margin-top:10px"><label class="master"><input type="checkbox" '+(v?'checked':'')+' onchange="plSet(\''+esc(p.name)+'\',\''+esc(s.key)+'\',this.checked)"><span><b>'+esc(s.label||s.key)+'</b></span></label></div>';
  if(s.type==='number')return '<div class="card" style="margin-top:10px"><div class="k">'+esc(s.label||s.key)+'</div><div style="margin-top:6px"><input type="number" value="'+esc(String(v??''))+'" style="width:110px" onchange="plSet(\''+esc(p.name)+'\',\''+esc(s.key)+'\',parseInt(this.value)||0)"></div></div>';
  return '<div class="card" style="margin-top:10px"><div class="k">'+esc(s.label||s.key)+'</div><input value="'+esc(String(v??''))+'" style="width:100%;margin-top:6px" onchange="plSet(\''+esc(p.name)+'\',\''+esc(s.key)+'\',this.value)"></div>';
 }).join('');
 return '<div class="card" style="margin-top:12px"><div class="k" style="display:flex;gap:8px;align-items:center"><div class="k" style="font-weight:600">插件设置</div><span class="badge" style="background:var(--tint);color:var(--dim)">✓ 修改后自动保存，即时生效</span></div></div>'+rowsS;
}
// 桥接脚本（进 srcdoc；__CH__/__NAME__/__FN__ 由 _sbSrcdoc 替换）：
// 提供与宿主同名的 api/esc/toast/dlgConfirm/plPage/head 包装；
// 收到宿主 init 消息后按宿主调用约定执行入口函数（传 data 与 manifest，
// 返回 Promise 也支持），最后若定义了「入口函数名+Init」再调它。
var _SB_BRIDGE=[
'(function(){',
'var _CH=__CH__,_NM=__NAME__,_FN=__FN__,_sq=0,_pd={},_pc={},_done=false,_shown=false;',
'function _post(m){try{parent.postMessage(m,"*")}catch(e){}}',
'window.api=function(p,o){return new Promise(function(res,rej){var id=++_sq;_pd[id]={res:res,rej:rej};_post({__sb:"api",ch:_CH,id:id,path:p,opts:o||{}})})};',
'window.esc=function(s){return String(s==null?"":s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;").replace(/\\x27/g,"&#39;")};',
'window.head=function(sub){return "<h2>插件</h2>"+(sub?"<div class=\\"sub\\">"+sub+"</div>":"")};',
'window.toast=function(m,ok){_post({__sb:"toast",ch:_CH,msg:m,ok:ok!==false})};',
'window.dlgConfirm=function(o){return new Promise(function(res){var id=++_sq;_pc[id]=res;_post({__sb:"confirm",ch:_CH,id:id,opts:o||{}})})};',
'window.plPage=function(n){_post({__sb:"plPage",ch:_CH,target:String(n||"")})};',
'window.addEventListener("message",function(ev){if(ev.source!==parent)return;var d=ev.data;if(!d||typeof d!=="object"||d.ch!==_CH)return;',
' if(d.__sb==="api_resp"&&_pd[d.id]){var q=_pd[d.id];delete _pd[d.id];if(d.err)q.rej(new Error(String(d.err)));else q.res(d.res)}',
' else if(d.__sb==="confirm_resp"&&_pc[d.id]){var f=_pc[d.id];delete _pc[d.id];f(d.v)}',
' else if(d.__sb==="init"&&!_done){_done=true;_boot(d)}});',
'function _boot(d){',
' var fn=window[_FN],args=d.args||[],el=document.getElementById("plpage");',
' var rep=function(t){if(el)el.innerHTML="<div class=\\"card\\">"+window.esc(t)+"</div>"};',
' try{',
'  if(typeof fn!=="function"){rep("插件页缺少 "+_FN+"()");_post({__sb:"error",ch:_CH,detail:"缺少 "+_FN+"()"});return}',
'  var ret=fn.apply(null,args);',
'  if(ret&&typeof ret.then==="function"){if(el)el.innerHTML="<div class=\\"card\\">页面生成中…</div>";ret.then(function(h){if(el&&typeof h==="string"){el.innerHTML=h;_shown=true}_h()}).catch(function(){})}',
'  else if(typeof ret==="string"){if(el)el.innerHTML=ret;_shown=true;_h()}',
'  else{rep("插件页 "+_FN+"() 必须返回 HTML 字符串（不得自写界面容器）")}',
' }catch(e){_post({__sb:"error",ch:_CH,detail:String(e&&e.message||e)})}',
' if(typeof window[_FN+"Init"]==="function"){try{window[_FN+"Init"].apply(null,args)}catch(e){}}',
'}',
'function _h(){try{_post({__sb:"height",ch:_CH,h:document.documentElement.scrollHeight})}catch(e){}}',
'window.addEventListener("load",_h);',
'try{if(typeof ResizeObserver==="function"){new ResizeObserver(function(){_h()}).observe(document.body)}else{setTimeout(_h,200);setTimeout(_h,900)}}catch(e){}',
'window.addEventListener("error",function(ev){_post({__sb:"error",ch:_CH,fatal:!_shown,detail:(ev.message||"")+" @"+String((ev.filename||"")).split("/").pop()+":"+(ev.lineno||0)})});',
'_post({__sb:"ready",ch:_CH});',
'})();'
].join('\n');
if(!window._sbMsgBound){window._sbMsgBound=true;window.addEventListener('message',_sbOnMsg)}
/* SBX-END */
async function plPage(name){
 const r=await api('/api/plugins').catch(()=>({plugins:[]}));
 const p=(r.plugins||[]).find(x=>x.name===name);
 if(!p){toast('插件不存在',false);return}
 const sbOn=true;
 // 插件包自带页面脚本：随 zip 分发（版本变化重新拉取）——页面改版走插件更新通道
 // 停用的插件不拉它的 page.js（服务端 /api/plugins/pagejs 同样只对启用插件回内容）
 // 版本缓存 window['__pj_'+name] 与脚本文本缓存 window['__pjText_'+name] 都留在宿主；
 // 沙箱模式每次渲染都要拿文本重建 srcdoc，命中文本缓存就不再发请求
 const verChanged=(!window['__pj_'+name]||window['__pj_'+name]!==p.version);
 let pjText='';
 if(p.enabled&&p.page&&p.page_js&&(verChanged||(sbOn&&!window['__pjText_'+name]))){
  const pj=await api('/api/plugins/pagejs?name='+encodeURIComponent(name)).catch(()=>({ok:false}));
  if(pj&&pj.ok&&pj.js){
   pjText=pj.js;
   window['__pj_'+name]=p.version;
   window['__pjText_'+name]=pjText;
  }
 }else if(!verChanged&&window['__pjText_'+name]){pjText=window['__pjText_'+name]}
 let data={};
 if(p.page&&p.page.data){data=await api(p.page.data).catch(()=>({}))}
 // 页面函数只认两处（WP-17 A 分派按「页面脚本是谁的」）：
 //  · 沙箱开着：只有「没自带 page.js 且入口名在 _PL_BUILTIN_PAGES 白名单里」的
 //    插件才允许执行管理台内置页面函数（QQ/微信聊天记录导入两个插件；带 page.js
 //    的插件其函数属于它自己的脚本，沙箱开着时不进宿主作用域）；
 //  · 沙箱关（排查兼容性用）：照旧允许 window[p.page.js]。
 // 停用的插件照旧不执行页面函数；白名单以外的名字一律落下面的「缺少 X()」卡。
 const fn=(p.enabled&&p.page&&(sbOn?(!p.page_js&&_PL_BUILTIN_PAGES.indexOf(p.page.js)>=0):true))?window[p.page.js]:null;
 // 消耗徽标（可选）：详情页头部显示该插件自己的估算
 let costBadge='';
 if(p.enabled&&p.cost_route){
  const v=await api('/api/plugins/call',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({name:name,method:p.cost_route,args:{}})}).catch(()=>null);
  const pct=parseFloat((v&&v.pct)||0)||0;
  if(pct>0)costBadge=plCostBadge(pct);
 }
 // 这个插件要用的权限（WP-19）：状态标数据优先用列表渲染时存下的 _psbCache；
 // 深链进专属页没有缓存才自己拉（两个现有端点），拉不到按现有规则兜底显示
 let psbC=window._psbCache;
 // 缓存带写入时刻（at）：超过 _PSB_CACHE_TTL 秒当没有，照原路重取两个接口并
 // 重写缓存——不做「先渲染再后台换卡片」，那会把用户正勾选到一半的权限卡重置
 if(psbC&&Date.now()-(psbC.at||0)>_PSB_CACHE_TTL*1000)psbC=null;
 if(!psbC){
  const psb0=await api('/api/plugins/sandbox').catch(()=>null);
  const cfg0=await api('/api/app-config').catch(()=>null);
  psbC={psb:psb0,psbOk:!!(psb0&&psb0.ok),
   masterOn:psbMasterOn(cfg0?cfg0.plugin_sandbox_enabled:undefined),at:Date.now()};
  window._psbCache=psbC;
 }
 $('#view').innerHTML=head('插件 · '+esc(p.title||name)+'  '+costBadge)+'<div style="margin-top:10px"><button class="act ghost" onclick="goTab(\'plugins\')">← 返回插件列表</button></div>'+(p.enabled?'':'<div class="card" style="border-color:#f0c36d;background:#fffcf0;margin-top:10px">插件已停用：设置可以先改，启用后生效</div>')+plPermCardHtml(p,psbC.psb,psbC.psbOk,psbC.masterOn)+'<div id="plpage" style="margin-top:12px"></div>';
 // 沙箱模式（WP-17 A）：只给「插件自带的页面脚本」——page_js 为真且脚本文本取到
 // 了才进 srcdoc iframe；文本没取到的走下面的「缺少 X()」兜底卡，不再在沙箱里
 // 报「页面脚本出错了」；管理台内置页面函数的两个导入插件也不再进沙箱
 if(sbOn&&p.enabled&&p.page&&p.page_js&&pjText){_sbRender(p,pjText,data);return}
 // 专属页结构：①插件自带 page（登录等专属界面）②声明式 settings 卡（任何插件都有）
 // 插件页契约（硬规矩）：page 函数必须是同步纯函数——接收预取 data、返回 HTML
 // 字符串；禁止自写 #view（会冲掉宿主注入的「← 返回插件列表」按钮与页面头）。
 // 需要异步数据的走 manifest.page.data 让宿主预取；插入后的动态填充用 setTimeout。
 let inner='';
 if(typeof fn==='function'){
   let html=fn(data,p);
   if(html&&typeof html.then==='function'){
     html.then(h=>{const el=document.getElementById('plpage');if(el&&typeof h==='string')el.innerHTML=h}).catch(()=>{});
     inner+='<div class="card">页面生成中…</div>'
   }else if(typeof html==='string'){inner+=html}
   else{inner+='<div class="card">插件页 '+esc(p.page.js)+'() 必须返回 HTML 字符串（不得自写界面容器）</div>'}
 }
 else if(p.enabled&&p.page){inner+='<div class="card">插件设置页加载失败：缺少 '+esc(p.page.js)+'()</div>'}
 inner+=plSettingsHtml(p);
 document.getElementById('plpage').innerHTML=inner||'<div class="card">该插件没有可配置项</div>';
 if(typeof fn==='function'&&typeof window[p.page.js+'Init']==='function'){try{window[p.page.js+'Init'](data,p)}catch(e){}}
}
async function plInstall(){
 // 两步制（PP-1）：先让服务端开文件对话框并只解包读清单（不安装）→ 弹窗列权限
 // → 确认后再装选中的那份 zip（安装端点对权限名宿主不认识/类型不对仍会再拒一次）
 const pv=await api('/api/plugins/preview-zip',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({})}).catch(e=>({ok:false,error:'请求失败'}));
 if(pv.ok===false){toast(pv.error||'未选择文件',false);return}
 if(pv.would_reject){toast('不能安装：'+pv.would_reject,false);return}
 if(!await dlgConfirm({title:'从 zip 安装插件「'+(pv.title||pv.name)+'」',body:plPermBody(pv,false),okText:'继续安装',danger:true}))return;
 const r=await api('/api/plugins/install',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({zip:pv.zip})}).catch(e=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'安装失败',false);return}
 toast('已安装/更新「'+(r.title||r.name||'')+'」，请在列表中启用');load();
 // 安装返回的 warning 之前被静默丢弃（页面根本没有 plnote 元素）：toast + 插件页里的 plnote 元素双通道显示
 if(r.warning){toast(r.warning,false);const n=document.getElementById('plnote');if(n){n.textContent=r.warning;n.style.display='block'}}}
async function plUninstall(name){
 if(!await dlgConfirm({title:'卸载插件',body:'卸载「'+name+'」？其设置将一并删除（内置插件不可卸载，只能停用）。',okText:'卸载',danger:true}))return;
 const r=await saveKV('/api/plugins/uninstall',{name:name},'插件已卸载');
 if(r.ok!==false)load()}
function biliPageHtml(d,p){
 const uid=(d&&d.uid)||'';
 const items=(d&&d.brief&&d.brief.items)||[];
 const sh=(d&&d.share)||{};
 const ownerUid=(d&&d.owner_uid)||'';
 const brief=items.slice(-6).reverse().map(it=>'<div class="k" style="margin:3px 0">📺 '+esc(String(it.title||'').slice(0,44))+(it.feeling?'<span class="k">（'+esc(String(it.feeling).slice(0,40))+'）</span>':'')+'</div>').join('');
 const tg=(k,label,desc)=>'<div style="margin:6px 0"><label class="master" style="margin:0"><input type="checkbox" '+(sh[k]?'checked':'')+' onchange="biliShareSet(\''+k+'\',this.checked)"><span><b>'+label+'</b><div class="k" style="margin-top:2px">'+desc+'</div></span></label></div>';
 return '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">B 站账号 '+(uid?'<span class="badge b-ok">已登录 UID '+esc(String(uid))+'</span> <button class="act ghost danger" style="margin:0;padding:4px 12px;font-size:12px" onclick="biliLogout()">退出登录</button>':'<span class="badge" style="background:var(--tint);color:var(--dim)">未登录</span> <button class="act" style="margin:0" onclick="biliScan()">扫码登录 B 站</button>')+'</div>'+
  '<div class="k" style="margin-top:8px">用<b>机器人自己单独注册的 B 站账号</b>扫码（不要用你的大号）。Cookie 只存本机。</div>'+
  '<div style="display:flex;gap:8px;margin-top:10px;align-items:center"><button class="act" style="margin:0" onclick="biliRun()">现在刷一轮</button><span class="k">后台执行，结果看运行日志 AGENT_BILI_*</span></div></div>'+
 '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:4px">主动分享<span class="badge" style="background:var(--tint);color:var(--dim)">刷到真心觉得好的才发</span></div>'+
  tg('share_enabled','开启主动分享','总开关：关闭时下面全部渠道都不发（挑选与人设/记忆兴趣不受影响）')+
  '<div class="'+(sh.share_enabled?'':'dimmed')+'">'+
  '<div class="k" style="margin:10px 0 2px;font-weight:600">通过 B 站站内私信分享</div>'+
   tg('share_bili_owner','主动给主人分享','开启后按下面的 UID 发站内私信')+
    '<div class="'+(sh.share_bili_owner?'':'dimmed')+'" style="display:flex;gap:8px;margin:4px 0 8px;align-items:center"><input id="pbiliuid" value="'+esc(String(ownerUid))+'" placeholder="主人的 B 站 UID" style="width:170px" onchange="pbUidSave()"></div>'+
   tg('share_bili_others','主动给其他人分享','开启后按下面填的 UID 一起发（想清楚再开：对方会收到机器人的安利）')+
    '<div class="'+(sh.share_bili_others?'':'dimmed')+'" style="margin:4px 0 8px"><input id="pshbiliuids" value="'+esc(String(sh.bili_uids||''))+'" placeholder="其他 B 站 UID（中英文逗号、顿号、空格分隔均可）" style="width:100%" onchange="biliShareSave(\'share_bili_uids\',\'pshbiliuids\')"></div>'+
  '<div class="k" style="margin:10px 0 2px;font-weight:600">通过 QQ 私信分享</div>'+
   tg('share_qq_owner','主动给主人分享','开启后发 QQ 私信给主人（用设置里的主人 QQ 号，无需填写）')+
   tg('share_qq_others','主动给其他人分享','开启后按下面填的 QQ 号一起发')+
    '<div class="'+(sh.share_qq_others?'':'dimmed')+'" style="margin:4px 0 8px"><input id="pshqqu" value="'+esc(String(sh.qq_users||''))+'" placeholder="其他 QQ 号（中英文逗号、顿号、空格分隔均可）" style="width:100%" onchange="biliShareSave(\'share_qq_users\',\'pshqqu\')"></div>'+
  '<div class="k" style="margin:10px 0 2px;font-weight:600">主动分享到 QQ 群</div>'+
   tg('share_qq_group','主动发到群里','开启后按下面的群号发（发群请确认该群欢迎机器人闲聊）')+
    '<div class="'+(sh.share_qq_group?'':'dimmed')+'" style="display:flex;gap:8px;margin:4px 0 8px;align-items:center"><input id="pshqqg" value="'+esc(String(sh.qq_groups||''))+'" placeholder="群号（中英文逗号、顿号、空格分隔均可；留空=默认）" style="flex:1" onchange="biliShareSave(\'share_qq_groups\',\'pshqqg\')"><button class="act ghost" style="margin:0;flex:none" onclick="biliImportGroups()">从白名单群导入</button></div>'+
  '</div>'+
 '</div>'+
 (brief?'<div class="card"><div class="k">最近刷到的见闻（会自然出现在她的聊天里）</div>'+brief+'</div>':'');
}
async function biliShareSet(key,on){await plSet('bili_scroll',key,on);plPage('bili_scroll')}
async function biliShareSave(key,id){
 const v=document.getElementById(id).value.trim();
 if(v&&!v.split(/[,，]/).every(x=>/^\d{1,12}$/.test(x.trim()))){toast('只填数字，逗号分隔',false);load();return}
 await plSet('bili_scroll',key,v)}
async function biliImportGroups(){
 const g=await api('/api/groups').catch(()=>null);
 const ids=((g&&g.groups)||[]).map(String).filter(x=>/^\d+$/.test(x));
 if(!ids.length){toast('白名单里没有群',false);return}
 const el=document.getElementById('pshqqg');
 const cur=el.value.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
 const merged=[...cur];
 ids.forEach(x=>{if(!merged.includes(x))merged.push(x)});
 el.value=merged.join(',');
 await biliShareSave('share_qq_groups','pshqqg');
 toast('已并入白名单群，共 '+merged.length+' 个')}
async function pbUidSave(){
 const v=document.getElementById('pbiliuid').value.trim();
 if(v&&!/^\d{1,12}$/.test(v)){toast('UID 应为数字',false);return}
 const r=await saveKV('/api/app-config',{owner_bilibili_uid:v},'B 站 UID 已保存');
 if(r.ok!==false)toast('已保存')}
async function plToggle(name,on){
 const r=await saveKV('/api/plugins/toggle',{name:name,enabled:on},'插件已'+(on?'启用':'停用')+'（即时生效）');
 if(r.ok!==false)load()}
// 插件沙箱总开关（WP-16 D3）：保存进应用配置后由服务端顺手更新插件状态
// 文件的修改时间（agent 按修改时间热加载、重新分拨）；成功后重拉列表与
// 沙箱状态，状态标即时换挡。服务端没能通知到 agent 时回包里带
// plugin_sandbox_reload=false——那种情况它不会热加载，就不说「即时生效」
async function psbMaster(box){
 const on=!!(box&&box.checked);
 let r;
 try{
  r=await api('/api/app-config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({plugin_sandbox_enabled:on})});
 }catch(e){
  toast('保存失败：网络错误',false);if(box)box.checked=!on;return}
 if(r.ok===false){toast('保存失败: '+(r.error||''),false);if(box)box.checked=!on;return}
 toast(r.plugin_sandbox_reload===false
  ?'插件沙箱已'+(on?'开启':'关闭')+'，但没能通知大脑组件：下次插件启停或大脑组件重启后生效'
  :'插件沙箱已'+(on?'开启':'关闭')+'（即时生效）');
 load()}
async function plSet(name,key,value){
 try{
  const r=await api('/api/plugins/setting',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,key:key,value:value})});
  if(r.ok===false){toast('保存失败: '+(r.error||''),false);return}
  toast('✓ 已保存（即时生效）');
 }catch(e){toast('保存失败：网络错误',false)}}
// ---- 聊天记录导入与学习（QQ/微信共用页，source=qq|wx） ----
function chatImpPage(d,p){
 const src=d&&d.source||'qq', label=(d&&d.label)||'聊天', hint=(d&&d.hint)||'';
 const ss=(d&&d.sessions)||[];
 const pb=(d&&d.probe)||{};
 const rows=ss.map(s=>'<div class="card" style="margin-top:10px"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b>'+esc(s.name)+'</b><span class="badge" style="background:var(--tint);color:var(--dim)">'+s.count+' 条</span>'+(s.range&&s.range[0]?'<span class="k">'+esc(s.range[0])+' ~ '+esc(s.range[1])+'</span>':'')+'<span style="margin-left:auto;display:flex;gap:6px"><button class="act" style="margin:0;padding:4px 14px;font-size:12.5px" data-src="'+esc(src)+'" data-name="'+esc(s.name)+'" onclick="ciLearn(this.dataset.src,this.dataset.name)">✨ 学习成人设</button><button class="act ghost danger" style="margin:0;padding:4px 12px;font-size:12px" data-src="'+esc(src)+'" data-name="'+esc(s.name)+'" onclick="ciDelete(this.dataset.src,this.dataset.name)">删除</button></span></div>'+(s.senders&&s.senders.length?'<div class="k" style="margin-top:4px">说话人：'+esc(s.senders.join('、'))+'</div>':'')+'</div>').join('');
 const envRow=(ok,txt)=>'<div class="k" style="margin:3px 0">'+(ok?'✅ ':'⚠ ')+esc(txt)+'</div>';
 const dirsHtml=(pb.data_dirs||[]).map(x=>'<div class="k mono" style="font-size:12px;margin:3px 0">📂 '+esc(x.label)+'：'+esc(x.path)+'</div>').join('')||'<div class="k">未在常见位置找到聊天记录数据库（可能装在自定义目录）</div>';
 const isQQ=src==='qq';
 const cp=(id,txt)=>'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:11.5px" onclick="ciCopy(\''+id+'\')">复制</button><textarea id="'+id+'" style="position:absolute;left:-9999px;top:0">'+esc(txt)+'</textarea>';
 const wxReady=(pb.wx_skill_installed&&pb.wx_cli_cmd);
 const step2=isQQ
  ?((pb.qq_cli_available
    ?'<div style="margin-top:8px"><div class="k" style="margin-bottom:4px">方式 A（推荐）：本机已装 qq-cli，直接导出</div>'+(pb.python_ok===false?'<div class="k" style="color:var(--danger,#c00)">⚠ 未检测到系统 Python（打包版调用 qq-cli 需要）：python.org 安装 Python 3 后重试</div>':'')+'<div style="display:flex;gap:8px;align-items:center"><input id="ci-chat" placeholder="QQ号 / 昵称 / 群名（需先运行过一次 qq_cli.py init 提取密钥）" style="flex:1" onchange=""><button class="act" style="margin:0" onclick="ciQqCliExport()">导出并导入</button></div></div><div class="k" style="margin-top:6px">方式 B：自己用 qq-cli 导出 md/json 后点下面按钮导入</div>'
    :'<div class="k">本机未装 qq-cli 技能——可在 ZCode 里安装 skillhub 的 <b>xujianpeng/qq-cli</b>（装好后回本页即可一键导出），或自己用 qq-cli / 任意工具导出 md/json</div>')
   +'<div style="margin-top:8px"><button class="act ghost" style="margin:0" onclick="ciPick(\''+src+'\')">选择已导出的文件导入…</button></div>'
   +'<div class="k" style="margin-top:10px;border-top:1px solid var(--line);padding-top:8px"><b>方式 C（免导出工具，任何 QQ 版本可用）：</b>在 QQ 里长按选中想让我学的聊天记录 → 合并转发发给机器人，并在消息里说「导入」。<span class="k">例如私聊里发一条合并转发+文字「导入 和小明的聊天」——内容直接进下面的隔离库。每次转发有限条数，记录多可分几次转发（会话名相同会自动编号，学习时可分别点）。</span></div>')
  :(wxReady
    ?'<div style="margin-top:8px"><div class="k" style="margin-bottom:4px">方式 A（推荐）：本机 wechat-cli 已就绪，直接导出</div><div style="display:flex;gap:8px;align-items:center"><input id="ci-wxchat" placeholder="联系人备注/昵称 或 群名" style="flex:1" onchange=""><button class="act" style="margin:0" onclick="ciWxCliExport()">导出并导入</button></div></div><div class="k" style="margin-top:6px">首次使用需先提取密钥（微信登录状态下，终端跑一次技能 scripts/extract_keys.py）</div><div style="margin-top:8px"><button class="act ghost" style="margin:0" onclick="ciPick(\''+src+'\')">选择已导出的文件导入…</button></div>'
    :'<div style="margin-top:8px"><div class="k" style="margin-bottom:4px">装好下面两步即可解锁「一键导出」（当前：'+(pb.wx_skill_installed?'技能 ✅':'技能 ⚠ 未装')+' · '+(pb.wx_cli_cmd?'命令 ✅':'命令 ⚠ 未装')+'）</div>'
     +'<div class="k mono" style="font-size:12px;margin:4px 0;display:flex;gap:6px;align-items:center">① skillhub install wechat-cli --namespace user_514405d2 '+cp('ci-cmd1','skillhub install wechat-cli --namespace user_514405d2')+'</div>'
     +'<div class="k mono" style="font-size:12px;margin:4px 0;display:flex;gap:6px;align-items:center">② pip install git+https://github.com/jidechao/py-wechat-cli.git '+cp('ci-cmd2','pip install git+https://github.com/jidechao/py-wechat-cli.git')+'</div>'
     +'<div class="k" style="margin-top:6px">②装完后再登录微信提取一次密钥（技能 scripts/extract_keys.py）；两步都 ✅ 后回本页刷新。装不动也没关系：用任意工具导出 md/txt 后点下面按钮导入。</div>'
     +'<div style="margin-top:8px"><button class="act ghost" style="margin:0" onclick="ciPick(\''+src+'\')">选择已导出的文件导入…</button></div></div>');
 return '<div class="card"><div class="k"><b>① 环境检测</b></div>'
 +envRow(pb.client_running,label+' 客户端正在运行'+(pb.client_running?'':'（导出/读库前请先打开并登录'+label+'）'))
 +'<div class="k" style="margin-top:4px">本机聊天数据目录：</div>'+dirsHtml
 +(isQQ?envRow(pb.qq_cli_available,'qq-cli 技能'+(pb.qq_cli_available?'已安装（位于 ~/.zcode/skills/qq-cli）':'未安装'))
   +envRow(pb.python_ok!==false,'系统 Python（打包版调用技能导出用）'+(pb.python_ok===false?'未检测到（python.org 安装）':'可用'))
   +envRow(pb.qq_key_ready,'QQ 数据库密钥'+(pb.qq_key_ready?'已配置（若导出报解密失败请重新提取）':'未提取——首次导出前需跑一次 init'))
   +(pb.qq_key_ready?'':'<div class="k mono" style="font-size:12px;margin:4px 0;display:flex;gap:6px;align-items:center">'+esc(pb.qq_cli_init_cmd||'')+' '+cp('ci-cmdinit',pb.qq_cli_init_cmd||'')+'</div><div class="k" style="font-size:12px;margin:2px 0 6px">保持 QQ 登录状态运行，按提示在 QQ 搜索框输入任意词触发提取（密钥从你登录中的 QQ 进程提取）；数据目录不在默认位置时加 --db-dir 指到 nt_db 所在目录。命令可直接复制粘贴（已含你的用户名绝对路径，PowerShell/cmd 通用）</div>'):envRow(pb.wx_skill_installed,'wechat-cli 技能（skillhub user_514405d2）'+(pb.wx_skill_installed?'已安装':'未安装'))+envRow(!!pb.wx_cli_cmd,'wechat-cli 命令（py-wechat-cli）'+(pb.wx_cli_cmd?'可用：'+esc(pb.wx_cli_cmd):'未安装')))
 +'</div>'
 +'<div class="card"><div class="k"><b>② 导出聊天记录</b></div><div class="k" style="margin-top:6px">'+esc(hint)+'</div>'+step2+'</div>'
 +'<div class="card"><div class="k"><b>③ 隔离库中的会话</b>（导入后在这里，点「学习成人设」让机器人消化）</div>'+(ss.length?rows:'<div class="k" style="margin-top:6px">还没有导入任何会话。</div>')+'</div>'
 +'<div class="k" style="margin-top:6px">隔离库位置：<span class="mono">~/.zcode-qq-bot/chat_import/</span>（不进记忆、不进上下文，只是学习原料）</div>';
}
function qqChatImpPage(d,p){return chatImpPage(Object.assign({},d,{source:'qq',label:'QQ',hint:'见上方方式 A/B'}),p)}
function wxChatImpPage(d,p){return chatImpPage(Object.assign({},d,{source:'wx',label:'微信',hint:'就绪后可直接一键导出；未就绪按第②步两行命令装好后回本页'}),p)}
let _VM=null;
// 插件页契约：page 函数接收宿主预取的 data、返回 HTML 字符串；
// 不允许自写 #view（会把宿主注入的「← 返回插件列表」按钮冲掉）
// （旧的 voicePage 整页构建已删：vVoice/vVoiceCards 重构后成为死代码，
//  曾因其残留的 v-prov 重复 id 干扰批量修改）
function voiceBill(){const P=_VM.providers||{};const k=document.getElementById('v-prov').value;const el=document.getElementById('v-bill');el.textContent=P[k]?P[k].billing:''}
// 配置字段即改即存（该卡所有字段共用；Key/目录/端口/音色类填完失焦自动保存）
async function voiceFieldSave(extra,note){
 const v=Object.assign(voiceCollect(),extra||{});
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:v})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('保存失败：'+((r&&r.error)||''),false);return}
 if(r.config)_VM.config=r.config;
 toast(note||'已保存（即时生效）');
}
// 清除语音专属 Key（专属 Key 已不回显，空串=保持原值，清空必须显式提交 <键名>_clear）
async function voiceKeyClear(key){
 if(!await dlgConfirm({title:'清除专属 Key',body:'清除后这项改用主密钥（或该语音的默认方式），确定吗？',okText:'清除',danger:true}))return;
 const extra={};extra[key+'_clear']=1;
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:Object.assign(voiceCollect(),extra)})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('清除失败：'+((r&&r.error)||''),false);return}
 if(r.config)_VM.config=r.config;
 toast('已清除：这项不再单独保存 Key');
 voiceProvChange();  // 重渲染供应商区，占位提示回到「未配置」
}
function voiceProvChange(){
 voiceBill();
 const c=_VM.config||{};const k=document.getElementById('v-prov').value;
 const box=document.getElementById('v-provbox');
 if(k==='gsv'){
  box.innerHTML='<div class="k" style="margin-bottom:6px">音色管理在下方<b>「GPT-SoVITS 本地引擎」</b>卡的音色列表里（启用/试听/删除），此处不重复展示。</div>'}
 else if(k==='edge'){box.innerHTML='<div class="k" style="margin-bottom:4px">音色（微软公共接口，免费）</div><select id="v-ev" onchange="voiceFieldSave({edge_voice:this.value},\'Edge 音色已保存（即时生效）\')">'+edgeOptsHtml()+'</select>'}
 else if(k==='zhipu'){
  box.innerHTML='<div class="k" style="margin-bottom:4px">智谱 API Key（留空 = 复用模型管理里的智谱 Key）</div>'
  +'<input id="v-zkey" type="password" value="" placeholder="'+(c.zhipu_key_set?'已配置，留空保持不变':'未配置')+'" style="max-width:420px" onchange="voiceFieldSave({zhipu_key:this.value.trim()},\'智谱 Key 已保存（即时生效；留空=复用模型管理的智谱 Key）\')">'
  +'<div style="margin-top:6px"><button class="act ghost" style="margin:0;padding:3px 12px;font-size:12px" onclick="voiceKeyClear(\'zhipu_key\')">清除</button></div>'
  +'<input type="hidden" id="v-zv" value="'+esc(String(c.zhipu_voice||'tongtong'))+'">'
  +'<input type="hidden" id="v-zid" value="'+esc(String(c.zhipu_speaker_id||''))+'">'
  +'<div id="zv-list" style="margin-top:12px"></div>'
  +'<div style="margin-top:12px;border:1px dashed var(--line);border-radius:8px;padding:12px">'
  +'<div class="k" style="margin-bottom:8px"><b>克隆新音色</b><span class="k">（逐步引导 · 克隆与合成都按智谱计费）</span></div>'
  +'<div id="vc-step1">'
  +'<div class="k" style="margin-bottom:6px"><b>第 1 步 · 选择素材</b><span class="k">（支持 mp4/mov/mp3/m4a/wav；智谱限 3-30 秒、≤10MB，页面会自动截取转码）</span></div>'
  +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
  +'<input type="file" id="v-file" accept="audio/*,video/*" style="flex:1;min-width:180px" onchange="vcStep1Done()">'
  +'<label class="k">起始 <input id="v-start" type="number" min="0" step="1" value="0" style="width:58px"> 秒</label>'
  +'<label class="k">时长 <input id="v-dur" type="number" min="3" max="30" step="1" value="12" style="width:52px"> 秒</label></div>'
  +'<input id="v-sample" placeholder="可选：这段音频里说的话（填了克隆更像）" style="width:100%;margin-top:6px">'
  +'</div>'
  +'<div id="vc-step2" class="dimmed" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>第 2 步 · 开始克隆</b><span class="k">（上传样本到智谱并复刻音色，约 10-30 秒）</span></div>'
  +'<button class="act" style="margin:0" onclick="voiceClone()">开始克隆</button>'
  +'</div>'
  +'<div id="vc-prog" style="display:none;margin-top:10px">'
  +'<div style="display:flex;gap:8px;align-items:center"><div style="flex:1;height:4px;background:var(--tint);border-radius:2px;overflow:hidden"><div id="vc-bar" style="height:100%;width:0%;background:var(--btn);transition:width .4s"></div></div><span class="k" id="vc-pct" style="flex:none;min-width:36px;text-align:right">0%</span></div>'
  +'<div class="k" id="v-cmsg" style="margin-top:4px">准备中…</div></div>'
  +'<div id="vc-step3" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>第 3 步 · 试听效果</b><span class="k">（用新音色合成了一句，听听像不像）</span></div>'
  +'<div class="k" id="vc-step3msg">合成试听中…</div></div>'
  +'<div id="vc-step4" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
  +'<div class="k" style="margin-bottom:6px"><b>第 4 步 · 满意就命名保存</b></div>'
  +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
  +'<input id="v-vname" placeholder="音色名（如 爱音）" style="width:130px">'
  +'<button class="act" style="margin:0" onclick="zvCloneSave()">保存到音色列表</button>'
  +'<button class="act ghost danger" style="margin:0" onclick="zvCloneDiscard()">不满意，放弃重来</button></div></div></div>'}
 else if(k==='siliconflow'){box.innerHTML='<div style="display:grid;grid-template-columns:1.4fr 1fr 1fr;gap:10px">'
  +'<div><div class="k" style="margin-bottom:4px">硅基流动 API Key</div><input id="v-sfk" type="password" value="" placeholder="'+(c.sf_key_set?'已配置，留空保持不变':'未配置')+'" onchange="voiceFieldSave({sf_key:this.value.trim()},\'硅基流动 Key 已保存（即时生效）\')"><button class="act ghost" style="margin:6px 0 0;padding:3px 12px;font-size:12px" onclick="voiceKeyClear(\'sf_key\')">清除</button></div>'
  +'<div><div class="k" style="margin-bottom:4px">模型</div><select id="v-sfm" onchange="voiceFieldSave({sf_model:this.value},\'模型已保存（即时生效）\')">'+sfMOptsHtml()+'</select></div>'
  +'<div><div class="k" style="margin-bottom:4px">音色</div><select id="v-sfv" onchange="voiceFieldSave({sf_voice:this.value},\'音色已保存（即时生效）\')">'+sfVOptsHtml()+'</select></div></div>'}
 else{box.innerHTML='<div style="display:grid;grid-template-columns:1.6fr 1fr 1fr 1fr;gap:10px">'
  +'<div><div class="k" style="margin-bottom:4px">接口地址（https，含 /v1/）</div><input id="v-cb" value="'+esc(String(c.custom_base||''))+'" placeholder="https://api.openai.com/v1/" onchange="voiceFieldSave({custom_base:this.value.trim()},\'接口地址已保存（即时生效）\')"></div>'
  +'<div><div class="k" style="margin-bottom:4px">API Key</div><input id="v-ck" type="password" value="" placeholder="'+(c.custom_key_set?'已配置，留空保持不变':'未配置')+'" onchange="voiceFieldSave({custom_key:this.value.trim()},\'Key 已保存（即时生效）\')"><button class="act ghost" style="margin:6px 0 0;padding:3px 12px;font-size:12px" onclick="voiceKeyClear(\'custom_key\')">清除</button></div>'
  +'<div><div class="k" style="margin-bottom:4px">模型</div><input id="v-cm" value="'+esc(String(c.custom_model||'tts-1'))+'" onchange="voiceFieldSave({custom_model:this.value.trim()},\'模型已保存（即时生效）\')"></div>'
  +'<div><div class="k" style="margin-bottom:4px">音色</div><input id="v-cv" value="'+esc(String(c.custom_voice||'alloy'))+'" onchange="voiceFieldSave({custom_voice:this.value.trim()},\'音色已保存（即时生效）\')"></div></div>'}
 // 引擎卡折叠：只在 GPT-SoVITS 供应商下展开
 const gwrap=document.getElementById('gsv-card-wrap');
 if(gwrap)gwrap.style.display=(k==='gsv')?'':'none';
 const gteaser=document.getElementById('gsv-teaser-wrap');
 if(gteaser)gteaser.style.display=(k==='gsv')?'':'none';
 zvRender();
}
function edgeOptsHtml(){return(_VM.edge_voices||[]).map(v=>'<option value="'+esc(v[1])+'" '+(v[1]===((_VM.config||{}).edge_voice||'zh-CN-XiaoxiaoNeural')?'selected':'')+'>'+esc(v[0])+'</option>').join('')}
// 智谱音色列表（统一：预设 + 克隆都在一个列表；使用中高亮不消失）
function zvRender(){
 const box=document.getElementById('zv-list');
 if(!box)return;
 const c=_VM.config||{};
 const curSid=String(c.zhipu_speaker_id||'');
 const curPre=String(c.zhipu_voice||'tongtong');
 const useClone=!!curSid;
 const clones=c.zhipu_saved_voices||[];
 const rows=[];
 (_VM.zhipu_voices||[]).forEach(p=>{rows.push({name:p[0],tag:'预设',val:p[1],active:!useClone&&p[1]===curPre,clone:false})});
 clones.forEach(v=>{rows.push({name:v.name||'(未命名)',tag:'克隆',sid:String(v.speaker_id||''),active:useClone&&String(v.speaker_id)===curSid,clone:true})});
 box.innerHTML='<div class="k" style="margin-bottom:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:15px">音色列表</b>'
  +'<span class="badge" style="background:var(--tint);color:var(--dim)">预设 '+rows.filter(r=>!r.clone).length+' · 克隆 '+clones.length+'</span>'
  +'<span class="k">点「启用」给机器人用，使用中的音色会高亮标记</span></div>'
  +'<div style="display:grid;gap:6px">'+rows.map(r=>
   '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(r.active?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(r.active?'#f0faf0':'transparent')+'">'
   +'<b style="min-width:56px">'+esc(r.name)+'</b>'
   +'<span class="badge" style="'+(r.clone?'background:#fff4e0;color:#b25e09':'background:var(--tint);color:var(--dim)')+'">'+r.tag+'</span>'
   +(r.active?'<span class="badge" style="background:#1a7f37;color:#fff">✓ 使用中</span>':'')
   +(r.clone&&r.sid?'<span class="k mono" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:170px" title="'+esc(r.sid)+'">'+esc(r.sid.slice(0,16))+'…</span>':'')
   +'<span style="margin-left:auto;display:flex;gap:6px">'
   +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="zvPreview(\''+esc(r.clone?r.sid:'')+'\',\''+esc(r.clone?'':r.val)+'\')">试听</button>'
   +(r.active?'':'<button class="act" style="margin:0;padding:3px 12px;font-size:12px" onclick="zvUse(\''+esc(r.clone?r.sid:r.val)+'\','+(r.clone?'true':'false')+',\''+esc(r.name)+'\')">启用</button>')
   +(r.clone?'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="zvDel(\''+esc(r.sid)+'\',\''+esc(r.name)+'\')">移除</button>':'')
   +'</span></div>').join('')+'</div>'
  +'<div class="k" style="margin-top:6px">「移除」只删本地列表条目；平台侧音色在 bigmodel.cn 控制台管理。预设不删、随官方更新。</div>';
}
async function zvUse(id,isClone,name){
 const zv=document.getElementById('v-zv'),zid=document.getElementById('v-zid');
 if(isClone){if(zid)zid.value=id;}
 else{if(zv)zv.value=id;if(zid)zid.value='';}
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:Object.assign(voiceCollect(),{zhipu_voice:(zv?zv.value:((_VM.config||{}).zhipu_voice||'tongtong')),zhipu_speaker_id:(zid?zid.value:'')})})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('启用失败：'+((r&&r.error)||''),false);return}
 if(r.config)_VM.config=r.config;
 toast('已启用「'+name+'」——机器人语音现在用这个音色');
 zvRender();
}
async function zvPreview(sid,pval){
 toast('合成试听中…（按智谱计费）');
 const vv={provider:'zhipu'};
 if(sid)vv.zhipu_speaker_id=sid;else vv.zhipu_voice=pval;
 const r=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:vv,text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('试听失败：'+((r&&r.error)||''),false);return}
 const au=document.getElementById('v-audio');
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
}
async function zvDel(sid,name){
 if(!await dlgConfirm({title:'从列表移除「'+name+'」？',body:'仅删除本地列表条目，不影响智谱平台侧的音色。',danger:true,okText:'移除'}))return;
 await api('/api/voice/zvoice-del',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({speaker_id:sid})}).catch(()=>({}));
 if(_VM.config)_VM.config.zhipu_saved_voices=((_VM.config.zhipu_saved_voices)||[]).filter(v=>String(v.speaker_id)!==sid);
 toast('已移除「'+name+'」');
 zvRender();
}
function zzOptsHtml(){return(_VM.zhipu_voices||[]).map(v=>'<option value="'+esc(v[1])+'" '+(v[1]===((_VM.config||{}).zhipu_voice||'tongtong')?'selected':'')+'>'+esc(v[0])+'</option>').join('')}
function sfMOptsHtml(){return(_VM.sf_models||[]).map(v=>'<option value="'+esc(v[1])+'" '+(v[1]===((_VM.config||{}).sf_model||'FunAudioLLM/cosyvoice2-0.5B')?'selected':'')+'>'+esc(v[0])+'</option>').join('')}
function sfVOptsHtml(){return(_VM.sf_voices||[]).map(v=>'<option value="'+esc(v)+'" '+(v===((_VM.config||{}).sf_voice||'anna')?'selected':'')+'>'+esc(v)+'</option>').join('')}
function voiceCollect(){
 const k=document.getElementById('v-prov').value;
 const mode=(document.querySelector('input[name="vmode"]:checked')||{}).value||'keyword';
 const v={enabled:document.getElementById('v-on').checked,provider:k,mode,
  private_enabled:document.getElementById('v-priv').checked,
  group_enabled:document.getElementById('v-grp').checked,
  with_text:document.getElementById('v-wt').checked,
  keywords:document.getElementById('v-kw').value.split(/[、,，]/).map(x=>x.trim()).filter(Boolean),
  prob:(parseFloat(document.getElementById('v-prob').value)||0)/100};
 const g=id=>{const el=document.getElementById(id);return el?el.value:''};
 // 跨供应商字段：当前供应商的表单不存在时沿用已存配置——切到别家再
 // 「保存设置」不该把这家选好的音色/Key 清掉（曾把 edge/zhipu 音色抹回默认）
 const gv=(id,cfgKey,dft)=>{const el=document.getElementById(id);return el?el.value:String(((_VM.config||{})[cfgKey])??dft??'')};
 v.edge_voice=gv('v-ev','edge_voice','zh-CN-XiaoxiaoNeural');
 v.zhipu_voice=gv('v-zv','zhipu_voice','tongtong');
 v.zhipu_speaker_id=gv('v-zid','zhipu_speaker_id','');
 // 密钥不再回显（GET 只回 *_set 布尔）：输入框为空就交空串，服务端按
 // 「保持原值」处理——绝不把 *_set 布尔或占位符当密钥发回去
 v.zhipu_key=g('v-zkey');
 v.sf_key=g('v-sfk');
 v.sf_model=gv('v-sfm','sf_model','FunAudioLLM/cosyvoice2-0.5B');
 v.sf_voice=gv('v-sfv','sf_voice','anna');
 // custom_base 回填的是打码串（可能带账号密码的地址）：原样交回，
 // 服务端认出打码串=没改，保持原值
 v.custom_base=g('v-cb')||((_VM.config||{}).custom_base||'');
 v.custom_key=g('v-ck');
 v.custom_model=gv('v-cm','custom_model','tts-1');
 v.custom_voice=gv('v-cv','custom_voice','alloy');
 v.gsv_dir=gv('v-gdir','gsv_dir','');v.gsv_port=gv('v-gport','gsv_port','9880');
 v.gsv_voice_id=gv('v-gvid','gsv_voice_id','');   // v-gvid 已移除（音色管理归引擎卡），恒走回退
 v.gsv_batch_size=gv('v-gbatch','gsv_batch_size','1');
 v.gsv_speed=gv('v-gspeed','gsv_speed','1');
 v.gsv_split=gv('v-gsplit','gsv_split','cut0');
 v.gsv_keepalive=document.getElementById('v-gkeep')?document.getElementById('v-gkeep').checked:((_VM.config||{}).gsv_keepalive!==false);
 v.gsv_ref_wav=gv('v-gref','gsv_ref_wav','');v.gsv_prompt_text=gv('v-gptext','gsv_prompt_text','');v.gsv_prompt_lang=gv('v-gplang','gsv_prompt_lang','zh');
 return v}
async function voiceSave(){
 const r=await api('/api/voice/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:voiceCollect()})}).catch(()=>({ok:false,error:'请求失败'}));
 const el=document.getElementById('v-ok');
 if(r.ok===false){toast(r.error||'保存失败',false);if(el)el.textContent='保存失败：'+(r.error||'');return}
 _VM.config=r.config||voiceCollect();toast('语音设置已保存（即时生效）');if(el)el.textContent='已保存 ✓'}
async function voicePreview(){
 const msg=document.getElementById('v-pmsg');const au=document.getElementById('v-audio');
 msg.textContent='合成中…（免费供应商约 1-3 秒）';au.style.display='none';
 const r=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:voiceCollect(),text:document.getElementById('v-ptext').value})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){msg.textContent='试听失败：'+(r.error||'');return}
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
 msg.textContent='试听音频 '+((r.size||0)/1024).toFixed(0)+' KB（每次试听按该供应商计费规则计费）'}
// ---- 一键克隆：浏览器解码 → 截取 → 16k 单声道 WAV → 上传智谱 ----
function vcB64(u8){let s='';const CH=0x8000;for(let i=0;i<u8.length;i+=CH){s+=String.fromCharCode.apply(null,u8.subarray(i,i+CH))}return btoa(s)}
function vcWav(ab,start,dur){
 const sr=16000;
 return new Promise((res,rej)=>{
  let off;try{off=new OfflineAudioContext(1,Math.max(1,Math.ceil(dur*sr)),sr)}catch(e){rej(e);return}
  const src=off.createBufferSource();src.buffer=ab;src.connect(off.destination);
  try{src.start(0,Math.max(0,start),dur)}catch(e){rej(e);return}
  off.startRendering().then(rendered=>{
   const f=rendered.getChannelData(0);const buf=new ArrayBuffer(44+f.length*2);const dv=new DataView(buf);
   const ws=(o,s)=>{for(let i=0;i<s.length;i++)dv.setUint8(o+i,s.charCodeAt(i))};
   ws(0,'RIFF');dv.setUint32(4,36+f.length*2,true);ws(8,'WAVE');ws(12,'fmt ');
   dv.setUint32(16,16,true);dv.setUint16(20,1,true);dv.setUint16(22,1,true);
   dv.setUint32(24,sr,true);dv.setUint32(28,sr*2,true);dv.setUint16(32,2,true);dv.setUint16(34,16,true);
   ws(36,'data');dv.setUint32(40,f.length*2,true);
   let o=44;for(let i=0;i<f.length;i++){const v=Math.max(-1,Math.min(1,f[i]));dv.setInt16(o,v<0?v*0x8000:v*0x7FFF,true);o+=2}
   res(new Uint8Array(buf));
  }).catch(rej);
 })}
let __ZVSID=null;   // 刚克隆成功、待命名保存的智谱音色 speaker_id
// ---- 引导式克隆向导（智谱）----
function vcStep1Done(){
 const f=(document.getElementById('v-file').files||[])[0];
 const s2=document.getElementById('vc-step2');
 if(s2){s2.style.display=f?'block':'none';s2.classList.toggle('dimmed',!f)}
}
let _vcProgTimer=null;
function vcProgStart(){          // 进度条：阶段推进 + 区间内缓慢爬升
 const box=document.getElementById('vc-prog');if(!box)return;
 box.style.display='block';
 const bar=document.getElementById('vc-bar'),pct=document.getElementById('vc-pct');
 if(!bar||!pct)return;
 bar.style.width='0%';pct.textContent='0%';
 if(_vcProgTimer)clearInterval(_vcProgTimer);
 let cur=0,target=10;
 _vcProgTimer=setInterval(()=>{
  if(cur<target)cur=Math.min(target,cur+Math.random()*3);
  bar.style.width=cur.toFixed(0)+'%';pct.textContent=cur.toFixed(0)+'%';
 },400);
}
function vcProgStage(target,label){  // 切阶段：设新目标上限+文案
 const bar=document.getElementById('vc-bar'),pct=document.getElementById('vc-pct'),msg=document.getElementById('v-cmsg');
 if(bar)bar.dataset.target=target;
 if(msg&&label)msg.textContent=label;
 vcProgTarget=target;
}
let vcProgTarget=10;
function vcProgDone(ok){        // 收尾：成功到 100%，失败变红
 if(_vcProgTimer){clearInterval(_vcProgTimer);_vcProgTimer=null}
 const bar=document.getElementById('vc-bar'),pct=document.getElementById('vc-pct');
 if(bar&&pct){
  if(ok===true){bar.style.width='100%';pct.textContent='100%'}
  else if(ok===false){bar.style.background='var(--err)'}
 }
}
async function voiceClone(){
 const msg=document.getElementById('v-cmsg');
 const f=(document.getElementById('v-file').files||[])[0];
 if(!f){msg.textContent='先在第 1 步选择一个音频或视频文件';return}
 if(f.size>120*1024*1024){msg.textContent='文件太大（超过 120MB），请先剪出 10-30 秒再上传';return}
 const start=Math.max(0,parseFloat(document.getElementById('v-start').value)||0);
 const dur=Math.min(30,Math.max(3,parseFloat(document.getElementById('v-dur').value)||12));
 vcProgStart();
 vcProgStage(15,'解码音频中…（长视频需要几秒）');
 let wav;
 try{
  const buf=await f.arrayBuffer();
  const Ctx=window.AudioContext||window.webkitAudioContext;
  const ac=new Ctx();
  const ab=await ac.decodeAudioData(buf);
  if(ac.close)ac.close();
  if(!ab||!ab.duration){vcProgDone(false);msg.textContent='解码失败：浏览器读不出这段音频';return}
  if(ab.duration<start+1){vcProgDone(false);msg.textContent='起始位置超出音频时长（该文件约 '+Math.round(ab.duration)+' 秒）';return}
  vcProgStage(25,'截取 '+dur+' 秒并转 WAV…');
  wav=await vcWav(ab,start,dur);
 }catch(e){vcProgDone(false);msg.textContent='音频解码失败：'+((e&&e.message)||e)+'。换 mp3/wav/m4a 试试，或先用工具剪一段。';return}
 vcProgStage(70,'上传样本并克隆中…（约 10-30 秒，按智谱计费）');
 const r=await api('/api/voice/clone',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:voiceCollect(),audio:vcB64(wav),sample_text:document.getElementById('v-sample').value,preview_text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){
  vcProgDone(false);
  const e=String((r&&r.error)||'未知错误');
  if(e.indexOf('1113')>=0||e.indexOf('余额')>=0){
   msg.textContent='克隆失败：所有已配置的智谱 Key 都没有克隆额度（1113 余额不足）。可到 bigmodel.cn 充值后重试，或改用 GPT-SoVITS 本地引擎克隆（完全免费）——引擎卡就在本页下方。';return}
  if(e.indexOf('1234')>=0||e.indexOf('网络错误')>=0||e.indexOf('HTTP 5')>=0){
   msg.textContent='克隆失败：平台处理这段样本时出错（多为样本本身或平台抖动）。已自动换 Key 重试过——请换一段 3-30 秒的清晰人声（单一说话人、无背景音乐）再试；仍失败可稍后再试，或先用本地引擎克隆。';return}
  msg.textContent='克隆失败：'+e;return}
 __ZVSID=r.voice_id;
 vcProgDone(true);
 const s3=document.getElementById('vc-step3');
 if(s3){s3.style.display='block'}
 const s3m=document.getElementById('vc-step3msg');
 if(s3m)s3m.textContent='✓ 克隆成功，正在用新音色合成试听…';
 const pr=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:{provider:'zhipu',zhipu_speaker_id:__ZVSID},text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false}));
 const s4=document.getElementById('vc-step4');
 if(pr&&pr.ok!==false){
  const au=document.getElementById('v-audio');
  au.src=pr.audio;au.style.display='block';au.play().catch(()=>{});
  if(s3m)s3m.textContent='✓ 试听播放中（上方播放器可反复听）。满意就进入第 4 步；不满意可回第 1 步调整片段重来（会再次计费）。';
  if(s4){s4.style.display='block'}
  const ne=document.getElementById('v-vname');if(ne)ne.focus();
 }else{
  if(s3m)s3m.textContent='✓ 克隆完成（试听失败：'+((pr&&pr.error)||'网络问题')+'）。可稍后在音色列表里试听。';
  if(s4){s4.style.display='block'}
 }
}
async function zvCloneDiscard(){
 __ZVSID=null;
 ['vc-step2','vc-step3','vc-step4','vc-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 const s2=document.getElementById('vc-step2');
 const au=document.getElementById('v-audio');if(au){try{au.pause()}catch(e){}au.style.display='none';au.removeAttribute('src')}
 const f=document.getElementById('v-file');if(f)f.value='';
 const n=document.getElementById('v-vname');if(n)n.value='';
 if(s2){s2.classList.add('dimmed')}
 vcStep1Done();
 const msg=document.getElementById('v-cmsg');if(msg)msg.textContent='';
 toast('已放弃本次克隆（不保存）。重新选素材即可再来（会再次计费）');
}
async function zvCloneSave(){
 const msg=document.getElementById('v-cmsg');
 const name=(document.getElementById('v-vname').value||'').trim();
 if(!__ZVSID){toast('先完成第 2 步克隆，成功后再保存',false);return}
 if(!name){toast('先填音色名再保存',false);return}
 const r=await api('/api/voice/zvoice-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,speaker_id:__ZVSID})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){msg.textContent='保存失败：'+((r&&r.error)||'');return}
 __ZVSID=null;
 ['vc-step2','vc-step3','vc-step4','vc-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 const m=await api('/api/voice/meta').catch(()=>null);
 if(m&&m.ok!==false&&m.config)_VM.config=m.config;
 if(msg)msg.textContent='';
 toast('✓ 已保存「'+name+'」到音色列表，在列表里「启用」即可给机器人用');
 zvRender();
}
// ---------------- 语音消息页（0.5.0 内置；原语音回复插件功能整体搬迁至此） ----------------
let _VM2=null;
function vGsvCardTeaser(){
 // 未安装：不显示大卡，只留一行可展开入口（含环境检测）
 return '<div class="card" style="border-style:dashed"><div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'
  +'<b>GPT-SoVITS 本地引擎</b><span class="badge" style="background:var(--tint);color:var(--dim)">可选 · 完全免费 · 需 NVIDIA 显卡</span>'
  +'<button class="act ghost" style="margin:0;margin-left:auto" onclick="gsvExpandSetup(this)">了解如何安装</button></div>'
  +'<div id="gsv-setup" style="display:none;margin-top:10px"><div class="k" id="gsv-env">环境检测中…</div>'
  +'<div id="gsv-steps" style="display:none">'
  +'<div class="k" style="margin-top:8px">① <b>下载整合包</b>（约 6.4GB）：<a href="https://hf-mirror.com/lj1995/GPT-SoVITS-windows-package/resolve/main/GPT-SoVITS-v3lora-20250228.7z?download=true" target="_blank">国内镜像直链</a> 或 <a href="https://www.yuque.com/baicaigongchang1145haoyuangong/ib3g1e/dkxgpiy9zb96hob4#KTvnO" target="_blank">官方网盘列表</a></div>'
  +'<div class="k" style="margin-top:6px">② 用 <a href="https://www.7-zip.org" target="_blank">7-Zip</a> 解压到 <b class="mono">E:\\GPTSoVITS\\</b>（放其他盘也行，装好后可在引擎卡里填目录）</div>'
  +'<div class="k" style="margin-top:6px">③ 解压完刷新本页——引擎卡会自动出现，点「启动引擎」即可（首次加载约 1 分钟）。</div>'
  +'<div class="k" style="margin-top:6px">合成完全免费（本机 GPU 推理）；没有 NVIDIA 显卡建议用云端的智谱 GLM-TTS。</div></div></div></div>';
}
 async function gsvExpandSetup(btn){
 btn&&(btn.disabled=true);
 const box=document.getElementById('gsv-setup');box&&(box.style.display='block');
 const env=document.getElementById('gsv-env');
 try{
  const r=await api('/api/voice/gsv/env',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
  if(r&&r.ok){
   env.innerHTML=r.has_nvidia
    ?('✓ 检测到 '+esc(r.gpu)+'（显存 '+(r.vram_mb||0)+'MB）'+(r.ok?' —— 可以安装。':' —— 显存偏小，可用但偶尔会回退。'))
    :('⚠ '+esc((r.notes&&r.notes[0])||'未检测到 NVIDIA 显卡。'));
  }else{env.textContent='环境检测失败（不影响手动安装尝试）';}
 }catch(e){env.textContent='环境检测失败（不影响手动安装尝试）';}
 const st=document.getElementById('gsv-steps');st&&(st.style.display='block');
 btn&&btn.parentElement&&btn.remove();
}
// 引擎自启动加载期徽标轮询：8s 探一次 meta，就绪即变「运行中」并 toast
// （只改徽标不动表单——整页重渲染会丢用户正在填的输入）
let _gsvPollTimer=null,_gsvPollT0=0;
function gsvBadgePoll(m){
 if(_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}
 const g=(m&&m.gsv)||{},c=(m&&m.config)||{};
 if(g.running||!c.gsv_autostart||!g.dir_ok)return;
 _gsvPollT0=Date.now();
 _gsvPollTimer=setInterval(async()=>{
  const r=await api('/api/voice/meta').catch(()=>null);
  const gg=(r&&r.gsv)||{};
  const el=document.getElementById('gsv-badge');
  if(!el){if(_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}return}
  if(gg.running){
   if(_gsvPollTimer){clearInterval(_gsvPollTimer);_gsvPollTimer=null}
   el.style.background='#e6f7e6';el.style.color='#1a7f37';
   el.textContent='● 运行中（端口 '+gg.port+'）';
   toast('✓ 语音引擎已就绪（本地合成可用）');
  }else{
   const secs=Math.round((Date.now()-_gsvPollT0)/1000);
   el.textContent='◐ 启动中…（模型加载约 40-90 秒，已等 '+secs+' 秒）';
  }
 },8000);
}
function vGsvCardInstalled(m,g){
 const c=m.config||{};
 // 自启动开启但端口未就绪 = 大概率正在加载（模型加载 40-90 秒）——
 // 此前这段窗口显示「已安装 · 未启动」，用户以为自启没生效（实测误解）
 const badge=g.running?'<span class="badge" id="gsv-badge" style="background:#e6f7e6;color:#1a7f37">● 运行中（端口 '+g.port+'）</span>'
  :(c.gsv_autostart?'<span class="badge" id="gsv-badge" style="background:#fff7e0;color:#8a6100">◐ 启动中…（模型加载约 40-90 秒，本页会自动刷新状态）</span>'
  :'<span class="badge" id="gsv-badge" style="background:var(--tint);color:var(--dim)">已安装 · 未启动</span>');
 return '<div class="card" id="gsv-card"><div class="k" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px"><b>GPT-SoVITS 本地引擎</b>'+badge
  +'<span style="margin-left:auto;display:flex;gap:8px">'
  +(g.running?'<button class="act ghost" style="margin:0" onclick="gsvStop()">停止引擎</button>':'<button class="act" style="margin:0" onclick="gsvStart()">启动引擎</button>')
  +'<button class="act ghost" style="margin:0" onclick="vVoice()">刷新状态</button></span></div>'
  +'<div class="k">整合包：'+esc(g.dir)+'</div>'
  +'<div class="k" style="margin-top:6px">引擎没开时合成会自动回退其他来源（不丢回复）。'
  +'<label style="margin-left:8px"><input type="checkbox" id="v-gauto" '+(c.gsv_autostart?'checked':'')+' onchange="gsvAutoSet(this.checked)"> 随应用自动启动引擎</label>'
  +(c.gsv_autostart?'<span class="k">（已开启）</span>':'')+'</div>'
  +'<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;margin-top:10px">'
  +'<div><div class="k" style="margin-bottom:4px">参考语言（参考音频说的语言）</div><select id="v-gplang" onchange="voiceFieldSave({gsv_prompt_lang:this.value},\'参考语言已保存（即时生效）\')">'
  +'<option value="zh"'+((c.gsv_prompt_lang||'zh')==='zh'?' selected':'')+'>中文</option>'
  +'<option value="ja"'+((c.gsv_prompt_lang)==='ja'?' selected':'')+'>日文</option>'
  +'<option value="en"'+((c.gsv_prompt_lang)==='en'?' selected':'')+'>英文</option></select></div>'
  +'<div><div class="k" style="margin-bottom:4px">整合包目录（默认自动探测 E:\\GPTSoVITS）</div><input id="v-gdir" value="'+esc(String(c.gsv_dir||''))+'" placeholder="留空自动探测" onchange="voiceFieldSave({gsv_dir:this.value.trim()},\'整合包目录已保存\')"></div>'
  +'<div><div class="k" style="margin-bottom:4px">端口</div><input id="v-gport" value="'+esc(String(c.gsv_port||'9880'))+'" onchange="voiceFieldSave({gsv_port:this.value.trim()},\'端口已保存（重启引擎后生效）\')"></div></div>'
  +'<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--line)"><div class="k" style="margin-bottom:4px"><b>合成优化</b>（性能与听感微调；普通用户保持默认即可）<span class="badge" style="background:#fff4e0;color:#b25e09;margin-left:8px">实测稳态 1.3-1.5s/条</span></div>'
  +'<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;margin-top:6px">'
  +'<div><div class="k" style="margin-bottom:4px">合成批次 <input type="number" id="v-gbatch" min="1" max="16" value="'+esc(String(c.gsv_batch_size||1))+'" style="width:56px" onchange="voiceFieldSave({gsv_batch_size:Math.max(1,Math.min(16,parseInt(this.value)||1))},\'合成批次已保存\')"><span class="k">（1-16；长句切分后并行合成，调大更快、更吃显存，4060 建议 2-4）</span></div></div>'
  +'<div><div class="k" style="margin-bottom:4px">语速 <input type="number" id="v-gspeed" min="0.5" max="2.5" step="0.05" value="'+esc(String(c.gsv_speed||1))+'" style="width:60px" onchange="voiceFieldSave({gsv_speed:Math.max(0.5,Math.min(2.5,parseFloat(this.value)||1))},\'语速已保存（即时生效）\')"><span class="k">（0.5-2.5，1=正常）</span></div></div>'
  +'<div><div class="k" style="margin-bottom:4px">长文切分 <select id="v-gsplit" onchange="voiceFieldSave({gsv_split:this.value},\'切分方式已保存\')">'
  +'<option value="cut0"'+((c.gsv_split||'cut0')==='cut0'?' selected':'')+'>不切分（短句最快）</option>'
  +'<option value="cut5"'+((c.gsv_split)==='cut5'?' selected':'')+'>按标点切（长文更稳）</option>'
  +'<option value="cut4"'+((c.gsv_split)==='cut4'?' selected':'')+'>中英符号切</option></select></div></div>'
  +'</div>'
  +'<label class="master" style="display:flex;gap:8px;align-items:flex-start;margin-top:10px"><input type="checkbox" id="v-gkeep" style="flex:none;margin-top:2px" '+(c.gsv_keepalive!==false?'checked':'')+' onchange="voiceFieldSave({gsv_keepalive:this.checked?1:0},\'防冷启动保活已\'+(this.checked?\'开启\':\'关闭\')+\'（即时生效）\')"> <span><b>防冷启动保活（推荐开启）</b><div class="k" style="margin-top:3px">引擎空闲超过 5 分钟，批处理/CUDA 缓存会被系统回收——下次合成第一条会慢 3 秒+。开启后每 5 分钟自动用一句超短文本热身（无声卡占用、显存代价数百 MB），让你每次发语音都吃到 1.3-1.5s 的稳态速度</div></span></label></div>'
 +'<div style="margin-top:10px;border:1px dashed var(--line);border-radius:8px;padding:12px">'
 +'<div class="k" style="margin-bottom:8px"><b>克隆新音色</b><span class="k">（逐步引导 · 完全免费）</span></div>'
 +'<div id="gw-step1">'
 +'<div class="k" style="margin-bottom:6px"><b>第 1 步 · 选择素材</b><span class="k">（参考音频限 3-10 秒——引擎硬限制，取一小段最代表音色的即可；样本语言要与参考语言一致）</span></div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<input type="file" id="v-gfile" accept="audio/*,video/*" style="flex:1;min-width:180px" onchange="gwStep1Done()">'
 +'<label class="k">起始 <input id="v-gstart" type="number" min="0" step="1" value="0" style="width:58px"> 秒</label>'
 +'<label class="k">时长 <input id="v-gdur" type="number" min="3" max="10" step="1" value="8" style="width:52px"> 秒</label></div>'
 +'<input id="v-gptext" placeholder="强烈建议填：这段音频里说的话（语言要与上方参考语言一致）" style="width:100%;margin-top:6px">'
 +'</div>'
 +'<div id="gw-step2" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
 +'<div class="k" style="margin-bottom:6px"><b>第 2 步 · 开始克隆</b><span class="k">（本地截取转码+合成试听，引擎约几秒）</span></div>'
 +'<button class="act" style="margin:0" onclick="gsvVoiceTry()">开始克隆</button>'
 +'<button class="act ghost danger" style="margin:0" onclick="gsvVoiceReset()">重来</button></div>'
 +'<div id="gw-prog" style="display:none;margin-top:10px">'
 +'<div style="display:flex;gap:8px;align-items:center"><div style="flex:1;height:4px;background:var(--tint);border-radius:2px;overflow:hidden"><div id="gw-bar" style="height:100%;width:0%;background:var(--btn);transition:width .4s"></div></div><span class="k" id="gw-pct" style="flex:none;min-width:36px;text-align:right">0%</span></div>'
 +'<div class="k" id="v-gmsg" style="margin-top:4px">准备中…</div></div>'
 +'<div id="gw-step4" style="display:none;margin-top:10px;padding-top:10px;border-top:1px solid var(--line)">'
 +'<div class="k" style="margin-bottom:6px"><b>第 3 步 · 满意就命名保存</b><span class="k">（试听在上方播放器，可反复听；不满意点「重来」调整片段）</span></div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<input id="v-gname" placeholder="音色名（如 安和昴）" style="flex:1;min-width:150px">'
 +'<button class="act" style="margin:0" onclick="gsvVoiceSave()">保存到音色列表</button></div></div></div>'
 +'<div style="margin-top:10px"><div class="card" style="border:1px solid var(--border);padding:10px">'
 +'<div class="k" style="margin-bottom:4px;display:flex;gap:8px;align-items:center;flex-wrap:wrap"><b style="font-size:15px">微调模型</b><span style="margin-left:auto"><button class="act ghost" style="margin:0" onclick="ftImportPick()">＋ 导入微调模型</button></span></div>'
 +'<div class="k" style="margin-bottom:8px">社区训练好的完整声音模型（.ckpt+.pth）——音色和说话习惯都来自大量素材训练，<b>还原度最高</b>；适合长期使用的固定音色。同一时刻只能加载一个，切换需重启引擎；生效期间克隆音色自动挂起，回退预设后恢复。</div>'
 +'<div id="gsv-ftlist">加载中…</div>'
 +'<div id="ft-prog" style="display:none;margin-top:8px">'
 +'<div style="display:flex;gap:8px;align-items:center"><div style="flex:1;height:4px;background:var(--tint);border-radius:2px;overflow:hidden"><div id="ft-bar" style="height:100%;width:0%;background:var(--btn);transition:width .4s"></div></div><span class="k" id="ft-pct" style="flex:none;min-width:36px;text-align:right">0%</span></div>'
 +'<div class="k" id="ft-progmsg" style="margin-top:4px">准备中…</div></div>'
 +'<div id="gsv-ftimport" style="display:none;margin-top:8px;padding-top:8px;border-top:1px dashed var(--line)">'
 +'<div class="k" style="margin-bottom:6px"><b>导入微调模型</b>（选包含 .ckpt + .pth 的文件夹——社区训练包原样即可；有 wav 参考音频会自动带上一条）</div>'
 +'<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">'
 +'<input id="ft-src" placeholder="模型文件夹路径（点右侧浏览选择）" style="flex:1;min-width:220px" readonly>'
 +'<button class="act ghost" style="margin:0" onclick="ftPickDir()">浏览…</button>'
 +'<input id="ft-name" placeholder="音色名（如 安和昴V2.5）" style="width:150px">'
 +'<button class="act" style="margin:0" onclick="ftImportGo()">导入</button>'
 +'<span class="k" id="ft-msg"></span></div>'
 +'<div class="k" style="margin-top:4px">导入只是复制文件；要点列表里的「启用」才会切换引擎模型（切换需重启引擎，约 40-90 秒）。</div></div></div>'
 +'<div class="card" style="border:1px solid var(--border);padding:10px">'
 +'<div class="k" style="margin-bottom:4px"><b style="font-size:15px">克隆音色</b></div>'
 +'<div class="k" style="margin-bottom:8px">用一段 3-10 秒的参考音频即时克隆——<b>快速灵活</b>，随时用新素材做一个；相似度略逊于微调模型。与微调模型<b>二选一</b>：启用微调模型时克隆音色自动挂起，回退预设后恢复。</div>'
 +'<div id="gsv-vlist"></div></div></div>'
 +'</div>';
}
async function gsvAutoSet(on){
 on=!!on;
 const r=await api('/api/voice/gsv/autostart',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({on:on})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('保存失败：'+((r&&r.error)||''),false);return}
 toast(on?'已开启：应用启动时自动拉起本地引擎':'已关闭：引擎需手动启动');
 if(on){ // 立即生效：若引擎没在跑就顺手启动
  const st=await api('/api/voice/meta').catch(()=>null);
  if(st&&st.gsv&&st.gsv.dir_ok&&!st.gsv.running){toast('正在启动引擎…（模型加载约 1 分钟）');await api('/api/voice/gsv/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});}
 }
}
// ---- 微调模型（方案A）----
let _GSV_RUN=false;   // 引擎端口是否就绪（gsvVoicesLoad 拉最新 meta 后更新）
async function ftListLoad(){
 const box=document.getElementById('gsv-ftlist');
 if(!box)return;
 const r=await api('/api/voice/gsv/ft-list',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>null);
 const ms=(r&&r.models)||[];
 const using=(r&&r.using_ft)||false;
 const missing=(r&&r.missing)||[];
 let warn='';
 if(missing.length){
  warn='<div class="k" style="color:var(--err);margin-bottom:6px;padding:6px 8px;border:1px solid var(--err);border-radius:6px">⚠ '+missing.map(m=>esc(m.name)).join('、')+' 的模型文件已不存在（可能被手动删除）——'+(missing.some(m=>m.active)?'当前启用的模型丢失，请点「回退预设模型」；':'')+'可点对应条目的「删除」清理索引</div>';
 }
 if(!ms.length&&!using){box.innerHTML='<div class="k" style="padding:8px 2px">（还没导入微调模型——点右上「＋ 导入微调模型」）</div>'+warn;return}
 let html=warn+'<div style="display:grid;gap:6px">'+ms.map(m=>{const miss=missing.find(x=>x.id===m.id);return '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(m.active?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(m.active?'#f0faf0':'transparent')+'">'
  +'<b style="min-width:56px">'+esc(m.name)+'</b>'
  +(miss?'<span class="badge" style="background:var(--err);color:#fff">文件缺失</span>':'')
  +(m.active?'<span class="badge" style="background:#1a7f37;color:#fff">'+(_GSV_RUN?'✓ 生效中':'✓ 引擎加载中…')+'</span>':'')
  +((m.has_ref&&!miss)?'<span class="k">含参考音频</span>':'<span class="k" style="color:var(--err)">⚠ 无参考音频</span>')
  +'<span class="k">'+(m.created?new Date(m.created*1000).toLocaleDateString():'')+'</span>'
  +'<span style="margin-left:auto;display:flex;gap:6px">'
  +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="ftPreview(\''+esc(m.id)+'\')">试听</button>'
  +(m.active?'':'<button class="act" style="margin:0;padding:3px 12px;font-size:12px" onclick="ftUse(\''+esc(m.id)+'\',\''+esc(m.name)+'\')">启用</button>')
  +'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="ftDel(\''+esc(m.id)+'\',\''+esc(m.name)+'\')">删除</button></span></div>'}).join('')+'</div>';
 if(using)html+='<div style="margin-top:6px"><button class="act ghost" style="margin:0;padding:3px 12px;font-size:12px" onclick="ftUse(\'\',\'预设模型\')">↩ 回退预设模型</button></div>';
 box.innerHTML=html;
}
async function ftPreview(id){
 // 微调模型试听：需先启用（引擎加载该模型）且含参考音频——用参考音频+当前引擎合成一句
 const r=await api('/api/voice/gsv/ft-list',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>null);
 const m=((r&&r.models)||[]).find(x=>x.id===id);
 if(!m){toast('模型不存在',false);return}
 if(!m.active){toast('先「启用」这个模型再试听（引擎需加载它，切换约 40-90 秒）',false);return}
 if(!m.has_ref){toast('该模型没有参考音频，无法试听（导入时自动找 wav 或用克隆向导配）',false);return}
 toast('合成试听中…（本地引擎约几秒）');
 const rr=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:{provider:'gsv',gsv_ft_ref:id},text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!rr||rr.ok===false){toast('试听失败：'+((rr&&rr.error)||''),false);return}
 const au=document.getElementById('v-audio');
 au.src=rr.audio;au.style.display='block';au.play().catch(()=>{});
}
function ftImportPick(){
 const box=document.getElementById('gsv-ftimport');
 if(box)box.style.display=(box.style.display==='none')?'block':'none';
}
async function ftPickDir(){
 const r=await api('/api/pick-dir',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'选择微调模型文件夹（含 .ckpt 和 .pth）'})}).catch(()=>({dir:''}));
 if(r&&r.dir){document.getElementById('ft-src').value=r.dir}
}
async function ftImportGo(){
 const msg=document.getElementById('ft-msg');
 const src=document.getElementById('ft-src').value.trim();
 const name=document.getElementById('ft-name').value.trim();
 if(!src){msg.textContent='先浏览选择模型文件夹';return}
 if(!name){msg.textContent='给模型起个音色名';return}
 // 命名冲突预检（与已导入的微调模型重名提示确认）
 const cur=await api('/api/voice/gsv/ft-list',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({models:[]}));
 if(((cur&&cur.models)||[]).some(m=>m.name===name)){
  if(!await dlgConfirm({title:'已有同名模型',body:'已导入名为「'+name+'」的微调模型，继续导入会出现两个同名条目。仍要继续？',okText:'继续导入'}))return}
 msg.textContent='导入中…（复制模型文件，约几秒到十几秒）';
 const r=await api('/api/voice/gsv/ft-import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({src_dir:src,name:name,prompt_lang:(document.getElementById('v-gplang')||{}).value||'zh'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){msg.textContent='导入失败：'+((r&&r.error)||'');return}
 msg.textContent='';
 toast('✓ 已导入「'+name+'」'+(r.has_ref?'（含参考音频）':'（未找到参考音频——启用后无法试听/合成需手动配）')+'；点列表「启用」切换引擎模型');
 document.getElementById('ft-src').value='';
 document.getElementById('ft-name').value='';
 ftListLoad();
}
// ---- 微调模型切换进度条（预估时间轴：写配置→拉起→加载权重，就绪即 100%）----
let _ftProgTimer=null,_ftBusy=false;
function ftProgStart(){
 const box=document.getElementById('ft-prog');if(!box)return;
 box.style.display='block';
 if(_ftProgTimer)clearInterval(_ftProgTimer);
 const bar0=document.getElementById('ft-bar'),pct0=document.getElementById('ft-pct');
 if(bar0){bar0.style.width='0%';bar0.style.background='var(--btn)'}
 if(pct0)pct0.textContent='0%';
 const t0=Date.now();let cur=0;
 _ftProgTimer=setInterval(()=>{
  const el=(Date.now()-t0)/1000;
  const tgt=el<2?8:(el<5?22:Math.min(92,22+(el-5)));
  cur=Math.min(tgt,cur+0.8+Math.random()*2.5);
  const bar=document.getElementById('ft-bar'),pct=document.getElementById('ft-pct'),msg=document.getElementById('ft-progmsg');
  if(bar)bar.style.width=cur.toFixed(0)+'%';
  if(pct)pct.textContent=cur.toFixed(0)+'%';
  if(msg)msg.textContent=el<2?'写入配置、停止旧引擎…':(el<5?'拉起引擎进程…':(el<75?'加载模型权重中…（共约 40-90 秒，因显卡而异）':'仍在加载，比预估慢一点…引擎就绪即完成'));
 },350);
}
function ftProgDone(ok,txt){
 if(_ftProgTimer){clearInterval(_ftProgTimer);_ftProgTimer=null}
 const bar=document.getElementById('ft-bar'),pct=document.getElementById('ft-pct'),msg=document.getElementById('ft-progmsg');
 if(bar&&pct){
  if(ok===true){bar.style.width='100%';pct.textContent='100%'}
  else if(ok===false){bar.style.background='var(--err)'}
 }
 if(msg&&txt)msg.textContent=txt;
}
function ftProgHide(){const box=document.getElementById('ft-prog');if(box)box.style.display='none'}
async function ftUse(id,name,skipConfirm){
 if(_ftBusy){toast('引擎切换进行中，稍候…',false);return}
 if(!skipConfirm){
  const cl=String((((_VM||{}).config)||{}).gsv_voice_id||'');
  if(id&&!await dlgConfirm({title:'切换到「'+name+'」？',body:'引擎将重启加载新模型（约 40-90 秒），期间语音合成暂不可用（自动回退其他来源）。'+(cl?'当前克隆音色会自动挂起，回退预设模型后恢复。':''),okText:'切换'}))return;
  if(!id&&!await dlgConfirm({title:'回退预设模型？',body:'引擎将重启加载预设模型（约 40-90 秒）。',okText:'回退'}))return;
 }
 _ftBusy=true;
 toast(id?('正在切换到「'+name+'」…'):'正在回退预设模型…');
 ftProgStart();
 const r=await api('/api/voice/gsv/ft-use',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).catch(()=>({ok:false,error:'请求失败'}));
 _ftBusy=false;
 if(!r||r.ok===false){ftProgDone(false,'✗ 切换失败：'+((r&&r.error)||''));toast('切换失败：'+((r&&r.error)||''),false);setTimeout(ftProgHide,6000);return}
 if(r.fallback){ftProgDone(false,'⚠ 模型加载失败，已自动回退预设模型——语音功能不受影响');toast(r.error||'模型加载失败，已自动回退预设模型',false);setTimeout(ftProgHide,8000)}
 else if(r.engine&&r.engine.ok){ftProgDone(true,'✓ 引擎已就绪，「'+(r.name||'')+'」生效中');toast('✓ 已切换到「'+(r.name||'')+'」');setTimeout(ftProgHide,6000)}
 else{ftProgDone(false,'配置已写入，但引擎启动异常：'+(((r.engine||{}).error)||''));toast('引擎重启异常：'+(((r.engine||{}).error)||''),false);setTimeout(ftProgHide,8000)}
 ftListLoad();gsvVoicesLoad();voiceBarRefresh();
}
async function voiceBarRefresh(){
 const m=await api('/api/voice/meta').catch(()=>null);
 if(!m||m.ok===false)return;
 _VM=m;
 const el=document.getElementById('voice-active-bar');
 if(el){const t=document.createElement('div');t.innerHTML=voiceActiveBar(m);const n=t.firstElementChild;if(n)el.replaceWith(n)}
}
async function ftDel(id,name){
 if(!await dlgConfirm({title:'删除微调模型「'+name+'」？',body:'删除复制的模型文件（约 240MB/个）；若正在使用会先回退预设模型。',danger:true,okText:'删除'}))return;
 const r=await api('/api/voice/gsv/ft-del',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('删除失败：'+((r&&r.error)||''),false);return}
 toast('已删除「'+name+'」'+(r.was_active?'（已回退预设模型并重启引擎）':''));
 ftListLoad();
}
async function gsvVoicesLoad(){
 const box=document.getElementById('gsv-vlist');
 if(!box)return;
 const m=await api('/api/voice/meta').catch(()=>({ok:false}));
 if(m&&m.ok!==false){_VM=m;_GSV_RUN=!!((m.gsv)||{}).running}   // 挂起判定/状态条/生效徽标都要最新状态
 ftListLoad();
 const vs=(m&&m.gsv_voices)||[];
 const cur=((m&&m.config)||{}).gsv_voice_id||'';
 const ftOn=!!String(((m&&m.config)||{}).gsv_ft_model||'');
 if(!vs.length){box.innerHTML='<div class="k" style="padding:8px;border:1px dashed var(--line);border-radius:8px">（还没有本地音色——上面「克隆新音色」做一个，完全免费）</div>';return}
 box.innerHTML='<div style="display:grid;gap:6px">'+vs.map(v=>'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 10px;border:1.5px solid '+(v.id===cur?'#1a7f37':'var(--line)')+';border-radius:8px;background:'+(v.id===cur?'#f0faf0':'transparent')+'">'
  +'<b style="min-width:56px">'+esc(v.name||'(未命名)')+'</b>'
  +(v.id===cur?(ftOn?'<span class="badge" style="background:#8a8a8a;color:#fff">⏸ 挂起（微调模型生效中）</span>':'<span class="badge" style="background:#1a7f37;color:#fff">✓ 使用中</span>'):'')
  +(v.dur?'<span class="k">参考 '+v.dur+'s</span>':'')
  +(v.warn?'<span class="k" style="color:#b42318">⚠ '+esc(v.warn)+'</span>':'')
  +'<span class="k" style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(v.prompt_text||'（未填原文）')+'</span>'
  +'<span style="margin-left:auto;display:flex;gap:6px">'
  +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="gsvVoicePreview(\''+esc(v.id)+'\')">试听</button>'
  +(v.id===cur?'':'<button class="act" style="margin:0;padding:3px 12px;font-size:12px" onclick="gsvVoiceUse(\''+esc(v.id)+'\')">启用</button>')
  +'<button class="act ghost danger" style="margin:0;padding:3px 10px;font-size:12px" onclick="gsvVoiceDel(\''+esc(v.id)+'\',\''+esc(v.name||v.id)+'\')">删除</button></span></div>').join('')+'</div>'
  +'<div class="k" style="margin-top:6px">'+(ftOn?'微调模型生效中，已选的克隆音色自动挂起（回退预设模型后恢复）。':'')+'删除不可恢复；删「使用中」的音色机器人自动退回其他来源。</div>';
}
let __GSVWAV=null;   // 已截取待保存的参考音频（b64）；试听→满意→保存三段共用
function gwStep1Done(){
 const f=(document.getElementById('v-gfile').files||[])[0];
 const s2=document.getElementById('gw-step2');
 if(s2){s2.style.display=f?'block':'none'}
}
let _gwProgTimer=null;
function gwProgStart(){
 const box=document.getElementById('gw-prog');if(!box)return;
 box.style.display='block';
 const bar=document.getElementById('gw-bar'),pct=document.getElementById('gw-pct');
 if(!bar||!pct)return;
 bar.style.width='0%';bar.style.background='var(--btn)';pct.textContent='0%';
 if(_gwProgTimer)clearInterval(_gwProgTimer);
 let cur=0;
 _gwProgTimer=setInterval(()=>{
  if(cur<gwProgTarget)cur=Math.min(gwProgTarget,cur+Math.random()*4);
  bar.style.width=cur.toFixed(0)+'%';pct.textContent=cur.toFixed(0)+'%';
 },350);
}
let gwProgTarget=15;
function gwProgStage(t,label){gwProgTarget=t;const m=document.getElementById('v-gmsg');if(m&&label)m.textContent=label}
function gwProgDone(ok){
 if(_gwProgTimer){clearInterval(_gwProgTimer);_gwProgTimer=null}
 const bar=document.getElementById('gw-bar'),pct=document.getElementById('gw-pct');
 if(bar&&pct){
  if(ok===true){bar.style.width='100%';pct.textContent='100%'}
  else if(ok===false){bar.style.background='var(--err)'}
 }
}
async function gsvVoiceTrim(){
 const msg=document.getElementById('v-gmsg');
 const f=(document.getElementById('v-gfile').files||[])[0];
 if(!f){msg.textContent='先在第 1 步选择一个音频/视频文件';return false}
 if(f.size>120*1024*1024){msg.textContent='文件太大（超 120MB），先剪出 10-30 秒';return false}
 const start=Math.max(0,parseFloat(document.getElementById('v-gstart').value)||0);
 const dur=Math.min(10,Math.max(3,parseFloat(document.getElementById('v-gdur').value)||8));
 gwProgStage(30,'解码音频中…');
 let wav;
 try{
  const buf=await f.arrayBuffer();
  const Ctx=window.AudioContext||window.webkitAudioContext;
  const ac=new Ctx();
  const ab=await ac.decodeAudioData(buf);
  if(ac.close)ac.close();
  if(!ab||!ab.duration){gwProgDone(false);msg.textContent='解码失败：浏览器读不出这段音频';return false}
  if(ab.duration<start+1){gwProgDone(false);msg.textContent='起始位置超出音频时长（约 '+Math.round(ab.duration)+' 秒）';return false}
  gwProgStage(50,'截取 '+dur+' 秒并转码…');
  wav=await vcWav(ab,start,dur);
 }catch(e){gwProgDone(false);msg.textContent='解码失败：'+((e&&e.message)||e);return false}
 __GSVWAV=vcB64(wav);
 return true;
}
async function gsvVoiceTry(){
 const msg=document.getElementById('v-gmsg');
 gwProgStart();
 if(!await gsvVoiceTrim())return;   // 每次都用当前文件+起始/时长重新截取（曾因复用缓存导致调参数无效）
 gwProgStage(85,'本地引擎合成试听中…（约几秒）');
 const r=await api('/api/voice/gsv/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({audio:__GSVWAV,prompt_text:document.getElementById('v-gptext').value,prompt_lang:document.getElementById('v-gplang').value,text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){gwProgDone(false);msg.textContent='克隆/试听失败：'+((r&&r.error)||'');return}
 gwProgDone(true);
 const au=document.getElementById('v-audio');
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
 msg.textContent='✓ 试听播放中（上方播放器可反复听）。';
 const s4=document.getElementById('gw-step4');
 if(s4){s4.style.display='block'}
 const ne=document.getElementById('v-gname');if(ne)ne.focus();
}
function gsvVoiceReset(){
 __GSVWAV=null;
 ['gw-step2','gw-step4','gw-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 const f=document.getElementById('v-gfile');if(f)f.value='';
 const au=document.getElementById('v-audio');if(au){try{au.pause()}catch(e){}au.style.display='none';au.removeAttribute('src')}
 const n=document.getElementById('v-gname');if(n)n.value='';
 const msg=document.getElementById('v-gmsg');if(msg)msg.textContent='';
 toast('已清空本次克隆，重新选素材即可再来');
}
async function gsvVoiceSave(){
 const msg=document.getElementById('v-gmsg');
 const name=(document.getElementById('v-gname').value||'').trim();
 if(!name){toast('先填音色名再保存',false);return}
 if(!__GSVWAV && !await gsvVoiceTrim())return;
 msg.textContent='保存中…';
 const r=await api('/api/voice/gsv/voice-save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:name,audio:__GSVWAV,prompt_text:document.getElementById('v-gptext').value,prompt_lang:document.getElementById('v-gplang').value})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){msg.textContent='保存失败：'+((r&&r.error)||'');return}
 __GSVWAV=null;
 ['gw-step2','gw-step4','gw-prog'].forEach(function(id){const el=document.getElementById(id);if(el)el.style.display='none'});
 if(msg)msg.textContent='';
 toast('✓ 已保存「'+name+'」到音色列表，在列表里「启用」即可给机器人用');
 await gsvVoicesLoad();
}
async function gsvVoicePreview(id){
 toast('合成试听中…（本地引擎约几秒）');
 const r=await api('/api/voice/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({voice:{provider:'gsv',gsv_voice_id:id},text:'你好呀，我是你的语音小助手，听听这个声音怎么样？'})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('试听失败：'+((r&&r.error)||''),false);return}
 const au=document.getElementById('v-audio');
 au.src=r.audio;au.style.display='block';au.play().catch(()=>{});
}
async function gsvVoiceUse(id){
 if(!id)return;   // 空占位项（还没有本地音色）
 const ftid=String((((_VM||{}).config)||{}).gsv_ft_model||'');
 if(ftid){
  // 互斥：微调模型生效中 → 启用克隆音色 = 退出微调模型 + 重启引擎
  const ft=((_VM.gsv_ft_models)||[]).find(x=>x.id===ftid);
  if(!await dlgConfirm({title:'切换到克隆音色？',body:'当前微调模型「'+((ft&&ft.name)||ftid)+'」生效中。改用克隆音色需退出微调模型并重启引擎（约 40-90 秒），期间语音合成暂不可用。',okText:'切换'}))return;
  await ftUse('','预设模型',true);
 }
 const r=await api('/api/voice/gsv/voice-use',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})}).catch(()=>({ok:false,error:'请求失败'}));
 if(!r||r.ok===false){toast('启用失败：'+((r&&r.error)||''),false);return}
 toast('已启用「'+(r.name||id)+'」——机器人语音现在用这个音色');
 gsvVoicesLoad();voiceBarRefresh();
}
async function gsvVoiceDel(id,name){
 if(!await dlgConfirm({title:'删除本地音色「'+name+'」？',body:'删除本机保存的参考音频（不可恢复）；机器人当前若在用会自动退回。',danger:true,okText:'删除'}))return;
 await api('/api/voice/gsv/voice-delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:id})});
 toast('已删除「'+name+'」');
 gsvVoicesLoad();
}
let _VM2OLD=null;
// 当前真实生效的供应商+音色状态条（读服务端配置，非表单态——用户区分"现在用的是啥"）
function voiceActiveBar(m){
 const P=m.providers||{};
 const cfg=m.config||{};
 const prov=String(cfg.provider||'edge');
 const label=(P[prov]&&P[prov].label)||prov;
 let voice='';
 if(prov==='gsv'){
  const ftid=String(cfg.gsv_ft_model||'');
  if(ftid){
   // 微调模型生效：音色由训练的说话人决定（克隆音色此时挂起）
   const ft=(_VM.gsv_ft_models||[]).find(x=>x.id===ftid);
   voice='微调模型「'+(ft?ft.name:ftid)+'」';
   if(!((m.gsv)||{}).running)voice+='（引擎未就绪——启动中或已停止）';
  }else{
   const vid=String(cfg.gsv_voice_id||'');
   const v=(_VM.gsv_voices||[]).find(x=>x.id===vid);
   voice=vid?((v&&v.name)||vid):'（未选本地音色——去引擎卡启用）';
  }
 }else if(prov==='zhipu'){
  const sid=String(cfg.zhipu_speaker_id||'').trim();
  if(sid){const zv=(_VM.config&&_VM.config.zhipu_saved_voices||[]).find(x=>String(x.speaker_id)===sid);
   voice=(zv&&zv.name)||('克隆音色 '+sid.slice(0,8)+'…')}
  else{const zv=String(cfg.zhipu_voice||'tongtong');
   voice=(_VM.zhipu_voices||[]).reduce((a,x)=>x[1]===zv?x[0]:a,'')||zv}
 }else if(prov==='edge'){voice=(_VM.edge_voices||[]).reduce((a,x)=>x[1]===(cfg.edge_voice||'zh-CN-XiaoxiaoNeural')?x[0]:a,'')||'晓晓（默认）'}
 else if(prov==='siliconflow'){voice=String(cfg.sf_voice||'anna')}
 else{voice=String(cfg.custom_voice||'alloy')}
 const on=cfg.enabled?'':'（语音回复总开关未开——下方「开关与策略」里开启）';
 return '<div class="card" id="voice-active-bar" style="border-color:var(--acc-border);background:var(--acc-soft);padding:10px 14px">'
  +'<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap">'
  +'<span style="flex:none;font-weight:600">🎙 当前生效</span>'
  +'<span class="badge" style="background:var(--btn);color:var(--btn-fg)">'+esc(label)+'</span>'
  +'<span>音色：<b>'+esc(voice)+'</b></span>'
  +'<span class="k" style="margin-left:auto">'+esc(on)+'</span></div></div>';
}

async function vVoice(){
 const m=await pwApi('/api/voice/meta',{ok:false});
 if(!m||m.ok===false){$('#view').innerHTML=head('语音引擎数据加载失败，刷新重试')+'<div class="card">加载失败：'+esc((m&&m.error)||'')+'</div>';return}
 _VM2=m;_VM=m;   // _VM 同步：voiceProvChange/voiceCollect 等共用函数读它
 const g=m.gsv||{};
 const provHtml=vVoiceCards(m,g);
 $('#view').innerHTML=head('让机器人开口说话：回复改发语音（内容跟人设走，只换发送形式）。')+voiceActiveBar(m)+provHtml;
 setTimeout(()=>{voiceProvChange();gsvVoicesLoad();zvRender();gsvBadgePoll(m);},0);
}
function vVoiceCards(m,g){
 const P=m.providers||{};const c=m.config||{};
 const prov=Object.keys(P);
 const cur=c.provider||'edge';
 const vopts=prov.map(k=>'<option value="'+k+'" '+(k===cur?'selected':'')+'>'+esc(P[k].label)+'</option>').join('');
 const mode=String(c.mode||'keyword');
 const kw=(c.keywords||[]).join('、');
 const gsvCard=(g.dir_ok?vGsvCardInstalled(m,g):vGsvCardTeaser());
 // 顺序：开关策略 → 语音来源与音色 → 本地引擎（非 gsv 供应商时折叠）→ 计费说明（垫底）
 const provCard='<div class="card"><div class="k" style="margin-bottom:8px"><b>语音来源与音色</b>（供应商可随时换，互不影响）</div>'
 +'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap"><span class="k">供应商</span><select id="v-prov" onchange="voiceProvChange();voiceFieldSave(null,\'语音来源已保存（即时生效）\')">'+vopts+'</select></div>'
 +'<div class="k" id="v-bill" style="margin-top:8px;padding:8px;border:1px solid var(--line);border-radius:8px"></div>'
 +'<div id="v-provbox" style="margin-top:10px"></div>'
 +'<div style="display:flex;gap:8px;align-items:center;margin-top:10px;flex-wrap:wrap">'
 +'<input id="v-ptext" value="你好呀，我是你的语音小助手，听听这个声音怎么样？" style="flex:1;min-width:240px">'
 +'<button class="act ghost" style="margin:0" onclick="voicePreview()">试听（用当前表单配置）</button></div>'
 +'<audio id="v-audio" controls style="margin-top:8px;width:100%;display:none"></audio>'
 +'<div class="k" id="v-pmsg" style="margin-top:6px"></div></div>';
 const billCard='<div class="card"><div class="k"><b>计费说明</b>（各家语音合成的收费情况，选前看清楚）</div>'
 +prov.map(k=>'<div style="margin-top:8px"><b>'+esc(P[k].label)+'</b><div class="k" style="margin-top:3px">'+esc(P[k].billing)+'</div></div>').join('')
 +'</div>';
 return '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px"><b>开关与策略</b><span class="badge" style="background:var(--tint);color:var(--dim)">语音内容跟人设走，只换发送形式</span></div>'
 +'<label class="master"><input type="checkbox" id="v-on" '+(c.enabled?'checked':'')+' onchange=""> <b>启用语音回复</b><div class="k" style="margin-top:3px">开启后按下面的策略把部分/全部回复改用语音发送；合成失败自动回退发文字，不会丢回复</div></label>'
 +'<div style="display:flex;gap:14px;margin-top:8px;flex-wrap:wrap">'
 +'<label><input type="checkbox" id="v-priv" '+(c.private_enabled!==false?'checked':'')+'> 私聊启用</label>'
 +'<label><input type="checkbox" id="v-grp" '+(c.group_enabled?'checked':'')+'> 群聊启用</label>'
 +'<label title="勾上=同一条回复发两个版本（先语音后同样内容的文字）；不勾=只发语音"><input type="checkbox" id="v-wt" '+(c.with_text?'checked':'')+'> 命中语音时同时发文字版</label></div>'
 +'<div class="k" style="margin-top:10px">触发方式</div>'
 +'<div style="display:flex;gap:14px;flex-wrap:wrap;margin-top:4px">'
 +'<label><input type="radio" name="vmode" value="keyword" '+(mode==='keyword'?'checked':'')+'> 对方消息含触发词时</label>'
 +'<label><input type="radio" name="vmode" value="always" '+(mode==='always'?'checked':'')+'> 所有回复都用语音</label>'
 +'<label><input type="radio" name="vmode" value="mixed" '+(mode==='mixed'?'checked':'')+'> 触发词必语音，其余按概率</label></div>'
 +'<div style="display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;align-items:center">'
 +'<input id="v-kw" value="'+esc(kw)+'" placeholder="触发词（中英文逗号、顿号、空格分隔均可；如：念一下、发语音）" style="flex:1;min-width:220px">'
 +'<label class="k">语音概率 <input id="v-prob" type="number" min="0" max="100" step="5" value="'+esc(String(Math.round((c.prob||0)*100)))+'" style="width:64px"> %</label><span class="k">（触发词必语音；其余消息按此概率语音回复）</span></div>'
 +'<div style="margin-top:10px"><button class="act" style="margin:0" onclick="voiceSave()">保存设置</button><span class="k" id="v-ok" style="margin-left:8px"></span></div></div>'
 +provCard
 +'<div id="gsv-card-wrap" style="display:'+(cur==='gsv'?'':'none')+'">'+gsvCard+'</div>'
 +'<div id="gsv-teaser-wrap" style="display:'+(cur==='gsv'?'none':'')+'">'+(g.dir_ok?'':gsvCard)+'</div>'
 +billCard
 +'</div>';
}
async function gsvStart(){
 const b=event.target;b&&(b.disabled=true);
 toast('引擎启动中…（模型加载约 1 分钟）');
 const r=await api('/api/voice/gsv/start',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 b&&(b.disabled=false);
 if(!r||r.ok===false){toast('启动失败：'+((r&&r.error)||''),false);return}
 toast('本地引擎已启动（免费合成已可用）');
 vVoice();
}
async function gsvStop(){
 const r=await api('/api/voice/gsv/stop',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 toast(r&&r.ok?'引擎已停止':'停止失败',!(r&&r.ok));
 vVoice();
}
function vGsvRefresh(){}
let _LM=null;
function larkPage(d){
 _LM=(d&&d.ok!==undefined)?d:(_LM||{config:{}});
 if(!_LM||_LM.ok===false){return '<div class="card">飞书数据加载失败，刷新重试</div>'}
 const c=_LM.config||{};
 const sdkTip=_LM.sdk?'':'（飞书→QQ 方向需要先在终端 pip install lark-oapi 并重启机器人；只开 QQ→飞书 则无需安装）';
 const brs=c.bridges||[];
 const rows=brs.map((b,i)=>'<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0;padding:8px;border:1px solid var(--line);border-radius:8px">'
  +'<input class="lkqq" value="'+esc(b.qq_group)+'" placeholder="QQ 群号" style="width:120px">'
  +'<span class="k">↔</span>'
  +'<input class="lklk" value="'+esc(b.lark_chat_id)+'" placeholder="飞书 chat_id（点右侧拉取选择）" style="flex:1;min-width:200px">'
  +'<label><input type="checkbox" class="lk2f" '+(b.to_lark!==false?'checked':'')+'> QQ→飞书</label>'
  +'<label><input type="checkbox" class="lk2q" '+(b.to_qq?'checked':'')+'> 飞书→QQ</label>'
  +'<button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="lkDel(this)">删</button></div>').join('');
 return '<div class="k" style="margin-bottom:10px">把 QQ 群和飞书群连起来：消息双向转发（各自可开关）。配置保存后即时生效。</div>'+
 '<div class="card"><div class="k" style="display:flex;gap:8px;align-items:center;margin-bottom:8px"><b>飞书自建应用</b><span class="badge" style="background:var(--tint);color:var(--dim)">免费 · 免公网</span></div>'
 +'<div class="k">先在 <a href="https://open.feishu.cn" target="_blank">open.feishu.cn</a> 免费创建「企业自建应用」：①添加「机器人」能力 ②权限管理开通 im:chat 与 im:message（收发消息） ③发布版本 ④把机器人拉进目标飞书群。然后填 App ID / App Secret（Secret 只存本机）。'+sdkTip+'飞书方向用 WebSocket 长连接收事件，不需要公网服务器。</div>'
 +'<div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px">'
 +'<div><div class="k" style="margin-bottom:4px">App ID</div><input id="lk-aid" value="'+esc(String(c.app_id||''))+'"></div>'
 +'<div><div class="k" style="margin-bottom:4px">App Secret（留空=保持已存）</div><input id="lk-sec" type="password" placeholder="'+(c.app_id?'已保存（留空不改）':'')+'"></div></div>'
 +'<label class="master" style="margin-top:8px"><input type="checkbox" id="lk-on" '+(c.enabled?'checked':'')+'> <b>启用互通</b><span class="k">（保存后生效；QQ→飞书即时转发，飞书→QQ 在重启机器人后接入长连接）</span></label></div>'
 +'<div class="card" id="lk-card"><div class="k" style="margin-bottom:6px"><b>桥接映射</b>（哪些 QQ 群和飞书群互通）</div>'+ (rows||'<div class="k">还没有桥接。点下面「添加桥接」。</div>')
 +'<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap"><button class="act ghost" style="margin:0" onclick="lkAdd()">＋ 添加桥接</button>'
 +'<button class="act ghost" style="margin:0" onclick="lkChats()">拉取飞书群列表</button>'
 +'<button class="act ghost" style="margin:0" onclick="lkTest()">发测试消息</button>'
 +'<button class="act" style="margin:0" onclick="lkSave()">保存</button></div>'
 +'<div class="k" id="lk-msg" style="margin-top:6px"></div></div>'
 +'<div class="card"><div class="k"><b>隐私说明</b></div><div class="k" style="margin-top:6px">桥接开启后，命中群的消息文本会经你的飞书应用转发到对应飞书群（带说话人昵称）；app_secret 与消息都不经过第三方。仅转发文本，图片/语音等不转发。</div></div>';
}
function lkAdd(){const d=document.createElement('div');d.style.cssText='display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:6px 0;padding:8px;border:1px solid var(--line);border-radius:8px';
 d.innerHTML='<input class="lkqq" value="" placeholder="QQ 群号" style="width:120px"><span class="k">↔</span><input class="lklk" value="" placeholder="飞书 chat_id" style="flex:1;min-width:200px"><label><input type="checkbox" class="lk2f" checked> QQ→飞书</label><label><input type="checkbox" class="lk2q"> 飞书→QQ</label><button class="act ghost" style="margin:0;padding:3px 10px;font-size:12px" onclick="this.parentElement.remove()">删</button>';
 const card=document.getElementById('lk-card');
 const btnrow=card.querySelector('div[style]');
 card.insertBefore(d,card.children[card.children.length-1])}
function lkDel(btn){btn.parentElement.remove()}
function lkCollect(){
 const rows=[...document.querySelectorAll('.lkqq')].map(inp=>inp.parentElement);
 const bridges=rows.map(d=>({qq_group:d.querySelector('.lkqq').value.trim(),
  lark_chat_id:d.querySelector('.lklk').value.trim(),
  to_lark:d.querySelector('.lk2f').checked,to_qq:d.querySelector('.lk2q').checked}))
  .filter(b=>b.qq_group&&b.lark_chat_id);
 return {enabled:document.getElementById('lk-on').checked,
  app_id:document.getElementById('lk-aid').value.trim(),
  app_secret:document.getElementById('lk-sec').value.trim(),
  bridges:bridges}}
async function lkSave(){
 const r=await api('/api/lark/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({config:lkCollect()})}).catch(()=>({ok:false,error:'请求失败'}));
 const m=document.getElementById('lk-msg');
 if(r.ok===false){toast(r.error||'保存失败',false);if(m)m.textContent='保存失败：'+(r.error||'');return}
 _LM=null;toast('飞书配置已保存');if(m)m.textContent='已保存 ✓（飞书→QQ 若首次启用，重启机器人后接入）'}
async function lkChats(){
 const m=document.getElementById('lk-msg');if(m)m.textContent='拉取中…';
 const r=await api('/api/lark/chats').catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){if(m)m.textContent='拉取失败：'+(r.error||'')+'（检查 App ID/Secret 与 im:chat 权限，且机器人已被拉进群）';return}
 const list=r.chats||[];
 if(!list.length){if(m)m.textContent='没拉到群：先把机器人拉进至少一个飞书群';return}
 const names=list.map(x=>x.name+'  =  '+x.chat_id).join('\n');
 prompt('复制需要的 chat_id 填到桥接里：',names);
 if(m)m.textContent='已拉到 '+list.length+' 个群（见弹窗）'}
async function lkTest(){
 const m=document.getElementById('lk-msg');if(m)m.textContent='发送中…';
 const bid=(document.querySelector('.lklk')||{}).value||'';
 if(!bid){toast('先填一个飞书 chat_id',false);return}
 const r=await api('/api/lark/test',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({chat_id:bid})}).catch(()=>({ok:false,error:'请求失败'}));
 if(m)m.textContent=r.ok?'测试消息已发，去飞书群看看 ✓':'发送失败：'+(r.error||'')}
async function ciQqCliExport(){
 const chat=document.getElementById('ci-chat').value.trim();
 if(!chat){toast('先填会话（QQ号/昵称/群名）',false);return}
 const r=await runTask('QQ 导出「'+chat.slice(0,12)+'」','/api/chatimport/qqcli-export',{chat:chat});
 if(r.ok===false){toast(r.error||'导出失败',false);return}
 toast('已导入「'+(r.session||chat)+'」'+(r.count||0)+' 条');load()}
async function ciWxCliExport(){
 const chat=document.getElementById('ci-wxchat').value.trim();
 if(!chat){toast('先填会话（联系人备注/昵称 或 群名）',false);return}
 const r=await runTask('微信导出「'+chat.slice(0,12)+'」','/api/chatimport/wxcli-export',{chat:chat});
 if(r.ok===false){toast(r.error||'导出失败',false);return}
 toast('已导入「'+(r.session||chat)+'」'+(r.count||0)+' 条');load()}
function ciCopy(id){
 const t=document.getElementById(id);if(!t)return;
 t.select();document.execCommand('copy');toast('已复制，去终端粘贴执行')}
async function ciPick(src){
 toast('请选择导出文件…');
 const r=await api('/api/chatimport/pick',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'解析失败',false);return}
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>导入到隔离库</h3><div class="dlg-body">'
 +'解析成功：<b>'+r.count+'</b> 条 · '+esc((r.range||[])[0]||'?')+' ~ '+esc((r.range||[])[1]||'?')+'<br>说话人：'+esc((r.senders||[]).join('、')||'?')+'<div class="k mono" style="margin-top:8px;font-size:12px">'+(r.preview||[]).map(x=>esc(x)).join('<br>')+'</div>'
 +'<div style="margin-top:10px"><div class="k" style="margin-bottom:4px">会话名（用于隔离库展示）</div><input id="ci-name" value="'+esc((r.path||'').split(/[\\\\/]/).pop()||'').replace(/\\.[^.]+$/,'')+'" style="width:100%"></div>'
 +'</div><div class="dlg-btns"><button class="act ghost">取消</button><button class="act">导入</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=e=>{if(e.target===m)close()};
 m.querySelector('.dlg-btns .act').onclick=async()=>{
  const name=document.getElementById('ci-name').value.trim()||'会话';
  close();
  const st=await api('/api/chatimport/store',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:src,session:name,path:r.path})}).catch(()=>({ok:false,error:'请求失败'}));
  if(st.ok===false){toast(st.error||'导入失败',false);return}
  toast('已导入「'+name+'」'+st.count+' 条到隔离库');load()};
}
async function ciDelete(src,name){
 if(!await dlgConfirm({title:'删除会话',body:'删除隔离库中的「'+esc(name)+'」？学习原料将不可恢复（已保存的人设/记忆不受影响）。',okText:'删除',danger:true}))return;
 const r=await api('/api/chatimport/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:src,session:name})}).catch(()=>({ok:false}));
 if(r.ok!==false)load();else toast('删除失败',false);
}
async function ciLearn(src,name){
 const who=await dlgPrompt({title:'学习「'+name+'」',body:'要让机器人重点学习谁的说话风格？<br>留空 = 学习整体氛围与主要说话人。',placeholder:'说话人名字（可留空）',okText:'开始学习'});
 if(who===null)return;
 toast('机器人正在消化记录（约 30-90 秒）…');
 const r=await api('/api/chatimport/learn',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({source:src,session:name,who:who||''})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false){toast(r.error||'学习失败',false);return}
 const ps=await api('/api/personas').catch(()=>({personas:[]}));
 const exist=(ps.personas||[]).map(x=>x.name);
 const suggest=r.persona_name||'';
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog" style="max-width:640px"><h3>学习结果 → 人设草稿</h3><div class="dlg-body">'
 +'<div class="k" style="margin-bottom:4px">人设名'+(exist.includes(suggest)?'（<b style="color:var(--err)">与现有人设重名，保存将覆盖</b>）':'')+'</div><input id="ci-pname" value="'+esc(suggest)+'" style="width:60%">'
 +'<div class="k" style="margin:8px 0 4px">人设卡正文（可编辑）</div><textarea id="ci-ptext" rows="12" style="width:100%;resize:vertical;font-size:13px">'+esc(r.persona)+'</textarea>'
 +'<div class="k" style="margin:8px 0 4px">候选记忆（勾选后写入长期记忆；需填关联对象）</div><div id="ci-mems" style="max-height:140px;overflow:auto">'+(r.memories||[]).map((x,i)=>'<label style="display:flex;gap:6px;align-items:flex-start;margin:3px 0"><input type="checkbox" checked data-i="'+i+'"> <span class="k">'+esc(x)+'</span></label>').join('')+'</div>'
 +'<div style="display:flex;gap:8px;margin-top:8px;align-items:center"><span class="k" style="flex:none">记忆关联</span><input id="ci-mid" placeholder="QQ号/群号（不填则不写记忆）" style="flex:1"></div>'
 +'</div><div class="dlg-btns"><button class="act ghost">取消</button><button class="act">保存人设</button></div></div>';
 document.body.appendChild(m);
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.onclick=e=>{if(e.target===m)close()};
 m.querySelector('.dlg-btns .act').onclick=async()=>{
  const pname=document.getElementById('ci-pname').value.trim();
  const ptext=document.getElementById('ci-ptext').value.trim();
  if(!pname||ptext.length<20){toast('人设名与正文不能为空/过短',false);return}
  if(exist.includes(pname)){
   const old=(ps.personas||[]).find(x=>x.name===pname);
   if(!await dlgConfirm({title:'覆盖人设「'+pname+'」',body:'已存在同名的人设卡（'+((old&&old.notes)||'')+'…）。<br><b>覆盖后旧内容将丢失，确定？</b>',okText:'覆盖保存',danger:true}))return;
  }
  const sv=await api('/api/personas/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:pname,text:ptext})}).catch(()=>({ok:false}));
  if(sv.ok===false){toast('人设保存失败',false);return}
  toast('人设「'+pname+'」已保存（人设页可启用）');
  const mid=document.getElementById('ci-mid').value.trim();
  const picked=[...document.querySelectorAll('#ci-mems input:checked')].map(cb=>(r.memories||[])[+cb.dataset.i]).filter(Boolean);
  if(mid&&/^\d{5,12}$/.test(mid)&&picked.length){
   for(const t of picked){await api('/api/memory/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({scope:'contact',id:mid,text:t})}).catch(()=>{})}
   toast('已写入 '+picked.length+' 条记忆');
  }
  close();load()};
}
async function biliRun(){
 const r=await api('/api/bili/run',{method:'POST'}).catch(e=>({ok:false,error:e}));
 if(r.ok===false){toast(r.error||'触发失败',false);return}
 toast('已在后台刷一轮，稍后看运行日志 AGENT_BILI_*')}
async function editMemo(idx){
 const d=await api('/api/memory');
 const it=(d.items||[]).find(x=>x.idx===idx);if(!it)return;
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>编辑记忆</h3>'
  +'<div class="dlg-body">修改这条记忆的类型、对象或内容，保存后机器人下一轮对话即用新记忆。</div>'
  +'<div style="display:flex;gap:8px;margin-top:12px;align-items:center">'
  +'<select class="mini"><option value="group" '+(it.scope==='group'?'selected':'')+'>群</option><option value="contact" '+(it.scope==='contact'?'selected':'')+'>联系人</option></select>'
  +'<input value="'+esc(String(it.id))+'" placeholder="群号/QQ号" style="width:130px">'
  +'</div><textarea rows="4" style="width:100%;margin-top:10px;resize:vertical" maxlength="300">'+esc(it.text)+'</textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">保存</button></div></div>';
 document.body.appendChild(m);
 const sel=m.querySelector('select'),cid=m.querySelector('input'),ta=m.querySelector('textarea');
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  if(!/^\d{5,12}$/.test(cid.value.trim())||!ta.value.trim()){toast('对象需为群号/QQ号，内容不能为空',false);return}
  close();
  const r=await saveKV('/api/memory/update',{idx:+idx,scope:sel.value,id:cid.value.trim(),text:ta.value.trim()},'记忆已更新（即时生效）');
  if(r.ok!==false)load()};
 m.onclick=e=>{if(e.target===m)close()};
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 setTimeout(()=>{ta.focus()},30)}
async function delMemo(idx){
 if(!await dlgConfirm({title:'删除记忆',body:'删除这条记忆？机器人将不再记得此事（不可恢复）。',okText:'删除',danger:true}))return;
 const r=await saveKV('/api/memory/delete',{idx:+idx},'记忆已删除（即时生效）');
 if(r.ok!==false)load()}
async function addMemo(){
 const m=document.createElement('div');m.className='dlg-mask';
 m.innerHTML='<div class="dlg" role="dialog"><h3>手动新增记忆</h3>'
  +'<div class="dlg-body">给指定群或联系人写入一条记忆，机器人与其对话时会记得。例如：选群 → 输入群号 →「周三有小组作业讨论」。</div>'
  +'<div style="display:flex;gap:8px;margin-top:12px;align-items:center">'
  +'<select class="mini"><option value="group">群</option><option value="contact">联系人</option></select>'
  +'<input placeholder="群号/QQ号" style="width:130px">'
  +'</div><textarea rows="3" style="width:100%;margin-top:10px;resize:vertical" maxlength="300" placeholder="记忆内容（不超过300字）"></textarea>'
  +'<div class="dlg-btns"><button class="act ghost">取消</button><button class="act">写入</button></div></div>';
 document.body.appendChild(m);
 const sel=m.querySelector('select'),cid=m.querySelector('input'),ta=m.querySelector('textarea');
 const close=()=>m.remove();
 m.querySelector('.dlg-btns .ghost').onclick=close;
 m.querySelector('.dlg-btns .act:not(.ghost)').onclick=async()=>{
  if(!/^\d{5,12}$/.test(cid.value.trim())||!ta.value.trim()){toast('对象需为群号/QQ号，内容不能为空',false);return}
  close();
  const r=await saveKV('/api/memory/add',{scope:sel.value,id:cid.value.trim(),text:ta.value.trim()},'记忆已写入（即时生效）');
  if(r.ok!==false)load()};
 m.onclick=e=>{if(e.target===m)close()};
 m.onkeydown=e=>{if(e.key==='Escape')close()};
 setTimeout(()=>cid.focus(),30)}
async function clearMem(){if(!await dlgConfirm({title:'清空记忆流水',body:'确认清空记忆流水？此操作不可恢复。',okText:'清空',danger:true}))return;await api('/api/memory/clear',{method:'POST'});toast('记忆流水已清空');load()}
let _curPool=null;
let _stPools=[];
let _stPoolCount=0;
async function vStickers(){
 const d=await api('/api/stickers');
 const pools=d.pools||[{id:'_global',label:'通用库'}];
 let cur=_curPool&&pools.find(x=>x.id===_curPool)?_curPool:null;
 if(!cur)cur=(d.pools&&d.pools.find(x=>x.id===(d.pool||'_global')))?(d.pool||'_global'):(d.fav_pool||'_global');
 _curPool=cur;_stPools=pools;
 const sel=pools.map(x=>`<option value="${esc(x.id)}" ${x.id===cur?'selected':''}>${esc(x.label)}</option>`).join('');
 const others=pools.filter(x=>x.id!==cur);
 const selOther=others.map(x=>`<option value="${esc(x.id)}">${esc(x.label)}</option>`).join('');
 const items=_curPool===(d.pool||'_global')?d.items:(await api('/api/stickers?pool='+encodeURIComponent(cur))).items;
 const rows=stickerRows(items||[],cur);
 _stPoolCount=(items||[]).length;
 const rv=await api('/api/reply-config').catch(()=>({}));
 const ratePct=Math.round(((typeof rv.sticker_rate_prob==='number'?rv.sticker_rate_prob:0.3))*100);
 const menuCap=(typeof rv.sticker_menu_cap==='number'&&rv.sticker_menu_cap>0)?rv.sticker_menu_cap:0;
 $('#view').innerHTML=head('表情包分库管理：机器人选表情 = 当前人设库 + 通用库 + QQ收藏库（收藏库可开关）')+
 `${d.fav_pool?`<div class="card"><label class="master"><input type="checkbox" ${d.fav_enabled!==false?'checked':''} onchange="toggleFavPool(this.checked)">
  <span><b>QQ收藏表情参与回复</b><div class="k" style="margin-top:3px">关闭后机器人选表情时只用人设库和通用库；收藏库数据与同步功能保留，随时可再开启（下一轮回复即生效）</div></span></label></div>`:''}
 <div class="card"><label class="master"><input type="checkbox" id="srateon" ${rv.sticker_rate_enabled?'checked':''} onchange="saveStickerRate(this.checked)">
  <span><b>表情包使用频率</b><div class="k" style="margin-top:3px">开启后按概率随语境使用表情包：没掷中的消息不提供表情菜单、也不会发表情（主人明确要表情时不受这个概率限制）。<b id="srateval">${ratePct}%</b>（100%也不保证每句都发——没有贴合语境的表情宁可不发）</div></span></label>
  <div id="sratectl" style="display:flex;gap:8px;align-items:center;margin-top:8px;${rv.sticker_rate_enabled?'':'opacity:.45'}">
   <input type="range" id="srateslide" min="0" max="100" value="${ratePct}" style="flex:1" ${rv.sticker_rate_enabled?'':'disabled'} oninput="stickerRatePaint(this.value)" onchange="saveStickerRate(undefined,this.value)">
   <input type="number" id="sratenum" min="0" max="100" value="${ratePct}" style="width:64px" ${rv.sticker_rate_enabled?'':'disabled'} oninput="stickerRatePaint(this.value)" onchange="saveStickerRate(undefined,this.value)">
  </div>
  <div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line);display:flex;gap:8px;align-items:center">
   <span class="k">每库最多注入：<input type="number" id="smenucap" min="0" max="200" value="${menuCap}" style="width:64px" onchange="saveStickerMenuCap(this)"> 张（0 = 不限，库里有多少给模型看多少）</span>
  </div></div>
 <div class="card">
 <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
  <select id="stpool">${sel}</select>
  <input id="sttags" placeholder="标签（中英文逗号、顿号、空格分隔均可）" style="width:180px">
  <input id="stdesc" placeholder="描述" style="width:160px">
  <label style="margin:0"><input type="file" id="stfile" accept=".jpg,.jpeg,.png,.gif,.webp,.bmp" multiple></label>
  <button class="act" style="margin:0" onclick="uploadStickers()">上传到当前库</button>
  <button class="act ghost" style="margin:0" onclick="syncQQ()">同步 QQ 收藏表情到当前库</button>
  <span style="display:inline-flex;gap:6px;align-items:center">
   <span class="k">同步当前表情库到：</span>
   <select id="stsyncto">${selOther}</select>
   <button class="act ghost" style="margin:0" ${others.length?'':'disabled'} onclick="syncPools()">同步</button>
   ${others.length?'':'<span class="k">没有其他表情库</span>'}
  </span>
 </div>
 <table style="margin-top:14px"><tr><th>预览</th><th>ID</th><th>备注</th><th>标签</th><th>使用</th><th>操作</th></tr>${rows||'<tr><td colspan=6 class="k">库为空</td></tr>'}</table></div>`;
 $('#stpool').onchange=()=>{_curPool=$('#stpool').value;loadStickerPool(_curPool)};
}
function stickerRows(items,pool){
 return items.map(s=>`<tr>
  <td><img src="/api/stickers/thumb?pool=${encodeURIComponent(pool)}&id=${s.id}&tk=${encodeURIComponent(UI_TOKEN)}" style="height:44px;max-width:64px;object-fit:contain;border-radius:6px;background:var(--tint)" loading="lazy" onerror="this.style.visibility='hidden'"></td>
  <td class="mono">${esc(String(s.id))}</td><td>${esc(s.desc||'')}</td><td>${esc((s.tags||[]).join(', '))}</td><td class="mono">用过${s.uses||0}次</td>
  <td><button class="act ghost" style="margin:0" onclick="editSticker(${s.id},'${esc(pool)}')">备注</button>
  <button class="act ghost danger" style="margin:0" onclick="delSticker(${s.id},'${esc(pool)}')">删除</button></td></tr>`).join('');
}
async function loadStickerPool(pool){const r=await api('/api/stickers?pool='+encodeURIComponent(pool));
 _stPoolCount=(r.items||[]).length;
 document.querySelector('#view table').innerHTML='<tr><th>预览</th><th>ID</th><th>备注</th><th>标签</th><th>使用</th><th>操作</th></tr>'+(stickerRows(r.items||[],pool)||'<tr><td colspan=6 class="k">库为空</td></tr>');}
async function uploadStickers(){
 const files=$('#stfile').files;if(!files.length){toast('请先选择图片',false);return}
 const pool=$('#stpool').value;const tags=$('#sttags').value;const desc=$('#stdesc').value;let okN=0,failN=0;
 for(const f of files){
  try{
   const b64=await new Promise((res,rej)=>{
    const rd=new FileReader();
    rd.onload=()=>{try{
      const url=String(rd.result);const b64part=url.slice(url.indexOf(',')+1);
      res(b64part);
     }catch(e){rej(e)}};
    rd.onerror=()=>rej(rd.error||new Error('读取失败'));
    rd.readAsDataURL(f);
   });
   const r=await api('/api/stickers/upload',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({pool,filename:f.name,data_b64:b64,tags,desc})});
   if(r.ok)okN++;else{failN++;toast('上传失败: '+(r.error||'')+'（'+f.name+'）',false)}
  }catch(e){failN++;toast('读取失败: '+f.name,false)}
 }
 if(okN)toast('已上传 '+okN+' 张到 '+(pool==='_global'?'通用库':pool)+(failN?('，失败 '+failN):''));
 load();
}
async function editSticker(id,pool){
 const r=await api('/api/stickers?pool='+encodeURIComponent(pool));
 const it=(r.items||[]).find(x=>x.id===id);if(!it)return;
 const desc=await dlgPrompt({title:'编辑表情 · 备注',body:'备注（给机器人的使用提示，可留空）：\n例如：对方难过时发的安慰图 / 胜利嘲讽专用',value:it.desc||'',okText:'下一步'});
 if(desc===null)return;
 const tagsStr=await dlgPrompt({title:'编辑表情 · 标签',body:'标签（中英文逗号/顿号/空格分隔均可；点取消=保持原标签不动）：\n例如：开心,猫猫',value:(it.tags||[]).join(','),okText:'保存'});
 const body={pool,id,desc:desc};
 if(tagsStr!==null)body.tags=tagsStr.split(/[,，]/).map(x=>x.trim()).filter(Boolean);
 const res=await api('/api/stickers/update',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify(body)});
 toast(res.ok?'已保存，机器人下次选表情即可感知':'保存失败: '+(res.error||''),res.ok===false);load();
}
async function delSticker(id,pool){if(!await dlgConfirm({title:'删除表情',body:'删除表情包 #'+id+'？',okText:'删除',danger:true}))return;await api('/api/stickers/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({id:+id,pool})});toast('已删除');load()}
async function toggleFavPool(on){const r=await api('/api/stickers/fav-toggle',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:on})});toast(r.ok?(on?'QQ收藏表情已启用（已生效，参与选表情）':'QQ收藏表情已停用（已生效）'):'保存失败: '+(r.error||''),r.ok!==false);load()}
async function syncQQ(){
 toast('同步中：拉取收藏表情并下载（可能需要几十秒）…');
 try{
  const r=await api('/api/stickers/sync-qq',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pool:$('#stpool').value,count:100})});
  toast(r.ok?('同步完成：新增 '+r.added+' 张（拉取 '+r.fetched+'，失败 '+r.failed+'，重复自动跳过）'):('同步失败: '+(r.error||'')),r.ok!==false);load();
 }catch(e){toast('同步失败: '+e,false)}
}
function stPoolLabel(id){const p=(_stPools||[]).find(x=>x.id===id);return p?p.label:(id==='_global'?'通用库':id)}
async function syncPools(){
 const from=_curPool,to=$('#stsyncto').value;
 if(!to||to===from){toast('没有其他表情库',false);return}
 const n=_stPoolCount;
 if(!await dlgConfirm({title:'同步表情库',body:'把「'+esc(stPoolLabel(from))+'」里的 '+n+' 张表情复制到「'+esc(stPoolLabel(to))+'」？内容相同的会跳过，不会删除或覆盖「'+esc(stPoolLabel(to))+'」里的任何表情。',okText:'同步'}))return;
 // 照 QQ/微信导出的做法接进度卡：POST 立即回 {task:id}，卡片轮询到结束；
 // 失败（含参数不合法/目标库不存在）在卡片上如实显示
 const r=await runTask('同步表情库','/api/stickers-sync',{from,to});
 if(r&&r.ok!==false){
  toast('已复制 '+r.copied+' 张到「'+stPoolLabel(to)+'」，跳过 '+r.skipped+' 张（已存在）'+(r.missing?('，'+r.missing+' 张文件缺失已跳过'):''));
  load();
 }
}
function stickerRatePaint(v){
 v=Math.max(0,Math.min(100,parseInt(v)||0));
 $('#srateslide').value=v;$('#sratenum').value=v;
 const t=document.getElementById('srateval');if(t)t.textContent=v+'%';
}
function stickerRateEnable(on){
 const ctl=document.getElementById('sratectl');
 if(ctl)ctl.style.opacity=on?'1':'.45';
 ['srateslide','sratenum'].forEach(id=>{const el=document.getElementById(id);if(el)el.disabled=!on});
}
async function saveStickerRate(on,probPct){
 const body={};
 if(on!==undefined)body.sticker_rate_enabled=!!on;
 if(probPct!==undefined)body.sticker_rate_prob=Math.max(0,Math.min(100,parseInt(probPct)||0))/100;
 await saveKV('/api/reply-config',body,'表情包使用频率已保存（下一条消息生效）');
 if(on!==undefined)stickerRateEnable(on);
}
async function saveStickerMenuCap(el){
 const n=Math.max(0,Math.min(200,parseInt(el.value)||0));
 const r=await saveKV('/api/reply-config',{sticker_menu_cap:n},'每库注入上限已保存（下一条消息生效）');
 if(r&&r.ok!==false)el.value=n;   // 保存成功才把钳过的值写回：失败时框里保留原值，与失败提示一致
}
/* ---- 长任务进度卡：runTask(label, url, body) → 右下角任务卡轮询直至完成 ----
   后端约定：POST 返回 {task: id}；GET /api/task/status?id= → {phase,pct,msg,done,ok,result} */
const _PHASE_TXT={download:'下载',export:'导出',store:'解析入库',install:'安装',sync:'同步',backup:'备份',starting:'准备',done:'完成',error:'失败'};
function _phaseTxt(p){return _PHASE_TXT[p]||p||''}
async function runTask(label,url,body){
 let st=document.getElementById('taskbox');
 if(!st){st=document.createElement('div');st.id='taskbox';
  st.style.cssText='position:fixed;right:16px;bottom:16px;z-index:9999;max-width:340px';
  document.body.appendChild(st)}
 const card=document.createElement('div');card.className='card';
 card.style.cssText='margin-top:8px;box-shadow:0 4px 16px rgba(0,0,0,.25)';
 const t0=Date.now();
 card.innerHTML='<div class="k" style="display:flex;gap:8px;align-items:center"><b>'+esc(label)+'</b><span class="k taskphase" style="margin-left:auto"></span></div>'
 +'<div style="height:6px;border-radius:3px;background:var(--line);margin-top:8px;overflow:hidden"><div class="taskbar" style="height:100%;width:0%;border-radius:3px;background:var(--accent,#4a7dff);transition:width .4s"></div></div>'
 +'<div class="k taskmsg" style="margin-top:6px;font-size:12px"></div>';
 st.appendChild(card);
 const set=(phase,pct,msg)=>{card.querySelector('.taskbar').style.width=(pct||0)+'%';
  card.querySelector('.taskphase').textContent=_phaseTxt(phase)+(pct?' '+pct+'%':'')+' · '+Math.round((Date.now()-t0)/1000)+'s';
  if(msg)card.querySelector('.taskmsg').textContent=msg};
 set('starting',0,'');
 const r=await api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})}).catch(()=>({ok:false,error:'请求失败'}));
 if(r.ok===false||!r.task){card.remove();return r}
 const tid=r.task;
 return new Promise(res=>{
  let miss=0;   // 连续查不到状态的次数（任务记录不在了，或界面服务没响应）
  const iv=setInterval(async()=>{
   const s=await api('/api/task/status?id='+encodeURIComponent(tid)).catch(()=>null);
   // 任务记录不在了（界面服务重启过、或被挤出最近几条）：连续 5 次查不到就
   // 停止轮询并在卡上说明，不再无限转圈
   if(!s||(s.ok===false&&!('done' in s))){if(++miss<5)return;
    clearInterval(iv);set('error',100,'任务记录查不到了（界面服务可能重启过）');
    setTimeout(()=>card.remove(),8000);res({ok:false,error:'任务记录查不到了（界面服务可能重启过）'});return}
   miss=0;
   if(!s.done){set(s.phase,s.pct,s.msg);return}
   clearInterval(iv);set(s.phase,100,s.ok?'完成':'失败：'+((s.result||{}).error||''));
   setTimeout(()=>card.remove(),s.ok?3500:8000);
   res(s.result||{ok:s.ok})
  },1200)})
}
load(); setInterval(()=>{if(TAB==='status')load()},10000);
/* ---- 沙盒试聊（WP-35）：不接 QQ 在管理台里跟机器人对话 ----
   纯文本渲染用 textContent；运行中每 1.5 秒拉一次新事件；切到别的视图就停
   （导航处的 _sbTimer 清理）。启动/收尾都在后端后台线程里做，这里只按状态
   轮询（starting / 停止中最坏要等约 60–70 秒，绝不挂着一个请求干等）。 */
let _sbTimer=null;
let _sb={seq:0,sentAt:0,hintShown:false,stopMode:''};
function sbClearTimer(){if(_sbTimer){clearInterval(_sbTimer);_sbTimer=null}}
// 沙盒端点全是 POST（管理台新端点的规矩；端点只挂在 do_POST 上）：统一走这里，
// 免得哪一处漏了 method 被 fetch 当成 GET 发出去（独立审查 2026-12-19 查出过：
// 三处取状态没带 method，页面永远拿不到状态）
async function sbApi(p,body){return api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})}
function sbHead(){return head('不接 QQ，在本机试聊')}
const SB_INFO='<div class="card"><div style="font-weight:600">沙盒模式：这里的对话走的是你配置的模型、消耗额度，但不会发到真实 QQ。</div>'
 +'<div class="k" style="margin-top:6px">沙盒用的是本机的人设、模型与对话设置；插件和会对外做事的功能（任务转交、设备操控、联网搜索、画图等）在沙盒里不启用，定时与主动消息也不会从本机带进来。</div></div>';
function sbMsgRow(ev){
 const row=document.createElement('div');
 row.style.cssText='display:flex;margin:4px 0;justify-content:'+(ev.role==='user'?'flex-end':'flex-start');
 const b=document.createElement('div');
 b.style.cssText='max-width:78%;white-space:pre-wrap;word-break:break-word;padding:6px 10px;border-radius:8px;'
  +(ev.role==='user'?'background:var(--tint);':'background:var(--line);');
 b.textContent=String(ev.text??'');
 row.appendChild(b);return row}
function sbAppendEvent(ev){
 const box=document.getElementById('sbMsgs');if(!box)return;
 box.appendChild(sbMsgRow(ev));
 if(ev.role==='bot')_sb.hintShown=true;
 box.scrollTop=box.scrollHeight}
function sbPaintHint(){
 const box=document.getElementById('sbMsgs');if(!box)return;
 if(_sb.sentAt>0&&!_sb.hintShown&&Date.now()-_sb.sentAt>60000&&!document.getElementById('sbHint')){
  const d=document.createElement('div');d.id='sbHint';
  d.className='k';d.style.cssText='color:var(--dim);margin-top:6px';
  d.textContent='还没有回应：模型可能较慢，或者密钥不可用';
  box.appendChild(d);box.scrollTop=box.scrollHeight}}
function sbWireInput(){
 const ta=document.getElementById('sbInput');if(!ta)return;
 // 回车发送、Shift+回车换行；输入法选字时的回车（isComposing）不发送
 ta.onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();sbSend()}};
}
async function vSandbox(){
 sbClearTimer();
 const st=await sbApi('/api/sandbox/status').catch(()=>({ok:false}));
 const kl=(await api('/api/keys').catch(()=>({keys:[]}))).keys||[];
 const state=(st&&st.state)||'stopped';
 let body='';
 if(!(kl.length>0)){
  body='<div class="card"><div class="k">先在「模型管理」里配好模型密钥</div>'
   +'<div style="margin-top:8px"><button class="act" onclick="goTab(\'models\')">去模型管理</button></div></div>';
 }else if(state==='running'){
  body='<div class="card" id="sbChat"><div id="sbMsgs" style="max-height:52vh;overflow-y:auto"></div>'
   // 全局 textarea 样式带 min-height:260px，输入框自己归零才是「两行」（真实浏览器里查出的）
   +'<textarea id="sbInput" rows="2" maxlength="300" style="width:100%;margin-top:8px;resize:vertical;min-height:0" placeholder="跟她说句话（回车发送，Shift+回车换行）"></textarea>'
   +'<div style="margin-top:8px;display:flex;gap:8px;flex-wrap:wrap">'
   +'<button class="act" onclick="sbSend()">发送</button>'
   +'<button class="act ghost" onclick="sbRestart()">重新开始</button>'
   +'<button class="act ghost danger" onclick="sbStop()">结束试聊</button></div></div>';
 }else if(state==='starting'){
  body='<div class="card"><div class="k">正在启动沙盒…</div></div>';
 }else if(state==='error'){
  body='<div class="card" style="border:1px solid var(--err)"><div class="k">沙盒没有启动：'+esc(String((st&&st.error)||''))+'</div>'
   +'<div style="margin-top:8px"><button class="act" onclick="sbStart()">重试</button></div></div>';
 }else{
  body='<div class="card"><button class="act" onclick="sbStart()">开始试聊</button></div>';
 }
 $('#view').innerHTML=sbHead()+SB_INFO+body;
 if(kl.length>0&&state==='running'){
  const h=await sbApi('/api/sandbox/history',{since:0}).catch(()=>null);
  _sb.seq=(h&&h.seq)||0;
  for(const ev of ((h&&h.events)||[]))sbAppendEvent(ev);
  _sb.hintShown=((h&&h.events)||[]).some(e=>e.role==='bot');
  sbWireInput();
 }
 if(kl.length>0&&(state==='running'||state==='starting'))_sbTimer=setInterval(sbPoll,1500);
}
async function sbPoll(){
 if(TAB!=='sandbox')return;
 const st=await sbApi('/api/sandbox/status').catch(()=>null);
 if(!st||st.ok===false)return;
 if(st.state==='running'){
  if(!document.getElementById('sbMsgs')){sbClearTimer();load();return}
  const h=await sbApi('/api/sandbox/history',{since:_sb.seq}).catch(()=>null);
  if(h&&h.events){for(const ev of h.events){if((ev.seq||0)>_sb.seq){_sb.seq=Math.max(_sb.seq,ev.seq||0);sbAppendEvent(ev)}}}
  sbPaintHint();
 }else{
  // starting→running、任意→stopped/error：整页重画（重画里按新状态重挂轮询）
  const done=_sb.stopMode;
  sbClearTimer();
  if(done==='restart'&&st.state==='stopped'){_sb.stopMode='';await sbStart();return}
  load();
  if(done==='stop'&&st.state==='stopped'){
   _sb.stopMode='';
   toast('沙盒已结束，这次对话的记录已清除');
  }
 }
}
async function sbStart(){
 sbClearTimer();
 _sb.seq=0;_sb.sentAt=0;_sb.hintShown=false;
 $('#view').innerHTML=sbHead()+SB_INFO+'<div class="card"><div class="k">正在启动沙盒…</div></div>';
 await sbApi('/api/sandbox/start').catch(()=>{});
 _sbTimer=setInterval(sbPoll,1500);
}
async function sbStop(){
 sbClearTimer();
 _sb.stopMode='stop';
 _sb.seq=0;_sb.sentAt=0;_sb.hintShown=false;
 $('#view').innerHTML=sbHead()+SB_INFO+'<div class="card"><div class="k">正在结束…</div></div>';
 await sbApi('/api/sandbox/stop').catch(()=>{});
 _sbTimer=setInterval(sbPoll,1500);
}
async function sbRestart(){
 sbClearTimer();
 _sb.stopMode='restart';
 _sb.seq=0;_sb.sentAt=0;_sb.hintShown=false;
 $('#view').innerHTML=sbHead()+SB_INFO+'<div class="card"><div class="k">正在结束…</div></div>';
 await sbApi('/api/sandbox/stop').catch(()=>{});
 _sbTimer=setInterval(sbPoll,1500);
}
async function sbSend(){
 const ta=document.getElementById('sbInput');if(!ta)return;
 const t=ta.value.trim();if(!t)return;
 const r=await sbApi('/api/sandbox/send',{text:t}).catch(()=>null);
 if(!r||r.ok===false){toast('发送失败: '+((r&&r.error)||'网络错误'),false);return}
 ta.value='';
 _sb.sentAt=Date.now();_sb.hintShown=false;
 const hint=document.getElementById('sbHint');if(hint)hint.remove();
 sbPoll();
}
function guideToggle(){window._guideOpen=!(window._guideOpen===true);load()}
