'use strict';
const $ = id => document.getElementById(id);
const states = {SHORT_SALE_WAIT:'等待融券條件',WAIT_ENTRY:'等待進場',ENTRY_PENDING:'進場待確認',EXTERNAL_RECONCILE:'成交已收 · 自動核對中',EXIT_WATCH:'等待停利／停損觸價',TP_PENDING:'停利限價已掛單',WAIT_EXIT_QUOTE:'等待有效行情',WAIT_MARKET_EXIT:'等待可用委託',STOP_ROD_PENDING:'停損限價已掛單',IOC_PENDING:'限價 IOC 出場中',MARKET_EXIT_PENDING:'市價 IOC 出場中',MARKET_ROD_PENDING:'市價 ROD 出場中',EXTREME_PENDING:'限價 ROD 出場中',MANUAL_REVIEW:'人工接手',CLOSE_REMAINDER:'收盤未平倉',CLOSED:'已了結'};
const orderStates = {WORKING:'委託中',PARTIAL:'部分成交',WAIT_ACK:'等待單號',CANCEL_PENDING:'撤單待確認',WAIT_FILL_DETAILS:'終態待成交明細',FILLED:'已成交',CANCELLED:'已取消',REJECTED:'已拒絕'};
const purposes = {ENTRY:'進場',TP:'停利',STOP_ROD:'停損限價 ROD',IOC:'停損 IOC',MARKET_ROD:'市價 ROD 出場',EXTREME:'停板限價 ROD 出場'};
const purposeText=order=>{
  if(order.paper_fill)return '指定價建倉';
  if(order.purpose==='TIMED_ROD')return '限定時間出場 · '+(order.side==='LONG'?'賣一':'買一')+'限價 ROD';
  if(order.exit_stage==='CLOSING')return order.short_sale_reference?'最後一盤 · 限空券賣 ROD':'最後一盤 · 停板限價 ROD';
  return order.exit_trigger?.reason==='LIMIT_GUARD'&&order.purpose==='IOC'?'停板保護 · 市價 IOC':(purposes[order.purpose]||order.purpose);
};
const timedExitStates={
  TIMED_ROD_PENDING:'限定時間出場 · 最佳一檔',
  TIMED_ROD_WAIT_DEPTH:'限定時間出場 · 等待有效一檔',
  CLOSING_RECONCILE:'13:25 交接 · 等待原單核對',
  CLOSING_ROD_PENDING:'最後一盤 · 停板限價委託'
};
const positionType = u => ({CASH:'現股',CASH_SELLING:u.origin==='external'&&u.entry_order_class!=='9'?'現股':'現股先賣',MARGIN:'融資',MARGIN_DayTrade:'融資',SHORT_SELLING:'融券',SHORT_DayTrade:'融券'}[u.entry_cond]||'交易別待確認');
const reportCondition = code => ({0:'現股',7:'當沖融資',8:'當沖融券',9:'現股先賣'}[code]||code||'—');
const orderStatus = o => o.rejection_message?'委託失敗 · '+o.rejection_message:o.send_state==='not_sent'?'未送出 · 本機撤回':o.status==='WAIT_ACK'&&o.send_state==='queued'?'等待送出':orderStates[o.status]||o.status;
function monitorState(broker){return broker?.monitoring||{status:'unverified',active:false,message:'尚未確認自動出場狀態，請重新開啟工作台',reason:'介面與監控引擎版本尚未一致，請重新開啟程式並確認帳號與帳務。',attempt:0,max_attempts:3}}
const labels = {'/api/open':'送出進場委託','/api/reconcile':'核對委託與庫存','/api/reconnect':'恢復連線與核對','/api/disconnect':'中斷測試連線','/api/cancel':'撤銷剩餘委託','/api/finish':'處理剩餘成交','/api/control':'更新行情監控','/api/quote':'更新股票行情','/api/new':'建立新帳本','/api/import-csv':'驗證並匯入行情','/api/fault':'套用異常情境','/api/export':'匯出帳本'};
const fmt = (n,d=0) => Number(n||0).toLocaleString('zh-TW',{maximumFractionDigits:d,minimumFractionDigits:d});
const signed = n => (Number(n)>0?'+':Number(n)<0?'−':'')+'$'+fmt(Math.abs(Number(n)));
const cls = n => Number(n)>0?'positive':Number(n)<0?'negative':'';
const esc = s => String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const delay = ms => new Promise(resolve=>setTimeout(resolve,ms));
const uid = () => crypto.randomUUID();
function shiftDecimal(value, places){
  let text=String(value).trim();if(text.startsWith('.'))text='0'+text;if(!/^\d+(\.\d+)?$/.test(text))throw Error('百分比請填非負數字');
  const [whole,fraction='']=text.split('.');let digits=whole+fraction,index=whole.length+places;
  if(index<=0){digits='0'.repeat(1-index)+digits;index=1}
  if(index>=digits.length)digits+='0'.repeat(index-digits.length);
  const integer=digits.slice(0,index).replace(/^0+(?=\d)/,'')||'0',decimal=digits.slice(index).replace(/0+$/,'');
  return integer+(decimal?'.'+decimal:'');
}
let state, token='', instance='', polling=null, selected='', lastSymbol='', lastRun='', previewSerial=0, previewTimer;
let busy=false, operation=null, operationStart=0, lastActivity=null, backendGone=false, instanceChanged=false, closing=false, shutdownWatch=null, shutdownObserved='';
let view='bubbles',activityKey='',dismissedActivityKey='',messageTimer=null;
const bubbles=new Map();
let bubbleRun='';
const bubbleField=Aquarium.install($('bubbles'));
let selectedControl=null,workingSignature='',settingsRun='';
let simulationBook='',seenSimulationExits=new Set(),simulationHistorySignature=null;
const hybridMode=()=>state?.broker?.startup_mode==='hybrid';
const accountMode=()=>hybridMode()||state?.broker?.startup_mode==='broker';
const paperMode=()=>state?.broker?.startup_mode==='paper'&&['offline','paper'].includes(state.mode)&&!state.broker.read_only;
let paperFillRun=null;
const directEntry=()=>paperMode()&&paperFillRun===state.run_id;
const entryPriceType=()=>directEntry()?'LMT':$('price-type').value;
labels['/api/paper-position']='指定價建倉';
labels['/api/paper-etf']='新增模擬 ETF';
labels['/api/order-control']='核對並撤銷委託';
labels['/api/book-recovery']='核對續抱與重建帳本資料';
const monitorPanel=document.querySelector('.position-panel'), recordsPanel=document.querySelector('.records'), reportPanel=$('broker-reports'),workingPanel=$('working-panel');
const showcasePanel=$('showcase-panel');
let showcaseActive=false;
const workArea=document.createElement('div');workArea.className='work-area';
const deskNav=document.createElement('nav');deskNav.className='desk-tabs';deskNav.setAttribute('aria-label','工作區');
deskNav.innerHTML='<button data-workspace="monitor" class="selected" aria-pressed="true">部位監控</button><button data-workspace="working" aria-pressed="false">在途委託</button><button data-workspace="records" aria-pressed="false">帳本與紀錄</button><button data-workspace="reports" aria-pressed="false">券商回報</button><span class="desk-note">依成交回報監控部位</span><button id="entry-toggle" hidden class="entry-toggle" aria-expanded="false" aria-controls="entry-panel">＋ 新增進場委託</button>';
monitorPanel.before(workArea);workArea.append(deskNav,monitorPanel,workingPanel,recordsPanel,reportPanel,showcasePanel);recordsPanel.hidden=true;
const showcase=Showcase.mount(showcasePanel,{onReturn(){selectWorkspace('monitor');$('initial-mode-showcase').focus()}});
function toggleEntry(expanded){
  if(expanded&&!paperMode())return;
  document.body.classList.toggle('entry-collapsed',!expanded);
  if(expanded)expandCanvas(false);
  $('entry-toggle').setAttribute('aria-expanded',String(expanded));
  $('entry-toggle').textContent=expanded?'收起下單區 ←':'＋ 新增進場委託';
  Aquarium.schedule();
}
function expandCanvas(expanded){
  document.body.classList.toggle('canvas-expanded',expanded);
  $('canvas-expand').setAttribute('aria-expanded',String(expanded));
  $('canvas-expand').textContent=expanded?'返回工作台':'放大畫布';
  const entryShown=!expanded&&!document.body.classList.contains('entry-collapsed');
  $('entry-toggle').setAttribute('aria-expanded',String(entryShown));
  $('entry-toggle').textContent=entryShown?'收起下單區 ←':'＋ 新增進場委託';
  Aquarium.schedule();
}
function selectWorkspace(page){
  if(page==='showcase'&&state?.broker?.startup_mode)return;
  showcaseActive=page==='showcase';document.body.classList.toggle('showcase-mode',showcaseActive);showcasePanel.hidden=!showcaseActive;
  if(showcaseActive&&$('initial-mode-dialog').open)$('initial-mode-dialog').close();
  showcase.setActive(showcaseActive);
  if(page!=='monitor')expandCanvas(false);
  monitorPanel.hidden=page!=='monitor';recordsPanel.hidden=page!=='records';reportPanel.hidden=page!=='reports';workingPanel.hidden=page!=='working';
  deskNav.querySelectorAll('[data-workspace]').forEach(b=>{const selected=b.dataset.workspace===page;b.classList.toggle('selected',selected);b.setAttribute('aria-pressed',String(selected))});
  Aquarium.schedule();
  if(!showcaseActive&&state)renderBroker();
}
function selectRecord(id){
  document.querySelectorAll('[data-record]').forEach(b=>b.classList.toggle('selected',b.dataset.record===id));
  document.querySelectorAll('.record-panel').forEach(panel=>panel.hidden=panel.id!==id);
}
deskNav.addEventListener('click',e=>{const button=e.target.closest('[data-workspace]');if(button)selectWorkspace(button.dataset.workspace)});
let accountSignature='',symbolSignature='',loginLineSignature='',loginError='',previewBasisSignature='',pendingAccountClose=null,settingsAfterLogin=null;
const monitorAccount=document.createElement('span');monitorAccount.id='monitor-account';monitorAccount.className='monitor-account';document.querySelector('.status-actions').before(monitorAccount);
const accountScope=document.createElement('p');accountScope.className='hint';accountScope.textContent='確認帳號後自動開啟該帳號的帳本。更換帳號請先登出，再登入並確認新帳號。';$('account-selection').append(accountScope);

function message(text,error=false){
  clearTimeout(messageTimer);messageTimer=null;
  $('message-text').textContent=text;$('message').classList.toggle('error',error);$('message').hidden=false;
  if(!error)messageTimer=setTimeout(()=>{$('message').hidden=true;messageTimer=null},10000);
}
function loginFeedback(text,error=false){$('login-feedback').hidden=!text;$('login-feedback').textContent=text;$('login-feedback').classList.toggle('error',error)}
async function request(path,body,timeout=5000){
  const controller=new AbortController(), timer=setTimeout(()=>controller.abort(),timeout);
  try{
    const response=await fetch(path,{method:body===undefined?'GET':'POST',cache:'no-store',signal:controller.signal,
      headers:{'Content-Type':'application/json','X-App-Token':token,'X-App-Instance':instance},
      ...(body===undefined?{}:{body:JSON.stringify(body)})});
    const result=await response.json();
    if(!response.ok){const error=Error(result.detail||'操作未完成');error.status=response.status;throw error}
    return result;
  }finally{clearTimeout(timer)}
}
const desktopAPI=()=>window.exitRadarDesktop||window.pywebview?.api;
function protectPage(event){if(!backendGone&&!desktopAPI()){event.preventDefault();event.returnValue=''}}
window.addEventListener('beforeunload',protectPage);

const creditEntry = () => $('daytrade-type').value === 'credit';
const creditPosition = unit => ['MARGIN_DayTrade','SHORT_DayTrade'].includes(unit.entry_cond);
function entryCondition(side){
  if(creditEntry())return side==='LONG'?'MARGIN_DayTrade':'SHORT_DayTrade';
  return side==='LONG'?'CASH':'CASH_SELLING';
}

function limitProblem(c){
  if(entryPriceType()!=='LMT'||!c)return '';
  const price=Number($('price').value);
  if(c.product==='ETF'){
    const steps=price<50?100:20;
    if(Math.round(price*steps)/steps!==price)return 'ETF 未滿 50 元每檔 0.01 元，50 元起每檔 0.05 元';
  }
  if(!price||price<Number(c.low)||price>Number(c.high))return directEntry()?'請輸入當日漲跌停範圍內的成交價':'請輸入當日漲跌停範圍內的合法限價';
  return '';
}
function waitingForOfflineCheck(){
  return state?.mode==='offline' && state.online && state.frozen && state.recovery?.phase==='waiting_data' && paperMode();
}
function entryProblem(){
  if(!paperMode())return '只有本機演練提供進場功能';
  const c=state.contracts?.[$('symbol').value],side=$('side').value;
  if(!c)return '請先在商品清單新增有效標的';
  if(!c.daytrade||!c.entry_conditions?.[side]?.includes(entryCondition(side)))return '這個商品未開放所選方向與交易別的當沖';
  if(!state.online||(state.account_frozen??state.frozen))return waitingForOfflineCheck()
    ?'離線演練可按右上角「核對委託與庫存」，核對完成後再進場。':'正在核對帳號與帳務，進場及自動出場暫停';
  const symbol=$('symbol').value;
  if(state.symbol_holds?.[symbol])return state.symbol_holds[symbol];
  if(state.units.some(u=>u.symbol===symbol&&creditPosition(u)===creditEntry()&&u.side!==side&&(u.position>0||state.orders.some(o=>o.unit===u.ticket&&o.purpose==='ENTRY'&&!o.terminal))))return '同標的與交易別有反向部位或未結進場單';
  return limitProblem(c);
}
function applyControls(){
  const locked=busy||closing||backendGone||instanceChanged||!state||state.backend.phase!=='ready'||['running','queued'].includes(state?.backend.active_operation?.status);
  const choosing=!state?.broker?.startup_mode;
  document.querySelectorAll('button,input,select').forEach(node=>{
    if(node.id==='caishen-theme')return; // The appearance switch is independent of trading readiness.
    if(node.closest('#showcase-panel,#review-dialog,#shutdown-screen,#shutdown-dialog,#help-dialog,#order-filters,.ledger-note')||node.dataset.close||['shutdown','initial-mode-exit','initial-mode-showcase','help-open','market-clock','view-bubbles','view-table','login-open','activity-login','settings-open','settings-summary-open','message-dismiss','shutdown-notice-dismiss','activity-dismiss','system-messages-open','quote-warning','canvas-expand','entry-toggle'].includes(node.id)||node.dataset.record||node.dataset.workspace)return;
    node.disabled=locked||(choosing&&!node.closest('#initial-mode-dialog'));
  });
  $('shutdown').disabled=backendGone||closing||(!desktopAPI()&&(instanceChanged||!state));
  if(!state||locked||choosing)return;
  $('open-submit').disabled=!!entryProblem();
  $('open-submit').title=entryProblem();
  $('play-button').disabled=state.cursor>=state.total;
  $('step-button').disabled=state.cursor>=state.total;
  const broker=state.broker||{},live=broker.quote_source==='live',actual=broker.startup_mode==='broker';
  $('monitoring-resume').disabled=locked;
  $('book-confirm').disabled=!bookRequest||!$('book-agree').checked;
  $('login-submit').disabled=!['logged_out','login_failed'].includes(broker.status)||(state.broker_setup&&state.broker_setup.status!=='ready');
  $('broker-setup-start').disabled=state.broker_setup?.status==='preparing';
  for(const id of ['person-id','login-password','login-environment'])$(id).disabled=$('login-submit').disabled;
  if(hybridMode())$('login-environment').disabled=true;
  $('account-confirm').disabled=!['choose_account','connected'].includes(broker.status)||!$('account-select').value;
  $('logout-button').disabled=['logged_out','logging_in','logging_out'].includes(broker.status);
  $('watch-open').disabled=!['connected','quote_only'].includes(broker.status)||!live;
  $('watch-add').disabled=broker.watch?.length>=50;
  $('query-reports').disabled=broker.status!=='connected'||!broker.account_key;
  $('mode-offline').disabled=accountMode();
  $('quote-login').disabled=accountMode()||!['no_securities','quote_only'].includes(broker.status);
  $('working-refresh').disabled=accountMode()&&(broker.status!=='connected'||!broker.account_key);
  const cancel=cancelEnabled();
  document.querySelectorAll('[data-order-action]').forEach(b=>b.disabled=!cancel);
  $('cancel-all-auto').disabled=!cancel||!autoExits().length;
  $('order-control-submit').disabled=!controlStillCurrent(selectedControl);
  if($('order-control-dialog').open&&$('order-control-submit').disabled)
    $('order-control-error').textContent='帳號、委託或部位已變更，請返回更新明細。';
  $('price').disabled=entryPriceType()!=='LMT';
  for(const id of ['play-button','step-button','new-run','speed','seek-submit','quote-submit','fault-submit','holdings-submit','recording-import','csv-import','disconnect','reconnect'])$(id).disabled=live||accountMode();
}

