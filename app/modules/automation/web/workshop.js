const API = '/api/automation';
const byId = id => document.getElementById(id);
const state = {groups: [], tab: 'drafts', selected: null, detail: null, request: 0, busy: false};
const modes = {preview: '只读试跑', live: '实机试跑', simulation: '模拟试跑'};
const outcomes = {completed: '通过', skipped: '已跳过', failed: '失败', pending: '等待中', eligible: '可执行',
  previewed: '只读核对完成', review: '待人工核对', running: '运行中'};
const actions = {click:'点击', fill:'填写', read:'读取', assert:'核对', wait:'等待', write:'业务写入',
  stop_if:'条件跳过', download:'下载', verify_xlsx:'核对 Excel', collect_table:'分页读表', for_each:'逐条处理',
  check_rows:'整组核对', select_option:'选择下拉', row_action:'行内操作', classify_u9:'核对审核结果',
  scroll:'滚动', press:'按键', ai_act:'多步操作', transform:'字段转换', validate_text:'核对字段格式', compare_fields:'核对两个字段'};

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(text, handler, className='secondary') {
  const element = node('button', text, className);
  element.type = 'button';
  element.addEventListener('click', handler);
  return element;
}

async function api(path, options={}) {
  const response = await fetch(API+path, options);
  const result = await response.json().catch(error=>{if(response.ok) throw error; return {};});
  if (!response.ok) {
    const detail = typeof result?.detail === 'string' ? result.detail : result?.detail?.[0]?.msg;
    throw Object.assign(new Error(detail || '操作失败，请检查输入后重试。'),{status:response.status});
  }
  return result;
}

function json(body) {
  return {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};
}

function usageKey(name) {
  try {
    const key='automation-use:'+name;
    const value=sessionStorage.getItem(key) || crypto.randomUUID().replaceAll('-','');
    sessionStorage.setItem(key,value);
    return value;
  } catch { return undefined; }
}
function clearUse(name) {
  try {sessionStorage.removeItem('automation-use:'+name);} catch {}
}
function reportUse(key,event,source) {
  if(key) void api('/usage/'+key,{...json({event,source}),keepalive:true}).catch(()=>{});
}

function notice(message='', error=false) {
  const area=byId('notice');
  area.textContent=message;
  area.hidden=!message;
  area.classList.toggle('error',error);
}

function renderLibrary() {
  const query=byId('search').value.trim().toLowerCase();
  const matches=state.groups.filter(group =>
    [group.latest.title, group.latest.source_name, group.latest.target_id].some(value => value?.toLowerCase().includes(query)));
  const section=byId('draft-list');
  section.replaceChildren();
  byId('count').textContent=matches.length+' 个应用草稿';
  if (!matches.length) section.append(node('p',query?'没有匹配的草稿。':'上传流程文件创建第一个草稿。','helper'));
  for (const group of matches) {
    const item=button('',()=>select(group.latest.id),'draft');
    if (group.id===state.detail?.group || group.versions.some(v=>v.id===state.selected)) item.setAttribute('aria-current','true');
    item.append(node('strong',group.latest.title),node('small',
      [group.versions.length+' 个版本',group.latest.step_count+' 步',group.latest.target_id === 'default' ? '' : group.latest.target_id].filter(Boolean).join('　')));
    section.append(item);
  }
}

function renderSteps(steps, prefix='') {
  const list=node('ol',undefined,'steps');
  steps.forEach((step,i)=>{
    const index=prefix+(i+1);
    const item=node('li',undefined,'step');
    if(!prefix){item.id='draft-workflow-step-'+index;item.tabIndex=-1;}
    const description=node('div',undefined,'step-description');
    const label=Object.hasOwn(actions,step.action)?actions[step.action]:'未识别的操作';
    description.append(node('div',step.target||'此步骤没有业务说明，请人工核对。'));
    if(['write','ai_act'].includes(step.action)){
      description.append(
        node('p','若只读试跑走到这里，会在执行本步前'+(prefix?'停止处理本条':'停止试跑')+'。本步及其后的步骤未核验。','step-branch'),
        node('p','实机前人工核查 · 此步骤可能写入业务数据，不表示已授权。','step-check'));
    } else if(!Object.hasOwn(actions,step.action) || !step.target){
      description.append(node('p','人工核查 · 这一步尚不能判断，请勿当作已确认。','step-check'));
    }
    if(step.action==='stop_if')description.append(node('p','符合条件时，流程跳过本条。','step-branch'));
    item.append(node('span',index,'index'),node('span',label,step.action==='write'?'verb write':'verb'),description);
    if(step.steps?.length){
      const branch=node('div',undefined,'step-children');
      branch.append(node('p',step.action==='for_each'?'对每一条符合条件的记录：':'子步骤：','step-branch'),
        renderSteps(step.steps,index+'.'));
      item.append(branch);
    }
    list.append(item);
  });
  return list;
}

function goToStage(id) {
  const section=byId(id);
  if(section){
    section.scrollIntoView({block:'start'});
    section.focus({preventScroll:true});
  }
}

function flowOverview(detail, canRevise=false) {
  const section=node('section',undefined,'detail-section sop-overview');
  section.append(node('h3','1. 核对文档理解与业务流程'),
    node('p',detail.source_kind==='text'?'来源：员工文字说明。'
      :detail.source_name?'来源文档：'+detail.source_name:'未提供来源文档名称。','helper'),
    node('p','以下是系统生成的草稿，请先核对步骤和分支。草稿不代表实际执行或发布。','helper'));
  section.append(node('p',detail.target_id==='default'
    ?'目标：默认配置，是否就绪以试跑检查为准。'
    :detail.target_id?'目标：草稿已选择目标，是否就绪以试跑检查为准。':'目标：未提供配置信息。','helper'));
  const steps=detail.live_steps || detail.flow?.steps;
  if(Array.isArray(steps)&&steps.length) section.append(renderSteps(steps));
  else section.append(node('p','该版本没有可显示的步骤，请先核对草稿。','helper'));
  const controls=node('div',undefined,'flow-controls');
  controls.append(button('前往试跑',()=>goToStage('trial-section'),'primary'));
  if(canRevise){
    const running=detail.trials?.some(trial=>trial.status==='running')===true;
    const revise=button('补充／修订流程说明',()=>openRevision(detail));
    revise.disabled=running;
    controls.append(revise);
    if(running)section.append(node('p','此版本仍在试跑。结束后可补充说明，也可以先查看试跑记录。','helper'));
  }
  const latest=detail.trials?.[0];
  if(latest){
    const mode=Object.hasOwn(modes,latest.mode)?modes[latest.mode]:'方式未知';
    const key=latest.result||latest.status;
    const summary=latest.mode==='preview' && ['eligible','previewed'].includes(key)?'查看只读范围'
      : Object.hasOwn(outcomes,key)?outcomes[key]:'状态未知';
    section.append(node('p','本版本最近试跑：'+mode+' · '+summary,'flow-latest'));
    const simulatedException=latest.result==='review' && canReviseTrial(latest);
    const openEvidence=latest.result==='failed' || simulatedException;
    const label=simulatedException?'查看模拟异常证据':openEvidence?'查看失败证据':'查看试跑记录';
    controls.append(button(label,()=>{
      goToStage('trial-history');
      const evidence=byId('trial-result-'+latest.id);
      if(openEvidence && evidence?.getAttribute('aria-expanded')==='false') evidence.click();
    }));
  } else {
    section.append(node('p','本版本尚无试跑记录。','flow-latest'));
  }
  section.append(controls);
  return section;
}

