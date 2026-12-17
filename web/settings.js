'use strict';
const $ = id => document.getElementById(id);
const monitorAccount = document.querySelector('meta[name="monitor-account"]')?.content || ''; 
const pageNames = {models:'模型与服务', scan:'扫描设置', robots:'飞书机器人'};
let nativeSelectionId = '';
let localModelRows = [];
let robots = [];
let manualTestActive = false;
let modelsBusy = false;
let modelDraftVersion = 0;
let localModelsLoaded = false;
let localModelsRequest = null;
let runtimeSnapshot = null;

let activeSettingsToken = settingsToken;
let tokenRefresh = null;
function refreshSettingsToken() {
  if (!tokenRefresh) tokenRefresh = (async () => {
    const response = await fetch('/', {cache:'no-store', redirect:'error'});
    if (!response.ok) throw new Error('无法刷新页面认证，请重新打开设置页。');
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    const token = doc.querySelector('meta[name="settings-token"]')?.content;
    if (!token || !/^[A-Za-z0-9_-]{16,128}$/.test(token)) throw new Error('页面认证已过期，请重新打开设置页。');
    activeSettingsToken = token;
  })().finally(() => { tokenRefresh = null; });
  return tokenRefresh;
}
async function api(action, data = {}) {
  const send = token => fetch('/api/' + action, {method:'POST', headers:{'Content-Type':'application/json','X-Settings-Token':token}, body:JSON.stringify(data)});
  const token = activeSettingsToken;
  let response = await send(token);
  let result = await response.json();
  // This exact rejection occurs before the server dispatches any action. Retry
  // only once after refreshing the same-origin CSRF token, never on ambiguity.
  if (response.status === 403 && result.error === 'Origin or token rejected') {
    if (activeSettingsToken === token) await refreshSettingsToken();
    response = await send(activeSettingsToken);
    result = await response.json();
  }
  if (!response.ok) throw new Error(result.error || '请求失败，请稍后重试。');
  return result;
}
function feedback(id, text, tone = '') {
  const node = $(id);
  node.textContent = text;
  node.classList.remove('success','error');
  if (tone) node.classList.add(tone);
}
function setPage(name, writeHash = true) {
  if (!pageNames[name]) name = 'models';
  for (const [key, label] of Object.entries(pageNames)) {
    $('page-' + key).hidden = key !== name;
    const button = document.querySelector(`[data-page="${key}"]`);
    button.classList.toggle('active', key === name);
    if (key === name) button.setAttribute('aria-current','page'); else button.removeAttribute('aria-current');
  }
  $('breadcrumb_page').textContent = pageNames[name];
  document.title = pageNames[name] + ' · 推文监控';
  if (writeHash) history.replaceState(null,'','#' + name);
  if (runtimeSnapshot) renderRuntimeNotice(runtimeSnapshot);
}
document.querySelectorAll('[data-page]').forEach(b => b.addEventListener('click', () => {setPage(b.dataset.page);window.scrollTo(0,0);}));
window.addEventListener('hashchange', () => {const name=location.hash.slice(1);if(pageNames[name])setPage(name,false);});
setPage(location.hash.slice(1) || 'models', false);