function renderActivity(){
  const active=operation||(state?.backend.active_operation);
  const running=busy||active?.status==='running'||active?.status==='queued';
  const recovery=state?.recovery,scoped=accountMode()&&!(state.account_frozen??state.frozen);
  // A pending broker reference can hold a fill before a position bubble exists.
  const blocked=Object.entries(state?.symbol_holds||{});
  const recovering=!!recovery&&recovery.phase!=='idle'&&(!scoped||blocked.length>0);
  const broker=state?.broker||{},needsSession=accountMode()||broker.quote_source==='live'||state?.mode==='paper';
  const needsLogin=needsSession&&['logged_out','login_failed'].includes(broker.status);
  const needsAccount=needsSession&&broker.status==='choose_account',needsQuotes=needsSession&&broker.status==='no_securities';
  const waitingForUser=needsLogin||needsAccount||needsQuotes;
  const recent=lastActivity&&Date.now()-lastActivity.at<15000;
  const monitoring=monitorState(broker),monitorBlocked=accountMode()&&!monitoring.active&&monitoring.status!=='read_only';
  $('activity-icon').className=running||(recovering&&!waitingForUser)?'spinner':'status-dot';
  $('activity').classList.toggle('error',!!(recent&&lastActivity.error));
  $('activity').classList.toggle('recovering',recovering&&!running&&!waitingForUser);
  $('activity').classList.toggle('waiting-login',waitingForUser&&!running);
  $('activity-login').hidden=running||!waitingForUser;
  activityKey='';
  if(running){
    activityKey='operation:'+(busy?operationStart:active?.id||active?.created_at||active?.path);
    $('activity-title').textContent=labels[active?.path]||'引擎正在處理';
    $('activity-detail').textContent=active?.stage||'等待後端確認，請勿重複送出';
    $('activity-elapsed').textContent=fmt((Date.now()-(operationStart||active.created_at*1000))/1000,1)+' 秒';
  }else if(waitingForUser){
    activityKey='login:'+state.run_id+':'+broker.status+':'+(recovery?.generation||0);
    const title=needsLogin?(broker.status==='login_failed'?'登入未完成，請重新登入':'請先登入，以恢復行情與部位監控'):needsAccount?'登入成功，請確認證券帳號':broker.startup_mode==='broker'?'此身分沒有證券帳號，無法使用實單功能':'登入成功，請完成行情連線';
    const detail=needsLogin?'已保留帳本與原委託。請登入並完成帳號確認，系統會接續恢復行情與帳務核對。':needsAccount?'選定證券帳號並確認後，系統會自動接續恢復。':broker.startup_mode==='broker'?'請於登入視窗確認帳號權限，或結束程式後選擇模擬模式。':'此身分沒有證券帳號，可於登入視窗準備行情連線。';
    for(const[id,text]of [['activity-title',title],['activity-detail',detail],['activity-elapsed',''],['activity-login',needsAccount?'開啟帳號確認 →':'開啟登入與行情 →']])if($(id).textContent!==text)$(id).textContent=text;
  }else if(monitorBlocked){
    activityKey='monitoring:'+monitoring.status+':'+monitoring.attempt;
    $('activity-title').textContent=monitoring.message;
    $('activity-detail').textContent=monitoring.reason||'已保留原帳本與券商委託，回報查詢仍可使用。';
    $('activity-elapsed').textContent=monitoring.status==='recovering'?'自動恢復 '+monitoring.attempt+' / '+monitoring.max_attempts:'';
  }else if(recovering){
    activityKey='recovery:'+state.run_id+':'+recovery.generation+(scoped?':'+blocked.map(([symbol])=>symbol).join(','):'');
    const offlineCheck=waitingForOfflineCheck();
    $('activity-title').textContent=offlineCheck?'本機帳本等待核對':scoped?'標的出場暫停':state.mode==='broker'?'自動出場暫停 · 正在恢復':'正在自動恢復';
    $('activity-detail').textContent=offlineCheck?'可按右上角「核對委託與庫存」，或等持有的每檔商品都有新成交。原委託不會重送。':scoped?blocked.map(([symbol,reason])=>symbol+' '+reason).join('、'):recovery.message+'。原委託保留，不重新送單。';
    $('activity-elapsed').textContent=recovery.next_retry?'約 '+Math.max(0,Math.ceil(recovery.next_retry-Date.now()/1000))+' 秒後重試':'';
  }else if(recent){
    if(lastActivity.error)activityKey='error:'+lastActivity.at;
    $('activity-title').textContent=lastActivity.title;
    $('activity-detail').textContent=lastActivity.detail;
    $('activity-elapsed').textContent=lastActivity.elapsed?fmt(lastActivity.elapsed,1)+' 秒':'';
  }else{
    const live=broker.quote_source==='live';
    const monitorTitle=monitoring.status==='read_only'?'唯讀監控':monitoring.active?'自動出場監控中':'工作台已就緒';
    $('activity-title').textContent=state?.frozen?'交易已凍結，等待核對':
      live?monitorTitle:state?.playing?'行情監控執行中':'工作台已就緒';
    $('activity-detail').textContent=live?
      [$('quote-availability').textContent,$('quote-warning').hidden?'':$('quote-warning').textContent].filter(Boolean).join(' · '):
      state?.playing?'正在播放測試行情':state?.backend.stage||'等待操作';
    $('activity-elapsed').textContent='';
  }
  $('activity').hidden=!activityKey||activityKey===dismissedActivityKey;
  $('system-current-status').textContent=[$('activity-title').textContent,$('activity-detail').textContent,$('activity-elapsed').textContent].filter(Boolean).join(' · ');
}
async function readOperation(id,expected){
  const result=await request('/api/operations/'+encodeURIComponent(id));
  if(result.instance_id!==expected)throw Error('後端識別已變更，請核對原操作；沒有重新送出');
  return result;
}
async function awaitOperation(id,expected,timeout=120000){
  const deadline=Date.now()+timeout;
  while(Date.now()<deadline){
    operation=await readOperation(id,expected);renderActivity();
    if(!['queued','running'].includes(operation.status))return operation;
    await delay(180);
  }
  throw Error('操作尚未取得最終結果，請核對原委託與帳本；沒有重新送出');
}
async function command(path,body={}){
  $('message').hidden=true;
  if(busy||closing||backendGone||instanceChanged)throw Error('請先等待目前操作或核對狀態');
  busy=true;operationStart=Date.now();operation={path,stage:'提交操作，等待後端接收',status:'queued'};lastActivity=null;applyControls();renderActivity();
  const id=uid(), expected=instance;
  sessionStorage.setItem('pending-operation',JSON.stringify({id,instance:expected,path}));
  try{
    let submitted;
    try{submitted=await request(path,{...body,request_id:id})}
    catch(error){
      if(error.status){sessionStorage.removeItem('pending-operation');throw error}
      message('通訊中斷，正在查詢原操作結果；沒有重送指令。',true);
      submitted={operation_id:id,instance_id:expected};
    }
    if(submitted.instance_id!==expected)throw Error('後端識別已變更，請核對原操作');
    const result=await awaitOperation(submitted.operation_id,expected);
    sessionStorage.removeItem('pending-operation');
    if(result.status!=='succeeded')throw Error(result.error||'操作未完成');
    lastActivity={at:Date.now(),title:(labels[path]||'操作')+'已完成',detail:result.steps.map(s=>s.message).slice(-2).join(' → ')||result.stage,elapsed:(Date.now()-operationStart)/1000};
    return result.result;
  }catch(error){
    lastActivity={at:Date.now(),title:'請核對操作結果',detail:error.message,error:true};throw error;
  }finally{await finishOperation()}
}
async function act(fn){try{await fn()}catch(error){message(error.message,true)}}
async function resumePending(){
  const raw=sessionStorage.getItem('pending-operation');if(!raw)return;
  let pending;try{pending=JSON.parse(raw)}catch{sessionStorage.removeItem('pending-operation');return}
  if(pending.instance!==instance){message('上一個後端仍有待核對操作，請依原帳本查明；不會自動重送。',true);sessionStorage.removeItem('pending-operation');return}
  busy=true;operationStart=Date.now();operation={path:pending.path,stage:'恢復查詢原操作結果',status:'queued'};applyControls();
  try{
    const result=await awaitOperation(pending.id,pending.instance);
    message(result.status==='succeeded'?'原操作已完成，已恢復帳本狀態':result.error,result.status!=='succeeded');
    sessionStorage.removeItem('pending-operation');
  }catch(error){message(error.message+'；請核對帳本後再操作。',true)}
  finally{await finishOperation()}
}
async function finishOperation(){
  // A timer may still be reading the pre-operation snapshot. Settle it first,
  // then request the new state before letting the user act on these rows.
  try{
    if(polling)await polling;
    operation=null;
    await refresh();
  }finally{
    busy=false;operation=null;applyControls();renderActivity();
  }
}
function refresh(){
  if(backendGone||instanceChanged)return;
  if(!polling)polling=readWorkspace().finally(()=>{polling=null});
  return polling;
}
async function readWorkspace(){
  let received=false;
  try{
    const next=await request('/api/state');received=true;
    if(instance&&next.backend.instance_id!==instance){instanceChanged=true;message('後端已重新啟動。請重新整理，核對原帳本後繼續。',true);applyControls();return}
    const first=!instance;instance=next.backend.instance_id;token=next.token;state=next;render();
    if(state.backend.shutdown_id&&state.backend.shutdown_id!==shutdownObserved&&['closing','finalizing','closed','close_failed'].includes(state.backend.phase)&&!shutdownWatch){observeShutdown(state.backend.shutdown_id)}
    if(first){
      resumePending();
      const previous=state.backend.previous_shutdown;
      if(previous){
        $('shutdown-notice-detail').textContent=(previous.saved?'本機帳本已保存。':'請核對帳本最後一筆保存狀態。')
          +(previous.broker_cleanup_confirmed?'':'券商登出未確認。')
          +'請重新登入並核對券商原單與庫存。關閉紀錄 '+previous.file;
        $('shutdown-notice').hidden=false;
      }
    }
  }catch(error){
    $('connection-label').textContent=received?'介面更新失敗 · 保留目前畫面':'後端連線中斷 · 保留目前畫面';
    if(!closing){$('activity-title').textContent=received?'介面未完成更新':'無法取得最新狀態';$('activity-detail').textContent=received?'請重新整理後核對狀態：'+error.message:'請確認程式仍在執行，勿依舊畫面重送交易'}
  }
}
function quote(){return state?.quotes.find(q=>q.symbol===$('symbol').value)}
function bubbleNetReturn(unit){
  const cost=Number(unit.average)*Number(unit.position),pnl=Number(unit.unrealized);
  return cost>0&&Number.isFinite(cost)&&Number.isFinite(pnl)?pnl/cost*100:0;
}
function quoteTime(at){
  if(!at)return '';
  const time=at.slice(11,19);
  return at.slice(0,10)===state.clock.slice(0,10)?time:at.slice(0,10)+' '+time;
}
function positionQuote(symbol,market){
  const feed=state.quote_feed, receipt=feed?.symbols[symbol];
  const hasPrice=Number.isFinite(Number(market?.last))&&Number(market.last)>0;
  const fresh=hasPrice&&!!market.fresh;
  const rejected=!fresh&&receipt?.consecutive_rejections>0;
  const tradeAt=market?.exchange_at||market?.at;
  let note=hasPrice?quoteTime(tradeAt):'等待行情';
  if(rejected)note=hasPrice?note+' · 時間戳未通過':'成交已收到，時間戳未通過';
  else if(!hasPrice&&feed)note=feed.connection==='recovering'?'行情重連中':
    feed.connection==='disconnected'?'行情尚未連線':receipt?.subscription==='confirmed'?
      '已訂閱，等待首筆有效成交':'行情訂閱待確認';
  const price=hasPrice?fmt(market.last,2):'—';
  return {hasPrice,fresh,rejected,note,price,at:tradeAt||'',
          label:hasPrice?(fresh?'成交價':'最後成交'):'',value:hasPrice?market.last:null};
}
function shortSaleText(u){
  const rule=u.short_sale, limit=u.short_sale_restriction;
  if(rule?.status==='BANNED')return '今日暫停融券賣出';
  if(rule?.status==='UNKNOWN')return '融券限制待確認';
  if(rule?.status==='FLOOR'&&!limit)return '限空 · 不得低於平盤 '+fmt(rule.reference,2);
  if(limit){
    const ref=fmt(limit.reference,2), min=fmt(u.short_sale_minimum??limit.reference,2);
    return '限空 · 平盤 '+ref+' · 最低券賣 '+min;
  }
  return rule?.status==='FREE'?'允許平盤下券賣':'';
}
function exitStatus(unit,quote){
  if(dismissed(unit))return ['已略過 · 手動處理',state.symbol_holds?.[unit.symbol]||'仍保留成交與庫存核對，本輪不會自動出場'];
  if(monitorState(state.broker).status==='read_only')return state.symbol_holds?.[unit.symbol]?['出場暫停',state.symbol_holds[unit.symbol]]:['唯讀監控','本次禁止券商送單、改單及撤單'];
  if(state.broker?.startup_mode==='broker'&&!monitorState(state.broker).active)return ['出場暫停',monitorState(state.broker).message];
  const order=state.orders.find(o=>o.id===unit.exit);
  const detail=order?orderStatus(order):'等待規則觸發或補掛';
  if(unit.create_conflict)return ['送單待核對','送單回報互相矛盾，暫停重送，請核對券商原單與成交明細'];
  if(unit.exit_rejection&&unit.position>0){
    const unsupported=unit.exit_rejection.includes('不支援此委託種類');
    return [unsupported?'拒單 · 交易別不支援':'出場委託失敗',unit.exit_rejection+' · 已停止重送，請核對剩餘部位'];
  }
  if(unit.intent==='MANUAL'&&unit.manual_scope_change&&unit.position>0)return ['加碼後需人工處理','停止監控後又有進場成交。合併部位未自動出場，請核對全部剩餘股數。'];
  if(unit.intent==='MANUAL')return unit.control_hold_id?['已停止自動出場','手動介入，仍會核對成交與餘額']:['人工接手',detail];
  if(unit.close_warned)return ['收盤仍有餘倉',detail];
  const reason=!state.online?'行情或券商通道待恢復':(state.account_frozen??state.frozen)?state.recovery?.message||'帳務核對中':state.symbol_holds?.[unit.symbol];
  if(unit.intent==='CLOSING'&&state.online&&!(state.account_frozen??state.frozen)&&
      (unit.state==='CLOSING_RECONCILE'||order?.status==='WAIT_FILL_DETAILS')){
    return [timedExitStates.CLOSING_RECONCILE,[reason,detail].filter(Boolean).join(' · ')];
  }
  if(reason){
    if(reason==='同商品原送單結果未明，成交歸屬待確認')
      return ['送單待核對 · 已收到成交','原委託結果未明，先確認這筆成交屬於哪張單，暫停重送'];
    const category=!state.online?'連線':reason.includes('送單結果未明')?'送單待核對':
      reason.includes('商品資料')?'商品資料':'核對';
    return ['出場暫停 · '+category,reason+' · '+detail];
  }
  const rule=unit.short_sale, limit=unit.short_sale_restriction;
  if(rule?.status==='BANNED'||rule?.status==='UNKNOWN')
    return [shortSaleText(unit),'暫停自動券賣，持續更新成交與部位'];
  if(limit){
    const ref=fmt(limit.reference,2), min=fmt(unit.short_sale_minimum??limit.reference,2);
    if(limit.waiting)return ['限空 · 等待 '+ref,'新成交達 '+ref+' 或以上恢復洗價 · 最低券賣 '+min+(order?' · '+detail:'')+(limit.closing_allowed?' · 13:25 起核對後掛剩餘張數':'')];
    if(unit.state==='CLOSING_ROD_PENDING')return ['尾盤券賣 '+min,'限價 ROD · '+detail];
    if(unit.state==='EXIT_WATCH'&&quote.fresh)return ['限空 · 洗價中',shortSaleText(unit)+' · 持續監控停利與停損'];
  }
  if(timedExitStates[unit.state]){
    const price=order?.price==null?'':' · '+fmt(order.price,2);
    return [timedExitStates[unit.state],detail+price];
  }
  if(unit.state==='EXIT_WATCH'&&!quote.fresh){
    const waiting=quote.hasPrice&&!quote.rejected?'停利／停損待新成交':'停利／停損待有效成交';
    return [waiting,'收到有效的整股成交後才評估觸價'];
  }
  return [states[unit.state]||'出場監控',detail];
}
function renderQuoteFeed(markets,held){
  const available=$('quote-availability'),warning=$('quote-warning'),feed=state.quote_feed;
  const live=state.broker?.quote_source==='live';
  const monitored=monitorState(state.broker);
  const count=[...held].filter(symbol=>markets.get(symbol)?.fresh).length;
  const pendingPositions=accountMode()&&Object.keys(state.symbol_holds||{}).length>0;
  const positionStatus=held.size?'持倉近期有成交 '+count+' / '+held.size+' 檔':
    pendingPositions||(state.broker?.startup_mode==='broker'&&!monitored.active)?'持倉待核對':'目前無持倉';
  const brokerStatus=state.broker?.status;
  const connection=['connected','quote_only'].includes(brokerStatus)?'券商已連線':
    brokerStatus==='reconnecting'||feed?.connection==='recovering'?'券商連線恢復中':'券商尚未連線';
  const label=connection+' · '+positionStatus;
  available.hidden=!live;
  if(available.textContent!==label){
    available.textContent=label;
    available.title=label+'。成交時間、最後收包與行情通道狀態請看系統訊息。沒有新成交不代表斷線。';
  }

  const clock=live&&state.broker.market_clock,info=DeskGuide.clockInfo(clock),clockButton=$('market-clock');
  clockButton.hidden=!clock;
  clockButton.textContent=info.short;
  clockButton.title=info.detail;
  clockButton.classList.toggle('needs-attention',!!clock&&!['synced','checking'].includes(clock.state));
  $('clock-diagnostics').hidden=!clock;
  $('clock-diagnostics').textContent=info.detail;
  const notices=[];
  if(feed?.connection==='recovering')notices.push('行情重連中');
  if(feed?.subscription_failure_at)notices.push('行情訂閱失敗');
  if(feed&&[...held].some(symbol=>feed.symbols[symbol]?.clock_warning||
      feed.symbols[symbol]?.timestamp_warning&&!markets.get(symbol)?.fresh)){
    notices.push('行情時間戳異常');
  }
  warning.hidden=!live||!notices.length;
  warning.textContent=notices.join(' · ');
  $('quote-diagnostics').hidden=!feed;
  if(!feed)return;
  const channel={connected:'行情通道已連線',pending:'行情通道待確認',recovering:'行情通道重連中',disconnected:'行情通道尚未連線'};
  $('quote-channel-status').textContent=(channel[feed.connection]||'行情通道待確認')+
    (feed.subscription_failure_at?' · '+quoteTime(feed.subscription_failure_at)+' 收到訂閱失敗事件':'');
  if($('event-panel').hidden)return;
  const reason={future:'成交時間晚於接收時間',stale:'成交抵達時已超過有效期'};
  $('quote-diagnostics-rows').innerHTML=Object.entries(feed.symbols).map(([symbol,receipt])=>{
    const quote=markets.get(symbol);
    const rejection=receipt.last_reject_at?
      quoteTime(receipt.last_reject_at)+' · '+(reason[receipt.rejection]||'時間戳未通過')+
      (receipt.consecutive_rejections>1?' · 連續 '+receipt.consecutive_rejections+' 筆':''):receipt.clock_warning?'行情時間異常，請確認校時':'—';
    return '<tr><td>'+esc(symbol)+'</td><td>'+esc(receipt.subscription==='confirmed'?'已確認':'待確認')+
      '</td><td>'+esc(quoteTime(receipt.last_packet_at)||'—')+'</td><td>'+esc(quoteTime(quote?.at)||'—')+
      '</td><td>'+esc(rejection)+'</td></tr>';
  }).join('')||'<tr><td colspan="5" class="empty-cell">目前無監控標的</td></tr>';
}
function renderUnrealized(active,positions){
  const oldBackend=!state.valuation;
  const covered=oldBackend?active.filter(unit=>positions.get(unit.symbol).hasPrice):[];
  const valuation=state.valuation||{
    held:positions.size,priced:new Set(covered.map(unit=>unit.symbol)).size,
    uses_last_trade:covered.some(unit=>!positions.get(unit.symbol).fresh),
    unrealized:covered.length||!active.length?covered.reduce((total,unit)=>total+Number(unit.unrealized),0):null
  };
  const basis=[];
  if(valuation.unrealized==null)basis.push('暫無估值');
  else{
    if(valuation.priced<valuation.held)basis.push('已估算 '+valuation.priced+' / '+valuation.held+' 檔');
    if(valuation.uses_last_trade)basis.push('含最後成交估值');
  }
  $('unrealized').textContent=valuation.unrealized==null?'—':signed(valuation.unrealized);
  $('unrealized').className=cls(valuation.unrealized);
  $('unrealized-basis').textContent=basis.join(' · ');
}
function defaults(force=false){
  if(!state)return;
  let needsPreview=false;
  const symbol=$('symbol').value,c=state.contracts?.[symbol],q=quote(),kind=entryPriceType();
  if(c){
    $('price').min=c.low;$('price').max=c.high;
    if(force||lastSymbol!==symbol){
      const reference=q?.last||c.reference||'';
      for(const id of ['price','quote-last','quote-bid','quote-ask'])$(id).value=reference;
      lastSymbol=symbol;needsPreview=true;
    }
    if(kind!=='LMT')$('price').value=kind==='MKT'?'':c[{LimitUp:'high',LimitDown:'low',Reference:'reference'}[kind]]||'';
    $('price-label').textContent=directEntry()?'指定成交價':kind==='MKT'?'市價（成交後計算）':kind==='LMT'?'進場限價':'委託參考價格';
  }
  if(lastRun!==state.run_id){
    lastRun=state.run_id;needsPreview=true;
  }
  const signature=JSON.stringify([symbol,$('daytrade-type').value,$('side').value,$('lots').value,state.units.filter(u=>u.symbol===symbol&&creditPosition(u)===creditEntry()&&u.position>0).map(u=>[u.ticket,u.position,u.cost_basis])]);
  if(signature!==previewBasisSignature){previewBasisSignature=signature;needsPreview=true}
  if(needsPreview)preview();
}
async function preview(){
  if(!paperMode()||!token||backendGone||closing)return;const serial=++previewSerial;
  if(entryPriceType()==='MKT'){$('take-price').textContent='成交後計算';$('stop-price').textContent='成交後計算';$('price-range').textContent='市價以成交回報確認成本；額度以當日漲停價預占。';return}
  try{
    const issue=limitProblem(state.contracts?.[$('symbol').value]);
    if(issue)throw Error(issue);
    const p=await request('/api/preview',{symbol:$('symbol').value,side:$('side').value,daytrade_type:$('daytrade-type').value,price:$('price').value,lots:Number($('lots').value)});
    if(serial!==previewSerial)return;
    const guard=p.protection;
    const guardText=guard?.limit_guard?('停板前 '+guard.ticks+' 檔 '+fmt(guard.limit_guard,2)+'，觸價優先走市價 ROD。'):'停板前保護暫無可用價位。';
    $('take-price').textContent=fmt(p.tp,2);$('stop-price').textContent=fmt(guard?.effective_stop||p.sl,2);$('price-range').textContent=(p.scale_in?'加碼後預估均價 '+fmt(p.average,2)+' · '+fmt(p.shares/1000)+' 張。':'')+'淨停損 '+fmt(p.sl,2)+' · '+guardText;
  }catch(error){if(serial===previewSerial){$('take-price').textContent='—';$('stop-price').textContent='—';$('price-range').textContent=error.message}}
}
function renderBroker(){
  const broker=state.broker||{},actual=broker.startup_mode==='broker',live=broker.quote_source==='live';
  const hybrid=hybridMode();
  const monitoring=monitorState(broker),blocked=(!hybrid&&broker.read_only)||accountMode()&&!monitoring.active;
  if(blocked&&!$('message').classList.contains('error')){clearTimeout(messageTimer);messageTimer=null;$('message').hidden=true}
  const review=monitoring.pending_review;
  const canRebuild=actual&&!broker.read_only&&broker.status==='connected'&&broker.settings_book_ready&&
    ['disabled','degraded'].includes(monitoring.status);
  $('monitoring-warning').hidden=!blocked&&!canRebuild;
  $('book-reset').hidden=!canRebuild;
  $('book-items').hidden=!canRebuild||!!review||!state.units.some(u=>u.position>0);
  $('book-carry').hidden=!canRebuild||!!review||!(state.ledger_day<state.clock.slice(0,10))||
    !state.units.some(u=>u.position>0&&u.side==='LONG');
  $('book-resume').hidden=!canRebuild||!review;
  $('monitoring-resume').hidden=!!review&&canRebuild;
  $('monitoring-warning').classList.toggle('disabled',monitoring?.status==='disabled');
  const monitorTitle=(broker.read_only&&!hybrid?'唯讀驗證 · ':'')+(monitoring?.message||'自動出場尚未啟動');
  if($('monitoring-warning-title').textContent!==monitorTitle)$('monitoring-warning-title').textContent=monitorTitle;
  const monitorDetail=review?'舊帳本已封存。請檢視重新納管股數，再確認恢復自動出場。':
    monitoring.status==='degraded'?'請先查看個別部位的暫停原因並重新核對。重置會影響整個帳號。':
    [broker.read_only?'本次為唯讀驗證，所有券商送單、改單及撤單均已封鎖。':'',monitoring?.reason,monitoring?.failure?.action].filter(Boolean).join(' ')||'登入並確認帳號後，系統會自動接回原帳本與當日剩餘部位。';
  if($('monitoring-warning-detail').textContent!==monitorDetail)$('monitoring-warning-detail').textContent=monitorDetail;
  $('monitoring-resume').textContent=broker.status==='connected'&&broker.account_key?'重新確認帳號與帳務':'開啟登入與帳號確認';
  monitorAccount.hidden=!broker.account_label;
  monitorAccount.textContent=broker.account_label?'監控帳號 '+broker.account_label:'';
  if(pendingAccountClose&&pendingAccountClose.key===broker.account_key&&broker.status==='connected'&&broker.generation>pendingAccountClose.generation){
    if(!settingsAfterLogin&&$('login-dialog').open)$('login-dialog').close();
    pendingAccountClose=null;loginError='';loginFeedback('');
  }
  resumeSettingsAfterLogin();
  $('login-description').textContent=hybrid?'登入正式證券帳號後，依當日整股成交分開監控現股與信用部位。信用部位只配對融資買、融券賣。觸發出場時只記錄在本機。':broker.read_only?'唯讀驗證：登入並確認原證券帳號後，讀取當日成交、庫存、原單與行情，驗證部位接續；本次禁止券商送單、改單及撤單。':actual?'確認證券帳號後，會分開監控帳戶當日的現股與信用整股成交，並依交易別建立出場委託。正式環境會送出真實委託。':'登入後可接收原始即時行情，在本機模擬成交。';
  if(hybrid)$('login-environment').value='production';
  const paper=paperMode();
  $('entry-toggle').hidden=$('entry-panel').hidden=$('entry-panel').inert=!paper;
  $('entry-limit-settings').hidden=!paper;
  $('paper-etf-open').hidden=!paper||live;
  $('watch-open').hidden=!live;
  if(!paper&&!document.body.classList.contains('entry-collapsed'))toggleEntry(false);
  $('settings-apply-note').textContent=hybrid?'調整目前帳本後續出場的判定參數，已模擬出場的紀錄會保留。':'下列參數套用至新帳本，原帳本與未完成狀態保留。';
  $('settings-apply').textContent=hybrid?'儲存出場參數':'確認參數並建立新帳本';
  $('account-confirm').textContent='確認帳號並返回工作台';
  const environment=broker.environment==='production'?'正式環境':'測試環境';
  const statusLabels={logged_out:'尚未登入',logging_in:'正在登入與驗證憑證',login_failed:'登入未完成',choose_account:'登入成功 · 請選擇證券帳號',selecting_account:'正在確認帳號與準備行情',connected:'券商已連線',no_securities:'登入成功 · 無證券帳號',quote_only:'行情連線已準備 · 無證券帳號',disconnected:'連線中斷，自動恢復中',reconnecting:'正在重新登入與訂閱',logging_out:'正在登出',logout_failed:'登出尚未完成',unresponsive:'券商呼叫尚未回應'};
  $('login-stage').textContent=statusLabels[broker.status]||'等候連線';
  const loginRunning=broker.status==='logging_in'||(busy&&operation?.path==='/api/login');
  $('login-submit').innerHTML=loginRunning?'<span class="spinner" aria-hidden="true"></span> 正在登入…':broker.status==='login_failed'?'重新登入':'登入並驗證憑證';
  $('login-submit').setAttribute('aria-busy',String(loginRunning));
  const setup=state.broker_setup,needsSetup=!!setup&&setup.status!=='ready';
  $('broker-setup').hidden=!needsSetup;
  if(needsSetup){
    $('broker-setup-status').textContent=setup.message;
    $('broker-setup-start').textContent=setup.status==='preparing'?'正在準備…':setup.status==='failed'?'重試準備券商元件':'準備券商元件';
  }
  $('login-stage-detail').textContent=broker.progress?.message||'開始登入後，會持續顯示目前步驟與等待時間。';
  $('login-elapsed').textContent=broker.elapsed_seconds==null?'':'已等待 '+fmt(broker.elapsed_seconds,1)+' 秒';
  const noSecurities=['no_securities','quote_only'].includes(broker.status),signedIn=['choose_account','selecting_account','connected','no_securities','quote_only'].includes(broker.status);
  $('login-form').hidden=signedIn||needsSetup;$('login-signed-in').hidden=!signedIn||noSecurities;
  $('account-selection').hidden=noSecurities;
  $('no-securities').hidden=!noSecurities;
  $('no-securities').textContent=hybrid?'此身分沒有證券帳號，請改用有證券帳號的身分登入。':actual?'此身分沒有證券帳號，請結束程式後選擇本機演練。':'此身分沒有證券帳號，可以使用行情權限進行本機演練。';
  $('quote-login').hidden=!noSecurities||accountMode()||broker.status==='quote_only';
  $('login-signed-in').textContent=broker.status==='connected'?'已連線，行情來源與交易模式會顯示在主畫面。':'登入驗證已完成，請在下方選擇證券帳號。';
  if(loginRunning)loginFeedback(broker.progress?.message||'登入要求已送出，正在準備券商元件。');
  else if(loginError)loginFeedback(loginError,true);
  else if(broker.last_error)loginFeedback(broker.last_error,true);
  else if(broker.status==='choose_account')loginFeedback('登入成功。請選擇證券帳號，再按「確認帳號並返回工作台」。');
  else if(broker.status==='connected')loginFeedback('帳號已確認。監控狀態與恢復進度請查看主畫面。');
  else if(noSecurities)loginFeedback(broker.status==='quote_only'?'行情連線已準備，不使用交易帳號。':'登入成功，此身分沒有證券帳號。');
  else if(broker.status==='logged_out')loginFeedback('登入後可接收行情；本次交易模式已在啟動時選定。');
  $('login-account').textContent=broker.account_label?environment+' · '+broker.account_label:'';
  $('login-open').textContent=broker.account_label?environment+' · '+broker.account_label:broker.status==='quote_only'?'行情已連線 · 無證券帳號':'登入與行情';
  document.body.dataset.runMode=broker.startup_mode||'unselected';
  $('mode-name').textContent=hybrid?'真實部位・模擬出場':broker.read_only?'唯讀驗證':broker.startup_mode?(actual?'實單模式':'本機模擬演練'):'請選擇本次模式';
  $('mode-symbol').dataset.mode=hybrid?'paper':broker.startup_mode||'unselected';
  if(!broker.startup_mode&&!closing&&!showcaseActive&&!$('initial-mode-dialog').open)$('initial-mode-dialog').showModal();
  if(broker.startup_mode&&$('initial-mode-dialog').open)$('initial-mode-dialog').close();
  $('execution-label').textContent=hybrid?'真實部位・模擬出場 · 券商委託唯讀':broker.read_only?'唯讀驗證 · 禁止券商送單、改單及撤單':actual?'實單模式 · '+environment+' · '+(broker.account_label||'尚未選定證券帳號'):'本機演練 · 不會送至券商';
  $('execution-label').classList.toggle('live',actual);
  if(!paperMode()||paperFillRun!==state.run_id)paperFillRun=null;
  const direct=directEntry();
  $('paper-entry-mode').hidden=!paperMode();
  $('entry-title').textContent=paperMode()?'本機進場':'新增進場委託';
  $('entry-scope').hidden=paperMode();
  $('paper-order-mode').setAttribute('aria-pressed',String(!direct));
  $('paper-fill-mode').setAttribute('aria-pressed',String(direct));
  $('order-terms').hidden=direct;
  $('lots-label').textContent=direct?'建倉張數':'委託張數';
  $('paper-fill-info').hidden=!direct;
  if(direct){
    const pending=state.orders.filter(o=>o.symbol===$('symbol').value&&o.purpose==='ENTRY'&&!o.terminal)
      .reduce((shares,o)=>shares+o.qty-o.filled,0);
    const reminder=pending?'同股另有 '+fmt(pending/1000)+' 張進場委託，建倉後仍可能成交。':'';
    if($('paper-pending').textContent!==reminder)$('paper-pending').textContent=reminder;
  }
  $('open-submit').textContent=direct?'建立模擬部位':'送出模擬進場委託';
  const entryProblemText=entryProblem(),entrySymbol=$('symbol').value;
  const entryVisible=paper&&!document.body.classList.contains('entry-collapsed')&&!document.body.classList.contains('canvas-expanded');
  $('execution-note').textContent=hybrid?'成交與庫存來自券商，出場訊號保存在本機。':entryVisible&&entryProblemText?
    '進場'+(entrySymbol?' '+entrySymbol:'')+' · '+entryProblemText:
    actual?'實單以券商成交回報更新部位；原有持股保留為基準。':
      direct?'指定價只記入模擬部位，不會改變市場行情。':
      live&&paperMode()&&!quote()?.fresh?'依有效買賣盤撮合。無對手盤時 ROD 等候，IOC 和 FOK 立即取消。':
      live?'即時行情 · 本機撮合，不送至券商。':'離線行情 · 登入後可接收即時行情。';
  const accounts=JSON.stringify(broker.accounts||[]);
  if(accounts!==accountSignature){
    const previous=$('account-select').value;accountSignature=accounts;
    $('account-select').innerHTML='<option value="">'+(broker.accounts?.length?'請選擇證券帳號':noSecurities?'無證券帳號':'請先登入')+'</option>'+(broker.accounts||[]).map(a=>'<option value="'+esc(a.key)+'">'+esc(a.label)+'</option>').join('');
    if((broker.accounts||[]).some(a=>a.key===previous))$('account-select').value=previous;
    if(broker.account_key)$('account-select').value=broker.account_key;
  }
  const lines=JSON.stringify(broker.lines||[]);
  if(lines!==loginLineSignature){loginLineSignature=lines;$('login-output').innerHTML=(broker.lines||[]).map(l=>'<li>'+esc(l.message)+'</li>').join('')||'<li>登入、憑證驗證與行情訂閱的進度會顯示在這裡。</li>';$('login-output').scrollTop=$('login-output').scrollHeight}
  const symbols=(live?(broker.watch||[]):Object.keys(state.contracts||{})).slice().sort(),signature=JSON.stringify([state.run_id,symbols]);
  if(signature!==symbolSignature){
    symbolSignature=signature;const previous=$('symbol').value;
    $('symbol').innerHTML=symbols.map(s=>'<option value="'+esc(s)+'">'+esc(s+' '+(state.contracts[s]?.name||''))+'</option>').join('')||'<option value="">請先新增股票</option>';
    if(symbols.includes(previous))$('symbol').value=previous;
    lastSymbol='';
  }
  const contract=state.contracts?.[$('symbol').value];
  const longOption=$('side').querySelector('[value="LONG"]'),shortOption=$('side').querySelector('[value="SHORT"]');
  const shortAllowed=!!contract?.entry_conditions?.SHORT?.includes(entryCondition('SHORT'))&&
    !(creditEntry()&&['UNKNOWN','BANNED'].includes(contract?.short_sale?.status));
  longOption.textContent=creditEntry()?'做多 · 融資買進':'做多 · 現股買進';
  shortOption.textContent=creditEntry()?'做空 · 融券賣出':'做空 · 當沖先賣';
  shortOption.disabled=!shortAllowed;
  if(!shortAllowed)$('side').value='LONG';
  $('symbol-eligibility').textContent=contract?(contract.eligibility||'商品資格待確認')+
    (creditEntry()&&contract.short_sale?' · '+shortSaleText({short_sale:contract.short_sale}):'')+
    (contract.product==='ETF'?' · ETF 每張 1,000 單位，未滿 50 元每檔 0.01 元，50 元起 0.05 元。':live?' · 實際交易仍依帳號權限':''):'';
  renderWatch();renderReports();
}
function renderWatch(){
  const b=state.broker||{},keys=b.subscription_keys||[],watch=b.watch||[];
  $('watch-count').textContent='已加入 '+watch.length+' / 50 檔 · 新增與移除會同步更新行情訂閱';
  $('watch-rows').innerHTML=watch.map(symbol=>{
    const c=state.contracts?.[symbol]||{},subscribed=keys.some(k=>k.split('.').slice(1).join('.')===symbol),fresh=state.quotes.some(q=>q.symbol===symbol&&q.fresh);
    return '<tr><td>'+esc(symbol+' '+(c.name||''))+'</td><td>'+esc(c.eligibility||'待確認')+'</td><td>'+(fresh?'收到有效成交':subscribed?'已訂閱 · 等待成交':'訂閱確認中')+'</td><td><button data-unwatch="'+esc(symbol)+'">移除</button></td></tr>';
  }).join('')||'<tr><td colspan="4" class="empty-cell">尚無股票，可在上方輸入有效代號新增。</td></tr>';
}
function renderReports(){
  const b=state.broker||{},report=b.report_view,kind=$('report-kind').value,filter=$('report-symbol').value.trim();
  const rows=(report?.[kind]||[]).filter(r=>!filter||r.symbol.includes(filter));
  $('report-count').textContent=rows.length+' 筆'+(report?' · 僅顯示最近回傳的資料':'');
  const note=b.report_error||(b.status!=='connected'||report?.generation!==b.generation?'等待回報更新':'自動更新');
  $('report-status').textContent=report?report.account_label+' · '+(report.environment==='production'?'正式環境':'測試環境')+' · 最後更新 '+new Date(report.read_at).toLocaleTimeString('zh-TW')+' · '+note:b.account_key?b.report_error||'等待載入券商回報。':'選定證券帳號後自動更新。';
  const sides={B:'買',S:'賣',Buy:'買',Sell:'賣',LONG:'買',SHORT:'賣'};
  $('report-rows').innerHTML=rows.map(r=>'<tr><td>'+esc((r.day||'')+' '+(r.at||''))+'</td><td>'+esc(r.order_id)+'</td><td>'+esc(r.symbol+' / '+(sides[r.side]||r.side))+'</td><td>'+esc(r.price)+'</td><td>'+esc(r.quantity+' '+r.unit)+'</td><td>'+esc(reportCondition(r.condition)+' / '+(r.tif||''))+'</td><td>'+esc([r.kind,r.code,r.message,r.sequence?'序號 '+r.sequence:''].filter(Boolean).join(' · '))+'</td></tr>').join('')||'<tr><td colspan="7" class="empty-cell">'+(report?'目前沒有符合篩選的回報。':'等待券商回報。')+'</td></tr>';
}

