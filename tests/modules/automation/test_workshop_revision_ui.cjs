const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

class Element {
  children = [];
  attributes = {};
  listeners = {};
  value = '';
  isConnected = true;
  get childElementCount() { return this.children.length; }
  replaceChildren(...children) { this.children = children; }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  addEventListener(event, fn) { this.listeners[event] = fn; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name]; }
  scrollIntoView() { this.scrolled = true; }
  click() { return this.listeners.click?.(); }
  showModal() { this.open = true; }
  focus() { this.focused = true; }
  close() { this.open = false; this.listeners.close?.(); }
  remove() { this.removed = true; }
}

function setup({network = [], realLibrary = false, notifications = false, hash = ""} = {}) {
  const body = new Element(), requests = [], opened = [], notices = [], elements = new Map(), timers = new Map();
  let nextTimer=0;
  const context = vm.createContext({
    FormData, TextEncoder, TypeError, queueMicrotask,
    ...(notifications ? {AbortSignal} : {}),
    location:{hash},history:{replaceState(_state,_title,next){context.location.hash=next;}},
    document: {body, getElementById: id=>elements.get(id), createElement(tag) { return Object.assign(new Element(), {tag}); }},
    fakeLoad: id => opened.push(id), notify: message => notices.push(message),
    fetch: async (url, options) => {
      requests.push({url, options});
      const next = network.shift();
      const reply = typeof next === 'function' ? await next() : next;
      if(reply instanceof Error) throw reply;
      return {ok: reply.ok, status:reply.status, json: async () => reply.data};
    },
    setTimeout(fn) {const id=++nextTimer;timers.set(id,fn);return id;},
    clearTimeout(id) {timers.delete(id);},
  });
  const source = fs.readFileSync(path.join(__dirname, '../../../app/modules/automation/web/workshop.js'), 'utf8');
  const beforeBoot = source.split("byId('search').addEventListener")[0];
  vm.runInContext(beforeBoot + (realLibrary ? '\nrenderLibrary=()=>{};trialForm=()=>node("form");'
    : '\nloadLibrary=id=>{fakeLoad(id);state.detail={id};};') + 'notice=notify;', context);
  return {context, body, requests, opened, notices, elements, timers};
}

function descendants(element) {
  return [element, ...element.children.flatMap(descendants)];
}

function button(element, text) {
  return descendants(element).find(item => item.tag === 'button' && item.textContent === text);
}

function trial(env, values) {
  env.context.trial = {mode:'simulation', status:'finished', result:'failed', id:'old-trial', ...values};
  return vm.runInContext("trialHistory({id:'old-draft',trials:[trial]})", env.context);
}

test('manual revision is offered only for a failed simulation or read-only trial', () => {
  for (const [values, expected] of [
    [{}, true], [{mode:'preview'}, true], [{mode:'live'}, false],
    [{result:'review'}, false], [{result:'completed'}, false], [{status:'running'}, false],
  ]) {
    const env = setup(), panel = trial(env, values);
    assert.equal(Boolean(button(panel, '根据失败修订')), expected);
    assert.equal(Boolean(button(panel, '查看试跑结果')), values.status !== 'running');
    assert.ok(!descendants(panel).some(item => item.href?.endsWith('/ledger')));
  }
});

test('reopen exact saved revision from its own finished trial without regenerating', () => {
  const env = setup();
  const original='a'.repeat(32), run='b'.repeat(32), child='c'.repeat(32), auto='d'.repeat(32);
  const sibling='e'.repeat(32), unrelated='f'.repeat(32);
  env.context.detail={id:original,group:original,trials:[{id:run,mode:'simulation',status:'finished',
    result:'review',error:'合成异常',revision_id:auto,
    manual_revision_ids:[child,child,unrelated,auto,original,'invalid',[sibling]]}]};
  env.context.groups=[{id:original,versions:[{id:original,number:1},{id:child,number:2},
    {id:auto,number:3},{id:sibling,number:4}]}];
  const panel=vm.runInContext("state.tab='drafts';state.detail=detail;state.groups=groups;trialHistory(detail)",env.context);
  const link=button(panel,'打开已保存修订草稿 · 版本 2');
  assert.ok(link);
  assert.deepEqual(descendants(panel).filter(x=>x.textContent?.startsWith('打开已保存修订草稿')), [link]);
  assert.ok(button(panel,'根据模拟异常修订'));
  assert.ok(button(panel,'查看自动修订版'));
  link.click();
  assert.deepEqual(env.opened,[child]);
  assert.deepEqual(env.requests,[]);
  link.click();
  assert.deepEqual(env.opened,[child]);
});

test('employee feedback retries exact draft and run, opens new revision only after success', async () => {
  const env = setup({network: [
    {ok:false, data:{detail:'暂时无法修订'}},
    {ok:true, data:{id:'new-draft'}},
  ]});
  button(trial(env, {}), '根据失败修订').listeners.click();
  const dialog = env.body.children[0], form = dialog.children[0];
  const fields = descendants(form), notes = fields.find(item => item.tag === 'textarea');
  assert.ok(dialog.open && notes.focused);
  notes.value = '核对列表后再结束';
  const submit = () => form.listeners.submit({preventDefault() {}});
  await submit();
  assert.ok(dialog.open);
  assert.equal(notes.value, '核对列表后再结束');
  assert.ok(fields.some(item => item.textContent === '暂时无法修订'));
  assert.deepEqual(env.opened, []);
  await submit();
  assert.ok(dialog.removed);
  assert.deepEqual(env.opened, ['new-draft']);
  assert.equal(env.requests.length, 2);
  for (const request of env.requests) {
    assert.equal(request.url, '/api/automation/drafts/old-draft/revise');
    assert.equal(request.options.method, 'POST');
    assert.deepEqual([...request.options.body], [['notes', '核对列表后再结束'], ['run_id', 'old-trial']]);
  }
  assert.match(env.notices[0], /原版本和试跑记录保留/);
});