function markModelDirty() {
  modelDraftVersion++;
  $('model_saved_state').textContent = '未保存';
  $('model_saved_state').className = 'badge dirty';
}
function updateBackend() {
  const backend = $('backend').value;
  const native = backend !== 'api';
  $('api_fields').hidden = native;
  $('native_fields').hidden = !native;
  for (const id of ['base_url','api_key','model','provider','models']) $(id).disabled = native;
  $('models_button').disabled = native || modelsBusy;
  for (const button of document.querySelectorAll('[data-engine]')) {
    const active = button.dataset.engine === backend;
    button.classList.toggle('selected', active);
    button.setAttribute('aria-pressed', String(active));
  }
  $('native_selected_model').textContent = nativeSelectionId && $('model').value ? $('model').value : '尚未选择型号';
  $('native_hint').textContent = backend === 'codex' ? '使用本机 Codex 用户登录，不混用 Cindy 账号。' : '使用本机 Pi 用户配置，不执行工具。';
}
function changeBackend(backend) {
  if ($('backend').value === backend) return;
  $('backend').value = backend;
  nativeSelectionId = '';
  updateBackend(); markModelDirty();
  if (backend !== 'api') {filterLocalModels();readLocalModels();}
}
document.querySelectorAll('[data-engine]').forEach(b => b.addEventListener('click', () => changeBackend(b.dataset.engine)));
$('backend').addEventListener('change', () => {nativeSelectionId='';updateBackend();markModelDirty();if($('backend').value!=='api'){filterLocalModels();readLocalModels();}});
const payload = () => ({backend:$('backend').value, selection_id:nativeSelectionId, provider:$('provider').value, base_url:$('base_url').value, api_key:$('api_key').value, model:$('model').value, enabled:$('enabled').checked});
function showSavedModelOption(model) {
  $('models').replaceChildren(new Option(model || '先读取列表，或手动填写型号', model || ''));
}
async function loadModel({preserveDraft = false} = {}) {
  const version = modelDraftVersion;
  const c = await api('config');
  $('summary_model').textContent = c.model || '尚未选择';
  $('summary_backend').textContent = `${c.backend === 'pi' ? '本机 Pi' : c.backend === 'codex' ? '本机 Codex' : '自定义 API'} · ${c.enabled ? '已启用' : '未启用'}`;
  if (preserveDraft || version !== modelDraftVersion) return;
  $('backend').value = c.backend || 'api'; nativeSelectionId = c.selection_id || '';
  for (const field of ['provider','base_url','model']) $(field).value = c[field] || '';
  $('enabled').checked = c.enabled === true;
  $('api_key').value = '';
  showSavedModelOption(c.model);
  updateBackend();
  $('summary_model').textContent = c.model || '尚未选择';
  $('summary_backend').textContent = `${c.backend === 'pi' ? '本机 Pi' : c.backend === 'codex' ? '本机 Codex' : '自定义 API'} · ${c.enabled ? '已启用' : '未启用'}`;
  $('model_saved_state').textContent = c.enabled ? '已启用' : '未启用';
  $('model_saved_state').className = c.enabled ? 'badge good' : 'badge';
  $('key_hint').textContent = c.key_saved ? '此地址已保存密钥，留空即可继续使用。' : '密钥保存在本机钥匙串，不会显示已保存的值。';
  feedback('status', c.backend && c.backend !== 'api' ? '已保存，使用当前来源的用户登录。' : c.key_saved ? '已载入配置 · 密钥已保存' : '填写接口与密钥，测试后保存。');
  if (c.backend && c.backend !== 'api') await readLocalModels();
}
for (const id of ['provider','base_url','api_key','model','enabled']) {
  $(id).addEventListener('input', markModelDirty);
}
$('model').addEventListener('input', () => showSavedModelOption($('model').value));
$('models').addEventListener('change', () => {$('model').value=$('models').value;markModelDirty();});
$('base_url').addEventListener('input', () => {
  $('models').replaceChildren(new Option('地址已变化，请刷新型号',''));
  $('api_key').value='';
  $('key_hint').textContent='地址已改变，请为此地址重新输入密钥；已保存的密钥仍只用于各自地址。';
  feedback('status','接口地址已修改，尚未测试或保存。');
});
async function runModel(action) {
  if (modelsBusy) return;
  if ($('backend').value !== 'api' && !nativeSelectionId) {feedback('status','请先选择本机模型，再测试或保存。','error');return;}
  modelsBusy = true;
  const version = modelDraftVersion;
  const submitted = payload();
  const catalogRoute = submitted.backend + '\n' + submitted.base_url;
  for (const id of ['models_button','test_button','save_button']) $(id).disabled = true;
  feedback('status', action === 'models' ? '正在读取模型列表…' : action === 'test' ? '正在验证翻译与结构化分析，临时失败最多重试一次…' : '正在保存…');
  try {
    const result = await api(action, submitted);
    if (action === 'models') {
      if (version !== modelDraftVersion || catalogRoute !== $('backend').value + '\n' + $('base_url').value) {feedback('status','配置或凭据已变化，未采用旧请求的型号列表。');return;}
      const current = $('model').value;
      $('models').replaceChildren(new Option('请选择模型',''));
      result.models.forEach(id => $('models').add(new Option(id,id)));
      if (result.models.includes(current)) $('models').value = current;
      feedback('status',`已读取 ${result.models.length} 个型号，请选择并测试。`,'success');
    } else if (action === 'save') {
      const changed = version !== modelDraftVersion;
      await loadModel({preserveDraft:changed});
      feedback('status',changed ? '已保存提交时的配置；你之后的修改仍未保存。' : result.message,'success');
      loadRuntime();
    } else if(version === modelDraftVersion) feedback('status',result.message,'success');
    else feedback('status','测试的是提交时的配置；当前修改尚未测试。');
  } catch (e) {feedback('status',e.message,'error');}
  finally {modelsBusy=false;for(const id of ['test_button','save_button'])$(id).disabled=false;updateBackend();}
}
$('models_button').addEventListener('click',()=>runModel('models'));
$('test_button').addEventListener('click',()=>runModel('test'));
$('save_button').addEventListener('click',()=>runModel('save'));