const origins={bubble_exit:'雷達・自動出場',bubble_entry:'雷達・手動進場',other:'其他平台',unverified:'來源待核對'};
function workingRows(){
  return (accountMode()?state.broker.working_view?.orders:state.working_orders)||[];
}
function cancelEnabled(){
  const b=state?.broker;
  return !!b&&!b.read_only&&(paperMode()?state.online:
    b.startup_mode==='broker'&&state.mode==='broker'&&b.status==='connected'&&
    !!b.account_key&&b.monitoring?.status!=='disabled'&&b.working_view?.account_key===b.account_key&&
    b.working_view?.generation===b.generation);
}
function autoExits(){
  return workingRows().filter(r=>r.can_cancel&&r.origin==='bubble_exit');
}
function originLabel(r){
  const origin=Object.hasOwn(origins,r.origin)?r.origin:'unverified';
  return '<span class="order-origin '+origin+'">'+origins[origin]+'</span>';
}
function renderWorking(){
  const account=accountMode(),view=state.broker?.working_view,rows=workingRows().filter(r=>r.issue||!r.terminal);
  const readOnly=hybridMode()||!!state.broker?.read_only;
  $('working-status').textContent=account?(view?view.account_label+' · 讀取於 '+new Date(view.read_at).toLocaleTimeString('zh-TW'):'登入並選定證券帳號後，可更新帳戶的在途委託。'):'本機模擬帳本 · '+rows.length+' 筆未了委託';
  $('working-note').textContent=readOnly?'券商在途委託僅供查詢。':
    '全撤只包含雷達自動出場單。'+(account?'其他平台與手動進場單請逐筆撤銷。撤單結果以券商回報為準。':'手動進場單請逐筆撤銷。這裡只操作本機模擬委託。');
  const controls=state.order_controls||[],signature=JSON.stringify([account,readOnly,rows,controls]);
  if(signature===workingSignature)return;
  workingSignature=signature;
  $('cancel-all-auto').hidden=readOnly;
  $('cancel-all-auto').textContent='一鍵全撤雷達自動出場單（'+autoExits().length+'）';
  const statuses={Submitted:'委託中',PartFilled:'部分成交',PendingSubmit:'送單待確認',Cancelled:'已撤銷'};
  $('working-rows').innerHTML=rows.map(r=>{
    const button=!readOnly&&r.can_cancel?'<button data-order-action="cancel" data-broker-id="'+esc(r.broker_id)+'">撤單</button>':'—';
    const origin=originLabel(r)+'<small class="cell-note">'+esc(r.broker_id)+(account?' · '+esc(r.day||'日期待確認'):'')+'</small>';
    const purpose=r.purpose?'<small class="cell-note">'+esc(purposeText(r))+'</small>':'';
    return '<tr><td>'+origin+'</td><td>'+esc(r.symbol)+' / '+(r.side==='B'?'買':'賣')+purpose+'</td>'+
      '<td>'+(r.quantity_unconfirmed?'待確認':fmt(r.quantity))+' / '+fmt(r.filled)+' / <strong>'+(r.quantity_unconfirmed?'待確認':fmt(r.remaining))+'</strong></td>'+
      '<td>'+(r.price_type==='MKT'?'市價':fmt(r.price,2))+' / '+esc(r.tif||'—')+'</td>'+
      '<td>'+esc(r.issue||statuses[r.status]||orderStates[r.status]||r.status)+'</td><td>'+button+'</td></tr>';
  }).join('')||'<tr><td colspan="6" class="empty-cell">'+(account&&!view?'尚未讀取在途委託。':'目前沒有尚未了結的委託。')+'</td></tr>';
  const names={pending:'已保存要求',submitted:'已送出，等待確認',confirmed:'已確認',unknown:'結果未明，正在補查',not_sent:'未送出',ended_before_confirmation:'原單已了結，撤單未生效'};
  $('control-results').innerHTML=controls.slice(-8).reverse().map(c=>{
    const result=c.stop_scope_changed?' · 新增成交，未停止監控，請重新確認':
      c.monitoring_stopped?' · 已停止此部位自動出場':
      c.manual_intervention&&c.status==='confirmed'&&c.origin==='bubble_exit'?' · 維持自動監控':'';
    const action=c.action==='cancel'?(c.manual_intervention?'手動介入撤單':'撤單'):'歷史改價 '+c.price;
    return '<li><time>'+esc((c.updated_at||c.at||'').slice(11,19))+'</time><span>'+
      esc([c.symbol,c.broker_id,origins[c.origin],action,names[c.status]||c.status].filter(Boolean).join(' · ')+result)+'</span></li>';
  }).join('')||'<li>尚無委託操作。</li>';
}
function showOrderControl(id){
  if(!cancelEnabled())return;
  const bulk=id===undefined;
  const rows=bulk?autoExits():workingRows().filter(r=>r.broker_id===id&&r.can_cancel);
  if(!rows.length)return;
  const b=state.broker,v=b.working_view,account=accountMode();
  selectedControl={rows,account,run_id:state.run_id,scope:bulk?'auto':'single',
    account_key:account?v.account_key:null,generation:account?v.generation:null};
  const intervention=rows.some(r=>r.can_stop);
  $('order-control-title').textContent=bulk?'確認手動介入並撤銷雷達自動出場單？':
    intervention?'要手動介入這筆部位並撤單嗎？':'確認撤銷這筆委託？';
  $('order-control-detail').textContent=(account?(b.environment==='production'?'正式環境':'測試環境')+' · '+v.account_label:'本機演練')+
    ' · '+rows.length+' 筆，共撤銷剩餘 '+fmt(rows.reduce((n,r)=>n+r.remaining,0))+' 股。'+(bulk?'只撤銷下列自動出場單。':'');
  $('order-control-list').innerHTML=rows.map((r,index)=>{
    const price=r.price_type==='MKT'?'市價':fmt(r.price,2)+' 元';
    const desc=[r.symbol+' '+(r.side==='B'?'買進':'賣出'),r.purpose?purposeText(r):'',price,r.tif].filter(Boolean).join(' · ');
    const detail='原單 '+r.broker_id+' · 已成交 '+fmt(r.filled)+' 股，剩餘 '+fmt(r.remaining)+' 股';
    const option=r.can_stop?'<label class="takeover-check"><input type="checkbox" data-stop-index="'+index+'">'+
      '停止 '+esc(r.symbol)+' '+esc(positionType(r))+' '+(r.position_side==='LONG'?'多單':'空單')+'（'+fmt(r.position)+' 股）的自動出場監控</label>':'';
    return '<li>'+originLabel(r)+' <strong>'+esc(desc)+'</strong><p>'+esc(detail)+'</p>'+option+'</li>';
  }).join('');
  $('order-control-note').textContent=(intervention?
    '預設繼續監控。出場條件成立時，系統可能再次掛單。勾選後，等撤單和成交明細確認，才會停止停利、停損與尾盤自動出場。確認前有新增進場成交，停止選項失效。停止後再加碼，合併部位請自行處理。':'')+
    (account?'送出後請核對券商回報，撤單前仍可能成交。':'只影響本機模擬帳本。');
  $('order-control-submit').textContent=bulk?'確認撤銷 '+rows.length+' 筆自動單':intervention?'確認手動介入並撤單':'確認撤單';
  $('order-control-error').textContent='';
  $('order-control-dialog').showModal();
  applyControls();
}
function controlStillCurrent(c){
  if(!c||!cancelEnabled()||c.run_id!==state.run_id||c.account!==accountMode())return false;
  if(c.account&&(state.broker.account_key!==c.account_key||state.broker.generation!==c.generation))return false;
  const available=new Set(workingRows().filter(r=>r.can_cancel).map(r=>r.cancel_token));
  return c.rows.every(row=>available.has(row.cancel_token));
}

