'use strict';
/* ============================================================
   任务队列（纯逻辑，无 Express 依赖，可单测）
   - 并发上限内立即执行，超出的按 FIFO 等待
   - 排队中的任务有位置、预计等待时间，位置变化会回调通知
   - 排队超过 waitTimeoutMs 自动出队并报错
   - stats() 供 /api/chat/queue 返回"排队是否拥挤"
   ============================================================ */

const DEFAULT_AVG_MS = 12000; // 还没有历史样本时的保守估计

function createTaskQueue(options = {}) {
  const maxConcurrent = Math.max(1, parseInt(options.maxConcurrent, 10) || 2);
  const waitTimeoutMs = Math.max(1000, parseInt(options.waitTimeoutMs, 10) || 60000);
  const fallbackAvgMs = Math.max(1000, parseInt(options.fallbackAvgMs, 10) || DEFAULT_AVG_MS);
  const sampleSize = Math.max(1, parseInt(options.sampleSize, 10) || 20);

  const waiting = [];
  const durations = [];
  let active = 0;

  function avgMs() {
    if (!durations.length) return fallbackAvgMs;
    return durations.reduce((sum, ms) => sum + ms, 0) / durations.length;
  }

  function record(ms) {
    if (!Number.isFinite(ms) || ms <= 0) return;
    durations.push(ms);
    if (durations.length > sampleSize) durations.shift();
  }

  /* 第 position 位（1 起）预计还要等多久：按并发分批 × 平均耗时 */
  function estimateMs(position) {
    if (!position || position <= 0) return 0;
    const batches = Math.ceil(position / maxConcurrent);
    return Math.round(batches * avgMs());
  }

  function level() {
    const queued = waiting.length;
    if (queued === 0) {
      /* 有人正在生成但没人排队，算满负荷："拥挤" */
      return active >= maxConcurrent ? 'crowded' : 'smooth';
    }
    if (queued >= maxConcurrent * 2 + 1) return 'busy';
    if (estimateMs(queued) >= Math.round(waitTimeoutMs / 2)) return 'busy';
    return 'crowded';
  }

  function reposition() {
    waiting.forEach((item, index) => {
      const pos = index + 1;
      if (item.position === pos) return;
      item.position = pos;
      item.estWaitMs = estimateMs(pos);
      if (typeof item.hooks.onMove === 'function') item.hooks.onMove(pos, item.estWaitMs);
    });
  }

  function pump() {
    while (active < maxConcurrent && waiting.length > 0) {
      const item = waiting.shift();
      clearTimeout(item.timer);
      item.timer = null;
      item.position = 0;
      item.estWaitMs = 0;
      reposition(); // 后面的人位置前移
      active += 1;
      const startedAt = Date.now();
      if (typeof item.hooks.onStart === 'function') item.hooks.onStart();
      Promise.resolve()
        .then(() => item.taskFn())
        .then(
          value => {
            record(Date.now() - startedAt);
            item.resolve(value);
          },
          error => {
            record(Date.now() - startedAt);
            item.reject(error);
          }
        )
        .finally(() => {
          active -= 1;
          pump();
        });
    }
  }

  function enqueue(id, taskFn, hooks = {}) {
    return new Promise((resolve, reject) => {
      const item = { id, taskFn, resolve, reject, hooks, position: 0, estWaitMs: 0, timer: null };
      item.timer = setTimeout(() => {
        const index = waiting.indexOf(item);
        if (index === -1) return; // 已经开始或已取消
        waiting.splice(index, 1);
        reposition();
        if (typeof hooks.onTimeout === 'function') hooks.onTimeout();
        reject(new Error('排队超时，请稍后再试'));
      }, waitTimeoutMs);
      if (item.timer.unref) item.timer.unref();
      waiting.push(item);
      if (active < maxConcurrent) {
        /* 有空闲槽位：直接开跑，不必先报"排队第 1 位" */
        pump();
      } else {
        positionOfNewcomer(item);
      }
    });
  }

  /* 新人加入时自己的位置 = 队列长度，但 pump 可能在本次调用内把它取走 */
  function positionOfNewcomer(item) {
    const index = waiting.indexOf(item);
    if (index === -1) return;
    item.position = index + 1;
    item.estWaitMs = estimateMs(item.position);
    if (typeof item.hooks.onMove === 'function') item.hooks.onMove(item.position, item.estWaitMs);
    reposition();
  }

  function cancel(id) {
    const index = waiting.findIndex(item => item.id === id);
    if (index === -1) return false;
    const [item] = waiting.splice(index, 1);
    if (item.timer) clearTimeout(item.timer);
    item.timer = null;
    item.position = 0;
    reposition();
    item.resolve({ cancelled: true }); // 不让 Promise 悬空
    return true;
  }

  function size() {
    return waiting.length;
  }

  function stats() {
    /* 有空闲槽位时可以立即开始，不必等；否则按队列长度估算 */
    const nextPosition = waiting.length + 1;
    const estWaitMs = active < maxConcurrent ? 0 : estimateMs(nextPosition);
    return {
      level: level(),
      active,
      waiting: waiting.length,
      max_concurrent: maxConcurrent,
      avg_duration_ms: Math.round(avgMs()),
      est_wait_ms: estWaitMs,
      wait_timeout_ms: waitTimeoutMs,
      updated_at: Date.now()
    };
  }

  return { enqueue, cancel, size, stats, maxConcurrent, waitTimeoutMs };
}

module.exports = { createTaskQueue, DEFAULT_AVG_MS };