function localSource() {return $('backend').value === 'codex' ? 'codex-user' : 'pi-user';}
function showLocalModel() {
  const row = localModelRows.find(r => r.selection_id === $('local_models_select').value);
  $('local_model_import').disabled = !row?.importable;
  $('local_model_native').disabled = !row?.native_usable;
  feedback('local_models_detail', row ? `${row.provider} · ${row.cached ? '本机缓存目录' : '本机配置'}，实际可用性以模型测试为准。` : '选择当前来源的型号，测试后保存。');
}
function filterLocalModels() {
  const source = localSource();
  const search = $('local_models_search').value.trim().toLowerCase();
  const selected = nativeSelectionId;
  const rows = localModelRows.filter(r => r.source === source && r.native_usable);
  $('local_models_select').replaceChildren(new Option(rows.length ? '请选择型号' : localModelsLoaded ? '此来源暂无型号，请刷新或检查本机配置' : '正在读取型号…',''));
  const groups = new Map();
  rows.filter(r => r.selection_id === selected || `${r.name} ${r.id} ${r.provider}`.toLowerCase().includes(search)).forEach(r => {
    if (!groups.has(r.provider)) {const group=document.createElement('optgroup');group.label=r.provider;groups.set(r.provider,group);$('local_models_select').append(group);}
    groups.get(r.provider).append(new Option(r.name.toLowerCase() === r.id.toLowerCase() ? r.id : `${r.name} · ${r.id}`,r.selection_id));
  });
  if (selected && !rows.some(r=>r.selection_id===selected)) $('local_models_select').add(new Option(($('model').value||'已保存型号')+' · 目录中暂未找到',selected));
  if (selected) $('local_models_select').value=selected;
  showLocalModel();
}
async function readLocalModels(force = false) {
  if (localModelsLoaded && !force) {filterLocalModels();return;}
  if (localModelsRequest) return localModelsRequest;
  $('local_models_read').disabled=true;feedback('local_models_detail','正在读取当前来源的型号…');
  localModelsRequest=(async()=>{
    try {
      const result=await api('local-models');localModelRows=result.models;localModelsLoaded=true;
      filterLocalModels();
      if (result.warnings?.length) feedback('local_models_detail',result.warnings.join('\n'),'error');
    }catch(e){feedback('local_models_detail',e.message+' 已选型号保持不变。','error');}
    finally{$('local_models_read').disabled=false;localModelsRequest=null;}
  })();
  return localModelsRequest;
}
$('native_pick_open').addEventListener('click',()=>readLocalModels());
$('local_models_read').addEventListener('click',()=>readLocalModels(true));
$('local_models_source').addEventListener('change',filterLocalModels);
$('local_models_search').addEventListener('input',filterLocalModels);
$('local_models_select').addEventListener('change',()=>{showLocalModel();if($('local_models_select').value)applyLocalModel(true);});
function applyLocalModel(native) {
  const row=localModelRows.find(r=>r.selection_id===$('local_models_select').value);
  if(!row || (native ? !row.native_usable : !row.importable))return;
  $('backend').value=native ? row.source==='codex-user' ? 'codex' : 'pi' : 'api';
  nativeSelectionId=native ? row.selection_id : '';
  $('provider').value=row.provider;$('base_url').value=native?'':row.base_url;$('model').value=row.id;$('api_key').value='';
  showSavedModelOption(row.id);updateBackend();markModelDirty();
  feedback('status','已选择 '+row.name+'，尚未保存。请测试连接后保存。');
  // Selection stays in place; no second apply/import step or page jump.
}
$('local_model_native').addEventListener('click',()=>applyLocalModel(true));
$('local_model_import').addEventListener('click',()=>applyLocalModel(false));