function renderSimulatedExits(){
  const attached=state.broker?.status==='connected'&&state.mode==='hybrid';
  const records=attached?state.simulation_exits||[]:[],notice=$('simulation-exit-notice');
  $('simulation-exit-history').hidden=!hybridMode();
  if(simulationBook!==state.run_id||!attached)notice.hidden=true;
  if(simulationBook!==state.run_id){
    simulationBook=state.run_id;seenSimulationExits=new Set();simulationHistorySignature=null;
  }
  if(!hybridMode())return;
  const inventory=Object.entries(state.broker_inventory||{}).filter(([,quantity])=>quantity!==0);
  const inventoryAt=state.broker_inventory_at;
  $('simulation-inventory').textContent=attached&&inventoryAt
    ?'券商現股整股庫存（'+inventoryAt.slice(11,19)+' 查詢） · '+(inventory.map(([symbol,shares])=>symbol+' '+fmt(shares)+' 股').join('、')||'目前無庫存')
    :'等待確認券商現股庫存';
  $('simulation-exit-count').textContent=records.length?'（最近 '+records.length+' 筆）':'';
  const signature=records.map(row=>row.id).join(',');
  if(signature!==simulationHistorySignature){
    simulationHistorySignature=signature;
    $('simulation-exit-rows').replaceChildren(...records.slice().reverse().map(row=>{
      const li=document.createElement('li');
      li.textContent=row.at.slice(0,16).replace('T',' ')+' · '+row.symbol+(row.entry_cond?' · '+positionType(row):'')+' · '+fmt(row.shares)+' 股 · '+row.label
        +(row.reference_price==null?' · 無參考價':' · 觸發參考價 '+row.reference_price)+' · 可成交性未確認';
      return li;
    }));
  }
  if(!attached)return;
  const recent=new Set(state.simulation_notice_ids||[]);
  const pending=records.filter(row=>recent.has(row.id)&&!seenSimulationExits.has(row.id));
  if(pending.length){
    pending.forEach(row=>seenSimulationExits.add(row.id));
    const last=pending.at(-1);
    $('simulation-exit-title').textContent=pending.length===1?last.symbol+(last.entry_cond?' · '+positionType(last):'')+' · '+fmt(last.shares)+' 股 · '+last.label+'，已模擬出場':'已記錄 '+pending.length+' 筆模擬出場';
    $('simulation-exit-detail').textContent='未送券商委託。詳情可在模擬出場紀錄查看。';
    notice.hidden=false;
  }
}