test('trial evidence checks real endpoint metadata before offering a ledger', async () => {
  for (const ledger of [false, true]) {
    const env = setup({network:[{ok:true,data:{
      status:'finished', result:{status:'failed',error:'合成失败原因'}, ledger_available:ledger,
    }}]});
    const panel = trial(env, {});
    button(panel, '查看试跑结果').listeners.click();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(env.requests[0].url, '/api/automation/runs/old-trial');
    assert.ok(descendants(panel).some(item => item.textContent === '合成失败原因'));
    assert.equal(descendants(panel).some(item => item.href === '/api/automation/runs/old-trial/ledger'), ledger);
  }
});


test('workflow shows real ordered branches and cautions without treating a draft as authorization', () => {
  const env = setup();
  env.context.detail = {source_name:'验收 SOP.docx', target_id:'default',
    flow:{steps:[
      {action:'for_each', target:'逐单核对', field:'INTERNAL_FIELD', steps:[
        {action:'stop_if', target:'库存不足'}, {action:'write', target:'提交单据', control_id:'INTERNAL_CONTROL'},
      ]},
      {action:'unknown-engine-action'},
    ]},
    trials:[{id:'old-trial',mode:'preview',status:'finished',result:'failed'}],
  };
  const panel = vm.runInContext('flowOverview(detail)', env.context);
  const nodes = descendants(panel), text = nodes.map(item=>item.textContent||'').join('\n');
  for (const label of ['验收 SOP.docx','逐单核对','1.1','1.2','库存不足','提交单据',
    '符合条件时，流程跳过本条','实机前人工核查','不表示已授权','未识别的操作','只读试跑 · 失败']) {
    assert.ok(text.includes(label), label);
  }
  for (const hidden of ['INTERNAL_FIELD','INTERNAL_CONTROL','unknown-engine-action']) assert.ok(!text.includes(hidden));

  const trialHistory = new Element(), runForm = new Element(), evidence = new Element();
  let shown = 0;
  evidence.setAttribute('aria-expanded','false');
  evidence.addEventListener('click',()=>{shown++;evidence.setAttribute('aria-expanded','true');});
  env.elements.set('trial-history', trialHistory);
  env.elements.set('trial-section', runForm);
  env.elements.set('trial-result-old-trial', evidence);
  button(panel,'查看失败证据').click();
  assert.equal(shown,1);
  button(panel,'查看失败证据').click();
  assert.equal(shown,1);
  assert.ok(trialHistory.scrolled && trialHistory.focused);
  button(panel,'前往试跑').click();
  assert.ok(runForm.scrolled && runForm.focused);
});

test('missing and unknown supplied state is not replaced with guessed success', () => {
  const env = setup();
  const missing = vm.runInContext("flowOverview({flow:{steps:[]},trials:[]})", env.context);
  const empty = descendants(missing).map(item=>item.textContent||'').join(' ');
  assert.match(empty,/未提供配置信息/);
  assert.match(empty,/没有可显示的步骤/);
  assert.match(empty,/尚无试跑记录/);
  const unknown = vm.runInContext("flowOverview({flow:{steps:[]},trials:[{mode:'unknown',status:'unknown'}]})", env.context);
  assert.match(descendants(unknown).map(item=>item.textContent||'').join(' '), /方式未知 · 状态未知/);
});


test('SOP source payload submits only the selected source and validates UTF-8 bytes', () => {
  const env = setup();
  const values = new FormData();
  values.set('file', 'current-file');
  values.set('text', '合成文字\r\n确认');
  values.set('sop-source', 'text');
  values.set('notes', '补充');
  env.context.payload = values;
  const text = vm.runInContext('prepareSopPayload(payload,true)',env.context);
  assert.deepEqual([...text],[['text','合成文字\n确认'],['notes','补充']]);

  values.set('file', 'current-file');
  const file = vm.runInContext('prepareSopPayload(payload,false)',env.context);
  assert.deepEqual([...file],[['notes','补充'],['file','current-file']]);

  values.set('text', '文'.repeat(2731));
  assert.throws(()=>vm.runInContext('prepareSopPayload(payload,true)',env.context), /不超过 8 KiB/);
});


test('notes-only revision is available before trial and does not send trial evidence', async () => {
  const env = setup({network:[
    {ok:false,status:404,data:{detail:'记录不存在'}},
    {ok:false,status:409,data:{detail:'该流程的累计模型请求额度已用完'}},
    {ok:true,status:200,data:{id:'corrected-draft'}},
  ]});
  env.context.detail = {id:'original-draft',flow:{steps:[]},trials:[]};
  const view = vm.runInContext('flowOverview(detail,true)',env.context);
  button(view,'补充／修订流程说明').click();
  const dialog=env.body.children[0], form=dialog.children[0];
  const fields=descendants(form), notes=fields.find(item=>item.tag==='textarea');
  assert.ok(fields.some(item=>item.textContent?.includes('不需要先试跑')));
  const submit=()=>form.listeners.submit({preventDefault(){}});
  await submit();
  assert.deepEqual(env.requests,[]);
  notes.value='必须先核对合成异常';
  for(const message of ['当前版本不存在或不再允许编辑。你填写的说明仍保留在此处。',
    '该流程的累计模型请求额度已用完']){
    await submit();
    assert.ok(dialog.open);
    assert.equal(notes.value,'必须先核对合成异常');
    assert.ok(fields.some(item=>item.textContent===message));
  }
  await submit();
  assert.equal(dialog.removed,true);
  assert.deepEqual(env.opened,['corrected-draft']);
  assert.equal(env.requests.length,3);
  for(const request of env.requests){
    assert.equal(request.url,'/api/automation/drafts/original-draft/revise');
    assert.deepEqual([...request.options.body],[['notes','必须先核对合成异常']]);
  }
});

