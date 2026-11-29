#!/usr/bin/env node
/* OpenFirefly AI 中转（仅本机）
 *
 * Agent ──(下游 Key)──▶ relay:3050 ──(上游 Key)──▶ DeepSeek
 *
 * - 上游配置来自主站后台「模型」页（默认模型行 + 全局兜底）
 * - 下游 Key 存 site_config.relay_key_agent，Agent 只拿这一把
 * - 上游失败（鉴权/余额/限流/超时）且尚未输出时自动切兜底
 * - 自带分钟级限流、单日请求与 token 配额
 */
'use strict';

const http = require('http');
const fs = require('fs');
const crypto = require('crypto');
const Database = require('/www/wwwroot/api.openfirefly.com.cn/chat-service/node_modules/better-sqlite3');

const HOST = '127.0.0.1';
const PORT = parseInt(process.env.RELAY_PORT || '3050', 10);
const DB_PATH = process.env.SITE_DB || '/var/lib/openfirefly/openfirefly.db';
const USAGE_FILE = process.env.RELAY_USAGE || '/var/lib/openfirefly/relay_usage.json';

const RATE_PER_MIN = 60;
const DAILY_REQUESTS = 5000;
const DAILY_TOKENS = 2000000;
const MAX_BODY = 256 * 1024;
const UPSTREAM_TIMEOUT = 110000;

const db = new Database(DB_PATH, { readonly: true, fileMustExist: true });
let cache = { at: 0, cfg: null };

function readConfig() {
  if (Date.now() - cache.at < 30000 && cache.cfg) return cache.cfg;
  const rows = db.prepare(
    "SELECT key, value FROM site_config WHERE key IN ('chat_default_model','chat_api_url','chat_api_key','chat_model','relay_key_agent')"
  ).all();
  const cfg = {};
  for (const r of rows) cfg[r.key] = String(r.value || '').trim();

  let row = null;
  if (cfg.chat_default_model) {
    row = db.prepare('SELECT api_url, api_key, upstream_model FROM chat_models WHERE slug = ?')
      .get(cfg.chat_default_model) || null;
  }

  const globalBase = (cfg.chat_api_url || 'https://api.deepseek.com').replace(/\/+$/, '');
  const targets = [];
  if (row) {
    const key = (row.api_key || '').trim() || cfg.chat_api_key;
    if (key) {
      targets.push({
        base: ((row.api_url || '').trim() || globalBase).replace(/\/+$/, ''),
        key,
        model: (row.upstream_model || '').trim() || cfg.chat_model || 'deepseek-chat'
      });
    }
  }
  if (cfg.chat_api_key) {
    const first = targets[0];
    if (!first || first.key !== cfg.chat_api_key || first.base !== globalBase) {
      targets.push({
        base: globalBase,
        key: cfg.chat_api_key,
        model: cfg.chat_model || 'deepseek-chat'
      });
    }
  }

  cache = { at: Date.now(), cfg: { downstream: cfg.relay_key_agent || '', targets } };
  return cache.cfg;
}

/* ---------- 用量与限流 ---------- */
function today() { return new Date().toISOString().slice(0, 10); }

function loadUsage() {
  try {
    const u = JSON.parse(fs.readFileSync(USAGE_FILE, 'utf8'));
    if (u.date === today()) return u;
  } catch (e) {}
  return { date: today(), requests: 0, tokens: 0 };
}

function saveUsage(u) {
  try { fs.writeFileSync(USAGE_FILE, JSON.stringify(u)); } catch (e) {}
}

const hits = [];

function checkLimits() {
  const now = Date.now();
  while (hits.length && now - hits[0] >= 60000) hits.shift();
  if (hits.length >= RATE_PER_MIN) return '请求过于频繁，请稍后再试';
  hits.push(now);

  const usage = loadUsage();
  if (usage.requests >= DAILY_REQUESTS) return '今日请求额度已用完';
  if (usage.tokens >= DAILY_TOKENS) return '今日 token 额度已用完';
  usage.requests += 1;
  saveUsage(usage);
  return '';
}

function countTokens(total) {
  const n = Number(total) || 0;
  if (n <= 0) return;
  const usage = loadUsage();
  usage.tokens += n;
  saveUsage(usage);
}