const renderOrderLedger=OrderLedger.mount({
  host:$('order-filters'),body:$('orders'),count:$('order-count'),note:$('order-hint'),
  esc,fmt,purposeText,orderStatus,paperMode,afterFilter:applyControls
});
function render(){
  renderBroker();
  renderWorking();
  renderSimulatedExits();
  defaults();
  $('source-label').textContent=state.source;$('market-time').textContent=state.clock.slice(11,19);$('market-date').textContent=state.clock.slice(0,10);
  $('run-label').textContent='帳本 '+state.run_id.slice(0,8)+(state.book_account_label?' · '+state.book_account_label:'');
  $('play-button').textContent=state.cursor>=state.total?'行情已結束':state.playing?'暫停行情':'啟動行情';$('market-running').textContent=state.playing?'行情監控執行中':'行情已暫停';$('speed').value=String(state.speed);$('replay-progress').value=state.total>0?state.cursor/state.total*100:0;
  $('market-running').hidden=state.broker?.quote_source==='live';
  $('connection-label').textContent=!state.online?'測試連線中斷':state.frozen?'交易凍結 · 等待核對':'引擎連線正常';document.querySelector('.status-bar').classList.toggle('frozen',state.frozen||!state.online);
  if(state.broker?.quote_source==='live'){
    $('connection-label').textContent=!state.online?'券商連線待恢復':(state.account_frozen??state.frozen)?'帳務核對中 · 出場暫停':state.frozen?'持倉出場暫停':Object.keys(state.symbol_holds||{}).length?'券商已連線 · 有標的待核對':'券商連線正常';
    $('replay-progress').value=0;
    $('play-button').textContent='即時接收';
  }
  if(hybridMode()){
    const monitoring=monitorState(state.broker);
    $('connection-label').textContent=monitoring.message;
    document.querySelector('.status-bar').classList.toggle('frozen',!monitoring.active||monitoring.status==='degraded');
    if(state.mode!=='hybrid'){$('source-label').textContent='尚未接上模擬出場帳本';$('market-date').textContent='';$('market-time').textContent='—'}
  }else if(state.broker?.startup_mode==='broker'){
    const monitoring=monitorState(state.broker);
    $('connection-label').textContent=monitoring.status==='read_only'?'唯讀監控 · 不送出委託':monitoring.active?(monitoring.status==='degraded'?'有標的待核對 · 請查看出場狀態':'自動出場監控中'):monitoring.status==='disabled'?'自動出場已停用':monitoring.status==='recovering'?'正在恢復 · 自動出場尚未啟動':'自動出場尚未啟動';
    document.querySelector('.status-bar').classList.toggle('frozen',!monitoring.active||monitoring.status==='degraded');
    if(state.mode!=='broker'){$('source-label').textContent='尚未接上實單帳本';$('market-date').textContent='';$('market-time').textContent='—';$('market-running').textContent='實單監控尚未就緒'}
  }
  $('connection-label').title=$('connection-label').textContent;
  const toolQuote=positionQuote($('symbol').value,quote());
  $('quote-price').textContent=toolQuote.price;
  $('quote-state').textContent=[toolQuote.label,toolQuote.note].filter(Boolean).join(' · ');
  $('quote-state').title=quote()?.exchange_at?'行情時間 '+quoteTime(quote().exchange_at)+'，本機收到 '+quoteTime(quote().at):'';
  $('config-summary').textContent='淨停利 '+fmt(Number(state.config.take_profit)*100,2)+'% · 淨停損 '+fmt(Number(state.config.stop_loss)*100,2)+'% · 停板前 '+(state.config.limit_guard_ticks??3)+' 檔';
  const recording=state.recording;
  if(recording)$('recording-status').textContent=(recording.error?'寫入異常：'+recording.error:recording.dropped?'紀錄有缺口：'+recording.dropped+' 筆未保存':'背景紀錄中 · 已保存 '+fmt(recording.written)+' 筆')+'；待寫入 '+fmt(recording.queued)+' 筆。';
  $('engine-status').textContent='獨立引擎運作中 · 已恢復 '+(state.backend.engine_restarts||0)+' 次。';
  $('holdings-status').textContent=Object.entries(state.external_holdings||{}).map(([s,h])=>s+' 原有整股 '+fmt(h.COMMON)+' 股 / 零股 '+fmt(h.ODD)+' 股').join('；')||'尚未設定既有庫存。';
  const active=state.units.filter(u=>u.position>0),visible=active.filter(u=>!dismissed(u));
  const ids=new Set(visible.map(u=>u.ticket));
  $('empty-state').hidden=(view==='bubbles'?visible:active).length>0;
  const markets=new Map(state.quotes.map(quote=>[quote.symbol,quote]));
  const held=new Set(active.map(unit=>unit.symbol));
  const positions=new Map([...held].map(symbol=>[symbol,positionQuote(symbol,markets.get(symbol))]));
  renderQuoteFeed(markets,held);
  renderUnrealized(active,positions);
  const differences=Object.entries(state.inventory_difference||{});
  $('inventory-warning').hidden=!differences.length;
  $('inventory-warning').textContent=differences.length?'券商庫存與監控帳本仍有差異：'+differences.map(([s,q])=>s+' '+fmt(q)+' 股').join('、')+'。正在補查成交與原委託，尚未確認平倉完成。':'';
  $('empty-state').querySelector('h3').textContent=differences.length?'帳戶部位仍在核對':'目前沒有持有部位';
  $('empty-state').querySelector('p').textContent=differences.length?'請保留連線，以上方庫存差異與券商回報為準。':state.broker?.startup_mode==='broker'?'帳戶的當日整股成交確認後，會自動出現在這裡。可從手機、其他平台或工作台進場。':'本機成交後會顯示剩餘股數、損益與出場狀態。';
  if(hybridMode()&&!differences.length){
    $('empty-state').querySelector('h3').textContent='目前沒有監控中的部位';
    $('empty-state').querySelector('p').textContent='已確認的當日進場成交會進入監控。模擬出場紀錄與券商庫存可在上方查看。';
  }
  if(accountMode()&&!active.length&&Object.keys(state.symbol_holds||{}).length){$('empty-state').querySelector('h3').textContent='部位資料待核對';$('empty-state').querySelector('p').textContent=Object.entries(state.symbol_holds).map(([symbol,reason])=>symbol+'：'+reason).join('；')}
  if(state.broker?.startup_mode==='broker'&&!monitorState(state.broker).active&&monitorState(state.broker).status!=='read_only'){$('empty-state').querySelector('h3').textContent='出場監控尚未接續';$('empty-state').querySelector('p').textContent='這裡尚不能代表帳戶沒有部位。請以上方監控狀態與券商回報為準，完成恢復後會接回剩餘部位。'}
  if(active.length&&!visible.length){
    $('empty-state').querySelector('h3').textContent='已移交手動處理';
    $('empty-state').querySelector('p').textContent='已收起 '+active.length+' 筆部位圖示。持股和成交紀錄仍在「列表」。';
  }
  $('active-count').textContent=visible.length===active.length?active.length:visible.length+' 圖示 · '+(active.length-visible.length)+' 已略過';
  $('realized-metric').hidden=hybridMode();
  $('position-count-label').textContent=hybridMode()?'監控中 / 已模擬出場':'持有部位 / 已了結';
  $('position-count').textContent=active.length+' / '+(hybridMode()?state.simulation_exit_count??0:state.summary.closed);
  if(bubbleRun!==state.run_id){for(const node of bubbles.values())node.remove();bubbles.clear();bubbleRun=state.run_id}
  for(const[id,node]of bubbles){
    if(ids.has(id)||node.dataset.departing)continue;
    const closed=state.units.find(u=>u.ticket===id&&u.state==='CLOSED'&&Number(u.closed)>0);
    const simulated=state.simulation_exits?.some(row=>row.id===id);
    if(closed||simulated){
      node.querySelector('.bubble-status').textContent=simulated?'已模擬出場':'出場成交';
      if(closed?.realized!=null){
        const basis=node.querySelector('.bubble-pnl small');
        basis.hidden=false;basis.textContent='已實現';
        node.querySelector('.bubble-pnl-value').textContent=signed(closed.realized);
      }
      Aquarium.depart(node,()=>{if(bubbles.get(id)===node){node.remove();bubbles.delete(id);Aquarium.schedule($('bubbles'))}});
    }else{node.remove();bubbles.delete(id)}
  }
  for(const u of visible){
    let node=bubbles.get(u.ticket);
    if(node?.dataset.departing){node.remove();bubbles.delete(u.ticket);node=null}
    if(!node){node=Aquarium.createBubble(u.ticket,()=>showUnit(u.ticket));bubbleField.append(node);Aquarium.arrive(node);bubbles.set(u.ticket,node)}
    const market=positions.get(u.symbol);
    const netReturn=market.hasPrice?bubbleNetReturn(u):0;
    const [status,reason]=exitStatus(u,market);
    node.className='bubble '+(netReturn>0?'gain':netReturn<0?'loss':'')+(status.startsWith('出場暫停')||u.state==='MANUAL_REVIEW'?' attention':'')+(['STOP_ROD_PENDING','IOC_PENDING','MARKET_EXIT_PENDING','MARKET_ROD_PENDING','EXTREME_PENDING','TIMED_ROD_PENDING','CLOSING_ROD_PENDING'].includes(u.state)?' exiting':'');
    node.style.setProperty('--diameter',Math.round(Math.max(168,Math.min(224,176+netReturn*16)))+'px');
    Aquarium.updatePrice(node,market.value,{fresh:market.fresh,at:market.at,label:market.label});
    node.querySelector('.bubble-price').hidden=!market.hasPrice;
    const note=node.querySelector('.bubble-quote-note');
    note.hidden=!market.note;note.textContent=market.note;note.dataset.rejected=String(!!market.rejected);
    const basis=node.querySelector('.bubble-pnl small');
    basis.hidden=!market.hasPrice;basis.textContent=market.fresh?'試算':'舊價估算';
    const pnl=node.querySelector('.bubble-pnl-value');
    pnl.textContent=market.hasPrice?signed(u.unrealized):'暫無估值';
    pnl.classList.toggle('no-market-value',!market.hasPrice);
    const pct=node.querySelector('.bubble-pct');
    pct.hidden=!market.hasPrice;pct.textContent=(Number(u.pnl_pct)>0?'+':'')+fmt(u.pnl_pct,2)+'% 毛報酬試算';
    node.querySelector('strong').textContent=u.symbol+' '+(u.side==='LONG'?'多':'空');
    node.querySelector('.bubble-name').textContent=u.name+' · '+positionType(u)+' · '+fmt(u.position/1000)+' 張';
    node.querySelector('.bubble-status').textContent=status;
    node.title=[shortSaleText(u),reason].filter(Boolean).join(' · ');
    node.setAttribute('aria-label',[u.symbol,positionType(u),u.side==='LONG'?'做多':'做空',
      fmt(u.position)+' 股',market.label,market.hasPrice?market.price:'',market.note,status,reason].filter(Boolean).join(' · '));
  }
  $('bubbles').hidden=view!=='bubbles';$('positions-table').hidden=view!=='table';
  Aquarium.schedule();
  $('positions').innerHTML=active.length?active.map(u=>{
    const market=positions.get(u.symbol),[status,detail]=exitStatus(u,market);
    const priceNote=[market.label,market.note].filter(Boolean).join(' · ');
    const pnl=market.hasPrice?signed(u.unrealized):'暫無估值';
    const basis=market.hasPrice&&!market.fresh?'<small class="cell-note">依最後成交估算</small>':'';
    return '<tr data-unit="'+esc(u.ticket)+'"><td><button class="text-button" data-unit="'+esc(u.ticket)+'">'+esc(u.symbol+' '+u.name+' '+positionType(u)+' '+(u.side==='LONG'?'多':'空'))+'</button></td><td>'+fmt(u.position)+'</td><td>'+fmt(u.average,2)+' / '+market.price+'<small class="cell-note '+(market.rejected?'quote-rejected':'')+'">'+esc(priceNote)+'</small></td><td class="'+(market.hasPrice?cls(u.unrealized):'')+'">'+pnl+basis+'</td><td>'+esc(status)+'<small class="cell-note">'+esc([shortSaleText(u),detail].filter(Boolean).join(' · '))+'</small></td></tr>';
  }).join(''):'<tr><td colspan="5" class="empty-cell">'+esc($('empty-state').querySelector('h3').textContent)+'</td></tr>';
  $('pending-entries').innerHTML=state.units.filter(u=>!u.position&&u.state!=='CLOSED').map(u=>'<p>'+esc(u.symbol+' '+(u.side==='LONG'?'多':'空')+' · '+(states[u.state]||u.state))+'</p>').join('');
  $('realized').textContent=signed(state.summary.realized);$('realized').className=cls(state.summary.realized);
  $('alerts-section').hidden=!state.alerts.length;
  $('alerts').innerHTML=state.alerts.map(e=>{
    const order=e.command;
    const details=order?.reason==='CLOSE_REMAINDER'?' · '+order.symbol+' '+fmt(order.shares)+' 股'+(order.order_id?' · 原單 '+order.order_id:''):'';
    return '<div class="alert-row"><small>'+esc(e.at.slice(11,19))+'</small><p>'+esc(e.message+details)+'</p></div>';
  }).join('');
  $('system-message-count').textContent=state.alerts.length;$('system-message-count').hidden=!state.alerts.length;
  $('system-messages-open').classList.toggle('has-alerts',state.alerts.length>0);
  const completed=state.units.filter(u=>u.state==='CLOSED'&&u.opened);
  $('history').innerHTML=completed.length?completed.map(u=>'<tr><td>'+esc(u.symbol+' '+(u.side==='LONG'?'做多':'做空'))+'</td><td>'+fmt(u.closed)+'</td><td>'+fmt(u.average,2)+'</td><td>'+fmt(Number(u.exit_value)/u.closed,2)+'</td><td class="'+cls(u.realized)+'">'+(u.realized===null?'待核對':signed(u.realized))+'</td><td>已確認了結</td></tr>').join(''):'<tr><td colspan="6" class="empty-cell">尚無已確認了結交易</td></tr>';
  $('order-panel').classList.toggle('ledger-account',!paperMode());
  renderOrderLedger(state);
  $('events').innerHTML=state.events.slice(0,80).map(e=>'<li><time>'+esc(e.at.slice(11,19))+'</time><span>'+esc(e.message)+(e.command?.purpose?' · '+esc(purposeText(e.command)):'')+'</span></li>').join('');
  if($('unit-dialog').open)renderUnit();applyControls();renderActivity();
}
function showUnit(id){selected=id;renderUnit();$('unit-dialog').showModal()}
function renderUnit(){
  const u=state.units.find(u=>u.ticket===selected);if(!u)return;
  const market=positionQuote(u.symbol,state.quotes.find(quote=>quote.symbol===u.symbol));
  $('unit-title').textContent=u.symbol+' '+u.name+' '+(u.side==='LONG'?'做多':'做空');
  const rows=[['狀態',u.create_conflict?'送單待核對':u.exit_rejection&&u.position?'拒單後停止重送':u.state==='CLOSING_ROD_PENDING'&&u.short_sale_restriction?'尾盤限價券賣':timedExitStates[u.state]||states[u.state]||u.state],['持倉週期',u.ticket],['入場委託',u.entries?.length>1?u.entries.length+' 筆（各原單保留）':u.entry_id||'等待確認'],['已開 / 已平',fmt(u.opened)+' / '+fmt(u.closed)+' 股'],['剩餘部位',fmt(u.position)+' 股'],['剩餘部位均價',fmt(u.average,2)],['出場目標','停利 '+fmt(u.tp,2)+' / 停損 '+fmt(u.sl,2)],['出場意圖',({TP:'停利與停損監控',STOP:'停損',FORCE:'定時出場',CLOSING:'最後一盤',MANUAL:'人工接手',EXTREME:'保護出場'})[u.intent]||u.intent],['進場 / 出場方式',creditPosition(u)?(u.side==='LONG'?'融資買進 / 融券賣出':'融券賣出 / 融資買進'):u.entry_cond+' / '+u.exit_cond],['預占額度','$'+fmt(u.reserved)]];
  rows.unshift(['成交來源',u.origin==='mixed'?'工作台與其他平台成交回報':u.origin==='external'?'帳戶外部成交回報':state.mode==='broker'?'工作台送單 · 券商成交回報':'本機模擬成交']);
  rows.push(['行情',[market.label,market.hasPrice?market.price:'',market.note].filter(Boolean).join(' · ')],
    ['觸價與出場',exitStatus(u,market)[0]],
    ['未實現淨損益試算',market.hasPrice?signed(u.unrealized)+(market.fresh?'':' · 依最後成交估算'):'暫無估值'],
    ['已實現淨損益試算',u.realized==null?'待核對':signed(u.realized)],
    ['毛報酬率試算',market.hasPrice?fmt(u.pnl_pct,2)+'%':'暫無估值']);
  if(u.manual_scope_change&&u.position>0)rows.push(['停止監控後有新增成交','原部位與加碼股數已合併，全部 '+fmt(u.position)+' 股請自行處理。']);
  if(u.last_intervention)rows.push(['最近手動介入',u.last_intervention.at.slice(11,19)+(u.last_intervention.stopped?' · 已停止自動出場':' · 維持自動監控')]);
  if(state.contracts[u.symbol]?.product==='ETF')rows.push(['ETF 賣出稅率試算',fmt(Number(u.sell_tax)*100,2)+'%']);
  if(!market.hasPrice&&u.position>0)rows.push(['以進場均價估算（含費用）',signed(u.unrealized)]);
  if(shortSaleText(u))rows.push(['融券限制',shortSaleText(u)]);
  if(u.short_sale_restriction&&u.short_wait_at)rows.push(['最近限空等待',u.short_wait_at.slice(11,19)+
    (u.short_resumed_at?' 開始等待 · '+u.short_resumed_at.slice(11,19)+' 恢復洗價':' 開始等待')]);
  if(u.exit_rejection)rows.push(['最近拒單',u.exit_rejection]);
  if(u.position&&(shortSaleText(u)||u.exit_rejection||state.symbol_holds?.[u.symbol]))rows.push(['出場說明',exitStatus(u,market)[1]]);
  if(u.protection?.limit_guard)rows.push(['停板前保護',fmt(u.protection.limit_guard,2)+'（提前 '+u.protection.ticks+(u.short_sale_restriction?' 檔 · 依限空價格掛單）':' 檔 · 優先市價 ROD）')],['最早保護觸發',fmt(u.protection.effective_stop,2)]);
  else if(u.protection?.unavailable)rows.push(['停板前保護',u.protection.unavailable]);
  if(u.exit_trigger?.reason==='LIMIT_GUARD'){
    const trigger=u.exit_trigger, active=state.orders.find(o=>o.id===u.exit);
    rows.push(['觸發原因','停板保護 · '+trigger.ticks+' 檔 · 正式成交 '+fmt(trigger.price,2)+' / 保護價 '+fmt(trigger.guard,2)]);
    if(active?.purpose==='TP'&&u.intent==='STOP')rows.push(['停板出場進度',active.status==='WAIT_FILL_DETAILS'?'等待原停利單成交明細':'等待原停利單撤銷確認']);
    if(active?.purpose==='IOC'&&active.filled)rows.push(['IOC 出場進度','已回報 '+fmt(active.filled)+' 股']);
    if(state.symbol_holds?.[u.symbol])rows.push(['待核對',state.symbol_holds[u.symbol]]);
  }
  $('unit-dismiss').hidden=!u.position||dismissed(u)||state.broker?.startup_mode!=='broker'||state.broker?.read_only||
    !state.broker?.settings_book_ready||!!state.broker?.monitoring?.pending_review;
  if(dismissed(u))rows.push(['已移交手動',u.dismissal.at.slice(0,19).replace('T',' ')+' · 本輪不會自動出場']);
  $('unit-detail').innerHTML='<dl>'+rows.map(([a,b])=>'<dt>'+esc(a)+'</dt><dd>'+esc(b)+'</dd>').join('')+'</dl>';applyControls();
}

