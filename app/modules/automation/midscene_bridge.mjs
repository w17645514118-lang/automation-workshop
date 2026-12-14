import readline from 'node:readline';
import {createReadStream} from 'node:fs';
import {randomUUID} from 'node:crypto';
import {chromium} from 'playwright';
import {PlaywrightAgent} from '@midscene/web/playwright';

import {chromiumEnvironment} from './chromium_environment.mjs';
import {jialingBrowser} from './jialing_u9.mjs';

class WorkshopError extends Error {}

let modelRequests=0;
let quotaExhausted=false;
const usageRequests=[];
const pendingUsage=new Set();
function usageOnly(value) {
  if(!value || typeof value!=='object') return undefined;
  const finiteKeys=(obj,keys)=>Object.fromEntries(keys.filter(key=>Number.isSafeInteger(obj?.[key])).map(key=>[key,obj[key]]));
  return {...finiteKeys(value,['prompt_tokens','completion_tokens','input_tokens','output_tokens','total_tokens']),
    prompt_tokens_details:finiteKeys(value.prompt_tokens_details||value.input_tokens_details,['cached_tokens']),
    completion_tokens_details:finiteKeys(value.completion_tokens_details||value.output_tokens_details,['reasoning_tokens'])};
}
async function readUsage(response, event) {
  const copy=response.clone();
  if(!copy.headers.get('content-type')?.includes('text/event-stream')){
    const body=await copy.json();
    event.usage=usageOnly(body?.usage);
    return;
  }
  const reader=copy.body.getReader(), decoder=new TextDecoder();
  let buffer='';
  for(;;){
    const {value,done}=await reader.read();
    if(done) break;
    buffer+=decoder.decode(value,{stream:true});
    const lines=buffer.split('\n');
    buffer=lines.pop();
    if(buffer.length>262144) buffer='';
    for(const line of lines){
      if(!line.startsWith('data:') || !line.includes('"usage"')) continue;
      try {const frame=JSON.parse(line.slice(5)); if(frame.usage) event.usage=usageOnly(frame.usage);} catch {}
    }
  }
}
const maxRequests=Number(process.env.AUTOMATION_MODEL_REQUEST_LIMIT || '40');
if(!Number.isSafeInteger(maxRequests) || maxRequests<1) throw new WorkshopError('Invalid model request limit');
let requestLimit=maxRequests;
const companyBase=process.env.COMPANY_MODEL_BASE_URL;
if(companyBase){
  const modelOrigin=new URL(companyBase).origin;
  const originalFetch=globalThis.fetch.bind(globalThis);
  globalThis.fetch=async(input,options)=>{
    const requestUrl=input instanceof Request ? input.url : String(input);
    if(new URL(requestUrl).origin!==modelOrigin) return originalFetch(input,options);
    if(quotaExhausted || modelRequests>=requestLimit) throw new WorkshopError('模型请求额度已用完');
    modelRequests++;
    const event={id:'browser:'+randomUUID().replaceAll('-',''),model:process.env.COMPANY_MODEL_NAME};
    usageRequests.push(event);
    const result=await originalFetch(input,options);
    if(result.status===429) quotaExhausted=true;
    if(result.ok){
      const measurement=readUsage(result,event).catch(()=>{}).finally(()=>pendingUsage.delete(measurement));
      pendingUsage.add(measurement);
    }
    return result;
  };
}

const send=output=>process.stdout.write(JSON.stringify({...output,modelRequests,usageRequests})+'\n');
const errors=message=>send({ok:false,error:message});
async function clickByExactLabel(page,target){
  const labels=[...target.matchAll(/(?:【([^】]{1,60})】|“([^”]{1,60})”)/g)];
  if(labels.length!==1) return false;
  const label=labels[0][1]||labels[0][2];
  const candidates=[];
  for(const frame of page.frames()){
    const controls=frame.locator('a,button,input[type=button],input[type=submit],[role=button],[role=tab],[role=menuitem]');
    for(const control of await controls.all()){
      const match=await control.evaluate((node,name)=>
        [node.getAttribute('aria-label'),node.value,node.textContent].some(v=>v?.trim()===name),label
      ).catch(()=>false);
      if(match && await control.isVisible() && await control.isEnabled()) candidates.push(control);
      if(candidates.length>1) return false;
    }
  }
  if(candidates.length!==1) return false;
  await candidates[0].click({timeout:2500});
  return true;
}

