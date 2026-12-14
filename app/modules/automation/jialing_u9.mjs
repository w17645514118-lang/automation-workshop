// The commissioned U9 UI uses its normal menus and form controls throughout.
const deadlineMs = 12_000;
const finder = {
  order: '#u_S_S1_DocNo_textbox',
  exact: '#u_S_S1_MatchTypeRadioBoxList_3',
  run: '#u_S_S1_FindButton_button',
  result: '#u_S_S1_DataGrid_MainBody',
  confirm: '#u_S_S1_ConfirmButton',
};
const id = suffix => '[id$="_' + suffix + '"]';
const tidy = value => (value || '').trim();
const doneStates = new Set(['关闭', '已审核', '已核准', '核准']);

export function jialingBrowser(page, origin, environment) {
  let orderFrame, issueFrame, issuePrefix;
  const issueId = field => '#' + issuePrefix + '_' + field;
  const frames = () => page.frames().filter(frame => {
    try { return new URL(frame.url()).origin === origin; } catch { return false; }
  });

  async function until(probe, message) {
    const deadline = Date.now() + deadlineMs;
    do {
      const result = await probe();
      if (result) return result;
      await new Promise(resolve => setTimeout(resolve, 60));
    } while (Date.now() < deadline);
    throw new Error(message);
  }

  async function locate(frame, selector, message) {
    const controls = frame.locator(selector).filter({visible:true});
    return until(async () => {
      const count = await controls.count();
      if (count > 1) throw new Error(message + '：控件不唯一');
      return count === 1 ? controls : null;
    }, message);
  }

  async function findFrame(selector, message, candidates = frames) {
    return until(async () => {
      const hits = [];
      for (const frame of candidates()) {
        if (await frame.locator(selector).filter({visible:true}).count()) hits.push(frame);
      }
      if (hits.length > 1) throw new Error(message + '：窗口不唯一');
      return hits[0];
    }, message);
  }

  async function text(frame, label, container = frame) {
    const control = container.getByText(label, {exact:true}).filter({visible:true});
    return until(async () => {
      const count = await control.count();
      if (count > 1) throw new Error('U9 控件不唯一：' + label);
      return count === 1 ? control : null;
    }, '无法定位 U9 控件：' + label);
  }

  async function click(frame, selector, message) {
    await (await locate(frame, selector + ':is(button,input,a,[role=button])', message)).click();
  }

  async function value(frame, selector, message) {
    return tidy(await (await locate(frame, selector, message)).inputValue());
  }

  async function waitValue(frame, selector, expected, message) {
    const control = await locate(frame, selector, message);
    await until(async () => tidy(await control.inputValue()) === expected, message);
  }

  async function visibleMessage(needles) {
    for (const frame of frames()) {
      for (const needle of needles) {
        const match = frame.getByText(needle, {exact:false}).filter({visible:true});
        if (await match.count()) return tidy(await match.first().innerText());
      }
    }
    return null;
  }

  async function lookup(frame, exactNumber) {
    await click(frame, id('BtnFind'), '找不到查找按钮');
    const popup = await findFrame(finder.order, '找不到查找窗口');
    const box = await locate(popup, finder.order, '找不到单号输入框');
    await box.fill(exactNumber);
    await click(popup, finder.exact, '找不到精确匹配选项');
    await click(popup, finder.run, '找不到查找执行按钮');
    const result = await locate(popup, finder.result, '找不到查询结果表');
    const match = await text(popup, exactNumber, result);
    const count = popup.getByText(/共计[：:]\s*1\s*条/).filter({visible:true});
    await until(async () => (await count.count()) > 0, 'U9 未返回唯一的精确匹配');
    await match.click();
    await click(popup, finder.confirm, '找不到查询结果确定按钮');
  }

  async function openOrder(order) {
    await (await text(page, '生产订单', page.locator('#quickMenuUl'))).click();
    orderFrame = await findFrame('#u_M_p0_DocNo922_textbox', '找不到生产订单页');
    await lookup(orderFrame, order);
    await waitValue(orderFrame, '#u_M_p0_DocNo922_textbox', order, '详情中的生产订单与这次查询不一致');
    return {order, state:await value(orderFrame, id('DocState0_textbox'), '无法查到生产订单状态')};
  }

  async function snapshot(receipt = '') {
    const read = (control, label) => value(issueFrame, issueId(control), '读不到领料单' + label);
    const [order, slip, state, person] = await Promise.all([
      read('MO288_textbox', '生产订单'), read('DocNo0_textbox', '单号'),
      read('DocState0_textbox', '状态'), read('HandlePerson0_textbox', '发料人'),
    ]);
    return {order, slip, state, receipt, issuer:person === environment.TARGET_ISSUER_CODE ? environment.TARGET_ISSUER : person};
  }

  async function assertSlip(context, allowed) {
    const current = await snapshot();
    if (current.order !== context.order || current.slip !== context.slip || (allowed && !allowed.has(current.state))) {
      throw new Error('当前生产订单、领料单号或单据状态已改变');
    }
    return current;
  }

  async function issueMenuItem(order) {
    await waitValue(orderFrame, '#u_M_p0_DocNo922_textbox', order, '生成前生产订单已变化');
    await waitValue(orderFrame, id('DocState0_textbox'), '开工', '生成前生产订单不处于开工状态');
    const menuItem = await text(orderFrame, '非成套领料');
    if (!(await menuItem.isEnabled())) throw new Error('非成套领料当前不可用');
    return menuItem;
  }

  async function prepare(order) {
    await waitValue(orderFrame, '#u_M_p0_DocNo922_textbox', order, '后续处理前生产订单已变化');
    await click(orderFrame, id('DDBtnActivity_button'), '找不到后续处理按钮');
    await issueMenuItem(order);
    return {order, ready:true};
  }

  async function generate(context) {
    await (await issueMenuItem(context.order)).click();
    issuePrefix = 'u_S_p0';
    issueFrame = await findFrame('#u_S_p0_MO288_textbox', '未显示生成后的生产领料单');
    const receipt = await until(() => visibleMessage(['生成领料单']), '未取得 U9 生单回执');
    const current = await snapshot(receipt);
    if (!receipt.includes(current.slip)) throw new Error('生单回执和领料单号不一致');
    return current;
  }

  async function allRows() {
    const finder = issueFrame.getByText(/共计[：:]\s*\d+\s*条/).filter({visible:true});
    const available = await until(async () => (await finder.count()) > 0 && await finder.allTextContents(),
      '未显示领料明细总行数');
    const totals = new Set(available.flatMap(item => [...item.matchAll(/共计[：:]\s*(\d+)\s*条/g)].map(match => Number(match[1]))));
    const [total] = totals;
    if (totals.size !== 1 || !total || total > 100) throw new Error('领料明细总数异常或超过单次核对上限（100 条）');
    if (total > 20) {
      const pager = issueFrame.locator('#txtGotoPage').locator('xpath=ancestor::*[contains(., "条/页")][1]');
      await (await text(issueFrame, total > 50 ? '100' : '50', pager)).click();
    }
    return total;
  }

  async function quantities(context) {
    await assertSlip(context);
    const total = await allRows();
    const grid = await locate(issueFrame, issueId('DataGrid1_MainBody'), '找不到领料明细');
    const table = await grid.evaluate(element => Array.from(element.querySelectorAll('tr'), row =>
      Array.from(row.cells, cell => (cell.innerText || cell.textContent || '').trim())));
    const columns = ['行号', '品名', '应发数量', '实发数量'];
    const positions = row => columns.map(name => row.findIndex(cell => cell.replace(/\s*\*$/, '') === name));
    const headerIndex = table.findIndex(row => positions(row).every(index => index >= 0));
    if (headerIndex < 0) throw new Error('无法识别领料明细中的默认数量列');
    const [line, item, expected, actual] = positions(table[headerIndex]);
    const numeric = input => /^-?[\d,]+(?:\.\d+)?$/.test(input || '') ? Number(input.replaceAll(',', '')) : null;
    const records = table.slice(headerIndex + 1).filter(row => /^\d+$/.test(row[line] || '') && row[item]);
    if (records.length !== total) throw new Error('未从 U9 读取到完整领料明细');
    await assertSlip(context);
    return {order:context.order, slip:context.slip, rows:records.map(row => ({
      line:numeric(row[line]), expected:numeric(row[expected]), actual:numeric(row[actual]),
    }))};
  }

  async function issuer(context) {
    await assertSlip(context, new Set(['开立']));
    const ctl = await locate(issueFrame, issueId('HandlePerson0_textbox'), '无法读取发料人');
    const person = tidy(await ctl.inputValue());
    if (person && person !== environment.TARGET_ISSUER_CODE && person !== environment.TARGET_ISSUER) {
      throw new Error('原领料单已有其他发料人，请业务人员核对');
    }
    if (!person) {
      await click(issueFrame, issueId('HandlePerson0_button'), '找不到发料人参照按钮');
      const popup = await findFrame(finder.confirm, '找不到发料人选择窗口');
      const grid = await locate(popup, finder.result, '找不到人员列表');
      const exactPerson = grid.getByRole('row').filter({has:popup.getByText(environment.TARGET_ISSUER_CODE, {exact:true})})
        .getByText(environment.TARGET_ISSUER, {exact:true}).filter({visible:true});
      await until(async () => (await exactPerson.count()) === 1, '人员列表找不到唯一匹配的发料人姓名和编码');
      await exactPerson.click();
      await click(popup, finder.confirm, '找不到发料人选择确定按钮');
      await until(async () => [environment.TARGET_ISSUER_CODE, environment.TARGET_ISSUER].includes(tidy(await ctl.inputValue())),
        '未回填指定发料人');
    }
    return assertSlip(context, new Set(['开立']));
  }

  async function finish(context, transition) {
    const [button, before, after, success] = transition;
    const current = await assertSlip(context, new Set([before]));
    if (current.issuer !== environment.TARGET_ISSUER) throw new Error('写入前发料人与 SOP 配置不一致');
    await click(issueFrame, issueId(button), '找不到本阶段的领料单按钮');
    return until(async () => {
      const receipt = await visibleMessage([success]);
      if (receipt) {
        const loaded = await snapshot(receipt);
        if (after.has(loaded.state)) return loaded;
      }
      if (button === 'BtnApprove') {
        const phrases = ['不允许负库存', '超过当前库存可用数量', '库存不足'];
        const warning = await visibleMessage(phrases) || await issueFrame.locator('[title],[aria-label]')
          .filter({visible:true}).evaluateAll((elements, phrases) =>
            elements.flatMap(el => [el.getAttribute('title'), el.getAttribute('aria-label')])
              .find(label => label && phrases.some(phrase => label.includes(phrase))), phrases);
        if (warning) return {...await assertSlip(context, new Set([before])), receipt:warning, shortage:true};
      }
      return null;
    }, 'U9 未取得本阶段的回执及对应状态');
  }

  const actions = {
    order: ({order}) => openOrder(order),
    prepare: ({order}) => prepare(order),
    generate,
    quantities,
    issuer,
    save: context => finish(context, ['BtnSave', '开立', new Set(['开立']), '已保存成功']),
    submit: context => finish(context, ['BtnSubmit', '开立', new Set(['核准中']), '提交操作成功']),
    approve: context => finish(context, ['BtnApprove', '核准中', doneStates, '通过审核']),
  };

  return async (action, context) => {
    if (!Object.hasOwn(actions, action) || !/^MO-\d{10}$/.test(context?.order || '')) throw new Error('无效的佳尔灵浏览器动作');
    if (['generate','issuer','save','submit','approve'].includes(action) && environment.TARGET_ALLOW_WRITES !== 'true') {
      throw new Error('目标未启用佳尔灵写入');
    }
    return actions[action](context);
  };
}