function addInput(parent,label,name,{type='text',accept,required=false,placeholder}={}) {
  const wrapper=node('label',label);
  const input=node('input');
  input.name=name;input.type=type;input.required=required;
  if(accept) input.accept=accept;
  if(placeholder) input.placeholder=placeholder;
  wrapper.append(input);
  parent.append(wrapper);
  return input;
}

function imageData(file) {
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(reader.result);
    reader.onerror=()=>reject(new Error('无法读取派工单图片。'));
    reader.readAsDataURL(file);
  });
}

function trialForm(detail, published=false, activeUse) {
  const section=node('section',undefined,'detail-section');
  section.id='trial-section';
  section.tabIndex=-1;
  section.append(node('h3',detail.builtin?'运行固定流程 · 版本 '+detail.version:published?'运行已发布版本':'2. 选择方式并试跑'));
  const form=node('form',undefined,'trial');
  const group=node('div',undefined,'fields'), inputs={};
  let photo, paperOrder;
  let recognizingOrder=false;
  if(detail.flow.input==='u9_dispatch'){
    paperOrder=addInput(group,'纸单工单号','paperOrder',{placeholder:'输入完整工单号'});
    photo=addInput(group,'派工单照片','image',{type:'file',accept:'image/png,image/jpeg'});
  }
  const fieldLabels={supplier:'供应商',month:'月份',reference:'业务单号'};
  if(detail.runtime_profile || detail.builtin) fieldLabels.paper_work_order_no='生产订单号';
  for(const field of detail.flow.fields||[]) {
    inputs[field]=addInput(group,detail.flow.image_fields?.[field]||fieldLabels[field]||field,field,{required:!detail.flow.image_fields?.[field]});
  }
  if(detail.runtime_profile==='jialing' && inputs.paper_work_order_no) {
    const orderInput=inputs.paper_work_order_no;
    const image=addInput(group,'派工单照片（可选）','jialing-photo',{type:'file',accept:'image/png,image/jpeg'});
    const status=node('p','可手填生产订单号，或从照片识别后核对。','helper');
    status.setAttribute('role','status');
    const recognize=button('识别生产订单号',async()=>{
      const file=image.files[0];
      if(!file || !['image/png','image/jpeg'].includes(file.type) || file.size>4_000_000){
        status.textContent='请选择 4 MB 以内的 PNG 或 JPEG 照片。';
        return;
      }
      if(state.busy || recognizingOrder) return;
      recognizingOrder=true;
      checkbox.checked=false;
      recognize.disabled=true;
      submit.disabled=true;
      status.textContent='正在识别生产订单号…';
      try{
        const body=new FormData();
        body.append('file',file);
        const headers=activeUse?{'X-Workshop-Usage':activeUse}:{};
        const result=await api('/recognize',{method:'POST',body,headers});
        orderInput.value=result.paperOrder;
        orderInput.dispatchEvent(new Event('input'));
        status.textContent='已填入识别结果。请对照纸单核对生产订单号。';
      }catch(error){
        status.textContent=error.message || '识别失败，请核对照片或手填生产订单号。';
      }finally{
        recognizingOrder=false;
        recognize.disabled=false;
        submit.disabled=unknownLaunch;
      }
    });
    image.addEventListener('change',()=>{checkbox.checked=false;});
    group.append(recognize,status);
  }
  if(!photo && Object.keys(detail.flow.image_fields||{}).length) {
    photo=addInput(group,'识别图片','image',{type:'file',accept:'image/png,image/jpeg'});
  }
  if(group.childElementCount) form.append(group);
  const modeLabel=node('label',published?'运行方式':'试跑方式'), mode=node('select');
  const directReadOnly = published && detail.mode==='live' && detail.direct_readonly===true;
  const availableModes = detail.run_modes || (published ? (detail.mode==='simulation' ? ['simulation']
                                                  : directReadOnly ? ['live','preview'] : ['preview','live'])
                                   : ['simulation','preview','live']);
  const publishedLabels={preview:'只读核对',live:'实机运行',simulation:'模拟运行'};
  for(const key of availableModes) {
    const option=node('option',published?publishedLabels[key]:modes[key]);option.value=key;mode.append(option);
  }
  if(detail.runtime_profile && availableModes.includes('preview')) mode.value='preview';
  modeLabel.append(mode);
  form.append(modeLabel);
  let scenario, scenarioLabel;
  if(detail.runtime_profile || detail.builtin) {
    const label=node('label','模拟场景');
    scenarioLabel=label;
    scenario=node('select');
    for(const [value,text] of [['normal','正常'],['shortage','库存不足'],['audited','已审核']]){
      const option=node('option',text);
      option.value=value;
      scenario.append(option);
    }
    label.append(scenario);
    form.append(label);
  }
  if(directReadOnly) form.append(node('p','此已发布版本只包含读取、核对或下载操作。「开始运行」会在目标浏览器实际执行。','helper'));
  if(!published)form.append(node('p','模拟使用你提供的样例，不连接目标；只读试跑按目标允许的范围核对，如到达写入或 AI 操作会在执行前停止当前流程或本条记录；实机试跑可能改变目标数据，由服务端检查权限。','helper'));
  const simulationFields = node('div',undefined,'fields');
  const fixtureInputs = new Map();
  function addFixtures(steps) {
    for(const step of steps) {
      if(step.steps?.length) addFixtures(step.steps);
      const isTable = ['collect_table','check_rows'].includes(step.action);
      if(!isTable && !['download','read'].includes(step.action)) continue;
      const key = isTable ? step.target : step.field;
      if(fixtureInputs.has(key)) continue;
      let input;
      if(step.action==='download') {
        input = addInput(simulationFields,'模拟下载文件 · '+key,key,{type:'file',accept:'.xlsx'});
      } else {
        input = addInput(simulationFields,(isTable?'模拟表格（JSON 行数组） · ':'模拟读取值 · ')+key,key);
      }
      fixtureInputs.set(key,input);
    }
  }
  if(availableModes.includes('simulation') && !detail.builtin && !detail.runtime_profile) addFixtures(detail.flow.steps);
  simulationFields.hidden = mode.value!=='simulation';
  if(fixtureInputs.size) form.append(simulationFields);
  const confirmation=node('label',undefined,'check'), checkbox=node('input');
  checkbox.type='checkbox';confirmation.hidden=true;
  confirmation.append(checkbox,node('span',detail.runtime_profile==='jialing'
    ? '我已核对生产订单及本次领料未重复处理，并授权本次写入'
    : '我已核对单号并授权本次实际写入'));
  form.append(confirmation);
  for(const input of Object.values(inputs)) input.addEventListener('input',()=>{checkbox.checked=false;});
  function syncMode(){
    confirmation.hidden=directReadOnly || mode.value!=='live';
    checkbox.required=!confirmation.hidden;
    if(scenarioLabel) scenarioLabel.hidden=mode.value!=='simulation';
    simulationFields.hidden=mode.value!=='simulation';
  }
  mode.addEventListener('change',()=>{
    checkbox.checked=false;
    syncMode();
  });
  syncMode();
  const autoRepair=node('input');
  autoRepair.type='checkbox';
  if(!published && !detail.runtime_profile){
    const repairLabel=node('label',undefined,'check');
    repairLabel.append(autoRepair,node('span','只读试跑失败时尝试自动修订'));
    form.append(repairLabel);
  }
  const footer=node('div',undefined,'actions'), submit=node('button',published?'开始运行':'开始试跑','primary');
  submit.type='submit';submit.disabled=state.busy;
  footer.append(submit);form.append(footer);
  const launchRecovery = node('div',undefined,'helper');
  if(published) form.append(launchRecovery);
  let unknownLaunch = false;
  if(published) form.addEventListener('input',()=>{
    if(!activeUse){activeUse=usageKey(detail.id);reportUse(activeUse,'begin','run_form');}
  });
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    if(recognizingOrder) return;
    if(state.busy || unknownLaunch || (checkbox.required && !checkbox.checked)) return;
    const request=state.request;
    let submitted = false;
    state.busy=true;submit.disabled=true;notice(published?'正在提交运行任务。':'正在提交试跑任务。');
    try{
      const payload={preview:mode.value==='preview',simulate:mode.value==='simulation',auto_revise:autoRepair.checked,fields:Object.fromEntries(Object.entries(inputs).map(([k,v])=>[k,v.value.trim()]))};
      if(published && activeUse) payload.usage_key=activeUse;
      if(checkbox.checked && mode.value==='live') payload.confirm_write=true;
      if(scenario && payload.simulate) payload.scenario=scenario.value;
      if(payload.simulate && !detail.builtin && !detail.runtime_profile) {
        payload.fixtures = Object.create(null);
        for(const [key,input] of fixtureInputs) {
          if(input.type==='file' && input.files.length) {
            if(input.files[0].size>8*1024*1024) throw new Error('模拟下载文件不能超过 8 MiB。');
            const encoded=await imageData(input.files[0]);
            payload.fixtures[key]=encoded.split(',')[1];
          } else if(input.type!=='file' && input.value.trim()) {
            payload.fixtures[key]=input.value.trim();
          }
        }
      }
      if(paperOrder?.value.trim()) payload.paperOrder=paperOrder.value.trim();
      if(photo?.files.length){
        const selected=photo.files[0];
        if(!['image/png','image/jpeg'].includes(selected.type)||selected.size>4_000_000) throw new Error('请上传 4 MB 以内的 PNG 或 JPEG 图片。');
        payload.image=await imageData(selected);
      }
      if(paperOrder && !payload.paperOrder && !payload.image) throw new Error('请填写工单号或上传派工单照片。');
      const endpoint=published?'/apps/'+detail.id+'/runs':'/drafts/'+detail.id+'/trials';
      submitted = true;
      const job=await api(endpoint,json(payload));
      if(published){
        if(!/^[a-f0-9]{32}$/.test(job?.id || '')) throw new Error('运行编号未确认。');
        clearUse(detail.id);
        activeUse=undefined;
        const output=node('div',undefined,'helper');
        form.append(output);
        await showRun(job.id,output,false,undefined,detail.id);
        return;
      }
      if(state.tab==='drafts' && state.selected===detail.id && state.request===request){
        notice('试跑已启动，可在该版本的试跑记录中查看结果。');
        state.busy=false;
        await select(detail.id,false);
      }
    }catch(error){
      if(published && submitted && (!error.status || error.status===408 || error.status===499 || error.status>=500)){
        unknownLaunch=true;
        launchRecovery.replaceChildren(node('p','未收到明确提交结果，不代表没有运行。请先核对历史，不要重新提交。','helper'));
        const still=()=>state.tab==='apps' && state.request===request && form.isConnected;
        const history=node('div');
        launchRecovery.append(button('核对本应用的运行历史',async()=>{
          if(!still()) return;
          try{await showAppRuns(detail,history,still);}
          catch{if(still()) history.textContent='暂时无法读取历史，请稍后再次核对。';}
        }),history);
      }else notice(error.message,true);
    }
    finally{state.busy=false;submit.disabled=unknownLaunch;}
  });
  section.append(form);
  return section;
}