test('known running version explains the draft correction lock; published view does not offer it', () => {
  const env=setup();
  env.context.detail={id:'original-draft',flow:{steps:[]},trials:[{status:'running'}]};
  const view=vm.runInContext('flowOverview(detail,true)',env.context);
  assert.equal(button(view,'补充／修订流程说明').disabled,true);
  assert.ok(descendants(view).some(item=>item.textContent?.includes('此版本仍在试跑')));
  const published=vm.runInContext('flowOverview(detail,false)',env.context);
  assert.equal(button(published,'补充／修订流程说明'),undefined);
});

test('only exact model configuration failure gets safe workbench guidance', () => {
  const env=setup();
  env.context.cancel={textContent:'取消'};
  for(const [status,message] of [[503,'请设置公司多模态网关地址、密钥和模型名'],
    [422,'生成草稿失败：请设置公司多模态网关地址、密钥和模型名'],[422,'请核对流程步骤']]){
    env.context.error={status,message};
    assert.equal(vm.runInContext('sopDraftFailure(error,cancel)',env.context),message);
    assert.equal(env.context.cancel.textContent,'取消');
  }
  for (const message of ['请设置公司多模态网关地址、密钥和模型名','模型网关配置不完整','模型网关配置存在冲突']) {
    env.context.error={status:422,message};
    const shown=vm.runInContext('sopDraftFailure(error,cancel)',env.context);
    assert.match(shown,/模型未接通.*暂不能生成新草稿/);
    assert.match(shown,/仍保留在本页.*联系工作区管理员/);
    assert.doesNotMatch(shown,/网关地址|密钥|模型名/);
    assert.equal(env.context.cancel.textContent,'返回已有草稿');
  }
});

test('known unconfigured-model failure keeps actual notes and lets employee return', async () => {
  const env=setup({network:[{ok:false,status:422,data:{detail:'模型网关配置不完整'}}]});
  env.context.detail={id:'current',flow:{steps:[]},trials:[]};
  const view=vm.runInContext('flowOverview(detail,true)',env.context);
  button(view,'补充／修订流程说明').click();
  const dialog=env.body.children[0], form=dialog.children[0];
  const notes=descendants(form).find(item=>item.tag==='textarea');
  notes.value='当前合成说明仍可编辑';
  await form.listeners.submit({preventDefault(){}});
  assert.ok(dialog.open);
  assert.equal(notes.value,'当前合成说明仍可编辑');
  assert.equal(env.opened.length,0);
  assert.equal(env.requests.length,1);
  button(form,'返回已有草稿').click();
  assert.ok(dialog.removed);
});

function activeRun(env) {
  const panel = new Element();
  env.elements.set('details',panel);
  vm.runInContext(`state.selected='old-draft';
    renderDetails=detail=>byId('details').replaceChildren(trialHistory(detail));
    renderLibrary=()=>{};`,env.context);
  panel.append(trial(env,{status:'running',result:null}));
  return panel;
}
const settle = () => new Promise(resolve=>setImmediate(resolve));
async function tick(env) {
  const [id, fn] = env.timers.entries().next().value;
  env.timers.delete(id);
  fn();
  await settle();
}
const success = data=>({ok:true,status:200,data});
const error = status=>({ok:false,status,data:{detail:'合成读取异常'}});

test('transient reads recover the same run; failed terminal result enables revision only after draft refresh', async()=>{
  const env=setup({network:[
    new TypeError('temporary disconnect'), success({status:'finished'}),
    success({id:'old-draft',trials:[{id:'old-trial',mode:'simulation',status:'finished',result:'failed'}]}),
  ]});
  const panel=activeRun(env);
  assert.ok(!button(panel,'根据失败修订'));
  await tick(env);
  assert.match(descendants(panel).map(node=>node.textContent).join(' '), /不代表试跑失败/);
  assert.ok(!button(panel,'根据失败修订'));
  await tick(env);
  assert.ok(button(panel,'根据失败修订'));
  assert.ok(button(panel,'查看试跑结果'));
  assert.deepEqual(env.requests.map(item=>[item.url,item.options.method,item.options.cache]),[
    ['/api/automation/runs/old-trial',undefined,'no-store'],
    ['/api/automation/runs/old-trial',undefined,'no-store'],
    ['/api/automation/drafts/old-draft',undefined,'no-store'],
  ]);
  assert.equal(env.timers.size,0);
});

test('completion refreshes the committed draft without a second status read', async()=>{
  const env=setup({notifications:true,network:[
    success({finished:true}),
    success({id:'old-draft',trials:[{id:'old-trial',mode:'simulation',status:'finished',result:'completed'}]}),
  ]});
  const panel=activeRun(env);
  await settle();
  assert.ok(button(panel,'查看试跑结果'));
  assert.deepEqual(env.requests.map(item=>item.url),[
    '/api/automation/runs/old-trial/completion',
    '/api/automation/drafts/old-draft',
  ]);
  assert.equal(env.timers.size,0);
});

test('failed completion notification leaves the original status read scheduled', async()=>{
  const env=setup({notifications:true,network:[new TypeError('disconnected'),success({status:'running'}),success({finished:false})]});
  activeRun(env);
  await settle();
  assert.equal(env.timers.size,1);
  await tick(env);
  assert.equal(env.requests[1].url,'/api/automation/runs/old-trial');
  assert.equal(env.timers.size,1);
});