async function showShutdown(){
  if($('shutdown-dialog').open)return;
  $('shutdown-impact').textContent='正在核對目前狀態…';$('shutdown-confirm').disabled=true;$('shutdown-dialog').showModal();
  try{
    const p=await request('/api/shutdown-preview');if(p.instance_id!==instance)throw Error('後端已變更，請先核對');
    $('shutdown-impact').textContent='本機最後狀態有 '+p.positions.length+' 筆持有部位、'+p.active_orders+' 筆未完成委託。';
  }catch(error){$('shutdown-impact').textContent='目前狀態無法確認，仍可結束。下次開啟請核對帳本與券商回報。'}
  finally{$('shutdown-confirm').disabled=false;}
}
function shutdownProgress(op){
  $('shutdown-stage').textContent=op.stage;
  $('shutdown-steps').innerHTML=op.steps.filter(s=>s.message!==op.stage).map(s=>'<li>'+esc(s.message)+'</li>').join('');
}
function closedScreen(result={}){
  backendGone=true;closing=false;window.removeEventListener('beforeunload',protectPage);
  clearInterval(refreshTimer);clearInterval(activityTimer);sessionStorage.removeItem('pending-operation');
  const needsReview=result.forced||!result.saved||result.broker_cleanup_confirmed===false;
  $('shutdown-icon').className='complete';$('shutdown-icon').textContent='✓';$('shutdown-title').textContent='程式已結束';
  $('shutdown-stage').textContent=result.saved?'帳本已保存，引擎已停止，本機服務已離線。':'引擎已停止，本機服務已離線。帳本的最後保存結果待核對。';
  $('shutdown-note').textContent=needsReview?'下次請核對帳本、券商委託和庫存。'+(result.recovery_file?' 關閉紀錄 '+result.recovery_file:' 關閉紀錄未能保存。'):
    result.recording_complete===false?'交易帳本已保存。部分診斷紀錄未完整保存。':'現在可以關閉這個分頁或視窗。';
  $('shutdown-recovery').hidden=true;applyControls();
  if(desktopAPI())setTimeout(finishDesktopClose,needsReview?1800:900);
}
async function finishDesktopClose(stop=false){
  try{
    const desktop=desktopAPI();
    if(!desktop)return;
    const done=await desktop.finish_close(instance,stop===true);
    if(done===false)throw Error('請從視窗右上角關閉');
  }catch(error){
    $('shutdown-note').textContent='視窗尚未關閉。可從右上角結束視窗。';
    $('shutdown-recovery').hidden=false;
  }
}
function showShutdownFailure(error){
  $('shutdown-screen').hidden=false;
  $('shutdown-title').textContent='尚未確認程式已結束';$('shutdown-stage').textContent=error.message;
  $('shutdown-icon').className='failed';$('shutdown-icon').textContent='!';
  $('shutdown-note').textContent='可再次要求程式結束，或關閉視窗。下次開啟請核對帳本與券商回報。';
  $('shutdown-recovery').hidden=false;
}
function observeShutdown(id){
  if(shutdownWatch)return shutdownWatch;
  shutdownObserved=id;
  closing=true;applyControls();document.querySelectorAll('dialog[open]').forEach(d=>d.close());
  $('shutdown-screen').hidden=false;$('shutdown-recovery').hidden=true;$('shutdown-icon').className='spinner large';$('shutdown-icon').textContent='';$('shutdown-title').textContent='正在結束工作台';
  const expected=instance;
  shutdownWatch=(async()=>{
    const deadline=Date.now()+35000;
    try{
      let result;
      while(Date.now()<deadline){
        const op=await readOperation(id,expected);shutdownProgress(op);
        if(op.status==='succeeded'){result=op.result;break}
        if(['failed','cancelled'].includes(op.status))throw Error(op.error||'資源尚未確認關閉');
        await delay(150);
      }
      if(!result?.engine_closed||result.instance_id!==expected)throw Error('尚未取得本次引擎停止確認');
      $('shutdown-stage').textContent='引擎已停止，正在確認本機服務結束';
      try{await request('/api/shutdown-ack',{operation_id:id,instance_id:expected});}
      catch(error){if(!(error instanceof TypeError)&&error.name!=='AbortError')throw error;}
      while(Date.now()<deadline){
        try{
          const health=await request('/api/health',undefined,1500);
          if(health.instance_id!==expected)throw Error('本機服務已被另一個程序接替，請重新核對');
        }catch(error){if(error instanceof TypeError){closedScreen(result);return}throw error}
        await delay(200);
      }
      throw Error('尚未確認本機服務已離線');
    }catch(error){
      showShutdownFailure(error);
      if(desktopAPI()&&instance===expected&&!instanceChanged)finishDesktopClose(true);
    }finally{shutdownWatch=null}
  })();
  return shutdownWatch;
}
async function startShutdown(){
  $('shutdown-dialog').close();closing=true;applyControls();
  const id=uid();
  try{
    const result=await request('/api/shutdown',{request_id:id});
    if(result.instance_id!==instance)throw Error('後端已變更，請核對原帳本');
    observeShutdown(result.operation_id);
  }catch(error){
    if(error instanceof TypeError||error.name==='AbortError'){
      if(desktopAPI())finishDesktopClose(true);
      observeShutdown(id);
    }else{
      showShutdownFailure(error);
    }
  }
}