function whenRunReady(runId, delay, callback) {
  let pending=true;
  const ready=(finished=false)=>{
    if(!pending) return;
    pending=false;
    callback(finished);
  };
  const timer=setTimeout(ready,delay);
  if(typeof globalThis.AbortSignal?.timeout==='function'){
    void api('/runs/'+runId+'/completion',{cache:'no-store',signal:AbortSignal.timeout(delay)})
      .then(hint=>{if(hint.finished===true){clearTimeout(timer);ready(true);}})
      .catch(()=>{}); // The scheduled read also works on old servers and disconnected browsers.
  }
  return timer;
}

function watchTrial(draftId,runId,refresh,status) {
  const request=state.request;
  const current=()=>state.tab==='drafts' && state.request===request && state.selected===draftId;
  let timer, checking=false, unavailable=false, retries=0, generation=0;
  const schedule=(delay, listen=false)=>{
    const scheduled=++generation;
    const read=(finished=false)=>{
      if(scheduled!==generation) return;
      timer=undefined;
      void check(finished);
    };
    timer=listen?whenRunReady(runId,delay,read):setTimeout(read,delay);
  };
  async function check(finished=false) {
    if(!current() || checking || unavailable) return;
    checking=true;
    refresh.disabled=true;
    try{
      const runStatus=finished?'finished':(await api('/runs/'+runId,{cache:'no-store'})).status;
      if(!current()) return;
      if(runStatus==='finished'){
        const detail=await api('/drafts/'+draftId,{cache:'no-store'});
        if(!current()) return;
        const confirmed=detail.trials?.find(trial=>trial.id===runId && trial.status==='finished');
        if(!confirmed) {
          status.textContent='尚未取得已确认的试跑结果，请刷新状态。';
          return;
        }
        // Invalidate any in-flight watches attached to the previous details.
        state.request++;
        state.detail=detail;
        renderDetails(detail);
        renderLibrary();
        notice('试跑结束。 '+(confirmed.mode==='preview' && ['eligible','previewed'].includes(confirmed.result)
          ? '请查看只读结果。' : (outcomes[confirmed.result]||'请查看结果。')));
      }else if(runStatus==='running'){
        retries=0;
        status.textContent='仍在试跑。';
        schedule(2000,true);
      }else{
        status.textContent='状态尚未确认，请刷新。';
      }
    }catch(error){
      if(!current()) return;
      if([401,403,404].includes(error.status)){
        unavailable=true;
        state.request++;
        state.detail=null;
        byId('details').replaceChildren();
        notice(error.status===401?'登录已失效，请重新登录再查看试跑。':'当前试跑或草稿已不可查看。',true);
        return;
      }
      status.textContent='暂未取得最新状态，不代表试跑失败。';
      if((error instanceof TypeError || error.status>=500) && retries<2){
        retries++;
        schedule(2000*retries);
      }
    }finally{
      checking=false;
      if(current()) refresh.disabled=unavailable;
    }
  }
  refresh.addEventListener('click',()=>{
    if(!current() || checking || unavailable) return;
    clearTimeout(timer);
    timer=undefined;
    generation++;
    retries=0;
    return check();
  });
  schedule(1800,true);
}

const SOP_MODEL_CONFIG_ERRORS = new Set([
  '请设置公司多模态网关地址、密钥和模型名',
  '模型网关配置不完整',
  '模型网关配置存在冲突',
]);

function sopDraftFailure(error, cancel) {
  if(error.status!==422 || !SOP_MODEL_CONFIG_ERRORS.has(error.message))
    return error.message;
  cancel.textContent='返回已有草稿';
  return '当前工作区的模型未接通，暂不能生成新草稿。你输入的说明和选择的文件仍保留在本页。请联系工作区管理员通过受控配置开通，不要在此填写账号凭据。';
}