test('temporary errors stop after two retries and employee can explicitly refresh once', async()=>{
  const env=setup({network:[error(503),error(503),error(503),success({status:'running'})]});
  const panel=activeRun(env);
  await tick(env);
  await tick(env);
  await tick(env);
  assert.equal(env.timers.size,0);
  assert.equal(env.requests.length,3);
  await button(panel,'刷新试跑状态').click();
  assert.equal(env.requests.length,4);
  assert.equal(env.timers.size,1);
  assert.ok(!button(panel,'根据失败修订'));
});

test('revoked or expired trial reads neither retry nor keep private draft controls', async()=>{
  for(const status of [401,403,404]){
    const env=setup({network:[error(status)]});
    const panel=activeRun(env);
    const refresh=button(panel,'刷新试跑状态');
    await tick(env);
    assert.equal(env.timers.size,0);
    assert.equal(panel.children.length,0);
    await refresh.click();
    assert.equal(env.requests.length,1);
    assert.match(env.notices[0], /登录已失效|已不可查看/);
  }
});

test('a pending response after switching draft or leaving the tab cannot refresh or annotate the new view', async()=>{
  for(const transition of ["state.selected='other';state.request++", "state.tab='apps';state.request++"]){
    let pending;
    const env=setup({network:[()=>new Promise(resolve=>pending=resolve)]});
    const panel=activeRun(env);
    await tick(env);
    vm.runInContext(transition,env.context);
    pending(success({status:'finished'}));
    await settle();
    assert.equal(env.requests.length,1);
    assert.deepEqual(env.notices,[]);
    assert.equal(env.timers.size,0);
    assert.ok(!button(panel,'根据失败修订'));
  }
});

test('terminal GET does not unlock revision until the same current draft confirms that run', async()=>{
  const env=setup({network:[
    success({status:'finished'}),
    success({id:'old-draft',trials:[{id:'old-trial',mode:'simulation',status:'running'}]}),
  ]});
  const panel=activeRun(env);
  await tick(env);
  assert.equal(env.requests.length,2);
  assert.match(descendants(panel).map(node=>node.textContent).join(' '), /尚未取得已确认的试跑结果/);
  assert.ok(!button(panel,'查看试跑结果'));
  assert.ok(!button(panel,'根据失败修订'));
  assert.equal(env.notices.length,0);
  assert.ok(button(panel,'刷新试跑状态'));
});

test('flow explains only the conditional read-only stop at write or AI steps', () => {
  const env=setup();
  env.context.steps=[
    {action:'wait',target:'等待列表'},
    {action:'for_each',target:'逐笔核对',steps:[{action:'ai_act',target:'更新记录'}]},
    {action:'write',target:'保存结果'},
    {action:'assert',target:'核对回执'},
  ];
  const panel=vm.runInContext('renderSteps(steps)',env.context);
  const steps=descendants(panel);
  assert.equal(steps.filter(step=>/若只读试跑走到这里/.test(step.textContent||'')).length,2);
  assert.equal(steps.filter(step=>/本步及其后的步骤未核验/.test(step.textContent||'')).length,2);
  const text=steps.map(step=>step.textContent).join(' ');
  assert.match(text,/核对回执/);
  assert.match(text,/停止处理本条/);
  assert.match(text,/停止试跑/);
});

test('only a finished preview with its own write-stop event shows the observed boundary', async()=>{
  for(const [mode,status,event,matched] of [
    ['preview','finished',{preview_stop:'write',item:null},true],
    ['preview','finished',{preview_stop:'ai_act',item:null},true],
    ['preview','finished',{preview_stop:'wait'},false],
    ['preview','finished',{action:'write'},false],
    ['preview','running',{preview_stop:'write',item:null},false],
    ['simulation','finished',{preview_stop:'write',item:null},false],
    ['live','finished',{preview_stop:'write',item:null},false],
  ]){
    const env=setup({network:[{ok:true,status:200,data:{
      mode,status,result:{status:'eligible'},events:[event],
    }}]});
    const panel=new Element();
    env.context.panel=panel;
    await vm.runInContext("showRun('same-trial',panel,true)",env.context);
    const text=descendants(panel).map(node=>node.textContent).join(' ');
    assert.equal(text.includes('已在写入或 AI 操作前停止'),matched);
    assert.equal(text.includes('不代表实机写入已获授权'),matched);
    assert.ok(!text.includes('preview_stop'));
  }
});


test('nested preview evidence distinguishes an item boundary from a top-level stop without showing item identifiers', async()=>{
  for(const [outcome, events, nested, top] of [
    ['previewed',[{preview_stop:'write',item:'private-item-1'}],true,false],
    ['eligible',[{preview_stop:'write',item:'private-item-1'},{preview_stop:'ai_act',item:null}],true,true],
    ['previewed',[{preview_stop:'write',item:null}],false,false],
    ['previewed',[],false,false],
    ['eligible',[{preview_stop:'write'}],false,false],
  ]){
    const env=setup({network:[{ok:true,status:200,data:{
      mode:'preview',status:'finished',result:{status:outcome,batch:nested?[{item:'private-item-1',status:'eligible'}]:[]},events,
    }}]});
    const panel=new Element();
    env.context.panel=panel;
    await vm.runInContext("showRun('same-trial',panel,true)",env.context);
    const text=descendants(panel).map(node=>node.textContent).join(' ');
    assert.equal(text.includes('有记录在写入或 AI 操作前停止'),nested);
    assert.equal(text.includes('不是整次试跑的停止位置'),nested);
    assert.equal(text.includes('只读试跑已在写入或 AI 操作前停止'),top);
    assert.ok(!text.includes('private-item-1'));
  }
});