$('lots').addEventListener('input',()=>{clearTimeout(previewTimer);previewTimer=setTimeout(preview,200)});
$('daytrade-type').addEventListener('change',render);
$('symbol').addEventListener('change',()=>{defaults(true);render()});$('side').addEventListener('change',()=>{preview();applyControls()});$('price-type').addEventListener('change',()=>{defaults(true);preview();applyControls()});
$('price').addEventListener('input',()=>{
  clearTimeout(previewTimer);
  ++previewSerial;
  applyControls();
  const issue=limitProblem(state.contracts?.[$('symbol').value]);
  $('take-price').textContent=$('stop-price').textContent='—';
  $('price-range').textContent=issue;
  if(!issue)previewTimer=setTimeout(preview,200);
});
function selectPaperEntry(direct){
  if(!paperMode()||direct===directEntry())return;
  paperFillRun=direct?state.run_id:null;
  if(direct&&!$('price').value)defaults(true);
  render();preview();
  if(direct){$('price').focus();$('price').select()}
}
$('paper-order-mode').addEventListener('click',()=>selectPaperEntry(false));
$('paper-fill-mode').addEventListener('click',()=>selectPaperEntry(true));
$('open-form').addEventListener('submit',e=>{
  e.preventDefault();
  act(async()=>{
    if(!paperMode()||entryProblem())return;
    const direct=directEntry();
    const body={symbol:$('symbol').value,side:$('side').value,daytrade_type:$('daytrade-type').value,
                lots:Number($('lots').value),price:$('price').value};
    body.run_id=state.run_id;
    if(!direct)Object.assign(body,{price_type:$('price-type').value,tif:$('entry-tif').value});
    const result=await command(direct?'/api/paper-position':'/api/open',body);
    const filled=result?.filled||0;
    if(direct&&filled===body.lots*1000){
      message(body.symbol+' 已按指定價 '+fmt(body.price,2)+' 元建立模擬部位，本次 '+body.lots+' 張。');return;
    }
    const summary=body.symbol+' 模擬委託'+(filled?'已成交 '+fmt(filled)+' 股':'尚未成交');
    if(result?.terminal==='FILLED')message(summary+'。');
    else if(result?.terminal==='CANCELLED')message(summary+'，'+body.tif+(filled?' 餘量已取消。':' 已取消。'));
    else if(result?.terminal==='REJECTED')message(body.symbol+' 模擬委託已拒絕。',true);
    else message(summary+'，'+(filled?'餘量':'')+'等待撮合，可至「在途委託」查看或撤單。');
  });
});
$('play-button').addEventListener('click',()=>act(()=>command('/api/control',{action:'play'})));$('step-button').addEventListener('click',()=>act(()=>command('/api/control',{action:'step'})));$('speed').addEventListener('change',()=>act(()=>command('/api/control',{action:'speed',value:Number($('speed').value)})));
$('new-run').addEventListener('click',()=>act(async()=>{if(!confirm('建立新帳本？原帳本與未完成狀態會保留，畫面將切換至新帳本。'))return;await command('/api/new');lastSymbol='';$('tools-dialog').close();message('已建立新帳本，原帳本仍保留。')}));
$('fault-submit').addEventListener('click',()=>act(async()=>{await command('/api/fault',{symbol:$('symbol').value,kind:$('fault-kind').value});message('已套用目前股票的異常測試情境。')}));
for(const id of ['disconnect','reconnect','reconcile'])$(id).addEventListener('click',()=>act(async()=>{
  const result=await command('/api/'+id,id==='disconnect'?{restore_after:3}:{});
  if(id==='reconcile'&&state.mode==='broker'){
    message(result?.ok?'券商原單與庫存核對完成。':'部分帳務仍待核對，請查看部位的出場狀態。');
  }else{
    message(id==='disconnect'?'本機通道暫時中斷，系統會持續自動恢復。':id==='reconnect'?'本機通道恢復，系統會自動核對並等待新的成交。':'已核對本機委託與策略庫存。');
  }
}));
$('quote-submit').addEventListener('click',()=>act(()=>command('/api/quote',{symbol:$('symbol').value,last:$('quote-last').value,bid:$('quote-bid').value,ask:$('quote-ask').value,bid_shares:Number($('bid-size').value),ask_shares:Number($('ask-size').value),trade_shares:Number($('trade-size').value),data_type:$('quote-type').value==='book'?1:2,simtrade:$('quote-type').value==='indicative'?1:0,mode:$('quote-type').value==='odd'?'ODD':'COMMON'})));
$('quote-last').addEventListener('change',()=>{for(const id of ['quote-bid','quote-ask'])$(id).value=$('quote-last').value});
$('seek-submit').addEventListener('click',()=>act(()=>command('/api/control',{action:'seek',at:$('seek-time').value})));
$('orders').addEventListener('click',e=>{const cancel=e.target.closest('[data-cancel]'),finish=e.target.closest('[data-finish]');if(cancel)showOrderControl(cancel.dataset.cancel);if(finish)act(()=>command('/api/finish',{order:finish.dataset.finish}))});
$('positions').addEventListener('click',e=>{const row=e.target.closest('[data-unit]');if(row)showUnit(row.dataset.unit)});
function settingsNeedAccount(){
  return accountMode()||state?.broker?.quote_source==='live';
}
function settingsBookReady(){
  return !settingsNeedAccount()||state.broker?.settings_book_ready===true;
}
function openSettings(){
  if(!state?.config||!state.broker?.startup_mode||closing||backendGone||instanceChanged)return;
  if(!settingsBookReady()){
    settingsAfterLogin={instance,mode:state.broker.startup_mode};
    $('settings-login-intent').hidden=false;
    if(!$('login-dialog').open)$('login-dialog').showModal();
    return;
  }
  showSettings();
}
function resumeSettingsAfterLogin(){
  const pending=settingsAfterLogin;
  if(!pending||!$('login-dialog').open)return;
  if(pending.instance!==instance||pending.mode!==state.broker?.startup_mode||closing||instanceChanged){
    settingsAfterLogin=null;$('settings-login-intent').hidden=true;return;
  }
  if(!state.config||!settingsBookReady()||state.backend.phase!=='ready')return;
  settingsAfterLogin=null;
  $('settings-login-intent').hidden=true;
  $('login-dialog').close();
  showSettings();
}
function requireSettingsBook(){
  if(settingsRun!==state?.run_id)throw Error('帳本已切換，請重新開啟交易參數');
  if(!settingsBookReady())throw Error('請先重新登入並確認原帳本，再開啟交易參數');
}
function showSettings(){
  if($('settings-dialog').open)return;
  settingsRun=state.run_id;
  const c=state.config;
  const fields={'tp-percent':shiftDecimal(c.take_profit,2),'sl-percent':shiftDecimal(c.stop_loss,2),
    'daily-limit':c.daily_limit,fee:c.fee,tax:c.tax,borrow:c.borrow,'guard-ticks':c.limit_guard_ticks??3,
    'entry-cutoff':c.cool,'force-time':state.effective_schedule?.force||c.force,
    'exit-reprice-seconds':c.exit_reprice_seconds??30};
  for(const [id,value] of Object.entries(fields))$(id).value=value;
  const legacy=$('legacy-exit-schedule'),savedClosing=c.closing_fallback||'13:28:00';
  legacy.hidden=fields['force-time']===c.force&&savedClosing==='13:25:00';
  legacy.textContent='舊帳本設定為 '+c.force+' 開始、'+savedClosing+
    ' 補掛。有效時間為 '+fields['force-time']+' 開始、13:25:00 交接。請確認後儲存。';
  $('schedule-error').hidden=true;
  $('settings-dialog').showModal();
}
for(const id of ['settings-open','settings-summary-open'])$(id).addEventListener('click',openSettings);
$('schedule-form').addEventListener('input',()=>{$('schedule-error').hidden=true});
$('schedule-form').addEventListener('submit',event=>{
  event.preventDefault();
  (async()=>{
    requireSettingsBook();
    $('schedule-error').hidden=true;
    const schedule={cool:$('entry-cutoff').value,force:$('force-time').value,closing_fallback:'13:25:00'};
    const saved=await command('/api/schedule',{run_id:settingsRun,schedule});
    $('settings-dialog').close();
    message('進出場時間已儲存至目前帳本。');
    if(saved.adjusted_from){
      $('schedule-adjustment-text').textContent='尾盤出場時間提前至 '+saved.schedule.force+'，最後進場時間已由 '+saved.adjusted_from+' 同步調整為 '+saved.schedule.cool+'。';
      $('schedule-adjustment').showModal();
    }
  })().catch(error=>{
    $('schedule-error').textContent=error.message;
    $('schedule-error').hidden=false;
  });
});
$('exit-reprice-form').addEventListener('submit',event=>{
  event.preventDefault();
  act(async()=>{
    requireSettingsBook();
    const seconds=Number($('exit-reprice-seconds').value);
    if(!Number.isSafeInteger(seconds)||seconds<1)throw Error('請輸入正整數秒數');
    await command('/api/exit-reprice',{run_id:settingsRun,seconds});
    $('settings-dialog').close();message('出場重掛等待已儲存至目前帳本。');
  });
});
$('settings-form').addEventListener('submit',event=>{
  event.preventDefault();
  act(async()=>{
    requireSettingsBook();
    if(!hybridMode()&&!confirm('以新參數建立新帳本？目前帳本的未完成狀態會保留。'))return;
    const config={...state.config,take_profit:shiftDecimal($('tp-percent').value,-2),
      stop_loss:shiftDecimal($('sl-percent').value,-2),daily_limit:$('daily-limit').value,
      fee:$('fee').value,tax:$('tax').value,borrow:$('borrow').value,
      limit_guard_ticks:Number($('guard-ticks').value),
      force:state.effective_schedule?.force||state.config.force,closing_fallback:'13:25:00'};
    await command(state.broker?.quote_source==='live'?'/api/settings':'/api/new',{config,run_id:settingsRun});
    lastSymbol='';$('settings-dialog').close();message(hybridMode()?'出場參數已儲存至目前帳本。':'新參數已套用至新帳本。');
  });
});
$('csv-import').addEventListener('click',()=>act(async()=>{const file=$('csv-file').files[0];if(!file)throw Error('請先選擇 CSV 檔');if(!confirm('驗證 CSV 並建立新帳本？目前帳本將保留。'))return;await command('/api/import-csv',{csv:await file.text()});lastSymbol='';$('tools-dialog').close();message('CSV 已匯入新帳本，資料品質仍須由提供者確認。')}));
async function saveFile(filename,text){const desktop=desktopAPI();if(desktop){const result=await desktop.save_file(filename,text);message(result.saved?'已儲存 '+result.filename:'已取消儲存。');return}const url=URL.createObjectURL(new Blob([text],{type:'application/json'}));const a=document.createElement('a');a.href=url;a.download=filename;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message('已整理紀錄並交給瀏覽器下載。')}
$('export').addEventListener('click',()=>act(async()=>{const data=await command('/api/export');await saveFile('trading-'+state.run_id.slice(0,8)+'.json',JSON.stringify(data,null,2))}));
$('recording-export').addEventListener('click',()=>act(async()=>{const data=await command('/api/export-recording');await saveFile(data.filename,data.text)}));
$('recording-import').addEventListener('click',()=>act(async()=>{const file=$('recording-file').files[0];if(!file)throw Error('請選擇 JSONL 紀錄');if(!confirm('使用紀錄建立新的回放帳本？原帳本會保留。'))return;await command('/api/import-recording',{text:await file.text()});lastSymbol='';$('tools-dialog').close();message('已建立行情回放帳本；舊委託不會重送。')}));
$('holdings-submit').addEventListener('click',()=>act(()=>command('/api/holdings',{symbol:$('symbol').value,common_shares:Number($('baseline-shares').value),odd_shares:Number($('odd-shares').value)})));
window.requestDesktopClose=()=>{if(backendGone){finishDesktopClose();return}if(!closing)act(showShutdown)};
const openGuide=DeskGuide.mount($('help-dialog'),()=>state);
$('help-open').addEventListener('click',()=>openGuide());
$('order-help').addEventListener('click',()=>openGuide('orders'));
$('market-clock').addEventListener('click',()=>openGuide('clock'));
$('tools-open').addEventListener('click',()=>$('tools-dialog').showModal());
document.querySelectorAll('[data-close]').forEach(b=>b.addEventListener('click',()=>$(b.dataset.close).close()));
for(const name of ['bubbles','table'])$('view-'+name).addEventListener('click',()=>{view=name;for(const n of ['bubbles','table']){$('view-'+n).classList.toggle('selected',n===name);$('view-'+n).setAttribute('aria-pressed',String(n===name))}render()});
document.querySelectorAll('[data-record]').forEach(button=>button.addEventListener('click',()=>selectRecord(button.dataset.record)));
$('message-dismiss').addEventListener('click',()=>{clearTimeout(messageTimer);messageTimer=null;$('message').hidden=true});
$('activity-dismiss').addEventListener('click',()=>{dismissedActivityKey=activityKey;$('activity').hidden=true});
for(const id of ['system-messages-open','quote-warning'])$(id).addEventListener('click',()=>{selectWorkspace('records');selectRecord('event-panel')});
$('canvas-expand').addEventListener('click',()=>expandCanvas(!document.body.classList.contains('canvas-expanded')));
$('entry-toggle').addEventListener('click',()=>toggleEntry(document.body.classList.contains('entry-collapsed')||document.body.classList.contains('canvas-expanded')));
$('working-refresh').addEventListener('click',()=>act(async()=>{if(accountMode())await command('/api/working-orders');else renderWorking()}));
$('working-rows').addEventListener('click',e=>{
  const b=e.target.closest('[data-order-action="cancel"]');if(b)showOrderControl(b.dataset.brokerId);
});
$('cancel-all-auto').addEventListener('click',()=>showOrderControl());
$('order-control-dialog').addEventListener('close',()=>{selectedControl=null});
$('order-control-form').addEventListener('submit',e=>{
  e.preventDefault();
  const c=selectedControl;
  if(busy||!controlStillCurrent(c))return;
  const orders=c.rows.map((r,index)=>({broker_id:r.broker_id,cancel_token:r.cancel_token,
    stop_monitoring:!!$('order-control-list').querySelector('[data-stop-index="'+index+'"]')?.checked}));
  $('order-control-dialog').close();
  act(async()=>{
    const result=await command(c.account?'/api/order-control':'/api/cancel',{
      action:'cancel',confirmed:true,run_id:c.run_id,scope:c.scope,orders,
      ...(c.account?{account_key:c.account_key,generation:c.generation}:{})});
    const ok=result.results.filter(r=>['submitted','confirmed'].includes(r.status)).length;
    const unknown=result.results.filter(r=>r.status==='unknown').length;
    const skipped=result.total-ok-unknown;
    const status=(c.account?'已送出 ':'已撤銷 ')+ok+' 筆'+(skipped?'，未送出 '+skipped+' 筆':'')+
      (unknown?'，結果未明 '+unknown+' 筆，請勿重送':'')+'。';
    message(status+(c.account?'請在「最近的委託操作」核對結果。':''),!!(unknown||skipped));
  });
});
document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!document.querySelector('dialog[open]')&&document.body.classList.contains('canvas-expanded')){expandCanvas(false);$('canvas-expand').focus()}});
$('shutdown').addEventListener('click',()=>act(showShutdown));$('shutdown-cancel').addEventListener('click',()=>$('shutdown-dialog').close());$('shutdown-confirm').addEventListener('click',startShutdown);
$('shutdown-return').addEventListener('click',()=>{$('shutdown-screen').hidden=true;closing=false;applyControls()});$('shutdown-retry').addEventListener('click',startShutdown);
$('shutdown-window-close').addEventListener('click',()=>{
  if(desktopAPI()){finishDesktopClose(true);return;}
  window.removeEventListener('beforeunload',protectPage);window.close();
  $('shutdown-note').textContent='可以關閉這個分頁。本機服務是否已結束仍待核對。';
});
$('shutdown-notice-dismiss').addEventListener('click',()=>$('shutdown-notice').hidden=true);
$('login-open').addEventListener('click',()=>$('login-dialog').showModal());
$('activity-login').addEventListener('click',()=>$('login-dialog').showModal());
$('login-dialog').addEventListener('close',()=>{
  settingsAfterLogin=null;
  $('settings-login-intent').hidden=true;
});
$('broker-setup-start').addEventListener('click',()=>act(async()=>{
  if(!state?.broker_setup||state.broker_setup.status==='preparing')return;
  $('broker-setup-start').disabled=true;
  try{await request('/api/prepare-broker',{});await refresh()}
  catch(error){$('broker-setup-start').disabled=false;loginFeedback(error.message,true)}
}));
$('login-form').addEventListener('submit',e=>{e.preventDefault();const body={person_id:$('person-id').value,password:$('login-password').value,environment:$('login-environment').value};$('login-password').value='';$('person-id').value='';loginError='';loginFeedback('登入要求已送出，正在準備券商元件；下方會持續更新進度。');act(async()=>{try{await command('/api/login',body);loginError='';renderBroker()}catch(error){loginError=error.message;loginFeedback(loginError,true);throw error}finally{body.password='';body.person_id=''}})});
$('account-select').addEventListener('change',applyControls);
$('account-confirm').addEventListener('click',()=>act(async()=>{
  const key=$('account-select').value;
  if(state.broker?.status==='connected'&&state.broker.account_key===key&&(!settingsAfterLogin||settingsBookReady())){
    if(settingsAfterLogin){resumeSettingsAfterLogin();return;}
    $('login-dialog').close();
    return;
  }
  const confirmation={key,generation:state.broker?.generation||0};
  pendingAccountClose=confirmation;loginError='';
  try{await command('/api/select-account',{key});renderBroker()}
  catch(error){if(pendingAccountClose===confirmation)pendingAccountClose=null;loginError=error.message;loginFeedback(loginError,true);throw error}
}));
function dismissed(unit){return !!unit.dismissal&&!unit.manual_scope_change}
let itemRequest=null;
function itemError(error){
  $('item-error').textContent=error.message;
  $('item-error').hidden=false;
  if(!$('item-dialog').open)message(error.message,true);
}
function listItems(){
  itemRequest=null;
  const held=state.units.filter(u=>u.position>0),prior=state.ledger_day<state.clock.slice(0,10);
  const remaining=held.filter(u=>!dismissed(u));
  $('item-error').hidden=$('item-preview').hidden=$('item-approve').hidden=$('item-back').hidden=true;
  $('item-carry').hidden=!prior||!!remaining.length||!held.length;
  $('item-guide').textContent=state.broker.account_label+' · '+state.ledger_day+'　尚有 '+remaining.length+' 筆未略過。'+
    (prior?'確認續抱後，請再檢視今日納管範圍。跨日核對完成前不會自動出場。':'只處理選取的部位，其他部位維持原狀。');
  const list=$('item-list');list.hidden=false;list.replaceChildren();
  for(const unit of held){
    const row=document.createElement('article'),info=document.createElement('div');
    const title=document.createElement('strong'),note=document.createElement('small');
    title.textContent=[unit.symbol,unit.name,positionType(unit),unit.side==='LONG'?'多':'空',fmt(unit.position)+' 股'].join(' ');
    const reason=state.symbol_holds?.[unit.symbol]||'';
    const quote=positionQuote(unit.symbol,state.quotes.find(q=>q.symbol===unit.symbol));
    note.textContent=[dismissed(unit)?'已略過 · 手動處理':prior?'跨日未平倉':exitStatus(unit,quote)[0],reason].filter(Boolean).join(' · ');
    info.append(title,note);row.append(info);
    if(!dismissed(unit)){
      const button=document.createElement('button');button.textContent='檢視這一筆';
      button.addEventListener('click',()=>reviewItem(unit.ticket));row.append(button);
    }
    list.append(row);
  }
  if(!$('item-dialog').open)$('item-dialog').showModal();
}
async function reviewItem(ticket){
  const owner={ticket,action:'dismiss',run_id:state.run_id,account_key:state.broker.account_key,generation:state.broker.generation};
  $('item-error').hidden=true;
  try{
    const r=await command('/api/book-recovery',{...owner,step:'preview'});
    if(!$('item-dialog').open)return;
    itemRequest={...owner,step:'commit',confirmed:true,token:r.token};
    $('item-list').hidden=$('item-carry').hidden=true;
    $('item-preview').hidden=$('item-back').hidden=$('item-approve').hidden=false;
    $('item-symbol').textContent=r.symbol+' · '+(r.credit?'資券':'現股')+(r.side==='LONG'?'做多':'做空')+' · '+fmt(r.shares)+' 股';
    $('item-data').textContent=r.account+'　'+r.day+(r.credit?'':'　券商現股庫存 '+fmt(r.inventory)+' 股')+(r.reason?'　'+r.reason:'');
    $('item-effect').textContent=(r.day<r.today?'這筆會從舊帳本的圖示畫面收起。今日新增成交另行核對，不會一起略過。':
      '這一輪改由你手動處理，停止停利、停損與尾盤出場。若再加碼，合併部位仍須手動處理。')+
      '不會送單、撤單或認列平倉。列表和庫存差異警示會保留。';
  }catch(error){itemError(error)}
}
$('book-items').addEventListener('click',listItems);
$('unit-dismiss').addEventListener('click',()=>{const id=selected;$('unit-dialog').close();listItems();reviewItem(id)});
$('item-close').addEventListener('click',()=>$('item-dialog').close());
$('item-back').addEventListener('click',listItems);
$('item-approve').addEventListener('click',async()=>{
  if(busy||!itemRequest)return;
  const body=itemRequest;itemRequest=null;
  try{
    await command('/api/book-recovery',body);
    if($('item-dialog').open)listItems();
  }catch(error){if($('item-dialog').open)listItems();itemError(error)}
});
$('item-carry').addEventListener('click',()=>{$('item-dialog').close();act(()=>reviewBook('carry'))});
let bookRequest=null;
async function reviewBook(action){
  const broker=state.broker,resume=action==='resume',carry=action==='carry';
  const owner={run_id:state.run_id,account_key:broker.account_key,generation:broker.generation};
  const view=resume?broker.monitoring.pending_review:await command('/api/book-recovery',{...owner,action,step:'preview'});
  if(!view||owner.run_id!==state.run_id||owner.account_key!==state.broker.account_key||owner.generation!==state.broker.generation)
    throw Error('帳本或帳號已變更，請重新檢視');
  bookRequest={...owner,action,step:resume?'resume':'commit',token:view.token,confirmed:true};
  $('book-title').textContent=resume?'恢復自動出場':carry?'確認現股續抱':'手動重置帳本';
  $('book-source').textContent=broker.account_label+'　原帳本 '+view.previous_day+'　→　監控日 '+view.day;
  const rows=$('book-rows');rows.replaceChildren();
  const columns=['previous','inventory','protected','today','credit'];
  $('book-manual').hidden=!view.rows.some(r=>r.manual);
  if(!$('book-manual').hidden)columns.splice(3,0,'manual');
  for(const r of view.rows){
    const tr=rows.insertRow();
    tr.insertCell().textContent=r.symbol;
    for(const key of columns)tr.insertCell().textContent=(r[key]??0).toLocaleString('zh-TW');
  }
  if(!view.rows.length){
    const cell=rows.insertRow().insertCell();cell.colSpan=6;cell.textContent='沒有需要納管的部位';
  }
  $('book-effect').textContent=resume?
    '恢復後將按原設定監控今日部位。若已到出清時間或符合出場條件，可能立即送出實單。':
    (carry?'前日現股多單轉為保留庫存，今天新增的成交另行納管。':'依券商庫存與今日成交重建整個帳號的監控範圍。')+
    '原帳本會封存，沿用交易參數及自選股。重建不會送單或撤單，完成後須另行確認恢復自動出場。';
  $('book-error').hidden=true;
  $('book-consent').textContent=resume?'我已確認監控股數，啟用實單自動出場。':'我已核對帳號、保留庫存及今日重新納管的股數。';
  $('book-confirm').textContent=resume?'恢復自動出場':carry?'確認續抱並重建':'確認重置帳本';
  $('book-agree').checked=false;
  $('book-confirm').disabled=true;
  $('book-dialog').showModal();
}
for(const action of ['carry','reset','resume'])
  $('book-'+action).addEventListener('click',()=>act(()=>reviewBook(action)));