/* ---------- 工具 ---------- */
function safeEqual(a, b) {
  const ab = Buffer.from(String(a || ''));
  const bb = Buffer.from(String(b || ''));
  if (!ab.length || ab.length !== bb.length) return false;
  return crypto.timingSafeEqual(ab, bb);
}

function json(res, code, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Content-Length': Buffer.byteLength(body) });
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    let size = 0;
    const chunks = [];
    req.on('data', c => {
      size += c.length;
      if (size > MAX_BODY) { reject(new Error('body_too_large')); req.destroy(); return; }
      chunks.push(c);
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });
}

async function handle(req, res) {
  if (req.method === 'GET' && req.url === '/health') return json(res, 200, { ok: true });
  if (req.method !== 'POST' || req.url !== '/v1/chat/completions') {
    return json(res, 404, { error: 'not found' });
  }

  const cfg = readConfig();
  if (!cfg.downstream) return json(res, 503, { error: '中转未配置下游密钥' });
  if (!cfg.targets.length) return json(res, 503, { error: '中转未配置上游模型' });

  const auth = String(req.headers.authorization || '').replace(/^Bearer\s+/i, '').trim();
  if (!safeEqual(auth, cfg.downstream)) return json(res, 401, { error: 'invalid key' });

  const limited = checkLimits();
  if (limited) return json(res, 429, { error: limited });

  let payload;
  try {
    payload = JSON.parse(await readBody(req));
  } catch (e) {
    return json(res, e.message === 'body_too_large' ? 413 : 400, { error: '请求体无效' });
  }

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), UPSTREAM_TIMEOUT);
  res.on('close', () => { if (!res.writableEnded) controller.abort(); });

  try {
    let upstream = null;
    let lastErr = null;
    for (let i = 0; i < cfg.targets.length; i++) {
      const target = cfg.targets[i];
      const body = JSON.stringify(Object.assign({}, payload, { model: target.model }));
      try {
        const r = await fetch(target.base + '/chat/completions', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'Authorization': 'Bearer ' + target.key
          },
          body,
          signal: controller.signal
        });
        if (r.status === 200) { upstream = r; break; }
        const text = await r.text();
        lastErr = new Error('upstream ' + r.status);
        console.warn('[relay] upstream ' + r.status + ' ' + text.slice(0, 120));
        if (i + 1 >= cfg.targets.length) return json(res, 502, { error: '模型服务不可用' });
      } catch (e) {
        lastErr = e;
        if (i + 1 >= cfg.targets.length) throw e;
        console.warn('[relay] upstream error, switching:', e.message);
      }
    }
    if (!upstream) throw lastErr || new Error('no upstream');

    res.writeHead(200, {
      'Content-Type': upstream.headers.get('content-type') || 'text/event-stream',
      'Cache-Control': 'no-cache, no-transform',
      'Connection': 'keep-alive',
      'X-Accel-Buffering': 'no'
    });

    const decoder = new TextDecoder();
    let tail = '';
    for await (const chunk of upstream.body) {
      res.write(chunk);
      tail += decoder.decode(chunk, { stream: true });
      let idx;
      while ((idx = tail.indexOf('\n')) >= 0) {
        const line = tail.slice(0, idx).trim();
        tail = tail.slice(idx + 1);
        if (!line.startsWith('data:')) continue;
        const data = line.slice(5).trim();
        if (!data || data === '[DONE]') continue;
        try {
          const obj = JSON.parse(data);
          countTokens(obj.usage && obj.usage.total_tokens);
        } catch (e) {}
      }
    }
    res.end();
  } catch (e) {
    if (res.headersSent) { res.end(); return; }
    json(res, e.name === 'AbortError' ? 504 : 502, { error: '模型服务不可用' });
  } finally {
    clearTimeout(timer);
  }
}

http.createServer((req, res) => {
  handle(req, res).catch(e => {
    console.error('[relay] handler error:', e.message);
    if (!res.headersSent) json(res, 500, { error: 'relay error' });
  });
}).listen(PORT, HOST, () => console.log('relay listening on ' + HOST + ':' + PORT));