test('reopen selects a finished trial by exact authorized revision and opens only that evidence', async () => {
  const id='a'.repeat(32), run='b'.repeat(32), newer='c'.repeat(32), group='d'.repeat(32);
  const detail={id,group,flow:{title:'合成 SOP',steps:[]},trials:[
    {id:newer,mode:'simulation',status:'finished',result:'failed'},
    {id:run,mode:'simulation',status:'finished',result:'failed'},
  ]};
  const env=setup({realLibrary:true,hash:'#draft/'+id+'/trial/'+run,network:[
    {ok:true,data:{groups:[{id:group,latest:{id},versions:[{id,number:1}]}]}},
    {ok:true,data:detail},
    {ok:true,data:{kind:'trial',source:id,status:'finished',result:{status:'failed',error:'确切旧证据'}}},
  ]});
  env.elements.set('details',new Element());
  await vm.runInContext('loadLibrary(undefined,true)',env.context);
  await new Promise(resolve=>setImmediate(resolve));
  const rows=descendants(env.elements.get('details'));
  const open=rows.find(e=>e.id==='trial-result-'+run);
  const other=rows.find(e=>e.id==='trial-result-'+newer);
  assert.equal(open.getAttribute('aria-expanded'),'true');
  assert.equal(other.getAttribute('aria-expanded'),'false');
  assert.equal(open.focused,true);
  assert.ok(rows.some(e=>e.textContent==='确切旧证据'));
  assert.ok(rows.some(e=>e.href==='/automation/#draft/'+id+'/trial/'+run && e.target==='_blank'));
  assert.deepEqual(env.requests.map(r=>r.url),['/api/automation/drafts','/api/automation/drafts/'+id,'/api/automation/runs/'+run]);
  assert.ok(env.requests.every(r=>r.options.method===undefined && r.options.cache==='no-store'));
});

test('out-of-version or unfinished bookmarked trial never triggers a run read', async () => {
  const id='a'.repeat(32), run='b'.repeat(32), other='c'.repeat(32), group='d'.repeat(32);
  for(const cases of [[id,[]],[id,[{id:run,mode:'simulation',status:'running'}]],[other,[]]]){
    const env=setup({realLibrary:true,hash:'#draft/'+cases[0]+'/trial/'+run,network:[
      {ok:true,data:{groups:[{id:group,latest:{id},versions:[{id,number:1}]}]}},
      {ok:true,data:{id,group,flow:{title:'合成 SOP',steps:[]},trials:cases[1]}},
    ]});
    env.elements.set('details',new Element());
    await vm.runInContext('loadLibrary(undefined,true)',env.context);
    await new Promise(resolve=>setImmediate(resolve));
    assert.ok(env.requests.every(r=>!r.url.includes('/runs/')));
    if(cases[0]===other)assert.equal(env.requests.length,1);
    else assert.match(env.notices[0],/暂不可查看/);
  }
});

test('a missing plain draft bookmark never opens another draft, while a clean entry opens the first authorized draft', async()=>{
  const requested='a'.repeat(32), other='b'.repeat(32), group='c'.repeat(32);
  const index={ok:true,data:{groups:[{id:group,latest:{id:other},versions:[{id:other,number:1}]}]}};
  const detail={ok:true,data:{id:other,group,flow:{title:'另一个有权草稿',steps:[]},trials:[]}};
  const bookmark=setup({realLibrary:true,hash:'#draft/'+requested,network:[index,detail]});
  bookmark.elements.set('details',new Element());
  await vm.runInContext('loadLibrary(undefined,true)',bookmark.context);
  assert.deepEqual(bookmark.requests.map(r=>r.url),['/api/automation/drafts']);
  assert.equal(bookmark.context.location.hash,'#draft/'+requested);
  assert.ok(descendants(bookmark.elements.get('details')).some(e=>/此草稿版本/.test(e.textContent||'')));
  assert.ok(!descendants(bookmark.elements.get('details')).some(e=>e.textContent==='另一个有权草稿'));
  const clean=setup({realLibrary:true,network:[index,detail]});
  clean.elements.set('details',new Element());
  await vm.runInContext('loadLibrary(undefined,true)',clean.context);
  assert.equal(clean.context.location.hash,'#draft/'+other);
  assert.ok(descendants(clean.elements.get('details')).some(e=>e.textContent==='另一个有权草稿'));
});

test('temporary draft detail failure retries only the exact version; stale or denied access does not show any other draft', async()=>{
  const id='a'.repeat(32), other='b'.repeat(32), group='c'.repeat(32);
  const detail={id,group,flow:{title:'重读的草稿',steps:[]},trials:[]};
  const env=setup({realLibrary:true,hash:'#draft/'+id,network:[
    {ok:true,data:{groups:[{id:group,latest:{id:other},versions:[{id,number:1},{id:other,number:2}]}]}},
    {ok:false,status:503,data:{}},{ok:true,data:detail},
    {ok:false,status:503,data:{}},{ok:false,status:403,data:{}},
  ]});
  const panel=new Element();env.elements.set('details',panel);
  await vm.runInContext('loadLibrary(undefined,true)',env.context);
  assert.equal(env.context.location.hash,'#draft/'+id);
  const retry=button(panel,'重新读取此草稿');
  assert.ok(retry);
  await retry.click();
  assert.ok(descendants(panel).some(e=>e.textContent==='重读的草稿'));
  await vm.runInContext(`select('${id}',false)`,env.context);
  const stale=button(panel,'重新读取此草稿');
  await vm.runInContext(`select('${other}')`,env.context);
  assert.ok(!button(panel,'重新读取此草稿'));
  await stale.click();
  assert.ok(!descendants(panel).some(e=>e.textContent==='重读的草稿'));
  assert.deepEqual(env.requests.map(r=>r.url),['/api/automation/drafts',...Array(3).fill('/api/automation/drafts/'+id),'/api/automation/drafts/'+other]);
  assert.ok(env.requests.every(r=>r.options.method===undefined && r.options.cache==='no-store'));
});