function openRevision(detail, trial=null) {
  const title=trial?'根据失败结果修订流程':'补充／修订流程说明';
  const dialog=node('dialog',undefined,'trial-revision');
  dialog.setAttribute('aria-label',title);
  const form=node('form');
  const label=node('label',trial?'这一步应该怎么处理？':'哪些业务步骤或异常规则需要补充？');
  const notes=node('textarea');
  notes.name='notes';notes.rows=4;notes.maxLength=2000;notes.required=true;
  label.append(notes);
  const status=node('p',undefined,'helper');
  status.setAttribute('role','status');
  const cancel=button('取消',()=>dialog.close());
  const submit=node('button','生成修订草稿','primary');
  submit.type='submit';
  const controls=node('div',undefined,'actions');
  controls.append(cancel,submit);
  form.append(node('h2',title),
    node('p',trial?'以这次试跑和你的说明生成一个新草稿。原版本保留，不会重新试跑或发布。'
      :'按说明生成新草稿，不需要先试跑。原版本保留，新草稿不会自动试跑或发布。','helper'),
    label,status,controls);
  form.addEventListener('submit',async event=>{
    event.preventDefault();
    const text=notes.value.trim();
    if(submit.disabled||!text){if(!text) status.textContent='请先填写你希望调整的步骤。';return;}
    if(!trial && state.detail?.id===detail.id && state.detail.trials?.some(item=>item.status==='running')){
      status.textContent='该版本正在试跑；结束后可重试。你填写的说明已保留在此处。';
      return;
    }
    submit.disabled=true;cancel.disabled=true;
    status.textContent='正在生成修订草稿。';
    try{
      const body=new FormData();
      body.set('notes',text);
      if(trial)body.set('run_id',trial.id);
      const revised=await api('/drafts/'+detail.id+'/revise',{method:'POST',body});
      dialog.close();
      try{
        await loadLibrary(revised.id);
        if(state.detail?.id!==revised.id) throw new Error('revision not opened');
        notice('已打开修订草稿，原版本和试跑记录保留。请核对流程后再试跑。');
      }catch(error){notice('修订草稿已生成。请重新打开草稿列表查看。',true);}
    }catch(error){
      status.textContent=error.status===401?'登录已失效。请先复制这段说明，再重新登录。'
        :[403,404].includes(error.status)?'当前版本不存在或不再允许编辑。你填写的说明仍保留在此处。'
        :sopDraftFailure(error,cancel);
    }
    finally{submit.disabled=false;cancel.disabled=false;}
  });
  dialog.addEventListener('cancel',event=>{if(submit.disabled) event.preventDefault();});
  dialog.addEventListener('close',()=>dialog.remove(),{once:true});
  dialog.append(form);document.body.append(dialog);dialog.showModal();notes.focus();
}