function updatePresets() {
  document.querySelectorAll('[data-interval]').forEach(b=>b.classList.toggle('active',Number(b.dataset.interval)===Number($('scan_interval').value)));
}
document.querySelectorAll('[data-interval]').forEach(b=>b.addEventListener('click',()=>{$('scan_interval').value=b.dataset.interval;updatePresets();feedback('scan_status','间隔已调整，保存后生效。');}));
$('scan_interval').addEventListener('input',updatePresets);
async function loadScan() {
  const c=await api('scan-config');$('scan_interval').value=c.interval_seconds;
  $('summary_interval').textContent=c.interval_seconds%60===0 ? c.interval_seconds/60+' 分钟' : c.interval_seconds+' 秒';
  updatePresets();feedback('scan_status',`当前已保存：${c.interval_seconds} 秒。`);
}
$('scan_save').addEventListener('click',async()=>{
  if(!$('scan_interval').reportValidity())return;
  $('scan_save').disabled=true;
  try{const result=await api('scan-save',{interval_seconds:Number($('scan_interval').value)});await loadScan();feedback('scan_status',result.message,'success');}
  catch(e){feedback('scan_status',e.message,'error');}
  finally{$('scan_save').disabled=false;}
});

function renderRobotList() {
  $('robot_list').replaceChildren();
  for(const bot of robots){
    const button=document.createElement('button');button.type='button';button.className='robot-item';button.dataset.robot=bot.target_id;
    button.classList.toggle('selected',bot.target_id===$('robot_select').value);
    button.setAttribute('aria-pressed',String(bot.target_id===$('robot_select').value));
    const avatar=document.createElement('span');avatar.className='robot-avatar';avatar.textContent=bot.name.slice(0,1);avatar.setAttribute('aria-hidden','true');
    const copy=document.createElement('span');copy.className='robot-item-copy';
    const name=document.createElement('strong');name.textContent=bot.name;
    const state=document.createElement('small');state.textContent=bot.enabled?'已启用':'已停用';copy.append(name,state);button.append(avatar,copy);
    button.addEventListener('click',()=>{$('robot_select').value=bot.target_id;selectRobot();});$('robot_list').append(button);
  }
  $('robot_empty').hidden=robots.length>0;$('robot_list_count').textContent=robots.length;
  $('nav_robot_count').textContent=robots.length;
  $('summary_robots').textContent=robots.filter(b=>b.enabled).length+' / '+robots.length+' 启用';
}
function selectRobot() {
  const bot=robots.find(b=>b.target_id===$('robot_select').value);
  $('robot_name').value=bot?.name||'';$('webhook').value='';$('signing_secret').value='';
  $('delivery_enabled').checked=bot?.enabled||false;$('signing_enabled').checked=bot?.signing_enabled||false;
  $('signature_details').open=bot?.signing_enabled||false;
  $('robot_delete').disabled=!bot;
  $('robot_editor_title').textContent=bot?.name||'新增机器人';
  $('robot_editor_badge').textContent=bot?bot.enabled?'已启用':'已停用':'未保存';
  $('robot_editor_badge').className=bot?.enabled?'badge good':'badge';
  feedback('delivery_status',bot?'已保存 · Webhook 留空可继续使用':'填写名称与 Webhook 后保存。');
  renderRobotList();
}
async function refreshRobots(selected) {
  const c=await api('delivery-config');robots=c.bots||[];
  $('robot_select').replaceChildren(new Option('＋ 新增机器人',''));
  robots.forEach(b=>$('robot_select').add(new Option(b.name,b.target_id)));
  $('robot_select').value=selected===undefined?(robots[0]?.target_id||''):selected;
  selectRobot();
}
$('robot_select').addEventListener('change',selectRobot);
$('robot_new').addEventListener('click',()=>{$('robot_select').value='';selectRobot();$('robot_name').focus();});
for(const id of ['robot_name','webhook','signing_secret','signing_enabled','delivery_enabled']){
  $(id).addEventListener('input',()=>{$('robot_editor_badge').textContent='未保存';$('robot_editor_badge').className='badge dirty';});
}
$('robot_delete').addEventListener('click',async()=>{
  const target=$('robot_select').value;if(!target||!confirm('移除此机器人？历史发送回执将保留，重新添加同一地址不会重复发送。'))return;
  $('robot_delete').disabled=true;
  try{const r=await api('delivery-save',{action:'delete',target_id:target});await refreshRobots();feedback('delivery_status',r.message,'success');}
  catch(e){feedback('delivery_status',e.message,'error');$('robot_delete').disabled=false;}
});
$('delivery_save').addEventListener('click',async()=>{
  if(!$('robot_name').value.trim()){feedback('delivery_status','请先填写机器人名称。','error');$('robot_name').focus();return;}
  $('delivery_save').disabled=true;
  try{
    const result=await api('delivery-save',{name:$('robot_name').value,target_id:$('robot_select').value,webhook:$('webhook').value,signing_secret:$('signing_secret').value,signing_enabled:$('signing_enabled').checked,enabled:$('delivery_enabled').checked});
    await refreshRobots(result.target_id);feedback('delivery_status',result.message,'success');
  }catch(e){feedback('delivery_status',e.message,'error');}
  finally{$('delivery_save').disabled=false;}
});

