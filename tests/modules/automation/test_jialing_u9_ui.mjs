import assert from 'node:assert/strict';
import {createServer} from 'node:http';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {jialingBrowser} from '../../../app/modules/automation/jialing_u9.mjs';

const load = createRequire(new URL('../../../app/modules/automation/package.json', import.meta.url));
const order = 'MO-0000000120';
const slip = 'LL-TEST-120';

const workbench = `<!doctype html><meta charset="utf-8">
<nav id="quickMenuUl"><button onclick="orderPanel.hidden=false">生产订单</button></nav>
<section id="orderPanel" hidden>
  <input id="u_M_p0_DocNo922_textbox" readonly><input id="u_M_p0_DocState0_textbox" value="开工" readonly>
  <button id="u_M_p0_BtnFind" onclick="openPicker('order')">查找</button>
  <button id="u_M_p0_DDBtnQuery_button" onclick="document.body.dataset.wrongControl='trace'">追溯查询</button>
  <button id="u_M_p0_DDBtnActivity_button" onclick="nonset.hidden=false">后续处理</button>
  <button id="nonset" hidden onclick="issue.hidden=false;notice.textContent='批量发料生成领料单:${slip}'">非成套领料</button>
</section>
<section id="issue" hidden>
  <input id="u_S_p0_MO288_textbox" value="${order}" readonly>
  <input id="u_S_p0_DocNo0_textbox" value="${slip}" readonly>
  <input id="u_S_p0_DocState0_textbox" value="开立" readonly>
  <input id="u_S_p0_HandlePerson0_textbox" readonly>
  <button id="u_S_p0_HandlePerson0_button" onclick="openPicker('person')">发料人</button>
  <p>共计：2 条</p>
  <div id="u_S_p0_DataGrid1_MainBody"><table>
    <tr><th>行号 *</th><th>品名 *</th><th>应发数量 *</th><th>实发数量</th><th>库存可用量</th><th>查询库存时间</th></tr>
    <tr><td>10</td><td>测试部件甲</td><td>5.00</td><td>5.00</td><td class="qty">0.00</td><td class="clock"></td></tr>
    <tr><td>20</td><td>测试部件乙</td><td>10.00</td><td>10.00</td><td class="qty">0.00</td><td class="clock"></td></tr>
  </table></div>
  <button id="u_S_p0_BtnSave" onclick="setStatus('开立','数据记录已保存成功！')">保存</button>
  <button id="u_S_p0_BtnSubmit" onclick="setStatus('核准中','当前数据记录提交操作成功！')">提交</button>
  <button id="u_S_p0_BtnApprove" onclick="location.search ? showWarning() : setStatus('关闭','当前数据记录通过审核！')">审核</button>
  <span id="stockWarning" hidden>!</span>
</section>
<p id="notice" role="status"></p>
<section id="picker" hidden>
  <input id="u_S_S1_DocNo_textbox">
  <input id="u_S_S1_MatchTypeRadioBoxList_3" type="radio">
  <button id="u_S_S1_FindButton_button" onclick="findResult()">查找</button>
  <div id="u_S_S1_DataGrid_MainBody"><table><tbody id="records"></tbody></table></div>
  <p id="found"></p>
  <span id="u_S_S1_ConfirmButton"><input type="submit" id="u_S_S1_ConfirmButton" value="确定" onclick="take()"></span>
</section>
<script>
let mode, selected;
function openPicker(kind) {
  mode=kind;
  selected=false;
  records.textContent='';
  found.textContent='';
  picker.hidden=false;
  if (kind==='person') addRow(['9000000001','仓库测试员']);
}
function addRow(values) {
  const row=records.insertRow();
  for (const value of values) row.insertCell().textContent=value;
  row.onclick=()=>{selected=true};
  found.textContent='共计：1 条';
}
function findResult() {
  if (document.getElementById('u_S_S1_DocNo_textbox').value==='${order}' &&
      document.getElementById('u_S_S1_MatchTypeRadioBoxList_3').checked) addRow(['${order}']);
}
function take() {
  if (!selected) return;
  if (mode==='order') document.getElementById('u_M_p0_DocNo922_textbox').value='${order}';
  if (mode==='person') document.getElementById('u_S_p0_HandlePerson0_textbox').value='9000000001';
  picker.hidden=true;
}
function setStatus(state, message) {
  document.getElementById('u_S_p0_DocState0_textbox').value=state;
  notice.textContent=message;
}
function showWarning() {
  setStatus('核准中','');
  stockWarning.title='超过当前库存可用数量';
  stockWarning.hidden=false;
}
</script>`;

test('Chrome can run all production-issue controls and verify each separate receipt',
  {skip: process.env.TEST_JIALING_BROWSER !== '1'}, async () => {
    const server = createServer((request, response) => {
      response.setHeader('Content-Type','text/html; charset=utf-8');
      response.end(workbench);
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const origin = 'http://127.0.0.1:' + server.address().port;
    const {chromium} = load('playwright');
    const browser = await chromium.launch({channel:'chrome', headless:true});
    try {
      const page = await browser.newPage();
      await page.route('**/*', route => route.request().url().startsWith(origin + '/') ? route.continue() : route.abort());
      const environment = {
        TARGET_ISSUER:'仓库测试员', TARGET_ISSUER_CODE:'9000000001', TARGET_ALLOW_WRITES:'true',
      };
      const context={order,slip};
      for(const shortage of [false,true]){
        await page.goto(origin+(shortage?'/?shortage':'/'));
        const run = jialingBrowser(page, origin, environment);
        assert.deepEqual(await run('order', {order}), {order,state:'开工'});
        assert.deepEqual(await run('prepare',{order}), {order,ready:true});
        assert.equal(await page.locator('#issue').isVisible(),false);
        assert.equal(await page.locator('body').getAttribute('data-wrong-control'),null);
        assert.equal((await run('generate',{order})).slip, slip);
        assert.deepEqual((await run('quantities',context)).rows, [
          {line:10,expected:5,actual:5},{line:20,expected:10,actual:10},
        ]);
        assert.equal((await run('issuer',context)).issuer, '仓库测试员');
        assert.equal((await run('save',context)).receipt, '数据记录已保存成功！');
        assert.equal((await run('submit',context)).state, '核准中');
        const result=await run('approve',context);
        if(shortage){
          assert.equal(result.shortage,true);
          assert.equal(result.state,'核准中');
        }else assert.deepEqual(result,{
          order,slip,state:'关闭',receipt:'当前数据记录通过审核！',issuer:'仓库测试员',
        });
      }
    } finally {
      await browser.close();
      await new Promise(resolve => server.close(resolve));
    }
  });
