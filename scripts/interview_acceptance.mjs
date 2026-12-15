/** Run after building the UI. A disposable app owns its own port, worker, DB and target. */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { createRequire } from 'node:module';
import { createServer } from 'node:net';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const { chromium } = createRequire(new URL('../frontend/package.json', import.meta.url))('playwright');
const lexical = process.argv.includes('--lexical');
const socket = createServer().listen(0, '127.0.0.1');
await once(socket, 'listening');
const { port } = socket.address();
socket.close();
await once(socket, 'close');
const origin = 'http://127.0.0.1:' + port;
const child = spawn(root + '.venv/bin/python', ['scripts/interview_demo.py', 'serve',
  '--port', String(port), ...(lexical ? ['--lexical'] : [])], { cwd: root, stdio: 'inherit' });
const closed = once(child, 'exit');
let browser;
const errors = [];
const get = async (path) => {
  const response = await fetch(origin + path, { signal: AbortSignal.timeout(5000) });
  assert.equal(response.status, 200, path);
  return response.json();
};

async function waitReady() {
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline && child.exitCode === null) {
    const ready = await get('/api/readiness').catch(() => null);
    if (ready) {
      // Refuse to operate on any workspace other than the child we just created.
      assert.equal(ready.demo, true);
      assert.equal(ready.worker.pid, child.pid);
      assert.equal(ready.worker.mode, 'offline');
      if (ready.worker.status === 'ready') return;
    }
    await sleep(200);
  }
  throw Error('Isolated interview worker failed to start');
}