async function currentControls(page, focused){
  const candidates=[];
  for(const frame of page.frames()){
    if(focused && frame===page.mainFrame()) continue;
    const items=await frame.locator('[id]:visible').evaluateAll(nodes=>nodes.flatMap(node=>{
      const tag=node.tagName.toLowerCase(), role=node.getAttribute('role')||'';
      if(!['input','button','select','textarea','a'].includes(tag) && !['button','dialog','menuitem'].includes(role)) return [];
      if(node.type==='password'||node.type==='hidden') return [];
      const label=(node.getAttribute('aria-label')||node.getAttribute('title')||node.textContent||'').trim().slice(0,70);
      return [{id:node.id,tag,role,type:node.type||'',label,
        caption: ['button','submit','reset'].includes(node.type) ? node.value : undefined}];
    }));
    candidates.push(...items.map(item=>({...item,frame:new URL(frame.url()).pathname})));
  }
  return candidates.slice(-180);
}

async function hitTarget(locator){
  return locator.evaluate(node=>{
    const rect=node.getBoundingClientRect();
    const hit=node.ownerDocument.elementFromPoint(rect.x+rect.width/2,rect.y+rect.height/2);
    return !!hit && (hit===node || node.contains(hit));
  }).catch(()=>false);
}

async function foregroundFrame(frame){
  while(frame.parentFrame()){
    const owner=await frame.frameElement();
    if(!await hitTarget(owner)) return false;
    frame=frame.parentFrame();
  }
  return true;
}

async function boundControl(page,id){
  if(!id||id.length>180) throw new WorkshopError('控件定位格式无效');
  const selector='[id='+JSON.stringify(id)+']:visible';
  const until=Date.now()+8000;
  while(Date.now()<until){
    const matches=[];
    for(const frame of page.frames()){
      for(const locator of await frame.locator(selector).all()) matches.push({frame,locator});
    }
    if(matches.length===1) return matches[0].locator;
    if(matches.length>1){
      const front=[];
      for(const {frame,locator} of matches){
        if(await hitTarget(locator) && await foregroundFrame(frame)) front.push(locator);
      }
      if(front.length===1) return front[0];
      if(front.length>1) throw new WorkshopError('多个前景控件匹配同一定位');
    }
    await page.waitForTimeout(200);
  }
  throw new WorkshopError('已绑定控件未出现');
}

async function boundAction(page,target,request){
  if(request.operation==='read_receipt_before'){
    if(!target || target.length>180) throw new WorkshopError('控件定位格式无效');
    const matches=[];
    const selector='[id='+JSON.stringify(target)+']';
    for(const frame of page.frames()) matches.push(...await frame.locator(selector).all());
    if(matches.length>1) throw new WorkshopError('目标回执区域不唯一');
    if(!matches.length) return null;
    return (await matches[0].evaluate(node=>node.value??node.textContent)).trim();
  }
  const locator=await boundControl(page,target);
  switch(request.operation){
    case 'assert': {
      if(request.value==null) return true;
      const deadline=Date.now()+12000;
      while(Date.now()<deadline){
        const current=await locator.inputValue({timeout:1200}).catch(()=>null);
        if(current?.trim()===String(request.value)) return true;
        await page.waitForTimeout(250);
      }
      throw new WorkshopError('控件当前值与预期不符');
    }
    case 'read': return (await locator.evaluate(node=>node.value??node.textContent)).trim();
    case 'fill':
      await locator.fill(String(request.value));
      if(await locator.inputValue()!==String(request.value)) throw new WorkshopError('控件填值后回读不一致');
      return true;
    case 'click':
    case 'write': await locator.click({timeout:8000}); return true;
    default: throw new WorkshopError('不支持的绑定操作');
  }
}

