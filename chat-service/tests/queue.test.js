'use strict';
/* 队列逻辑单测：并发上限、FIFO、位置与预计等待、取消、排队超时、拥挤等级。
   运行：node tests/queue.test.js
   不依赖网络、数据库或登录，只验证 queue.js 本身。 */

const assert = require('assert');
const { createTaskQueue } = require('../queue');

const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
let passed = 0;

async function test(name, fn) {
  try {
    await fn();
    passed += 1;
    console.log('PASS ' + name);
  } catch (err) {
    console.error('FAIL ' + name + ' | ' + err.message);
    process.exitCode = 1;
  }
}

(async () => {
  await test('并发不超过上限且按 FIFO 执行', async () => {
    const q = createTaskQueue({ maxConcurrent: 2, waitTimeoutMs: 5000 });
    let running = 0;
    let peak = 0;
    const order = [];
    const all = [];
    for (let n = 1; n <= 5; n += 1) {
      all.push(q.enqueue('t' + n, async () => {
        running += 1;
        peak = Math.max(peak, running);
        order.push(n);
        await sleep(40);
        running -= 1;
        return n;
      }));
    }
    const snapshot = q.stats();
    assert.strictEqual(snapshot.active, 2, '立即应有 2 个在跑');
    assert.strictEqual(snapshot.waiting, 3, '应有 3 个在排队');
    const results = await Promise.all(all);
    assert.deepStrictEqual(results, [1, 2, 3, 4, 5]);
    assert.deepStrictEqual(order, [1, 2, 3, 4, 5], '执行顺序应为 FIFO');
    assert.strictEqual(peak, 2, '峰值并发应为 2');
    assert.strictEqual(q.stats().active, 0);
    assert.strictEqual(q.stats().waiting, 0);
    assert.ok(q.stats().avg_duration_ms < 12000, '平均耗时应使用实测值');
  });

  await test('排队位置与预计等待随前移更新', async () => {
    const q = createTaskQueue({ maxConcurrent: 1, waitTimeoutMs: 5000, fallbackAvgMs: 10000 });
    const moves = { b: [], c: [] };
    const a = q.enqueue('a', () => sleep(60));
    const b = q.enqueue('b', () => sleep(10), { onMove: (pos, ms) => moves.b.push([pos, ms]) });
    const c = q.enqueue('c', () => sleep(10), { onMove: (pos, ms) => moves.c.push([pos, ms]) });
    assert.deepStrictEqual(moves.b[0], [1, 10000], 'b 初始第 1 位，约 10s');
    assert.deepStrictEqual(moves.c[0], [2, 20000], 'c 初始第 2 位，约 20s');
    await Promise.all([a, b, c]);
    const lastC = moves.c[moves.c.length - 1];
    assert.strictEqual(lastC[0], 1, 'a 结束后 c 应前移到第 1 位');
    assert.ok(lastC[1] <= 1000, '前移后按实测平均耗时重新估算，应明显小于初始 20s：' + lastC[1]);
  });

  await test('取消排队中的任务会出队并释放 Promise', async () => {
    const q = createTaskQueue({ maxConcurrent: 1, waitTimeoutMs: 5000 });
    const a = q.enqueue('a', () => sleep(80));
    const b = q.enqueue('b', () => 'should-not-run');
    assert.strictEqual(q.stats().waiting, 1);
    assert.strictEqual(q.cancel('b'), true);
    assert.strictEqual(q.stats().waiting, 0);
    const result = await b;
    assert.deepStrictEqual(result, { cancelled: true });
    assert.strictEqual(q.cancel('b'), false, '重复取消应返回 false');
    await a;
  });

  await test('排队超时会出队、回调并 reject', async () => {
    const q = createTaskQueue({ maxConcurrent: 1, waitTimeoutMs: 1000 });
    let timeoutFired = false;
    const a = q.enqueue('a', () => sleep(1600));
    const b = q.enqueue('b', () => 'x', { onTimeout: () => { timeoutFired = true; } });
    await assert.rejects(b, /排队超时/);
    assert.strictEqual(timeoutFired, true, '应触发 onTimeout 回调');
    assert.strictEqual(q.stats().waiting, 0);
    await a;
  });

  await test('拥挤等级：空闲流畅 / 满负荷拥挤 / 队长繁忙', async () => {
    const q = createTaskQueue({ maxConcurrent: 2, waitTimeoutMs: 60000 });
    assert.strictEqual(q.stats().level, 'smooth');
    const blockers = [];
    for (let n = 0; n < 2; n += 1) blockers.push(q.enqueue('busy' + n, () => sleep(300)));
    assert.strictEqual(q.stats().level, 'crowded', '两个槽位占满但无人排队 → 拥挤');
    for (let n = 0; n < 5; n += 1) blockers.push(q.enqueue('wait' + n, () => sleep(10)));
    const snapshot = q.stats();
    assert.strictEqual(snapshot.waiting, 5);
    assert.strictEqual(snapshot.level, 'busy', '排队 5 人 → 繁忙');
    assert.ok(snapshot.est_wait_ms > 0, '应给出预计等待');
    await Promise.all(blockers);
    assert.strictEqual(q.stats().level, 'smooth');
  });

  await test('stats 字段完整且为纯数字/枚举', async () => {
    const q = createTaskQueue({ maxConcurrent: 2 });
    const s = q.stats();
    ['level', 'active', 'waiting', 'max_concurrent', 'avg_duration_ms', 'est_wait_ms', 'wait_timeout_ms', 'updated_at']
      .forEach(key => assert.ok(Object.prototype.hasOwnProperty.call(s, key), '缺少字段 ' + key));
    assert.ok(['smooth', 'crowded', 'busy'].includes(s.level));
  });

  console.log(`\nRESULT ${process.exitCode ? 'FAIL' : 'OK'} (${passed} 项通过)`);
})();