test('failed pinned trial offers only its last unambiguous top-level step and manual revision',async()=>{
  const draft='a'.repeat(32),run='b'.repeat(32);
  const trial={id:run,result:'failed',status:'finished',mode:'simulation'};
  const detail={id:draft,flow:{steps:[{action:'wait'},{action:'for_each'},{action:'read'}]},trials:[trial]};
  const trace=[{step:1,action:'wait',target:'secret-target'},{step:2,action:'for_each'},
    {step:1,action:'read',item:'private-row'}];
  const job={source:draft,mode:'simulation',kind:'trial',status:'finished',result:{status:'failed'},events:trace};
  const env=setup({realLibrary:true,network:[{ok:true,data:job},{ok:true,data:{...job,events:[...trace,{step:2,action:'wait'}]}}]});
  env.context.detail=detail;env.context.draft=draft;env.context.run=run;
  const pin=vm.runInContext('state.detail=detail; renderSteps(detail.flow.steps)',env.context);
  const step=descendants(pin).find(el=>el.id==='draft-workflow-step-2');
  assert.ok(step);
  env.elements.set(step.id,step);
  const panel=new Element();env.context.panel=panel;
  await vm.runInContext('showRun(run,panel,true,draft)',env.context);
  assert.ok(button(panel,'查看流程第 2 步'));
  assert.ok(descendants(panel).some(el=>/最后记录到第 2 步/.test(el.textContent||'')));
  assert.ok(!descendants(panel).some(el=>/secret-target|private-row/.test(el.textContent||'')));
  const old=button(panel,'查看流程第 2 步');
  old.click();assert.ok(step.focused&&step.scrolled);
  assert.equal(env.requests.length,1);
  button(panel,'用这次证据修订').click();
  assert.ok(env.body.children[0].open);
  assert.equal(env.requests.length,1);
  await vm.runInContext('showRun(run,panel,true,draft)',env.context);
  assert.ok(descendants(panel).some(el=>/无法定位/.test(el.textContent||'')));
  assert.ok(!button(panel,'查看流程第 2 步'));
  step.focused=false;
  vm.runInContext('state.detail={...detail,id:"other"}',env.context);
  old.click();assert.equal(step.focused,false);
});

test('revision source evidence remains distinct and opens only the exact previous trial',()=>{
  const env=setup();
  const parent='a'.repeat(32), child='b'.repeat(32), run='c'.repeat(32);
  env.context.input={id:child,revision_evidence:{draft_id:parent,run_id:run}};
  env.context.group={versions:[{id:child},{id:parent}]};
  const section=vm.runInContext("priorTrialEvidence(input,group)",env.context);
  const nodes=descendants(section);
  const link=nodes.find(n=>n.tag==='a');
  assert.equal(link.href,'/automation/#draft/'+parent+'/trial/'+run);
  assert.equal(link.target,'_blank');
  assert.match(nodes.find(n=>n.tag==='p').textContent,/不属于当前版/);
  assert.equal(nodes.some(n=>n.tag==='button'),false);
  assert.equal(env.requests.length,0);
  assert.equal(vm.runInContext("priorTrialEvidence(input,{versions:[{id:input.id}]})",env.context),null);
  assert.equal(vm.runInContext("priorTrialEvidence({...input,revision_evidence:null},group)",env.context),null);
});

test('simulation review with an explicit failure can open the exact evidence repair, not live or ambiguous review',async()=>{
  const draft='d'.repeat(32),run='b'.repeat(32);
  const error='字段格式不符合要求：status';
  const trace=[{step:1,action:'write'},{step:2,action:'read'},{step:3,action:'validate_text'}];
  for(const entry of [
    {mode:'simulation',error, result:'review', mayRevise:true},
    {mode:'simulation',error:'', result:'review', mayRevise:false},
    {mode:'preview',error, result:'review', mayRevise:false},
    {mode:'live',error, result:'review', mayRevise:false},
  ]) {
    const {mayRevise, ...state}=entry;
    const trial={id:run,status:'finished',...state};
    const detail={id:draft,flow:{steps:trace.map(({action})=>({action}))},trials:[trial]};
    const job={source:draft,kind:'trial',status:'finished',mode:entry.mode,
      result:{status:entry.result,error:entry.error,values:{status:'FAIL'}},events:trace,ledger_available:true};
    const env=setup({realLibrary:true,network:[{ok:true,data:job}]});
    const panel=new Element();
    Object.assign(env.context,{detail,panel,run,draft});
    const history=vm.runInContext('state.detail=detail; trialHistory(detail)',env.context);
    assert.equal(Boolean(button(history,'根据模拟异常修订')),mayRevise);
    await vm.runInContext('showRun(run,panel,true,draft)',env.context);
    assert.equal(Boolean(button(panel,'用这次证据修订')),mayRevise);
    assert.equal(Boolean(button(panel,'查看流程第 3 步')),mayRevise);
    assert.ok(descendants(panel).some(item=>item.textContent==='status · FAIL'));
    assert.ok(descendants(panel).some(item=>item.href==='/api/automation/runs/'+run+'/ledger'));
    if(mayRevise) {
      button(panel,'用这次证据修订').click();
      assert.ok(env.body.children[0]?.open);
    }
    assert.deepEqual(env.requests.map(request=>[request.url,request.options.method]),[
      ['/api/automation/runs/'+run,undefined],
    ]);
  }
});