async function readRows(page,config){
  const matches=[];
  for(const frame of page.frames()){
    const tables=await frame.locator('table:visible').all();
    for(const table of tables){
      const data=await table.evaluate((element,config)=>{
        if(config.tableId && element.id!==config.tableId) return null;
        const normalize=s=>(s??'').normalize('NFKC').replace(/[_\-\s]/g,'').toLowerCase();
        const wanted=config.headers.map(normalize);
        const ownRows=[...element.rows].filter(row=>row.closest('table')===element);
        const index=ownRows.findIndex(row=>{
          const headings=[...row.cells].map(x=>normalize(x.innerText));
          return wanted.every(name=>headings.filter(x=>x===name).length===1);
        });
        if(index<0) return null;
        const headings=[...ownRows[index].cells].map(x=>normalize(x.innerText));
        const columns=wanted.map(name=>headings.indexOf(name));
        const rows=ownRows.slice(index+1).filter(row=>row.getClientRects().length &&
          columns.every(i=>row.cells[i]));
        const data=rows.map(row=>Object.fromEntries(config.headers.map((name,i)=>
            [name,row.cells[columns[i]].innerText.trim()])));
        const marker=[...element.ownerDocument.querySelectorAll('[aria-current="page"],.paginate_button.current,.pagination .active')]
          .map(node=>node.innerText.trim()).join('|');
        const signature=JSON.stringify([marker,rows.map(row=>row.innerText)]);
        return {data,signature};
      },config);
      if(data!==null) matches.push({table,frame,...data});
    }
  }
  if(matches.length!==1) throw new WorkshopError('网页表格无法唯一匹配指定表头');
  return matches[0];
}

async function nextPage(current,label){
  const controls=current.frame.locator('a,button,input,[role=button],[role=link]');
  const matches=[];
  for(const control of await controls.all()){
    if(await control.isVisible() && await control.evaluate((node,label)=>
      [node.innerText,node.value,node.getAttribute('aria-label')].some(value=>value?.trim()===label),label)) matches.push(control);
  }
  if(matches.length!==1) throw new WorkshopError('分页控件无法唯一匹配');
  return matches[0];
}

async function paginatedTable(page,config){
  let current=await readRows(page,config);
  let rows=[];
  for(let n=0;n<config.maxPages;n++){
    rows.push(...current.data);
    if(rows.length>10000) throw new WorkshopError('表格记录数超过上限');
    if(!config.nextLabel) return rows;
    const next=config.nextControlId ? await boundControl(page,config.nextControlId) : await nextPage(current,config.nextLabel);
    if(config.nextControlId && await next.elementHandle().then(handle=>handle.ownerFrame())!==current.frame)
      throw new WorkshopError('分页按钮与表格不在同一窗口');
    if(!await next.isEnabled() || await next.evaluate(node=>node.closest('[disabled],[aria-disabled="true"],.disabled')!==null)) return rows;
    if(n+1===config.maxPages) throw new WorkshopError('分页达到上限，尚未读完全部记录');
    const previous=current.signature;
    await next.click({timeout:8000});
    const deadline=Date.now()+9000;
    do {
      await page.waitForTimeout(250);
      current=await readRows(page,config);
      if(current.signature!==previous && current.data.length) break;
    } while(Date.now()<deadline);
    if(current.signature===previous || !current.data.length) throw new WorkshopError('分页结果未变更或无法确认');
  }
  return rows;
}