try {
  await waitReady();
  browser = await chromium.launch({ channel: process.env.PLAYWRIGHT_CHANNEL || 'chrome' });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
  page.setDefaultTimeout(30000);
  page.on('pageerror', error => errors.push(error.message));
  page.on('console', info => { if (info.type() === 'error') errors.push(info.text()); });
  await page.route('**/*', route => {
    if (new URL(route.request().url()).origin === origin) return route.continue();
    errors.push('Unexpected external request');
    return route.abort();
  });
  const button = name => page.getByRole('button', { name, exact: true });
  const visible = text => page.getByText(text, { exact: true }).first().waitFor();
  const checkLayout = async (width, height) => {
    await page.setViewportSize({ width, height });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'Overflow at ' + width);
  };

  await page.goto(origin);
  await button('开始诊断').waitFor();
  await checkLayout(390, 844);
  await checkLayout(1280, 720);
  await button('退出演示视图').click();
  await button('演示视图').click();
  let session = await get('/api/demo');
  for (const approve of [false, true]) {
    assert.equal(session.project_id, 'route-demo');
    assert.equal(session.distance, 1);
    assert.equal(session.health_status, 200);
    assert.equal(session.business_ok, false);
    assert.deepEqual((await get('/api/runs')).items, []);
    await checkLayout(1440, 900);
    await button('开始诊断').dblclick();
    await button('批准当前服务操作').waitFor({ timeout: 90000 });
    const tasks = (await get('/api/runs')).items;
    assert.equal(tasks.length, 1);
    const path = '/api/runs/' + tasks[0].id;
    const pending = await get(path);
    assert.equal(pending.status, 'WAITING_APPROVAL');
    assert.equal(pending.action_receipt, null);
    assert.equal((await get('/api/demo')).distance, 1);
    await page.reload();
    await button('批准当前服务操作').waitFor();
    assert.equal((await get(path)).operation.params_digest, pending.operation.params_digest);
    await checkLayout(1280, 720);
    await button('查看证据 服务配置').first().click();
    await page.locator('mark').waitFor();
    assert.equal(await page.locator('mark').innerText(), '"self_distance": 1');
    await button('关闭来源证据').click();
    await button('检索审计').click();
    const audit = page.getByRole('region', { name: '检索与发送记录' });
    await audit.getByLabel('各阶段片段量和耗时').waitFor();
    assert.match(await audit.innerText(), /BM25/);
    if (lexical) assert.doesNotMatch(await audit.innerText(), /Cross-Encoder/);
    console.log((await audit.innerText()).split('候选来源')[0].replaceAll('\n', ' '));
    await checkLayout(390, 844);
    await button('诊断与处置').click();
    await checkLayout(390, 844);
    const trigger = button('查看证据 服务配置').first();
    await trigger.click();
    await page.getByRole('dialog', { name: '来源证据' }).locator('mark').waitFor();
    await page.keyboard.press('Escape');
    await page.getByRole('dialog', { name: '来源证据' }).waitFor({ state: 'hidden' });
    assert(await trigger.evaluate(el => document.activeElement === el));
    await checkLayout(1440, 900);
    await button(approve ? '批准当前服务操作' : '拒绝当前服务操作').click();
    const verify = button('运行只读业务检查并保存证据');
    await verify.waitFor();
    const run = await get(path);
    assert.equal(run.status, 'SUCCEEDED');
    assert.equal(run.operation.decision, approve ? 'approve' : 'reject');
    if (approve) assert.equal(run.action_receipt.status, 'SUCCEEDED');
    else assert.equal(run.action_receipt, null);
    assert.equal((await get('/api/demo')).distance, approve ? 0 : 1);
    assert.deepEqual((await get(path + '/verify-business')).items, []);
    assert.equal(await page.getByText('复验通过', { exact: true }).count(), 0);
    await verify.click();
    await visible(approve ? '登记的业务断言通过。' : '业务响应未满足登记断言。');
    assert.equal((await get(path + '/verify-business')).items.length, 1);
    await button('根因验证').click();
    await visible('逐条核对假设');
    const board = await get(path + '/investigation');
    assert.deepEqual(board.summary_flags, []);
    assert.equal(board.claims.length, 2);
    assert.equal(board.claims[0].status, 'supported');
    assert.equal(board.claims[1].status, 'weakened');
    assert.equal(board.branches[1].status, 'supported', 'later checks cannot rewrite incident evidence');
    await checkLayout(390,844);
    await checkLayout(1440,900);
    await button('评测中心').click();
    await visible('执行轨迹');
    await button('运行离线评测').click();
    await button('重新评测').waitFor();
    assert.equal((await get(path + '/verify-business')).items.length, 1);
    await button('诊断与处置').click();
    if (approve) {
      await button('根据检查结果填写核对').click();
      await button('保存人工核对').click();
      await visible('已保存人工核对 v1');
      assert(await page.getByText('已保存人工核对 v1').evaluate(el => {
        const box = el.getBoundingClientRect();
        return box.top >= 0 && box.bottom <= innerHeight;
      }));
      const { outcome } = await get(path + '/outcome');
      assert.equal(outcome.recovery_assessment, 'verified');
      assert.equal(outcome.revision, 1);
      await page.reload();
      await visible('已记录人工核对 v1 · 查看或修订');
      await visible('复验通过');
      await checkLayout(390, 844);
    }
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const reset = page.waitForResponse(origin + '/api/demo/reset');
    await button('复位演示').click();
    assert.equal((await reset).status(), 200);
    await button('开始诊断').waitFor();
    const next = await get('/api/demo');
    assert.notEqual(next.session_id, session.session_id);
    assert.equal(next.distance, 1);
    assert.deepEqual((await get('/api/runs')).items, []);
    assert.equal(await page.evaluate(() => document.getAnimations().length), 0);
    session = next;
    console.log(approve ? 'Approved, verified, saved, reloaded and reset.' : 'Rejected, verified failure and reset.');
  }
  assert.deepEqual(errors, []);
  const stopped = await fetch(origin + '/api/demo/stop', {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ session_id: session.session_id }),
  });
  assert.equal(stopped.status, 200);
  const timer = setTimeout(() => child.kill('SIGTERM'), 15000);
  try { assert.equal((await closed)[0], 0); } finally { clearTimeout(timer); }
} finally {
  await browser?.close();
  if (child.exitCode === null) child.kill('SIGTERM');
  await closed;
}