function overviewSetup(network) {
  const env=setup({network});
  for(const id of ['overview-flow','overview-run','view-all-runs']) env.elements.set(id,new Element());
  vm.runInContext("state.tab='home'; changeTab=(tab,target)=>{fakeLoad({tab,target});return Promise.resolve();};",env.context);
  return env;
}

test('V8 overview binds the real permitted app and history to exact drill-down actions without launching a run',async()=>{
  const run='5'.repeat(32);
  const env=overviewSetup([
    {ok:true,data:{apps:[{id:'approved-simulation',title:'本人可见的流程',mode:'simulation'}]}},
    {ok:true,data:{runs:[{id:'old-non-task-placeholder',status:'finished',outcome:'completed'},
      {id:run,status:'finished',outcome:'review',mode:'simulation'}]}},
  ]);
  await vm.runInContext('loadOverview()',env.context);
  const flow=env.elements.get('overview-flow'), recent=env.elements.get('overview-run');
  assert.ok(descendants(flow).some(e=>e.textContent==='本人可见的流程'));
  assert.ok(descendants(recent).some(e=>e.textContent==='待人工核对'));
  assert.equal(descendants(recent).find(e=>e.tag==='a').href,'#run/'+run);
  await button(flow,'打开流程').click();
  await button(flow,'查看执行步骤').click();
  await env.elements.get('view-all-runs').onclick();
  assert.deepEqual(JSON.parse(JSON.stringify(env.opened)),[
    {tab:'apps',target:{id:'approved-simulation',mode:'open'}},
    {tab:'apps',target:{id:'approved-simulation',mode:'steps'}},
    {tab:'apps',target:{id:'approved-simulation',mode:'history'}},
  ]);
  assert.deepEqual(env.requests.map(x=>x.url),['/api/automation/apps?include_builtin=true','/api/automation/apps/approved-simulation/runs']);
  assert.ok(env.requests.every(x=>!x.options.method));
});

test('V8 overview does not show fabricated completion on unavailable or empty data or late result after leaving',async()=>{
  const env=overviewSetup([{ok:true,data:{apps:[]}}]);
  await vm.runInContext('loadOverview()',env.context);
  assert.ok(descendants(env.elements.get('overview-flow')).some(e=>e.textContent==='还没有可运行流程'));
  assert.ok(descendants(env.elements.get('overview-run')).some(e=>e.textContent==='暂无运行记录。'));
  assert.equal(env.elements.get('view-all-runs').hidden,true);
  assert.equal(env.requests.length,1);
  let resolve;
  const slow=overviewSetup([{ok:true,data:{apps:[{id:'first',title:'当前流程'}]}},
    ()=>new Promise(done=>{resolve=done;})]);
  const loading=vm.runInContext('loadOverview()',slow.context);
  await new Promise(setImmediate);
  assert.equal(typeof resolve,'function');
  vm.runInContext("state.tab='drafts'; ++state.request",slow.context);
  resolve({ok:true,data:{runs:[{id:'8'.repeat(32),status:'finished',outcome:'completed'}]}});
  await loading;
  assert.ok(!descendants(slow.elements.get('overview-run')).some(e=>e.textContent==='已完成'));
});

test('V8 ignores a run-history reply after the same drawer was repurposed',async()=>{
  let resolve;
  const env=setup({network:[()=>new Promise(done=>{resolve=done;})]});
  env.context.panel=new Element();
  env.context.latest=true;
  const request=vm.runInContext("showAppRuns({id:'allowed-flow'},panel,()=>latest)",env.context);
  env.context.latest=false;
  env.context.panel.append(Object.assign(new Element(),{textContent:'当前执行步骤'}));
  resolve({ok:true,data:{runs:[{id:'8'.repeat(32),status:'finished',outcome:'completed'}]}});
  await request;
  assert.deepEqual(descendants(env.context.panel).filter(e=>e.textContent).map(e=>e.textContent),['当前执行步骤']);
  assert.equal(env.requests[0].options.cache,'no-store');
});

test('a new revision not yet listed never opens or enables a different draft; exact refresh can find it', async()=>{
  const wanted='a'.repeat(32), old='b'.repeat(32), group='c'.repeat(32);
  const oldOnly={ok:true,data:{groups:[{id:group,latest:{id:old},versions:[{id:old,number:1}]}]}};
  const exactIndex={ok:true,data:{groups:[{id:group,latest:{id:wanted},versions:[{id:old,number:1},{id:wanted,number:2}]}]}};
  const exact={ok:true,data:{id:wanted,group,flow:{title:'本次修订的新版本',steps:[]},trials:[]}};
  const env=setup({realLibrary:true,hash:'#draft/'+old,network:[oldOnly,exactIndex,exact]});
  const panel=new Element(); env.elements.set('details',panel);
  await vm.runInContext(`loadLibrary('${wanted}')`,env.context);
  assert.deepEqual(env.requests.map(r=>r.url),['/api/automation/drafts']);
  assert.equal(env.context.location.hash,'#draft/'+wanted);
  assert.equal(vm.runInContext('state.detail',env.context),null);
  assert.ok(!descendants(panel).some(e=>e.tag==='form'));
  const retry=button(panel,'重新读取此草稿');
  assert.ok(retry);
  await retry.click();
  assert.deepEqual(env.requests.map(r=>r.url),['/api/automation/drafts','/api/automation/drafts','/api/automation/drafts/'+wanted]);
  assert.ok(env.requests.every(r=>r.options.method===undefined && r.options.cache==='no-store'));
  assert.ok(descendants(panel).some(e=>e.textContent==='本次修订的新版本'));
});