let browser;
try {
  const lines=readline.createInterface({input:process.stdin,crlfDelay:Infinity});
  let page, agent, origin, jialing;
  for await(const line of lines) {
    const request=JSON.parse(line);
    requestLimit=Number.isSafeInteger(request.modelLimit) ? Math.min(maxRequests, request.modelLimit) : maxRequests;
    try {
      let {action,target,value}=request;
      if(action==='usage_snapshot') {
        let timer;
        await Promise.race([Promise.allSettled([...pendingUsage]), new Promise(resolve=>{timer=setTimeout(resolve,500)})]);
        clearTimeout(timer);
        send({ok:true,value:null});
        continue;
      }
      if(action==='open') {
        const url=process.env.TARGET_URL;
        if(!url) throw new WorkshopError('缺少目标系统地址');
        origin=new URL(url).origin;
        browser=await chromium.launch({channel:process.env.AUTOMATION_BROWSER_CHANNEL || 'chrome',headless:process.env.HEADLESS!=='false',env:chromiumEnvironment(process.env)});
        const readyControl=process.env.TARGET_READY_CONTROL;
        let loginSubmit, loginPending=Boolean(readyControl);
        const probe=process.env.TARGET_PROBE_ONLY==='true';
        page=await browser.newPage({acceptDownloads:true,
          ...(readyControl ? {serviceWorkers:'block'} : {})});
        page.setDefaultTimeout(15000);
        if(readyControl){
          const context=page.context();
          await context.routeWebSocket(/.*/, socket=>socket.close());
          await context.route('**/*',async route=>{
            const request=route.request(), address=new URL(request.url());
            if(address.origin!==origin) return route.abort();
            if((loginPending || probe) && !['GET','HEAD'].includes(request.method())){
              if(request.method()!=='POST' || address.href!==loginSubmit) return route.abort();
              loginSubmit=undefined;
            }
            try{
              const response=await route.fetch({maxRedirects:0,timeout:15000});
              const location=response.headers().location;
              if(location && new URL(location,address).origin!==origin) return route.abort();
              await route.fulfill({response});
            }catch { await route.abort().catch(()=>{}); }
          });
        }else{
          await page.route('**/*',route=>{
            if((route.request().isNavigationRequest() || process.env.TARGET_DETERMINISTIC_UI==='true')
                && new URL(route.request().url()).origin!==origin) return route.abort();
            return route.continue();
          });
        }
        await page.goto(url,{waitUntil:'domcontentloaded',timeout:20000});
        if(process.env.TARGET_ORG){
          if(!process.env.TARGET_ORG_SELECTOR) throw new WorkshopError('缺少组织下拉框定位');
          await page.locator(process.env.TARGET_ORG_SELECTOR).selectOption({label:process.env.TARGET_ORG});
        }
        if(process.env.TARGET_USER) {
          const password=page.locator(process.env.TARGET_PASSWORD_SELECTOR || '#password');
          await page.locator(process.env.TARGET_USER_SELECTOR || '#userName').fill(process.env.TARGET_USER);
          await password.fill(process.env.TARGET_PASSWORD || '');
          await password.press('Tab');
          if(await page.locator('#code').isVisible()) throw new WorkshopError('U9 登录需要人工输入验证码');
          const login=page.locator(process.env.TARGET_LOGIN_SELECTOR || '#loginBtn');
          if(readyControl){
            const submit=process.env.TARGET_LOGIN_SUBMIT_URL || await login.evaluate(node=>node.form?.action);
            if(!submit || new URL(submit,url).origin!==origin) throw new WorkshopError('请配置站点内的登录提交地址');
            loginSubmit=new URL(submit,url).href;
          }
          await login.click();
          await password.waitFor({state:'hidden',timeout:18000}).catch(()=>{throw new WorkshopError('U9 登录未完成，请核对账号、组织或验证码');});
        }
        if(readyControl) await boundControl(page,readyControl);
        loginPending=false;
        if(process.env.TARGET_JIALING_FLOW==='true') jialing=jialingBrowser(page,origin,process.env);
        send({ok:true,value:{title:await page.title()}});
        continue;
      }
      if(!page || new URL(page.url()).origin!==origin) throw new WorkshopError('目标页面尚未打开或离开了目标系统');
      if(action==='jialing') {
        if(!jialing) throw new WorkshopError('佳尔灵实机目标未配置');
        try {
          send({ok:true,value:await jialing(target,value)});
        } catch (error) {
          throw new WorkshopError(error.name==='TimeoutError' ? '等待 U9 控件或回执超时' : error.message);
        }
        continue;
      }
      if(action==='select_option' || action==='row_action') {
        const candidates=[];
        const normal=text=>(text??'').normalize('NFKC').replace(/\s+/g,'').replace(/^(\d+)行$/,'$1');
        for(const frame of page.frames()){
          if(action==='select_option'){
            for(const control of await frame.locator('select:visible').all()){
              const options=await control.evaluate(select=>[...select.options].map(o=>({label:o.label,value:o.value})));
              const desired=options.find(o=>[o.label,o.value].some(text=>normal(text)===normal(value.value)));
              if(desired) candidates.push({control,option:desired.value});
            }
          }else{
            for(const row of await frame.locator('tr:visible').all()){
              if(!await row.evaluate((row,name)=>[...row.cells].some(c=>c.innerText.trim()===name),value.value)) continue;
              for(const control of await row.locator('a:visible,button:visible,input:visible,[role=button]:visible').all()){
                if(await control.evaluate((node,label)=>
                  [node.textContent,node.value,node.getAttribute('title')].some(t=>t?.trim()===label),value.label)) candidates.push({control});
              }
            }
          }
        }
        if(action==='select_option' && candidates.length===0 && value.control_id){
          const dropdown=await boundControl(page,value.control_id);
          await dropdown.click({timeout:8000});
          const text=value.value.trim().replace(/[|｜]/g,' | ').split(/\s+/).filter(Boolean).map(p=>p.replace(/[.*+?^$${}()|[\]\\]/g,'\\$&')).join('\\s*');
          const options=[];
          for(const frame of page.frames()){
            for(const item of await frame.getByText(new RegExp('^\\s*'+text+'\\s*$')).all()){
              if(await item.isVisible()) options.push(item);
            }
          }
          if(options.length!==1) throw new WorkshopError('控件未找到唯一的自定义下拉选项');
          await options[0].click({timeout:8000});
          send({ok:true,value:true});
          continue;
        }
        if(candidates.length!==1) throw new WorkshopError('控件无法唯一匹配行内按钮或下拉选项');
        if(action==='select_option') {
          await candidates[0].control.selectOption(candidates[0].option);
        } else {
          const popupPromise=page.waitForEvent('popup',{timeout:4500}).catch(error=>{
            if(error.name==='TimeoutError') return null;
            throw error;
          });
          await candidates[0].control.click({timeout:8000});
          const popup=await popupPromise;
          if(popup){
            let popupOrigin=null;
            const until=Date.now()+12000;
            while(Date.now()<until){
              try {
                const opened=new URL(popup.url());
                if(['http:','https:'].includes(opened.protocol)){popupOrigin=opened.origin;break;}
              }catch{}
              await popup.waitForTimeout(200);
            }
            if(!popupOrigin) throw new WorkshopError('目标页面的新窗口尚未加载');
            await popup.waitForLoadState('domcontentloaded',{timeout:15000});
            if(popupOrigin!==origin) {
              await popup.close();
              throw new WorkshopError('目标页面跳转到了其他站点');
            }
            page=popup;
            page.setDefaultTimeout(15000);
            agent=undefined;
          }
        }
        send({ok:true,value:true});
        continue;
      }
      if(action==='web_table') {
        send({ok:true,value:await paginatedTable(page,value)});
        continue;
      }
      if(action==='inspect') {
        send({ok:true,value:await currentControls(page,value==='child')});
        continue;
      }
      if(action==='bound') {
        try {
          send({ok:true,value:await boundAction(page,target,value)});
          continue;
        } catch(error) {
          if(value.strict || value.operation!=='click' || !value.description || error.message!=='多个前景控件匹配同一定位') throw error;
          target=value.description+'。按截图所示，操作前景窗口下方的对应按钮。';
          action='visual_click';
        }
      }
      if(action==='observe_text') {
        const matches=[];
        for(const frame of page.frames()){
          for(const item of await frame.getByText(target,{exact:true}).all()){
            if(!await item.isVisible()) continue;
            matches.push(await item.evaluate(node=>{
              const chain=[];
              for(let n=node;n&&chain.length<5;n=n.parentElement){
                const s=getComputedStyle(n);
                chain.push({tag:n.tagName,role:n.getAttribute('role'),className:String(n.className||''),
                  disabled:n.disabled===true,ariaDisabled:n.getAttribute('aria-disabled'),
                  color:s.color,cursor:s.cursor,pointerEvents:s.pointerEvents});
              }
              return chain;
            }));
          }
        }
        send({ok:true,value:matches});
        continue;
      }
      if(action==='match_text') {
        const deadline=Date.now()+8000;
        let found=null;
        while(Date.now()<deadline){
          const matches=[];
          for(const frame of page.frames()){
            for(const item of await frame.getByText(target,{exact:true}).all()){
              if(await item.isVisible()) matches.push(item);
            }
          }
          if(matches.length===1){found=matches[0];break;}
          if(matches.length>1) throw new WorkshopError('页面存在多条精确匹配文本');
          await page.waitForTimeout(250);
        }
        if(!found) throw new WorkshopError('页面未显示唯一精确匹配文本');
        if(value==='click') await found.click({timeout:8000});
        send({ok:true,value:true});
        continue;
      }
      if(action==='screenshot') {
        send({ok:true,value:'data:image/jpeg;base64,'+(await page.screenshot({type:'jpeg',quality:55})).toString('base64')});
        continue;
      }
      if(!agent) {
        const base=process.env.COMPANY_MODEL_BASE_URL?.replace(/\/+$/,'').replace(/\/chat\/completions$/,'');
        const key=process.env.COMPANY_MODEL_API_KEY;
        const name=process.env.COMPANY_MODEL_NAME;
        if(!base||!key||!name) throw new WorkshopError('请配置公司多模态模型');
        agent=new PlaywrightAgent(page,{generateReport:false,modelConfig:{
          MIDSCENE_MODEL_BASE_URL:base,MIDSCENE_MODEL_API_KEY:key,MIDSCENE_MODEL_NAME:name,
          MIDSCENE_MODEL_FAMILY:process.env.COMPANY_MODEL_FAMILY,
          MIDSCENE_MODEL_RETRY_COUNT:0,
          ...(process.env.COMPANY_MODEL_USER ? {MIDSCENE_MODEL_EXTRA_BODY_JSON:JSON.stringify({user:process.env.COMPANY_MODEL_USER})} : {}),
        }});
      }
      let result=true;
      switch(action) {
        case 'ai_act':
          if(process.env.AUTOMATION_ALLOW_AI_ACT!=='true') throw new WorkshopError('未启用多步规划执行');
          result=await agent.aiAct(target);
          break;
        case 'scroll': await agent.aiScroll(target,{direction:value||'down',scrollType:'once'}); break;
        case 'press':
          if(!['Tab','Escape','ArrowDown','ArrowUp','PageDown','PageUp','Home','End'].includes(value)) throw new WorkshopError('不支持的按键');
          await agent.aiKeyboardPress(target,{keyName:value});
          break;

        case 'click': if(!(await clickByExactLabel(page,target))) await agent.aiTap(target); break;
        case 'visual_click': case 'write': await agent.aiTap(target); break;
        case 'fill': await agent.aiInput(target,{value:String(value)}); break;
        case 'download': {
          const [download]=await Promise.all([page.waitForEvent('download',{timeout:45000}),agent.aiTap(target)]);
          const path=await download.path();
          const chunks=[];
          let size=0;
          for await (const chunk of createReadStream(path)) {
            size+=chunk.length;
            if(size>8*1024*1024) throw new WorkshopError('下载文件超过上限');
            chunks.push(chunk);
          }
          result=Buffer.concat(chunks).toString('base64');
          break;
        }
        case 'read': result=(await agent.aiQuery('{value: string} '+target+'。只读页面实际显示值。')).value; break;
        case 'assert': await agent.aiAssert(target); break;
        case 'wait': await agent.aiWaitFor(target); break;
        case 'classify_u9': result=await agent.aiQuery('{approved:boolean,shortage:boolean,slip:string,order:string,reason:string} '+target+'。只读当前单据。只有明确显示已审核时 approved 才为 true。'); break;
        default: throw new WorkshopError('不支持的浏览器动作');
      }
      send({ok:true,value:result});
    } catch (error) {
      const message=error.message;
      errors(quotaExhausted?'公司模型网关返回限额错误':modelRequests>=requestLimit?'本次任务已达到模型请求上限':error instanceof WorkshopError?message:'浏览器动作失败，请核对目标页面或模型配置');
    }
  }
} finally {
  await browser?.close();
}