function draftLocation() {
  const match=location.hash.match(/^#draft\/([a-f0-9]{32})(?:\/trial\/([a-f0-9]{32}))?$/);
  return match ? {id:match[1], evidence:match[2]} : null;
}

function canReviseTrial(trial) {
  if(trial?.status!=='finished') return false;
  if(trial.result==='failed') return ['preview','simulation'].includes(trial.mode);
  // An explicit failure after a simulated write can be reported as review.
  // The exception is only for simulations; never unlock a real/preview review.
  return trial.mode==='simulation' && trial.result==='review' &&
    typeof trial.error==='string' && Boolean(trial.error.trim());
}

function trialHistory(detail, evidenceId) {
  const section=node('section',undefined,'detail-section');
  section.id='trial-history';
  section.tabIndex=-1;
  section.append(node('h3','3. 查看试跑结果与发布记录'));
  const list=node('ul',undefined,'history');
  if(!detail.trials.length) list.append(node('li','该版本还没有试跑记录。','helper'));
  for(const trial of detail.trials) {
    const row=node('li'), title=node('div');
    const key=trial.result||trial.status;
    const summary=trial.mode==='preview' && ['eligible','previewed'].includes(key)?'查看只读范围':(outcomes[key]||key);
    title.append(node('strong',(modes[trial.mode]||trial.mode)+'　'+summary));
    if(trial.error) title.append(node('p',trial.error,'failure'));
    row.append(title);
    const links=node('div',undefined,'actions');
    if(trial.status==='finished'){
      const exact=/^[a-f0-9]{32}$/.test(detail.id) && /^[a-f0-9]{32}$/.test(trial.id);
      const bookmark=exact?'#draft/'+detail.id+'/trial/'+trial.id:null;
      const evidence=node('div',undefined,'trial-evidence');
      evidence.hidden=true;
      const view=button('查看试跑结果',()=>{
        evidence.hidden=!evidence.hidden;
        view.setAttribute('aria-expanded',String(!evidence.hidden));
        if(!evidence.hidden && bookmark){
          history.replaceState(null,'',bookmark);
          return showRun(trial.id,evidence,true,detail.id);
        }
        if(!evidence.hidden) return showRun(trial.id,evidence,true);
        if(bookmark && location.hash===bookmark) history.replaceState(null,'','#draft/'+detail.id);
      });
      view.id='trial-result-'+trial.id;
      view.setAttribute('aria-expanded','false');
      links.append(view);
      if(bookmark) {
        const open=node('a','单独打开此试跑证据');
        open.href='/automation/'+bookmark;
        open.target='_blank';
        open.rel='noopener';
        links.append(open);
      }
      if(exact && trial.id===evidenceId){
        evidence.hidden=false;
        view.setAttribute('aria-expanded','true');
        queueMicrotask(()=>{
          if(evidence.isConnected && state.detail===detail && location.hash===bookmark) {
            evidence.scrollIntoView({block:'nearest'});
            view.focus({preventScroll:true});
            void showRun(trial.id,evidence,true,detail.id);
          }
        });
      }
      if(canReviseTrial(trial)){
        const versions = state.groups.find(group=>group.id===detail.group)?.versions || [];
        const manual = Array.isArray(trial.manual_revision_ids) ? trial.manual_revision_ids : [];
        const linked = new Set(manual.filter(id=>typeof id==='string' && /^[a-f0-9]{32}$/.test(id) && id!==detail.id && id!==trial.revision_id));
        for(const id of [...linked].slice(0,5)){
          const version=versions.find(candidate=>candidate.id===id);
          if(!version) continue;
          links.append(button('打开已保存修订草稿 · 版本 '+version.number,()=>{
            if(state.tab==='drafts' && state.detail===detail) return loadLibrary(id);
          }));
        }
        links.append(button(trial.result==='review'?'根据模拟异常修订':'根据失败修订',()=>openRevision(detail,trial)));
      }
      row.append(evidence);
    } else if(trial.status==='running'){
      const refresh=node('button','刷新试跑状态','secondary');
      refresh.type='button';
      const status=node('p',undefined,'helper');
      status.setAttribute('role','status');
      links.append(refresh);
      row.append(status);
      watchTrial(detail.id,trial.id,refresh,status);
    }
    if(trial.revision_error) title.append(node('p',trial.revision_error,'failure'));
    if(trial.revision_id) links.append(button('查看自动修订版',()=>loadLibrary(trial.revision_id)));
    if(trial.publishable) links.append(button('发布此版本',async()=>{
      if(!window.confirm('确认已核对该版本的试跑结果？')) return;
      try{
        const result=await api('/drafts/'+detail.id+'/publish?'+new URLSearchParams({trial_id:trial.id,confirmed:'true'}),{method:'POST'});
        notice(result.title+' 已发布，可在「已发布应用」中找到。');
        await loadLibrary(detail.id);
      }catch(error){notice(error.message,true);}
    }));
    row.append(links);list.append(row);
  }
  section.append(list);
  return section;
}

function priorTrialEvidence(detail, group) {
  const ref=detail.revision_evidence;
  if(!ref || typeof ref.draft_id!=='string' || typeof ref.run_id!=='string' ||
      !/^[a-f0-9]{32}$/.test(ref.draft_id) || !/^[a-f0-9]{32}$/.test(ref.run_id) || ref.draft_id===detail.id ||
      !group?.versions.some(version=>version.id===ref.draft_id)) return null;
  const section=node('section',undefined,'detail-section');
  section.append(node('h3','本次修订采用的旧试跑证据'),
    node('p','这是原草稿版本的试跑，不属于当前版，不能用于本版试跑或发布。','helper'));
  const link=node('a','在新标签页查看旧试跑证据');
  link.href='/automation/#draft/'+ref.draft_id+'/trial/'+ref.run_id;
  link.target='_blank'; link.rel='noopener';
  section.append(link);
  return section;
}

function renderDetails(detail, evidenceId) {
  const panel=byId('details'), group=state.groups.find(g=>g.id===detail.group);
  panel.replaceChildren(node('h2',detail.flow.title),node('p',
    '草稿版本 · 核对后再试跑','meta'));
  if(group){
    const label=node('label','草稿版本'), select=node('select');
    select.id='version-select';label.htmlFor=select.id;
    for(const version of [...group.versions].reverse()){
      const option=node('option','版本 '+version.number+(version.published?'（已发布）':''));
      option.value=version.id;option.selected=version.id===detail.id;select.append(option);
    }
    select.addEventListener('change',()=>selectDraftVersion(select.value));
    const bar=node('div',undefined,'version-bar');bar.append(label,select);panel.append(bar);
  }
  const version=group?.versions.find(item=>item.id===detail.id);
  panel.append(flowOverview(detail,version?.published===false && !detail.runtime_profile));
  const prior=priorTrialEvidence(detail,group);
  if(prior) panel.append(prior);
  panel.append(trialForm(detail),trialHistory(detail,evidenceId));
}

function selectDraftVersion(id) {return select(id);}

function renderDraftProblem(message, retry) {
  const panel=byId('details'), explanation=node('p',message,'helper');
  explanation.setAttribute('role','status');
  panel.replaceChildren(explanation);
  if(retry) panel.append(button('重新读取此草稿',retry));
}

async function select(id,updateHash=true,evidenceId) {
  state.selected=id;
  const token=++state.request;
  if(updateHash) history.replaceState(null,'','#draft/'+id);
  state.detail=null;
  byId('details').replaceChildren();
  renderLibrary();
  try{
    const detail=await api('/drafts/'+id,{cache:'no-store'});
    if(token!==state.request || state.tab!=='drafts') return;
    if(detail?.id!==id) {
      renderDraftProblem('无法核对此草稿版本，请从列表明确选择一个版本。');
      return;
    }
    if(evidenceId && !detail.trials?.some(trial=>trial.id===evidenceId && trial.status==='finished')){
      history.replaceState(null,'','#draft/'+id);
      evidenceId=undefined;
      notice('此试跑证据不属于当前版本，或暂不可查看。',true);
    }
    state.detail=detail;renderDetails(detail,evidenceId);renderLibrary();
  }catch(error){
    if(token!==state.request || state.tab!=='drafts') return;
    if(error.status===401) {
      renderDraftProblem('登录已失效，请重新登录后查看草稿。');
    } else if(error.status===403 || error.status===404) {
      renderDraftProblem('此草稿版本暂不可查看。请从草稿列表选择有权查看的版本。');
    } else {
      const transient=!error.status || error.status>=500;
      renderDraftProblem('暂时无法读取这份草稿。没有切换版本，也没有启动试跑。',transient?()=>{
        if(token!==state.request || state.tab!=='drafts' || state.selected!==id) return;
        return select(id,false,evidenceId);
      }:undefined);
    }
  }
}

async function loadLibrary(preferred, restoreAddress=false) {
  const token=preferred?++state.request:state.request;
  if(preferred) {
    state.selected=null;
    state.detail=null;
    if(/^[a-f0-9]{32}$/.test(preferred)) history.replaceState(null,'','#draft/'+preferred);
    byId('details').replaceChildren(node('p','正在读取这份新草稿。','helper'));
    renderLibrary();
  }
  const current=()=>token===state.request && state.tab==='drafts';
  const retry=()=>{if(current()) return loadLibrary(preferred);};
  let groups;
  try {
    ({groups}=await api('/drafts',(preferred||restoreAddress)?{cache:'no-store'}:undefined));
  } catch(error) {
    if(!preferred) throw error;
    if(!current()) return;
    const denied=[401,403,404].includes(error.status);
    renderDraftProblem(denied?'这份新草稿暂不可查看，没有切换到其他版本。'
      :'暂时无法找到这份新草稿的状态，没有切换到其他版本。',denied?undefined:retry);
    return;
  }
  if(!current()) return;
  state.groups=groups;
  const saved=draftLocation();
  const requested=preferred||(restoreAddress?saved?.id:null)||state.selected||saved?.id;
  const id=state.groups.some(group=>group.versions.some(v=>v.id===requested))?requested:state.groups[0]?.latest.id;
  if(preferred && id!==preferred) {
    // Keep the intended version in the address; never substitute another runnable draft.
    renderLibrary();
    renderDraftProblem('暂未找到这份新草稿，没有切换到其他版本。',retry);
    return;
  }
  if(restoreAddress && saved && id!==saved.id) {
    state.selected=null;
    state.detail=null;
    renderLibrary();
    renderDraftProblem(saved.evidence?'此草稿版本或试跑证据暂不可查看。请从草稿列表选择有权查看的版本。':'此草稿版本暂不可查看。请从草稿列表选择有权查看的版本。');
    return;
  }
  if(id) {
    const restore=restoreAddress && saved?.id===id;
    await select(id,!restore,restore?saved.evidence:undefined);
  }
  else {
    renderLibrary();
    byId('details').replaceChildren(node('p','上传流程文档后，在这里查看编排和试跑记录。','muted'));
  }
}

function recordedTopLevelStep(events, steps) {
  if(!Array.isArray(events) || !Array.isArray(steps)) return;
  let last=0;
  for(const event of events){
    // Nested workflow numbering starts again for each record and cannot be
    // resolved as a top-level step. Event target may contain business inputs.
    if(!event || !Object.hasOwn(event,'step') || Object.hasOwn(event,'item')) continue;
    const index=event.step;
    if(!Number.isSafeInteger(index) || index<=last || index>steps.length ||
        !Object.hasOwn(actions,event.action) || steps[index-1]?.action!==event.action) return;
    last=index;
  }
  return last || undefined;
}

const evidenceReads=new WeakMap();
async function showRun(id, panel, employeeTrial=false, expectedDraft, expectedApp, standaloneDetail=false) {
  const selected=state.detail, token={};
  evidenceReads.set(panel,token);
  const current=()=>panel.isConnected && evidenceReads.get(panel)===token &&
    state.tab==='drafts' && state.detail===selected && selected?.id===expectedDraft;
  try {
    const data=await api('/runs/'+id,(expectedDraft || expectedApp)?{cache:'no-store'}:undefined);
    if(!panel.isConnected || evidenceReads.get(panel)!==token || (expectedDraft && !current())) return;
    if(expectedDraft && (data.source!==expectedDraft || data.kind!=='trial' || data.status!=='finished')){
      panel.replaceChildren(node('p','此试跑证据暂不可查看。','helper'));
      return;
    }
    if(expectedApp && (data.kind!=='run' || data.source!==expectedApp)){
      panel.replaceChildren(node('p','此记录不属于当前应用。','helper'));
      return;
    }
    const result=data.result;
    if(data.status==='finished' && data.usage_id){
      void fetch('/api/v1/workshop-usage/'+data.usage_id+'/events',
        {...json({event:'visible'}),keepalive:true}).catch(()=>{});
    }
    const previewBoundary=data.mode==='preview' && data.status==='finished' &&
      ['eligible','previewed'].includes(result?.status);
    const boundaryEvents=previewBoundary && Array.isArray(data.events)
      ? data.events.filter(event=>['write','ai_act'].includes(event?.preview_stop)) : [];
    const stoppedBeforeWrite=result?.status==='eligible' && boundaryEvents.some(event=>event.item===null);
    const stoppedItems=new Set(boundaryEvents.map(event=>event.item)
      .filter(item=>(typeof item==='string' && item.trim()) || Number.isFinite(item)));
    const statusText=previewBoundary
      ? (stoppedBeforeWrite?'只读试跑已在写入或 AI 操作前停止':'只读结果待核对')
      : (result?.status==='completed' && standaloneDetail
        ? '已完成' : (outcomes[result?.status || data.status] || data.status));
    let resultPanel=panel, logPanel=panel;
    if(standaloneDetail){
      const title=data.output_title || '自动化运行';
      const overview=node('header',undefined,'v8-card run-overview');
      const titleGroup=node('div');titleGroup.append(node('h2',title),node('p',modes[data.mode] || '运行记录','helper'));
      const controls=node('div',undefined,'actions');
      controls.append(button('返回自动化工坊',()=>{
        if(window.parent!==window && window.parent.location.hash.startsWith('#module/automation/')){
          window.parent.location.hash='module/automation';
        } else return changeTab('home');
      }));
      if(data.status==='finished' && data.kind==='run' && typeof data.source==='string' && data.source){
        controls.append(button('再次运行',()=>changeTab('apps',{id:data.source,mode:'open'}),'primary'));
      }
      overview.append(titleGroup,controls);
      const grid=node('div',undefined,'run-detail-grid');
      const steps=node('section',undefined,'v8-card'), stepList=node('ol',undefined,'run-step-list');
      steps.append(node('h2','执行步骤'));
      for(const event of data.events || []){
        if(!event || !Object.hasOwn(actions,event.action) || !Number.isSafeInteger(event.step) || Object.hasOwn(event,'item')) continue;
        const item=node('li'), disclosure=node('details');
        disclosure.append(node('summary','第 '+event.step+' 步 · '+actions[event.action]));
        if(event.target || event.intent) disclosure.append(node('p',event.target || event.intent,'helper'));
        item.append(disclosure);stepList.append(item);
      }
      steps.append(stepList.childElementCount?stepList:node('p','暂无可展示的步骤记录。','helper'));
      resultPanel=node('section',undefined,'v8-card run-result');
      logPanel=node('section',undefined,'v8-card run-log');
      resultPanel.append(node('h2','运行结果'));
      logPanel.append(node('h2','运行记录'));
      grid.append(steps,resultPanel);
      panel.replaceChildren(overview,grid,logPanel);
    } else panel.replaceChildren();
    resultPanel.append(node('p',statusText,panel===resultPanel?'':'v8-badge'+(result?.status==='completed'?' v8-badge-ok':'')));
    if(employeeTrial && expectedDraft && canReviseTrial({...data,result:result?.status,error:result?.error})) {
      const trial=selected?.trials?.find(x=>x.id===id && x.result===result.status && x.mode===data.mode);
      if(canReviseTrial(trial) && current() && (trial.result!=='review' || trial.error===result.error)) {
        const step=recordedTopLevelStep(data.events,selected.flow?.steps);
        if(step) {
          panel.append(node('p','最后记录到第 '+step+' 步。这里只标出开始记录的位置，不代表已经查明失败原因。','helper'));
          panel.append(button('查看流程第 '+step+' 步',()=>{
            if(current()) goToStage('draft-workflow-step-'+step);
          }));
        } else panel.append(node('p','当前证据无法定位到确切步骤，可按失败说明修订。','helper'));
        panel.append(button('用这次证据修订',()=>{ if(current()) openRevision(selected,trial); }));
      }
    }
    if(stoppedBeforeWrite){
      panel.append(node('p','停止的步骤及其后步骤未核验，不代表实机写入已获授权。','helper'));
    }
    if(stoppedItems.size){
      panel.append(node('p','有记录在写入或 AI 操作前停止。只表示对应记录的本步及其后步骤未核验，不是整次试跑的停止位置，也不代表实机写入已获授权。','helper'));
    }
    if(!employeeTrial) {
      const identifier=node('p','运行编号 '+id,'helper');
      if(logPanel===panel) panel.prepend(identifier);else logPanel.append(identifier);
    }
    if(!employeeTrial && data.events?.length) {
      const log=node('details'), list=node('ol');
      log.append(node('summary','执行日志'));
      if(logPanel!==panel) log.open=true;
      for(const event of data.events) {
        const label=event.target || event.intent || event.receipt || event.item_result?.status;
        if(label) list.append(node('li',[stoppedItems.has(event.item)?'一条记录':event.item,actions[event.action],label].filter(Boolean).join(' · ')));
      }
      log.append(list);
      logPanel.append(log);
    }
    if(data.status==='running') {
      whenRunReady(id,1500,()=>{
        if(panel.isConnected && evidenceReads.get(panel)===token)
          void showRun(id,panel,employeeTrial,expectedDraft,expectedApp,standaloneDetail);
      });
      return;
    }
    if(!result) return;
    if(result.error) resultPanel.append(node('p',result.error,'failure'));
    const runLabels={target_reference:'业务单号',paperOrder:'输入工单号',order:'生产订单',slip:'领料单号',state:'单据状态',issuer:'发料人',quantity:'实发合计',lines:'明细条数',stock_checked_at:'库存核对时间',receipt:'目标回执',receipt_source:'证据来源',reason:'处理说明'};
    for(const [field,value] of Object.entries(result.values||{})){
      if(value!=null && typeof value!=='object') resultPanel.append(node('p',(runLabels[field]||field)+' · '+value));
    }
    for(const item of result.batch||[]){
      if(stoppedItems.has(item.item)) resultPanel.append(node('p','一条记录 · 只读范围到写入或 AI 操作前'));
      else resultPanel.append(node('p',item.item+' · '+(outcomes[item.status]||item.status)+(item.reason?' · '+item.reason:'')));
    }
    const links=node('div',undefined,'actions'), base=API+'/runs/'+id;
    for(const field of result.files||[]) {
      if(!/^[a-zA-Z][a-zA-Z0-9_]{0,39}$/.test(field)) continue;
      const file=node('a','下载结果文件 · '+field);
      file.href=base+'/files/'+encodeURIComponent(field);
      links.append(file);
    }
    if(data.ledger_available) {
      const ledger=node('a','下载运行台账');
      ledger.href=base+'/ledger';
      links.append(ledger);
    }
    if(links.childElementCount) resultPanel.append(links);
    else if(resultPanel!==panel) resultPanel.append(node('p','此运行没有可下载结果文件。','helper'));
  }catch(error){
    if(evidenceReads.get(panel)!==token || !panel.isConnected || (expectedDraft && !current())) return;
    panel.replaceChildren(node('p', error.message, 'failure'));
    if(!employeeTrial && (!error.status || error.status>=500)){
      panel.append(node('p','状态读取失败不代表运行失败。','helper'),
        button('重读本次运行结果',()=> {
          if(panel.isConnected && evidenceReads.get(panel)===token) return showRun(id,panel,false,undefined,expectedApp,standaloneDetail);
        }));
    }
  }
}

async function showAppRuns(app, panel, current) {
  const history=await api('/apps/'+encodeURIComponent(app.id)+'/runs',{cache:'no-store'});
  if(!current()) return;
  const list=node('ul',undefined,'history');
  panel.replaceChildren(node('h3','历史运行记录'),list);
  if(!history.runs.length) list.append(node('li','暂无运行记录。','helper'));
  for(const run of history.runs){
    const row=node('li'), detail=node('div');
    const status=outcomes[run.outcome||run.status]||run.outcome||run.status;
    row.append(node('strong',(modes[run.mode]||run.mode)+'　'+status));
    row.append(button('查看运行结果',()=>showRun(run.id,detail,false,undefined,app.id)),detail);
    list.append(row);
  }
}

function safeAutomationRun(run) {
  return run && /^[a-f0-9]{32}$/.test(run.id) &&
    ['running','finished'].includes(run.status);
}

async function loadOverview() {
  const current=++state.request;
  const flow=byId('overview-flow'), recent=byId('overview-run'), runs=byId('view-all-runs');
  const still=()=>state.tab==='home' && state.request===current;
  flow.replaceChildren(node('p','正在读取可用流程…','helper'));
  recent.replaceChildren(node('p','正在读取运行记录…','helper'));
  runs.hidden=true;
  runs.onclick=null;
  const search=byId('flow-query')?.value.trim().toLocaleLowerCase() || '';
  let apps;
  try{
    const data=await api('/apps?include_builtin=true',{cache:'no-store'});
    if(!still()) return;
    apps=(data.apps || []).filter(x=>typeof x.id==='string' && typeof x.title==='string' &&
      x.title.toLocaleLowerCase().includes(search));
  }catch{
    if(still()){
      flow.replaceChildren(node('p','暂时无法读取流程。','helper'),button('重新读取',loadOverview));
      recent.replaceChildren(node('p','暂时无法读取运行记录。','helper'));
    }
    return;
  }
  if(!apps.length && search){
    flow.replaceChildren(node('h3','没有符合条件的流程'),button('清除搜索',()=>{
      byId('flow-query').value='';return loadOverview();
    }));
    recent.replaceChildren(node('p','暂无匹配流程的运行记录。','helper'));
    return;
  }
  if(!apps.length){
    flow.replaceChildren(node('h3','还没有可运行流程'),node('p','创建流程后可提交核对；现有草稿可从列表打开。','helper'),
      button('查看 SOP 草稿',()=>changeTab('drafts').catch(e=>notice(e.message,true))));
    recent.replaceChildren(node('p','暂无运行记录。','helper'));
    return;
  }
  flow.replaceChildren();
  const go=(app,mode)=>changeTab('apps',{id:app.id,mode}).catch(e=>notice(e.message,true));
  for(const app of apps){
    const card=node('article',undefined,'flow-overview-card'), heading=node('div',undefined,'v8-flow-name');
    heading.append(node('h3',app.title),node('span',app.builtin?'固定流程 · 版本 '+app.version:'已配置','v8-badge'));
    const controls=node('div',undefined,'v8-flow-actions');
    controls.append(button('查看执行步骤',()=>go(app,'steps')),button('打开流程',()=>go(app,'open'),'primary'),
      button('历史运行',()=>go(app,'history')));
    const description=app.builtin && app.run_modes?.includes('live')?'可在 U9 核对库存、办理领料并下载回执台账。'
      :app.mode==='live'?'可到已配置的目标系统运行并查看回执。'
      :app.mode==='simulation'?'模拟流程。用于核对步骤和结果。':'打开流程后核对所需资料和运行方式。';
    card.append(heading,node('p',description,'helper'),controls);flow.append(card);
  }
  const app=apps.find(row=>row.builtin) || apps[0];
  runs.hidden=false;
  runs.onclick=()=>go(app,'history');
  try{
    const data=await api('/apps/'+encodeURIComponent(app.id)+'/runs',{cache:'no-store'});
    if(!still()) return;
    const latest=(data.runs || []).filter(safeAutomationRun).slice(0,5);
    if(!latest.length){recent.replaceChildren(node('p','此流程暂无运行记录。','helper'));return;}
    const table=node('table'), head=node('thead'), heading=node('tr'), body=node('tbody');
    for(const label of ['流程名称','运行方式','状态','操作']){
      const cell=node('th',label);cell.scope='col';heading.append(cell);
    }
    head.append(heading);
    for(const run of latest){
      const row=node('tr'), action=node('td'), status=node('td');
      const outcome=run.outcome||run.status;
      status.append(node('span',outcome==='completed'?'已完成':(outcomes[outcome]||'查看记录'),
        'v8-badge'+(outcome==='completed'?' v8-badge-ok':'')));
      const detail=node('a','查看执行详情','v8-link');detail.href='#run/'+run.id;action.append(detail);
      row.append(node('td',app.title),node('td',modes[run.mode]||'运行记录'),status,action);body.append(row);
    }
    table.append(head,body);recent.replaceChildren(table);
  }catch{
    if(still()) recent.replaceChildren(node('p','暂时无法读取此流程的运行记录。','helper'));
  }
}

function selectTab(tab) {
  if(state.tab!==tab) state.request++;
  state.tab=tab;
  byId('detail-nav').hidden=tab==='home';
  byId('overview').hidden=tab!=='home';
  byId('workshop-main').classList.toggle('is-detail',tab!=='home');
  byId('draft-screen').hidden=tab!=='drafts';
  byId('app-screen').hidden=tab!=='apps';
  byId('page-title').textContent=tab==='home'?'自动化工坊':tab==='drafts'?'SOP 工作台':'已发布应用';
  byId('page-caption').textContent=tab==='home'?'整理重复工作，确认步骤后运行并回查结果。':tab==='drafts'?'上传或描述 SOP，核对业务流程，再通过试跑查看结果。':'查看已经发布的自动化流程。';
  for(const item of document.querySelectorAll('[data-tab]')){
    if(item.dataset.tab===tab)item.setAttribute('aria-current','page');else item.removeAttribute('aria-current');
  }
}

async function changeTab(tab, target) {
  selectTab(tab);
  if(tab==='home' || location.hash.startsWith('#run/')) history.replaceState(null,'',location.pathname+location.search);
  if(tab==='home') {await loadOverview();return;}
  const current=++state.request;
  if(tab==='drafts') await loadLibrary();
  if(tab==='apps'){
    try{
      const list=byId('app-screen');
      list.replaceChildren(node('p','正在读取已发布应用…','helper'));
      const data=await api('/apps?include_builtin=true',{cache:'no-store'});
      if(state.tab!=='apps' || current!==state.request) return;
      list.replaceChildren();
      if(!data.apps.length)list.append(node('p','暂无已发布应用。','muted'));
      for(const app of data.apps){
        const row=node('div',undefined,'app-row');
        row.append(node('strong',app.title),node('span',app.builtin?'固定流程 · 版本 '+app.version:app.mode==='simulation'?'模拟应用':'已发布','muted'));
        const runner=node('div',undefined,'app-drawer');
        let openRequest=0;
        const open=async (mode)=>{
          if(state.tab!=='apps' || current!==state.request) return;
          const activeUse=mode==='open'?usageKey(app.id):undefined;
          if(activeUse) reportUse(activeUse,'begin','run_form');
          const request=++openRequest;
          const still=()=>state.tab==='apps' && current===state.request && request===openRequest && runner.isConnected;
          try{
            if(mode==='history') {await showAppRuns(app,runner,still);return;}
            const detail=await api('/apps/'+encodeURIComponent(app.id),{cache:'no-store'});
            if(!still()) return;
            if(mode==='steps'){
              const heading=node('h3','执行步骤');
              const steps=detail.live_steps || detail.flow?.steps;
              runner.replaceChildren(heading,Array.isArray(steps) && steps.length?
                renderSteps(steps):node('p','此流程没有可展示的步骤。','helper'));
            }else runner.replaceChildren(trialForm(detail,true,activeUse));
          }catch(error){if(still()) notice(error.message,true);}
        };
        row.append(button('运行应用',()=>open('open')));
        row.append(button('查看执行步骤',()=>open('steps')));
        row.append(button('历史运行',()=>open('history')));
        const version=app.id.replace(/^published-/,'');
        if(state.groups.some(g=>g.versions.some(v=>v.id===version))){
          row.append(button('查看来源草稿',async()=>{await changeTab('drafts');await select(version);}));
        }
        list.append(row,runner);
        if(target?.id===app.id) void open(target.mode);
      }
      if(target && !data.apps.some(app=>app.id===target.id))
        notice('该流程暂不可查看。请从列表选择当前可用流程。',true);
    }catch(error){if(state.tab==='apps' && current===state.request) notice(error.message,true);}
  }
}

function prepareSopPayload(payload, useText) {
  payload.delete('sop-source');
  payload.delete(useText?'file':'text');
  if(useText){
    const value=String(payload.get('text')||'').replace(/\r\n?/g,'\n');
    if(!value.trim()||new TextEncoder().encode(value).length>8192)
      throw new Error('请输入不超过 8 KiB（约 2700 个汉字）的 SOP 说明。');
    payload.set('text',value);
  }
  return payload;
}

byId('search').addEventListener('input',renderLibrary);
for(const tab of document.querySelectorAll('[data-tab]')){
  tab.addEventListener('click',()=>changeTab(tab.dataset.tab).catch(error=>notice(error.message,true)));
}
const dialog=byId('upload-dialog'), upload=byId('upload');
let currentSopUse;
function beginSopUse(source) {
  if(currentSopUse) return;
  currentSopUse=usageKey('sop');
  reportUse(currentSopUse,'begin',source);
}
upload.elements.namedItem('file').addEventListener('click',()=>beginSopUse('picker'));
upload.elements.namedItem('file').addEventListener('cancel',()=>reportUse(currentSopUse,'cancel','picker'));
upload.elements.namedItem('text').addEventListener('input',()=>beginSopUse('sop_text'));
dialog.addEventListener('close',()=>reportUse(currentSopUse,'cancel','picker'));
function syncSopEntry() {
  const useText=upload.elements.namedItem('sop-source').value==='text';
  byId('sop-file-group').hidden=useText;
  byId('sop-text-group').hidden=!useText;
  const file=upload.elements.namedItem('file'), text=upload.elements.namedItem('text');
  file.disabled=useText;file.required=!useText;
  text.disabled=!useText;text.required=useText;
  return useText;
}
for(const option of upload.querySelectorAll('[name=sop-source]'))option.addEventListener('change',syncSopEntry);
byId('new-draft').onclick=()=>{byId('upload-status').textContent='';byId('upload-cancel').textContent='取消';syncSopEntry();dialog.showModal();void loadSopTargets();};
async function loadSopTargets(){
  let target=upload.elements.namedItem('target_id');
  const selected=target?.value;
  target?.closest('label')?.remove();
  let choices;
  try { choices=(await api('/targets',{cache:'no-store'})).targets; } catch { return; }
  if(!dialog.open || !choices?.length) return;
  target=upload.elements.namedItem('target_id');
  if(!target){
    const label=node('label','目标系统');
    target=node('select');target.name='target_id';
    label.append(target);
    byId('upload-status').before(label);
  }
  const auto=node('option','自动识别或默认目标');auto.value='default';
  target.replaceChildren(auto,...(choices||[]).map(item=>{
    const option=node('option',item.label);option.value=item.id;return option;
  }));
  if([...target.options].some(option=>option.value===selected)) target.value=selected;
}
byId('upload-cancel').onclick=()=>dialog.close();
upload.addEventListener('submit',async event=>{
  event.preventDefault();
  const submit=upload.querySelector('[type=submit]'), status=byId('upload-status'), cancel=byId('upload-cancel');
  if(submit.disabled)return;
  let payload;
  try{const useText=syncSopEntry();payload=prepareSopPayload(new FormData(upload),useText);}
  catch(error){status.textContent=error.message;return;}
  submit.disabled=true;cancel.disabled=true;status.textContent='正在理解 SOP 并生成待核对草稿。';
  try{
    const created=await api('/drafts',{method:'POST',body:payload,
      ...(currentSopUse?{headers:{'X-Workshop-Usage':currentSopUse}}:{})});
    clearUse('sop');currentSopUse=undefined;
    dialog.close();upload.reset();
    try{
      selectTab('drafts');
      await loadLibrary(created.id);
      if(state.detail?.id!==created.id) throw new Error('草稿未打开');
      notice('已生成待核对草稿，未试跑或发布。');
    }catch(error){notice('草稿已生成。请重新打开草稿列表查看。',true);}
  }catch(error){status.textContent=sopDraftFailure(error,cancel);}
  finally{submit.disabled=false;cancel.disabled=false;}
});
dialog.addEventListener('cancel',event=>{if(upload.querySelector('[type=submit]').disabled)event.preventDefault();});
byId('view-all-flows').addEventListener('click',()=>changeTab('apps'));
byId('overview-search')?.addEventListener('submit',event=>{event.preventDefault();void loadOverview();});
byId('overview-create')?.addEventListener('click',()=>byId('new-draft').click());
byId('focus-runs')?.addEventListener('click',()=>{
  byId('recent-title').focus();
  byId('recent-title').scrollIntoView({block:'start'});
});
byId('open-workspace-chat').addEventListener('click',()=>{
  if(window.parent!==window) window.parent.postMessage({type:'v8:open-chat'},location.origin);
  else location.assign('/');
});

async function followRoute() {
  state.request++;
  const run=location.hash.match(/^#run\/([a-f0-9]{32})$/);
  if(!run) {
    state.detail=null;
    byId('details').replaceChildren();
    if(draftLocation()){
      selectTab('drafts');
      await loadLibrary(undefined,true);
    }else{
      selectTab('home');
      await loadOverview();
    }
    return;
  }
  selectTab('apps');
  byId('page-title').textContent='流程运行详情';
  byId('page-caption').textContent='查看执行步骤、输出结果和运行记录。';
  const panel=node('section',undefined,'run-detail');
  panel.append(node('p','正在读取运行记录…','helper'));
  byId('app-screen').replaceChildren(panel);
  await showRun(run[1],panel,false,undefined,undefined,true);
}
function route() { followRoute().catch(error=>notice(error.message,true)); }
if(window.parent===window) document.body.classList.add("standalone");
window.addEventListener('hashchange',route);
route();