$('book-agree').addEventListener('change',()=>{$('book-confirm').disabled=!bookRequest||!$('book-agree').checked||busy});
$('book-cancel').addEventListener('click',()=>$('book-dialog').close());
$('book-dialog').addEventListener('close',()=>{bookRequest=null});
$('book-confirm').addEventListener('click',async()=>{
  if(!bookRequest||!$('book-agree').checked||busy)return;
  const request=bookRequest;bookRequest=null;
  try{
    const result=await command('/api/book-recovery',request);
    $('book-dialog').close();
    if(result.ready)message('已重新核對並恢復監控');
  }catch(error){
    $('book-error').textContent=error.message;
    $('book-error').hidden=false;
    if(!$('book-dialog').open)message(error.message,true);
  }
});
$('monitoring-resume').addEventListener('click',()=>{if(state.broker?.status!=='connected'||!state.broker.account_key){$('login-dialog').showModal();return}act(async()=>{await command('/api/reconcile');renderBroker()})});
$('logout-button').addEventListener('click',()=>act(async()=>{if(!confirm('登出後將停止即時行情與自動監控；券商未完成委託不會自動取消。確定登出？'))return;await command('/api/logout',{confirmed:true});loginError='';message('已登出券商，帳本保留。')}));
$('mode-offline').addEventListener('click',()=>act(async()=>{await command('/api/mode',{mode:'offline'});$('login-dialog').close();message('已切回獨立的離線帳本。')}));
$('simulation-exit-dismiss').addEventListener('click',()=>$('simulation-exit-notice').hidden=true);
for(const mode of ['hybrid','paper','broker'])$('choose-'+mode).addEventListener('click',()=>act(async()=>{
  try{
    await command('/api/select-mode',{mode});$('initial-mode-error').textContent='';
    if(mode==='hybrid'){if(!$('login-dialog').open)$('login-dialog').showModal()}
    else message('本次固定使用'+(mode==='paper'?'本機演練':'實單模式')+'；變更請結束後重新開啟。');
  }
  catch(error){$('initial-mode-error').textContent=error.message;throw error}
}));
$('initial-mode-dialog').addEventListener('cancel',event=>{if(!state?.broker?.startup_mode)event.preventDefault()});
$('initial-mode-exit').addEventListener('click',()=>act(showShutdown));
$('initial-mode-showcase').addEventListener('click',()=>selectWorkspace('showcase'));
$('quote-login').addEventListener('click',()=>act(()=>command('/api/quote-login')));
let etfRun=null;
$('paper-etf-open').addEventListener('click',()=>{
  if(!paperMode()||state.mode!=='offline')return;
  etfRun=state.run_id;
  $('paper-etf-form').reset();
  $('paper-etf-error').textContent='';
  $('paper-etf-dialog').showModal();
  $('paper-etf-symbol').focus();
});
$('paper-etf-form').addEventListener('submit',async e=>{
  e.preventDefault();
  if(!paperMode()||state.mode!=='offline'||busy)return;
  try{
    const result=await command('/api/paper-etf',{run_id:etfRun,symbol:$('paper-etf-symbol').value.trim().toUpperCase(),reference:$('paper-etf-price').value});
    $('symbol').value=result.symbol;
    $('paper-etf-dialog').close();
    defaults(true);render();
    message('已選取 '+result.symbol+'。可指定價建倉，或用演練工具提供模擬行情。');
  }catch(error){$('paper-etf-error').textContent=error.message}
});
$('watch-open').addEventListener('click',()=>{$('watch-feedback').textContent='';renderWatch();$('watch-dialog').showModal()});
$('watch-form').addEventListener('submit',e=>{e.preventDefault();act(async()=>{
  const symbol=$('watch-symbol').value.trim().toUpperCase();
  try{await command('/api/watch',{symbol});$('symbol').value=symbol;defaults(true);$('watch-symbol').value='';$('watch-feedback').textContent='已新增 '+symbol+'，等待訂閱確認與有效成交行情。'}
  catch(error){$('watch-feedback').textContent=error.message;throw error}
})});
$('watch-rows').addEventListener('click',e=>{const button=e.target.closest('[data-unwatch]');if(button)act(async()=>{
  try{await command('/api/unwatch',{symbol:button.dataset.unwatch});$('watch-feedback').textContent='已移除 '+button.dataset.unwatch+' 並取消行情訂閱。'}
  catch(error){$('watch-feedback').textContent=error.message;throw error}
})});
$('query-reports').addEventListener('click',()=>act(()=>command('/api/query-reports')));
$('report-kind').addEventListener('change',renderReports);$('report-symbol').addEventListener('input',renderReports);

const refreshTimer=setInterval(refresh,500),activityTimer=setInterval(renderActivity,200);
refresh();
