/** Browser-to-database acceptance on two synthetic incidents. Run after building the UI. */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createRequire } from 'node:module';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const { chromium } = createRequire(new URL('../frontend/package.json', import.meta.url))('playwright');
const child = spawn(root + '.venv/bin/python', ['scripts/memory_ui_fixture.py'], {
  cwd: root, stdio: ['pipe', 'pipe', 'inherit'],
  env: { PATH: process.env.PATH, PYTHONUTF8: '1', HF_HUB_OFFLINE: '1' },
});
const exited = once(child, 'exit');
const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
async function fixture() {
  const result = await lines.next();
  assert(!result.done, 'Disposable server stopped before the incident was ready');
  const { port, id } = JSON.parse(result.value);
  assert(Number.isInteger(port) && port > 0 && port < 65536);
  assert.match(id, /^[a-f0-9-]+$/);
  return { id, origin: 'http://127.0.0.1:' + port };
}

let browser;
try {
  const { id: first, origin } = await fixture();
  const center = async id => {
    const response = await fetch(origin + '/api/runs/' + id + '/memories/center', {
      signal: AbortSignal.timeout(5000),
    });
    assert.equal(response.status, 200);
    return response.json();
  };
  assert.equal((await center(first)).draft, null);
  browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'chromium' });
  const page = await browser.newPage({ viewport: { width: 1440, height: 940 } });
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('response', response => { if (response.status() >= 400) errors.push(response.url()); });
  await page.route('**/*', route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    errors.push('Unexpected external request');
    return route.abort();
  });
  const button = name => page.getByRole('button', { name, exact: typeof name === 'string' });
  const label = name => page.getByLabel(name, { exact: true });
  const visible = text => page.getByText(text, { exact: false }).first().waitFor();
  const approveDraft = async (run, note) => {
    await visible('登记的业务断言通过');
    await page.getByText('尚未记录 · 填写本次核对').click();
    await label('诊断核对').selectOption('confirmed');
    await label('诊断核对依据').fill('缓存指标和业务观测一致');
    await label('业务恢复').selectOption('verified');
    await label('业务核对依据').fill('查询复验通过');
    await page.getByRole('checkbox', { name: /business_ok/ }).check();
    await page.getByRole('checkbox', { name: /cache_hit_ratio/ }).check();
    await button('保存人工核对').click();
    await button('前往记忆中心审核经验').click();
    assert.equal(await label('确认根因').inputValue(), '缓存容量不足');
    const before = await center(run);
    assert.equal(before.draft.revision, 1);
    assert.ok(!before.items.some(item => item.run_id === run));
    await label('审核笔记').fill(note);
    await button('审核并保存经验').click();
    await visible('已保存到本项目的审核经验');
    const after = await center(run);
    assert.equal(after.items.find(item => item.run_id === run)?.note, note);
  };

  await page.goto(origin);
  const note = '缓存命中率下降，结合当前容量和回源队列核查。';
  await approveDraft(first, note);
  child.stdin.write('next\n');
  const { id: second, origin: again } = await fixture();
  assert.equal(again, origin);
  const recalled = await center(second);
  assert.equal(recalled.mode, 'standard');
  assert.equal(recalled.audit.length, 1);
  assert.equal(recalled.audit[0].source, first);
  assert.equal(recalled.audit[0].adjustment, 0);
  await page.reload();
  await button(new RegExp('选择任务 ' + second.slice(0, 8))).click();
  await approveDraft(second, '缓存命中率下降，核实缓存容量。');
  await button(/召回审计/).click();
  await button('有帮助').click();
  await page.getByRole('button', { name: '有帮助', pressed: true }).waitFor();
  assert.equal((await center(second)).audit[0].feedback, 'helpful');
  if (process.argv.includes('--capture')) {
    const region = page.getByRole('region', { name: '记忆中心' });
    await region.scrollIntoViewIfNeeded();
    await region.screenshot({ path: root + 'docs/release/memory-center.png', animations: 'disabled' });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await button(/关系与规律/).click();
  for (const kind of ['conflict', 'clear']) {
    await button('核对关系').click();
    await label('关系类型').selectOption(kind);
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await button('确认关系').click();
    await button('确认关系').waitFor({ state: 'hidden' });
    const reviewed = await center(second);
    assert.equal(reviewed.audit[0].available, kind === 'clear');
    assert.equal(reviewed.relations.length, Number(kind !== 'clear'));
  }
  await button(/案例库/).click();
  await label('搜索已审核经验').fill(first);
  await button('撤销').click();
  await button('确认撤销').click();
  await visible('已撤销。');
  const revoked = await center(second);
  assert.deepEqual(revoked.items.map(item => item.run_id), [second]);
  assert.equal(revoked.audit[0].available, false);
  await button(/召回审计/).click();
  await visible('该版本已不可用');
  assert.equal(await button('有帮助').count(), 0);
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({
    scope:'synthetic_reports_and_probes', model_api_calls:0, reviewed:2,
    recall:true, feedback:true, conflict:true, cleared:true, revocation:true,
  }));
} finally {
  child.stdin.end();
  await browser?.close();
  const [code] = await exited;
  assert.equal(code, 0, 'Temporary API exited unsuccessfully');
}