test('a pending exact draft read hides prior controls and a denial does not fetch or retry them', async()=>{
  const wanted='a'.repeat(32), old='b'.repeat(32);
  let reply;
  const pending=new Promise(resolve=>{reply=resolve;});
  const env=setup({realLibrary:true,hash:'#draft/'+old,network:[()=>pending]});
  const panel=new Element(); panel.append(new Element());
  env.elements.set('details',panel);
  vm.runInContext(`state.detail={id:'${old}'};state.selected='${old}'`,env.context);
  const read=vm.runInContext(`loadLibrary('${wanted}')`,env.context);
  assert.equal(vm.runInContext('state.detail',env.context),null);
  assert.ok(descendants(panel).some(e=>/正在读取/.test(e.textContent||'')));
  reply({ok:false,status:403,data:{}});
  await read;
  assert.ok(!button(panel,'重新读取此草稿'));
  assert.deepEqual(env.requests.map(r=>r.url),['/api/automation/drafts']);
  assert.ok(descendants(panel).some(e=>/暂不可查看/.test(e.textContent||'')));
});

test('latest simulated exception opens its evidence but a plain review still only opens history', ()=>{
  for(const [mode,result,error,action,opens] of [
    ['simulation','review','后续校验失败','查看模拟异常证据',true],
    ['simulation','review','  ','查看试跑记录',false],
    ['preview','review','后续校验失败','查看试跑记录',false],
    ['live','review','后续校验失败','查看试跑记录',false],
    ['live','failed','已有正式执行失败','查看失败证据',true],
  ]){
    const env=setup();
    env.context.detail={flow:{steps:[]},trials:[{id:'latest',mode,status:'finished',result,error},
      {id:'prior',mode:'simulation',status:'finished',result:'failed'}]};
    const history=new Element(), latest=new Element(), prior=new Element();
    let shown=0;
    for(const [id,entry] of [['latest',latest],['prior',prior]]) {
      entry.setAttribute('aria-expanded','false');
      entry.addEventListener('click',()=>{assert.equal(id,'latest');shown++;entry.setAttribute('aria-expanded','true');});
      env.elements.set('trial-result-'+id,entry);
    }
    env.elements.set('trial-history',history);
    const panel=vm.runInContext('flowOverview(detail,true)',env.context);
    const link=button(panel,action);
    assert.ok(link);
    link.click();
    link.click();
    assert.ok(history.scrolled && history.focused);
    assert.equal(shown,opens?1:0);
    assert.deepEqual(env.requests,[]);
  }
});

test('verified strict-read published form launches the exact real run and recovers the result using GET only', async()=>{
  const run='a'.repeat(32), id='published-'+ 'b'.repeat(32);
  const env=setup({network:[
    {ok:true,data:{id:run}},
    new TypeError('Network temporarily unavailable'),
    {ok:true,data:{kind:'run',source:id,status:'finished',result:{status:'completed',files:['statement']}}},
  ]});
  env.context.detail={id,mode:'live',direct_readonly:true,flow:{input:'fields',fields:['supplier'],steps:[{action:'read'}]}};
  const section=vm.runInContext("state.tab='apps';trialForm(detail,true)",env.context);
  const form=descendants(section).find(e=>e.tag==='form');
  const mode=descendants(form).find(e=>e.tag==='select');
  // A real select uses its first option as the initial value.
  assert.equal(mode.children[0].value,'live');
  mode.value=mode.children[0].value; mode.listeners.change();
  const confirm=descendants(form).find(e=>e.type==='checkbox');
  assert.equal(confirm.required,false);
  descendants(form).find(e=>e.name==='supplier').value='合成供应商';
  await form.listeners.submit({preventDefault(){}});
  const retry=button(section,'重读本次运行结果');
  assert.ok(retry);
  await retry.click();
  assert.deepEqual(env.requests.map(x=>[x.url,x.options.method || 'GET']),[
    ['/api/automation/apps/'+id+'/runs','POST'],
    ['/api/automation/runs/'+run,'GET'],['/api/automation/runs/'+run,'GET'],
  ]);
  const body=JSON.parse(env.requests[0].options.body);
  assert.equal(body.preview,false);
  assert.equal(body.simulate,false);
  assert.ok(descendants(section).find(e=>e.href==='/api/automation/runs/'+run+'/files/statement'));
});

test('ambiguous published launch blocks blind retry and opens only exact app run history',async()=>{
  const id='published-'+ 'c'.repeat(32);
  const env=setup({network:[
    new TypeError('Network temporarily unavailable'),{ok:true,data:{runs:[]}},
  ]});
  env.context.detail={id,mode:'live',direct_readonly:false,flow:{input:'fields',fields:[],steps:[]}};
  const section=vm.runInContext("state.tab='apps';trialForm(detail,true)",env.context);
  const form=descendants(section).find(e=>e.tag==='form');
  const mode=descendants(form).find(e=>e.tag==='select');
  assert.equal(mode.children[0].value,'preview');
  mode.value='live'; mode.listeners.change();
  const confirm=descendants(form).find(e=>e.type==='checkbox');
  assert.equal(confirm.required,true);
  await form.listeners.submit({preventDefault(){}});
  assert.equal(env.requests.length,0);
  confirm.checked=true;
  await form.listeners.submit({preventDefault(){}});
  assert.equal(button(section,'开始运行').disabled,true);
  await form.listeners.submit({preventDefault(){}});
  await button(section,'核对本应用的运行历史').click();
  assert.deepEqual(env.requests.map(x=>[x.url,x.options.method || 'GET']),[
    ['/api/automation/apps/'+id+'/runs','POST'],
    ['/api/automation/apps/'+id+'/runs','GET'],
  ]);
});