const terminalTest=s=>['sent','failed','uncertain','idle'].includes(s);
function showManualTest(result) {
  feedback('delivery_test_status',(result.updated_at?'手动测试 · '+formatTime(result.updated_at)+'\n':'')+result.message+(result.tweet_id?'\n推文 '+result.tweet_id:''),result.status==='sent'?'success':['failed','uncertain'].includes(result.status)?'error':'');
  manualTestActive=!terminalTest(result.status);$('delivery_test_latest').disabled=manualTestActive;
  if(!manualTestActive)sessionStorage.removeItem('manual-feishu-request');
}
async function pollManualTest(requestId) {
  try{
    const result=await api('delivery-test-status',requestId?{request_id:requestId}:{});showManualTest(result);
    if(manualTestActive)setTimeout(()=>pollManualTest(result.request_id),1500);
  }catch(e){feedback('delivery_test_status','状态查询失败，请刷新确认结果，不要立即重复发送。','error');$('delivery_test_latest').disabled=true;}
}
$('delivery_test_latest').addEventListener('click',async()=>{
  if(manualTestActive)return;
  if(!$('robot_select').value){feedback('delivery_test_status','请先保存并选择要测试的机器人。','error');return;}
  manualTestActive=true;$('delivery_test_latest').disabled=true;
  const requestId=sessionStorage.getItem('manual-feishu-request')||crypto.randomUUID();sessionStorage.setItem('manual-feishu-request',requestId);
  feedback('delivery_test_status','正在准备最新一条测试，请稍候…');
  try{const result=await api('delivery-test-latest',{request_id:requestId,target_id:$('robot_select').value});showManualTest(result);if(manualTestActive)setTimeout(()=>pollManualTest(result.request_id),1000);}
  catch(e){feedback('delivery_test_status',e.message+' 如结果不明，请刷新确认。','error');manualTestActive=false;$('delivery_test_latest').disabled=false;}
});
function formatTime(value) {
  if(!value)return '暂无成功记录';
  const date=new Date(value);return Number.isNaN(date.getTime())?'时间不可读':date.toLocaleString('zh-CN',{hour12:false})+'（本机时间）';
}
function renderPipeline(pipeline, unavailable = false) {
  for (const stage of ['translation','analysis','delivery']) {
    const node=$('pipeline_'+stage);
    node.textContent=unavailable?'无法核实':pipeline?.[stage]?.label||'暂无状态';
    node.dataset.state=unavailable?'unknown':pipeline?.[stage]?.status||'unknown';
  }
  $('pipeline_message').textContent=unavailable?'查询失败，未沿用旧的处理结论。':pipeline?.message||'采集到推文后会显示处理进度。';
  $('pipeline_retry_at').hidden=!pipeline?.retry_at||unavailable;
  $('pipeline_retry_at').textContent=pipeline?.retry_at&&!unavailable?'最早重试：'+formatTime(pipeline.retry_at):'';
}
function renderLatestTweet(tweet, unavailable = false) {
  const show = !!tweet;
  $('runtime_tweet_body').hidden=!show;$('runtime_tweet_empty').hidden=show;
  $('runtime_tweet_source').hidden=!show;
  $('runtime_tweet_empty').textContent=unavailable?'暂时无法核实最新扫描内容，恢复后自动更新。':'最近一次扫描没有可预览的推文；本地历史不会冒充本轮结果。';
  $('runtime_tweet_link').hidden=true;$('runtime_tweet_link').removeAttribute('href');
  for(const id of ['runtime_tweet_author','runtime_tweet_published','runtime_tweet_text','runtime_tweet_translation','runtime_tweet_observed'])$(id).textContent='';
  $('runtime_tweet_translation_details').hidden=true;
  if(!show){
    $('runtime_tweet_title').textContent='最近扫描可见的最新推文';
    $('runtime_tweet_context').textContent=unavailable?'查询恢复后自动更新，不将旧内容标作本轮结果。':'只展示已读取内容，不会额外请求 X 或调用模型。';
    return;
  }
  const scanned=tweet.source==='scan';
  $('runtime_tweet_title').textContent=scanned?'最近扫描可见的最新推文':'本地历史最新推文';
  $('runtime_tweet_source').textContent=scanned?'最近扫描':'历史缓存';
  $('runtime_tweet_context').textContent=scanned?'来自最近一次成功扫描的可见页面，不代表 X 完整时间线。':'尚无本轮扫描记录，以下仅为本地历史；不会额外请求 X 或调用模型。';
  $('runtime_tweet_author').textContent='@'+tweet.author;
  $('runtime_tweet_published').textContent='发布于 '+formatTime(tweet.published_at);
  $('runtime_tweet_text').textContent=tweet.text||'（此推文没有文字正文）';
  if(tweet.translation){$('runtime_tweet_translation_details').hidden=false;$('runtime_tweet_translation').textContent=tweet.translation;}
  $('runtime_tweet_observed').textContent=scanned?(tweet.observed_at?'扫描于 '+formatTime(tweet.observed_at):'来自上次扫描记录'):'首次收录于 '+formatTime(tweet.first_seen_at);
  if(/^[A-Za-z0-9_]{1,15}$/.test(monitorAccount)&&/^\d+$/.test(tweet.id)&&String(tweet.author).toLowerCase()===monitorAccount.toLowerCase()){
    $('runtime_tweet_link').href='https://x.com/'+monitorAccount+'/status/'+tweet.id;
    $('runtime_tweet_link').hidden=false;
  }
}
function renderRuntimeNotice(r) {
  const freshnessOnly=r.state==='running'&&!!r.warning;
  $('runtime_notice').hidden=r.state==='running'&&(!r.warning||$('page-scan').hidden);
  $('runtime_notice').textContent=(freshnessOnly?r.warning:r.message)||'无法核实后台状态，请查看扫描设置。';
}
let runtimeRequest = 0;
async function loadRuntime() {
  const request = ++runtimeRequest;
  try{
    const r=await api('runtime-status');
    if(request !== runtimeRequest)return;
    const label={running:'运行中',waiting:'自动恢复中',attention:'需要关注',stopped:'未运行',unknown:'状态未知'}[r.state]||'状态未知';
    $('runtime_state').textContent=label;$('runtime_last_success').textContent=formatTime(r.last_success_at);
    $('runtime_tweet_count').textContent=r.tweet_count??'—';$('summary_runtime').textContent=label;
    $('runtime_coverage').textContent={public_preview:'公开预览 · 最新性未确认',visible_only:'网页可见范围 · 非全量保证'}[r.coverage]||'尚未记录';
    $('runtime_latest_visible').textContent=r.latest_visible_at?formatTime(r.latest_visible_at):'暂无可核实记录';
    $('runtime_unique_posts').textContent=r.unique_posts==null?'—':r.unique_posts+' / '+(r.new_posts??'—');
    renderLatestTweet(r.latest_tweet);
    renderPipeline(r.pipeline);
    runtimeSnapshot=r;
    renderRuntimeNotice(r);
  }catch(e){
    if(request !== runtimeRequest)return;
    runtimeSnapshot=null;
    $('summary_runtime').textContent='状态无法读取';$('runtime_state').textContent='状态无法读取';
    $('runtime_last_success').textContent='待重新核实';$('runtime_tweet_count').textContent='—';
    $('runtime_coverage').textContent='待重新核实';$('runtime_latest_visible').textContent='待重新核实';$('runtime_unique_posts').textContent='—';
    renderLatestTweet(null,true);
    renderPipeline(null,true);
    $('runtime_notice').hidden=false;
    $('runtime_notice').textContent='暂时无法核实当前扫描状态，不代表服务已停止。'+e.message;
  }
}
$('runtime_refresh').addEventListener('click',loadRuntime);
document.querySelector('[data-page="scan"]').addEventListener('click',loadRuntime);
document.addEventListener('visibilitychange',()=>{if(!document.hidden)loadRuntime();});
window.addEventListener('focus',()=>{if(!document.hidden)loadRuntime();});
window.addEventListener('pageshow',()=>{if(!document.hidden)loadRuntime();});
loadModel().catch(e=>feedback('status',e.message,'error'));
loadScan().catch(e=>feedback('scan_status',e.message,'error'));
refreshRobots().catch(e=>feedback('delivery_status',e.message,'error'));
pollManualTest(sessionStorage.getItem('manual-feishu-request'));
loadRuntime();
setInterval(()=>{if(!document.hidden)loadRuntime();},30000);
