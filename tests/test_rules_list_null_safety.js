// 自动化规则列表页空值容错回归：
// 对应截图报错 TypeError: Cannot read properties of null (reading 'map')
// 接口返回 null / {} / {rules:null} / 坏条目时，loadRules 不能崩页。
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const root = path.resolve(__dirname, '..');
const core = fs.readFileSync(path.join(root, 'autoloop/static/js/core.js'), 'utf8');
const dashboard = fs.readFileSync(path.join(root, 'autoloop/static/js/dashboard.js'), 'utf8');

async function runLoadRules(payload, filterTrig) {
  const boxes = {
    rulesBox: { innerHTML: '' },
    ruleFilterCount: { textContent: '' },
    ruleTrigFilter: { value: filterTrig || '' },
    ruleNameFilter: { value: '' },
  };
  const sandbox = {
    console, setTimeout, clearTimeout,
    setInterval: () => 0, clearInterval: () => {},
    Date, Math, Number, String, Array, Object, JSON, RegExp, Error,
    fetch: async () => ({ ok: true, status: 200, json: async () => payload }),
    document: {
      getElementById: id => boxes[id] || null,
      addEventListener: () => {},
      querySelectorAll: () => [],
    },
    window: { addEventListener: () => {} },
    toast: () => {},
    ruleCache: {},
    RULE_ORDER: [],
  };
  vm.createContext(sandbox);
  vm.runInContext(core, sandbox);
  vm.runInContext(dashboard, sandbox);
  await sandbox.loadRules();
  return { boxes, sandbox };
}

(async () => {
  const emptyPayloads = [null, undefined, {}, { rules: null },
                         { rules: 'oops' }, { rules: {} }];
  for (const payload of emptyPayloads) {
    const { boxes, sandbox } = await runLoadRules(payload);
    assert.ok(!/加载失败/.test(boxes.rulesBox.innerHTML),
      '空值不该显示加载失败：' + JSON.stringify(payload) + ' -> ' + boxes.rulesBox.innerHTML);
    assert.ok(/还没有自动化任务/.test(boxes.rulesBox.innerHTML),
      '应显示空态：' + JSON.stringify(payload));
    assert.strictEqual(boxes.ruleFilterCount.textContent, '');
    await sandbox.loadRulesCache();
  }

  const mixed = { rules: [null, 42,
    { name: '周报提醒', when: { cron: '0 18 * * 5' }, enabled: true, prompt: '写周报' },
    { name: '坏触发', when: null, enabled: true, prompt: 'x' },
  ] };
  for (const trig of ['', 'cron', 'manual', 'webhook']) {
    const { boxes, sandbox } = await runLoadRules(mixed, trig);
    assert.ok(!/加载失败/.test(boxes.rulesBox.innerHTML),
      '坏条目不该让页面报错：' + boxes.rulesBox.innerHTML);
    if (!trig) {
      assert.ok(boxes.rulesBox.innerHTML.includes('周报提醒'));
      assert.ok(boxes.rulesBox.innerHTML.includes('坏触发'));
      assert.strictEqual(boxes.ruleFilterCount.textContent, '共 2 条');
    } else if (trig === 'cron') {
      assert.ok(boxes.rulesBox.innerHTML.includes('周报提醒'));
      assert.ok(!boxes.rulesBox.innerHTML.includes('坏触发'));
      assert.strictEqual(boxes.ruleFilterCount.textContent, '显示 1 / 2 条');
    } else {
      assert.ok(/没有匹配的规则/.test(boxes.rulesBox.innerHTML),
        '不该匹配到规则：' + boxes.rulesBox.innerHTML);
    }
    await sandbox.loadRulesCache();
  }

  console.log('rules list null-safety JS checks passed');
})().catch(e => { console.error(e); process.exit(1); });
