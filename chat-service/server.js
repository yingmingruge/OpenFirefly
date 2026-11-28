require('dotenv').config();
const express = require('express');
const cookieParser = require('cookie-parser');
const jwt = require('jsonwebtoken');
const { spawn } = require('child_process');
const { EventEmitter } = require('events');
const fs = require('fs');
const os = require('os');
const path = require('path');
const db = require('better-sqlite3')(process.env.DB_PATH);
const { loadPersona } = require('./lib/persona_store');

/* 预留结构：对话状态 / 记忆 / 知识库。记忆与知识库引擎尚未实现，仅建表占位。 */
try {
  db.exec(`
    CREATE TABLE IF NOT EXISTS chat_session_states (
      session_id INTEGER PRIMARY KEY,
      state_json TEXT NOT NULL,
      updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS chat_memories (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      uid INTEGER NOT NULL,
      session_id INTEGER,
      category TEXT NOT NULL DEFAULT 'semantic',
      content TEXT NOT NULL,
      source_kind TEXT NOT NULL DEFAULT 'A',
      source_note TEXT DEFAULT '',
      confidence REAL DEFAULT 0.5,
      status TEXT NOT NULL DEFAULT 'active',
      created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
      updated_at DATETIME
    );
    CREATE INDEX IF NOT EXISTS idx_chat_memories_uid ON chat_memories(uid, category);
    CREATE TABLE IF NOT EXISTS chat_knowledge_documents (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT NOT NULL,
      source_file TEXT DEFAULT '',
      version TEXT DEFAULT '',
      status TEXT NOT NULL DEFAULT 'draft',
      created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS chat_knowledge_chunks (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      document_id INTEGER NOT NULL,
      chunk_index INTEGER DEFAULT 0,
      content TEXT NOT NULL,
      char_start INTEGER DEFAULT 0,
      char_end INTEGER DEFAULT 0,
      embedding_json TEXT,
      meta_json TEXT DEFAULT '{}',
      created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    );
  `);
} catch (e) {
  console.log('[schema] init failed:', e.message);
}

const app = express();
app.use(express.json({ limit: '1mb' }));
app.use(cookieParser());

const JWT_SECRET = process.env.JWT_SECRET;
const MAX_CONCURRENT = parseInt(process.env.MAX_CONCURRENT || '2', 10);

/* 登录设备会话校验：用户中心「下线设备」后立即失效 */
function sessionAlive(sid, uid) {
  try {
    const row = db.prepare('SELECT uid, revoked FROM login_devices WHERE sid = ?').get(String(sid));
    return !!row && Number(row.uid) === Number(uid) && row.revoked === 0;
  } catch (e) {
    /* 主站尚未创建 login_devices 表时不阻断登录态 */
    return true;
  }
}

function requireUser(req, res, next) {
  const token = (req.cookies && req.cookies.user_token) || (req.headers.authorization || '').replace(/^Bearer\s+/i, '');
  if (!token) return res.status(401).json({ error: '请先登录' });
  try {
    const payload = jwt.verify(token, JWT_SECRET);
    const user = db.prepare('SELECT uid, nickname, username, role, status FROM users WHERE uid = ?').get(payload.uid);
    if (!user || user.status === 'banned') return res.status(401).json({ error: '账号异常或已封禁' });
    if (payload.sid && !sessionAlive(payload.sid, user.uid)) {
      res.clearCookie('user_token');
      return res.status(401).json({ error: '登录已失效，请重新登录' });
    }
    req.user = user;
    next();
  } catch (e) {
    return res.status(401).json({ error: '登录已过期' });
  }
}

let auditWordsCache = [];
let lastCacheTime = 0;
function getAuditWords() {
  if (Date.now() - lastCacheTime > 60000) {
    const rows = db.prepare('SELECT word FROM audit_words').all();
    auditWordsCache = rows.map(r => r.word);
    lastCacheTime = Date.now();
  }
  return auditWordsCache;
}
function auditText(text) {
  if (!text) return true;
  const words = getAuditWords();
  for (let w of words) if (text.includes(w)) return false;
  return true;
}

// ================== 频率控制（10秒内最多3次） ==================
const userChatTimes = new Map();
// 只回收已过期记录，不改变原有 10 秒限频规则。
setInterval(() => {
  const now = Date.now();
  for (const [uid, times] of userChatTimes) {
    const recent = times.filter(time => now - time < 10000);
    if (recent.length) userChatTimes.set(uid, recent);
    else userChatTimes.delete(uid);
  }
}, 60000).unref();

const { createTaskQueue } = require('./queue');
const taskQueue = createTaskQueue({ maxConcurrent: MAX_CONCURRENT });
const activeTasks = new Map();

/* 任务结束后保留一段时间，供 SSE / 轮询读取结果 */
function scheduleTaskCleanup(taskId, ms) {
  const t = setTimeout(() => activeTasks.delete(taskId), ms || 30000);
  if (t.unref) t.unref();
}

/* 排队状态：给前端展示"流畅 / 拥挤 / 繁忙"，以及每个任务的预计等待 */
function queueHooks(taskId) {
  const at = () => activeTasks.get(taskId);
  return {
    onStart() {
      const task = at();
      if (!task) return;
      task.status = 'processing';
      task.position = 0;
      task.estWait = 0;
      if (task.emitter) task.emitter.emit('state', { status: 'processing', position: 0, estWait: 0 });
    },
    onMove(position, estWaitMs) {
      const task = at();
      if (!task) return;
      task.position = position;
      task.estWait = Math.max(1, Math.round(estWaitMs / 1000));
      if (task.emitter) {
        task.emitter.emit('state', { status: task.status, position: position, estWait: task.estWait });
      }
    },
    onTimeout() {
      const task = at();
      if (!task) return;
      task.status = 'error';
      task.position = 0;
      task.reply = '排队超时，请稍后再试';
    }
  };
}

/* ============================================================
   模型 API 配置
   - 后台（/admin → 聊天）写入 site_config，改完即时生效，无需重启
   - 未填地址时可执行「自动获取脚本」拿到地址（结果缓存 5 分钟）
   ============================================================ */
const SYSTEM_PROMPT = '你是「流萤」（Firefly），来自《崩坏：星穹铁道》的角色助手。请用亲切自然的语气回答，默认使用简体中文；回答保持简洁，不要编造事实。';

function readConfig(key) {
  try {
    const row = db.prepare('SELECT value FROM site_config WHERE key = ?').get(key);
    return row && row.value != null ? String(row.value) : '';
  } catch (e) {
    return '';
  }
}

function getChatConfig() {
  const timeout = parseInt(readConfig('chat_api_timeout'), 10);
  const url = readConfig('chat_api_url').trim();
  const rawMode = readConfig('chat_api_mode').trim();
  return {
    /* 显式选择 api/script；未设置时按旧逻辑推断，保证兼容 */
    mode: rawMode === 'api' || rawMode === 'script' ? rawMode : (url ? 'api' : 'script'),
    url,
    key: readConfig('chat_api_key').trim() || process.env.CHAT_API_KEY || process.env.DEEPSEEK_API_KEY || '',
    model: readConfig('chat_model').trim() || process.env.CHAT_MODEL || 'deepseek-chat',
    timeout: Math.min(Math.max(timeout || 60, 5), 300),
    script: readConfig('chat_api_script').trim(),
    maxContext: 8192
  };
}

/* ---------- 模型（chat_models）：每个模型独立的服务方式与上下文 ---------- */
function readModelRows() {
  try {
    return db.prepare('SELECT * FROM chat_models ORDER BY sort_order, id').all();
  } catch (e) {
    return [];
  }
}

/* 会话指定的模型 → 默认模型 → 第一个模型；都没有时返回 null（走全局兜底） */
function pickChatModel(sessionModel) {
  const rows = readModelRows();
  if (!rows.length) return null;

  const slug = String(sessionModel || '').trim();
  const hit = slug ? rows.find(r => r.slug === slug) : null;
  if (hit) return hit;

  const def = readConfig('chat_default_model').trim();
  return rows.find(r => r.slug === def) || rows[0];
}

/* 模型配置：模型自身字段优先，留空时沿用全局兜底配置 */
function getModelConfig(model) {
  const g = getChatConfig();
  if (!model) return g;

  const maxContext = Math.min(Math.max(parseInt(model.max_context, 10) || 8192, 512), 2000000);
  const timeout = parseInt(model.timeout, 10) || g.timeout;
  return {
    slug: model.slug,
    name: model.name_zh || '',
    mode: model.mode === 'script' ? 'script' : 'api',
    url: String(model.api_url || '').trim() || g.url,
    script: String(model.api_script || '').trim() || g.script,
    key: String(model.api_key || '').trim() || g.key,
    model: String(model.upstream_model || '').trim() || g.model,
    /* 人格统一从人格档案文件读取（data/persona/firefly_persona.md） */
    persona: loadPersona() || SYSTEM_PROMPT,
    temperature: (() => {
      const t = parseFloat(model.temperature);
      return Number.isFinite(t) ? Math.min(Math.max(t, 0), 2) : 0.8;
    })(),
    maxTokens: Math.max(parseInt(model.max_tokens, 10) || 0, 0),
    timeout: Math.min(Math.max(timeout, 5), 300),
    maxContext
  };
}

/* 组装 System Prompt：人格（模型优先，其次文件）+ 对话状态 + 额外规则 + 设定资料 */
function buildSystemPrompt(cfg, stateSummary) {
  const parts = [String((cfg && cfg.persona) || loadPersona() || SYSTEM_PROMPT).trim()];
  if (stateSummary) parts.push('## 当前对话状态（由系统维护，用于保持连贯）\n' + stateSummary);
  return parts.join('\n\n');
}

/* 聊天总开关：后台「模型」页关闭后，所有人（含已登录用户）都无法使用 */
function isChatEnabled() {
  return readConfig('chat_enabled') !== '0';
}

/* 把 base 地址补全成 chat/completions 端点 */
function normalizeEndpoint(url) {
  let u = String(url || '').trim().replace(/\/+$/, '');
  u = u.replace(/\/models$/i, '');
  if (!/^https?:\/\//i.test(u)) return '';
  if (/\/chat\/completions$/i.test(u)) return u;
  if (/\/v\d+$/i.test(u)) return u + '/chat/completions';
  return u + '/v1/chat/completions';
}

function pickUrlFromOutput(text) {
  const lines = String(text || '').split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  for (const line of lines) {
    const m = line.match(/https?:\/\/[^\s"'<>]+/i);
    if (m) return normalizeEndpoint(m[0]);
  }
  return '';
}

/* 以 www 身份执行自动获取脚本（5 秒超时，stdout 里的第一个 http 地址即 API 地址） */
function runDetectScript(script) {
  return new Promise((resolve) => {
    const file = path.join(os.tmpdir(), 'chat-api-detect-' + process.pid + '-' + Date.now() + '-' + Math.random().toString(36).slice(2, 8) + '.js');
    try {
      fs.writeFileSync(file, script, { mode: 0o644 });
    } catch (e) {
      return resolve({ ok: false, error: '脚本写入失败：' + e.message, out: '' });
    }
    let out = '';
    let err = '';
    let done = false;
    const finish = (result) => {
      if (done) return;
      done = true;
      fs.unlink(file, () => {});
      resolve(result);
    };

    let child;
    try {
      child = spawn('su', ['-s', '/bin/sh', 'www', '-c', `cd /tmp && ${process.execPath} ${file}`], { timeout: 5000 });
    } catch (e) {
      return finish({ ok: false, error: '脚本启动失败：' + e.message, out: '' });
    }
    child.stdout.on('data', d => { if (out.length < 20000) out += d.toString(); });
    child.stderr.on('data', d => { if (err.length < 5000) err += d.toString(); });
    child.on('error', e => finish({ ok: false, error: e.message, out }));
    child.on('close', (code, signal) => {
      if (signal) return finish({ ok: false, error: '脚本执行超时或被杀（' + signal + '）', out, err });
      if (code !== 0) return finish({ ok: false, error: '脚本退出码 ' + code, out, err });
      finish({ ok: true, out, err });
    });
  });
}

/* 脚本解析结果按脚本内容缓存 5 分钟（多个模型可共用同一脚本） */
const scriptCache = new Map();

async function resolveEndpoint(cfg) {
  if (cfg.mode === 'script') {
    if (!cfg.script) return '';
    const cached = scriptCache.get(cfg.script);
    if (cached && Date.now() - cached.at < 5 * 60 * 1000 && cached.url) return cached.url;

    const r = await runDetectScript(cfg.script);
    const url = r.ok ? pickUrlFromOutput(r.out) : '';
    if (url) {
      if (scriptCache.size > 20) scriptCache.clear();
      scriptCache.set(cfg.script, { url, at: Date.now() });
    }
    return url;
  }
  if (cfg.url) return normalizeEndpoint(cfg.url);
  return '';
}

/* ---------- 上下文窗口：最多使用模型设定 Token 的 80% ---------- */
const CONTEXT_RATIO = 0.8;

/* 粗略估算 token：CJK 字符按 1 个，其他字符按 4 个 1 个 */
function estimateTokens(text) {
  const s = String(text || '');
  let cjk = 0;
  let other = 0;
  for (const ch of s) {
    const code = ch.codePointAt(0);
    if ((code >= 0x4e00 && code <= 0x9fff) ||
        (code >= 0x3400 && code <= 0x4dbf) ||
        (code >= 0x3040 && code <= 0x30ff) ||
        (code >= 0xac00 && code <= 0xd7af)) {
      cjk++;
    } else {
      other++;
    }
  }
  return cjk + Math.ceil(other / 4);
}

function trimToTokens(text, budget) {
  let s = String(text || '');
  if (estimateTokens(s) <= budget) return s;
  let cut = s.length;
  while (cut > 1 && estimateTokens(s.slice(0, cut)) > budget) {
    cut = Math.floor(cut * 0.8);
  }
  return s.slice(0, Math.max(cut, 1));
}

/* 从最新消息往前拼，超出预算就丢最早的整条；最新一条至少保留截断后的内容 */
function buildContextMessages(history, systemPrompt, maxContext) {
  const limit = Math.max(256, Math.floor(maxContext * CONTEXT_RATIO));
  let used = estimateTokens(systemPrompt) + 4;
  const kept = [];
  let dropped = 0;
  let truncated = false;

  for (let i = history.length - 1; i >= 0; i--) {
    const msg = history[i] || {};
    const content = String(msg.content || '');
    const cost = estimateTokens(content) + 4;

    if (used + cost <= limit) {
      kept.unshift({ role: msg.role, content });
      used += cost;
      continue;
    }

    /* 最新一条必须保留：放不下就截断到剩余预算 */
    if (!kept.length) {
      const budget = Math.max(limit - used - 4, 32);
      const cut = trimToTokens(content, budget);
      if (cut) {
        kept.unshift({ role: msg.role, content: cut });
        used += estimateTokens(cut) + 4;
        truncated = true;
      }
      dropped += i;
    } else {
      dropped += i + 1;
    }
    break;
  }

  return {
    messages: [{ role: 'system', content: systemPrompt }].concat(kept),
    limit,
    used,
    dropped,
    truncated
  };
}

/* 真正调用模型 API（OpenAI 兼容 /chat/completions）
   - cfg 为模型配置（API/脚本、Key、上游模型名、上下文上限）
   - 开启上游流式（stream: true），收到一段就回调一段
   - 上游不支持流式（返回普通 JSON）时自动整包处理 */
async function callGPU(messages, cfg, onDelta, externalSignal) {
  const endpoint = await resolveEndpoint(cfg);
  const where = cfg.name ? `模型「${cfg.name}」` : '模型';
  if (!endpoint) {
    throw new Error(cfg.mode === 'script'
      ? `${where}的获取脚本没有返回有效的 API 地址：请在管理后台「模型」中检查`
      : `${where}未配置 API 地址：请在管理后台「模型」中填写，或切换为脚本方式`);
  }
  if (!cfg.key) {
    throw new Error(`${where}未配置 API Key：请在管理后台「模型」中填写`);
  }

  const controller = new AbortController();
  let onExternalAbort = null;
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else {
      onExternalAbort = () => controller.abort();
      externalSignal.addEventListener('abort', onExternalAbort);
    }
  }
  let timer = null;
  /* 空闲超时：每收到一段数据就重置，避免长回答被总时长截断 */
  const armTimer = () => {
    if (timer) clearTimeout(timer);
    timer = setTimeout(() => controller.abort(), cfg.timeout * 1000);
  };
  armTimer();

  let reply = '';
  try {
    const res = await fetch(endpoint, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'Authorization': 'Bearer ' + cfg.key
      },
      body: JSON.stringify(Object.assign({
        model: cfg.model,
        messages,
        temperature: cfg.temperature == null ? 0.8 : cfg.temperature,
        stream: true
      }, cfg.maxTokens ? { max_tokens: cfg.maxTokens } : {})),
      signal: controller.signal
    });

    const ctype = String(res.headers.get('content-type') || '').toLowerCase();

    if (!res.ok) {
      const raw = await res.text();
      let msg = raw.slice(0, 300);
      try {
        const j = JSON.parse(raw);
        msg = (j.error && j.error.message) || j.message || msg;
      } catch (e) {}
      throw new Error(`模型接口返回 ${res.status}：${msg}`);
    }

    if (ctype.includes('text/event-stream') && res.body) {
      const decoder = new TextDecoder();
      let buffer = '';
      let finished = false;
      for await (const chunk of res.body) {
        armTimer();
        buffer += decoder.decode(chunk, { stream: true });
        let idx;
        while ((idx = buffer.indexOf('\n')) >= 0) {
          const line = buffer.slice(0, idx).replace(/\r$/, '').trim();
          buffer = buffer.slice(idx + 1);
          if (!line || line.charAt(0) === ':') continue;
          if (!/^data:/i.test(line)) continue;
          const payload = line.slice(5).trim();
          if (!payload) continue;
          if (payload === '[DONE]') { finished = true; break; }
          let data;
          try { data = JSON.parse(payload); } catch (e) { continue; }
          if (data.error) throw new Error('模型接口返回错误：' + (data.error.message || JSON.stringify(data.error)));
          const choice = data.choices && data.choices[0];
          const piece = choice && choice.delta && choice.delta.content;
          if (piece) {
            reply += piece;
            if (onDelta) onDelta(piece);
          }
        }
        if (finished) break;
      }
    } else {
      const raw = await res.text();
      let data;
      try { data = JSON.parse(raw); } catch (e) { throw new Error('模型接口返回的不是合法 JSON'); }
      const choice = data && data.choices && data.choices[0];
      const full = (choice && ((choice.message && choice.message.content) || choice.text)) || '';
      if (full) {
        reply = full;
        if (onDelta) onDelta(full);
      }
    }

    const out = String(reply).trim();
    if (!out) throw new Error('模型接口没有返回内容');
    return out;
  } catch (e) {
    if (e.name === 'AbortError') {
      if (externalSignal && externalSignal.aborted) {
        const err = new Error('已停止生成');
        err.code = 'CANCELLED';
        throw err;
      }
      throw new Error(`模型响应超时（${cfg.timeout} 秒无新数据）`);
    }
    if (e.cause && e.cause.code === 'ECONNREFUSED') throw new Error(`无法连接模型 API：连接被拒绝（${endpoint}）`);
    if (e.cause && e.cause.code === 'ENOTFOUND') throw new Error(`无法连接模型 API：域名解析失败（${endpoint}）`);
    throw e;
  } finally {
    if (timer) clearTimeout(timer);
    if (externalSignal && onExternalAbort) externalSignal.removeEventListener('abort', onExternalAbort);
  }
}

/* ---------- 生成：统一交给 Agent 服务 ----------
   AI 生成只在 api 子域的 Agent（8787）内发生，这里只做会话、排队与流转发。
   调用方拿不到模型密钥，也无法指定模型或绕过工具/记忆/审核规则。 */
const AGENT_BASE = String(process.env.AGENT_BASE_URL || 'http://127.0.0.1:8787').replace(/\/+$/, '');
const AGENT_TOKEN = String(process.env.AGENT_INTERNAL_TOKEN || '');

async function callAgent(uid, message, onDelta, externalSignal) {
  if (!AGENT_TOKEN) {
    throw new Error('未配置 AGENT_INTERNAL_TOKEN：AI 生成统一由 Agent 服务提供，请补全后重启');
  }
  const controller = new AbortController();
  let onExternalAbort = null;
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else {
      onExternalAbort = () => controller.abort();
      externalSignal.addEventListener('abort', onExternalAbort);
    }
  }

  let reply = '';
  try {
    const res = await fetch(AGENT_BASE + '/api/internal/agent/run', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'X-Internal-Token': AGENT_TOKEN
      },
      body: JSON.stringify({ external_id: String(uid), message: String(message) }),
      signal: controller.signal
    });

    if (!res.ok) {
      const raw = await res.text();
      throw new Error(`Agent 服务返回 ${res.status}：${raw.slice(0, 200)}`);
    }

    const decoder = new TextDecoder();
    let buffer = '';
    for await (const chunk of res.body) {
      buffer += decoder.decode(chunk, { stream: true });
      let idx;
      while ((idx = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, idx).trim();
        buffer = buffer.slice(idx + 1);
        if (!line.startsWith('data:')) continue;
        let data;
        try { data = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
        if (data.type === 'delta' && data.text) {
          reply += data.text;
          if (onDelta) onDelta(data.text);
        } else if (data.type === 'error') {
          const err = new Error(data.message || 'Agent 生成失败');
          err.code = data.code;
          throw err;
        } else if (data.type === 'done' && data.reply && !reply) {
          reply = data.reply;
          if (onDelta) onDelta(reply);
        }
      }
    }

    const out = String(reply).trim();
    if (!out) throw new Error('Agent 没有返回内容');
    return out;
  } catch (e) {
    if (e.name === 'AbortError') {
      if (externalSignal && externalSignal.aborted) {
        const err = new Error('已停止生成');
        err.code = 'CANCELLED';
        throw err;
      }
      throw new Error('Agent 响应超时');
    }
    throw e;
  } finally {
    if (externalSignal && onExternalAbort) externalSignal.removeEventListener('abort', onExternalAbort);
  }
}

/* ---------- 聊天页可选模型列表 ---------- */
app.get('/api/chat/models', (req, res) => {
  const rows = readModelRows().map(r => ({
    slug: r.slug,
    name: r.name_zh || r.slug,
    desc: r.desc_zh || '',
    max_context: parseInt(r.max_context, 10) || 8192
  }));
  const def = pickChatModel('');
  res.json({ models: rows, default: def ? def.slug : '' });
});

app.get('/api/chat/sessions', requireUser, (req, res) => {
  const rows = db.prepare(`SELECT s.id, s.title, s.model, s.created_at, s.updated_at, (SELECT COUNT(*) FROM chat_messages WHERE session_id = s.id) AS msg_count FROM chat_sessions s WHERE s.uid = ? ORDER BY s.updated_at DESC LIMIT 50`).all(req.user.uid);
  res.json({ sessions: rows });
});

// 👇 修改点：新增了最多 100 个对话的限制
app.post('/api/chat/sessions', requireUser, (req, res) => {
  const countRow = db.prepare('SELECT COUNT(*) AS n FROM chat_sessions WHERE uid = ?').get(req.user.uid);
  if (countRow.n >= 100) {
    return res.status(400).json({ error: '您的对话数量已达上限（100个），请删除一些旧对话后再试。' });
  }

  const requested = String(req.body?.model || '').trim();
  const rows = readModelRows();
  const chosen = (requested && rows.find(r => r.slug === requested)) || pickChatModel('');
  const defaultSlug = chosen ? chosen.slug : 'firefly-v1';
  const info = db.prepare(`INSERT INTO chat_sessions (uid, title, model) VALUES (?, '新对话', ?)`).run(req.user.uid, defaultSlug);
  res.json({ ok: true, session: db.prepare('SELECT * FROM chat_sessions WHERE id = ?').get(info.lastInsertRowid) });
});
// 👆 结束

app.patch('/api/chat/sessions/:id', requireUser, (req, res) => {
  const session = db.prepare('SELECT id, title, model FROM chat_sessions WHERE id = ? AND uid = ?')
    .get(req.params.id, req.user.uid);
  if (!session) return res.status(404).json({ error: '会话不存在' });

  let title = session.title;
  if (typeof req.body?.title === 'string') title = String(req.body.title).slice(0, 60);

  let model = session.model;
  const requested = typeof req.body?.model === 'string' ? req.body.model.trim() : '';
  if (requested) {
    const hit = readModelRows().find(r => r.slug === requested);
    if (!hit) return res.status(400).json({ error: '模型不存在' });
    model = hit.slug;
  }

  db.prepare('UPDATE chat_sessions SET title = ?, model = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ? AND uid = ?')
    .run(title, model, req.params.id, req.user.uid);
  res.json({
    ok: true,
    session: db.prepare('SELECT id, title, model, created_at, updated_at FROM chat_sessions WHERE id = ?').get(req.params.id)
  });
});

app.delete('/api/chat/sessions/:id', requireUser, (req, res) => {
  const removeSession = db.transaction(() => {
    const session = db.prepare('SELECT id FROM chat_sessions WHERE id = ? AND uid = ?')
      .get(req.params.id, req.user.uid);
    if (!session) return false;
    db.prepare('DELETE FROM chat_messages WHERE session_id = ?').run(session.id);
    // 兼容未启用分享表 / 状态表的旧数据库，其余错误必须回滚。
    try { db.prepare('DELETE FROM chat_shares WHERE session_id = ?').run(session.id); }
    catch (error) { if (!/no such table: chat_shares/.test(error.message)) throw error; }
    try { db.prepare('DELETE FROM chat_session_states WHERE session_id = ?').run(session.id); }
    catch (error) { if (!/no such table: chat_session_states/.test(error.message)) throw error; }
    db.prepare('DELETE FROM chat_sessions WHERE id = ? AND uid = ?').run(session.id, req.user.uid);
    return true;
  });
  if (!removeSession()) return res.status(404).json({ error: '会话不存在' });
  res.json({ ok: true });
});

app.get('/api/chat/sessions/:id/messages', requireUser, (req, res) => {
  const s = db.prepare('SELECT id, title, model FROM chat_sessions WHERE id = ? AND uid = ?').get(req.params.id, req.user.uid);
  if (!s) return res.status(404).json({ error: '会话不存在' });
  const messages = db.prepare(`SELECT id, role, content, model, created_at FROM chat_messages WHERE session_id = ? ORDER BY id ASC LIMIT 500`).all(req.params.id);
  res.json({ session: s, messages });
});

/* 清空当前会话的消息与状态（保留会话本身） */
app.delete('/api/chat/sessions/:id/messages', requireUser, (req, res) => {
  const s = db.prepare('SELECT id FROM chat_sessions WHERE id = ? AND uid = ?').get(req.params.id, req.user.uid);
  if (!s) return res.status(404).json({ error: '会话不存在' });
  db.transaction(() => {
    db.prepare('DELETE FROM chat_messages WHERE session_id = ?').run(s.id);
    try { db.prepare('DELETE FROM chat_session_states WHERE session_id = ?').run(s.id); }
    catch (error) { if (!/no such table: chat_session_states/.test(error.message)) throw error; }
    db.prepare('UPDATE chat_sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?').run(s.id);
  })();
  res.json({ ok: true });
});

app.post('/api/chat/send', requireUser, (req, res) => {
  const { sessionId, content, verifyToken } = req.body || {};
  const text = String(content || '').trim();
  if (!text) return res.status(400).json({ error: '消息不能为空' });

  /* 聊天总开关关闭：不落库、不排队、不请求模型 API */
  if (!isChatEnabled()) {
    return res.status(403).json({ error: '聊天功能暂时关闭，请稍后再试', code: 'chat_disabled' });
  }

  // ================== 滑块频率验证核心逻辑 ==================
  const now = Date.now();
  const uid = req.user.uid;
  // 获取该用户 10 秒内的发送记录
  const times = (userChatTimes.get(uid) || []).filter(t => now - t < 10000);

  if (times.length >= 3) {
    // 超过3次，检查是否带了 verifyToken
    if (!verifyToken) {
      return res.status(428).json({ error: '请求过于频繁，请完成安全验证' });
    }
    try {
      // 校验主站签发的 verifyToken
      const payload = jwt.verify(verifyToken, JWT_SECRET);
      if (payload.type !== 'captcha') throw new Error('invalid');
      // 验证成功，清空时间记录
      userChatTimes.set(uid, []);
    } catch (e) {
      return res.status(428).json({ error: '人机验证已失效，请重新验证' });
    }
  } else {
    // 没超限，记录本次时间
    times.push(now);
    userChatTimes.set(uid, times);
  }
  // =========================================================

  const session = db.prepare('SELECT id, title, model FROM chat_sessions WHERE id = ? AND uid = ?').get(sessionId, req.user.uid);
  if (!session) return res.status(404).json({ error: '会话不存在' });
  if (!auditText(text)) return res.status(400).json({ error: '您的消息包含敏感词，请修改后再试。' });

  /* 生成统一由 Agent 完成：模型、上下文、人格、记忆都由 Agent 决定，这里只保留展示标签 */
  const modelSlug = session.model || 'firefly-v1';

  const userInfo = db.prepare(`INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'user', ?)`).run(sessionId, text);

  const taskId = 'task_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8);
  const position = taskQueue.size() + 1;

  const task = {
    status: 'waiting', position: position, reply: '', buffered: '',
    sessionId, uid: uid, userInfoId: userInfo.lastInsertRowid, text: text,
    model: modelSlug, fallback: false, cancelled: false,
    aiId: null, emitter: new EventEmitter(),
    controller: new AbortController()
  };
  task.emitter.setMaxListeners(100);
  activeTasks.set(taskId, task);

  taskQueue.enqueue(taskId, async () => {
    const onDelta = piece => {
      task.buffered += piece;
      task.emitter.emit('delta', piece);
    };
    const activeSlug = modelSlug;
    let reply = '';
    try {
      reply = await callAgent(uid, text, onDelta, task.controller.signal);
    } catch (e) {
      if (e && e.code === 'CANCELLED') {
        const partial = String(task.buffered || '').trim();
        let cancelledAiId = null;
        if (partial && auditText(partial)) {
          const info = db.prepare(`INSERT INTO chat_messages (session_id, role, content, model) VALUES (?, 'assistant', ?, ?)`)
            .run(sessionId, partial, activeSlug);
          cancelledAiId = info.lastInsertRowid;
        }
        db.prepare('UPDATE chat_sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?').run(sessionId);
        task.status = 'cancelled';
        task.reply = partial;
        task.aiId = cancelledAiId;
        task.position = 0;
        task.emitter.emit('cancelled', { reply: partial, aiId: cancelledAiId });
        scheduleTaskCleanup(taskId);
        return;
      }

      throw e;
    }

    if (!auditText(reply)) reply = '抱歉，模型生成的内容包含敏感信息，已被系统拦截。';
    const aiInfo = db.prepare(`INSERT INTO chat_messages (session_id, role, content, model) VALUES (?, 'assistant', ?, ?)`).run(sessionId, reply, activeSlug);

    if (session.title === '新对话') {
      db.prepare('UPDATE chat_sessions SET title = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?').run(text.slice(0, 30), sessionId);
    } else {
      db.prepare('UPDATE chat_sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?').run(sessionId);
    }

    /* 对话状态与短期记忆由 Agent 维护，这里不再重复记录 */

    task.status = 'done';
    task.reply = reply;
    task.aiId = aiInfo.lastInsertRowid;
    task.position = 0;
    task.emitter.emit('done', { reply: reply, aiId: task.aiId, model: activeSlug, fallback: task.fallback });
    scheduleTaskCleanup(taskId);
  }, queueHooks(taskId)).catch((e) => {
    if (task.status === 'cancelled') { scheduleTaskCleanup(taskId); return; }
    task.status = 'error';
    task.reply = e.message;
    task.emitter.emit('task-error', e.message);
    scheduleTaskCleanup(taskId);
  });

  res.json({ ok: true, taskId, userMessage: { id: userInfo.lastInsertRowid, role: 'user', content: text } });
});

/* ============================================================
   停止生成
   POST /api/chat/cancel/:taskId
   - 排队中：直接出队并标记取消
   - 生成中：中断上游请求，保留已生成内容
   ============================================================ */
app.post('/api/chat/cancel/:taskId', requireUser, (req, res) => {
  const taskId = req.params.taskId;
  const task = activeTasks.get(taskId);
  if (!task) return res.status(404).json({ error: '任务不存在或已过期' });
  if (task.uid !== req.user.uid) return res.status(403).json({ error: '无权访问该任务' });
  if (task.status === 'done' || task.status === 'error' || task.status === 'cancelled') {
    return res.json({ ok: true, status: task.status });
  }

  task.cancelled = true;
  if (task.status === 'waiting') {
    taskQueue.cancel(taskId);
    task.status = 'cancelled';
    task.position = 0;
    task.estWait = 0;
    task.emitter.emit('cancelled', { reply: '', aiId: null });
    scheduleTaskCleanup(taskId);
    return res.json({ ok: true, status: 'cancelled' });
  }

  if (task.controller) task.controller.abort();
  res.json({ ok: true, status: 'cancelling' });
});

/* ============================================================
   流式输出（SSE）
   GET /api/chat/stream/:taskId
   - 事件：state / delta / done / error
   - 连接时先补发已生成内容，避免晚连接或重连丢字
   ============================================================ */
app.get('/api/chat/stream/:taskId', requireUser, (req, res) => {
  const taskId = req.params.taskId;
  const task = activeTasks.get(taskId);
  if (!task) return res.status(404).json({ error: '任务不存在或已过期' });
  if (task.uid !== req.user.uid) return res.status(403).json({ error: '无权访问该任务' });

  res.writeHead(200, {
    'Content-Type': 'text/event-stream; charset=utf-8',
    'Cache-Control': 'no-cache, no-transform',
    'Connection': 'keep-alive',
    'X-Accel-Buffering': 'no'
  });
  if (res.flushHeaders) res.flushHeaders();

  let closed = false;
  const send = (event, data) => {
    if (closed) return;
    try {
      res.write('event: ' + event + '\ndata: ' + JSON.stringify(data) + '\n\n');
    } catch (e) { finish(); }
  };

  const heartbeat = setInterval(() => {
    if (closed) return;
    try { res.write(': ping\n\n'); } catch (e) { finish(); }
  }, 15000);
  if (heartbeat.unref) heartbeat.unref();

  const onDelta = piece => send('delta', { text: piece });
  const onState = s => send('state', s);
  const cleanup = () => {
    if (closed) return;
    closed = true;
    clearInterval(heartbeat);
    task.emitter.removeListener('delta', onDelta);
    task.emitter.removeListener('state', onState);
    task.emitter.removeListener('done', onDone);
    task.emitter.removeListener('task-error', onError);
    task.emitter.removeListener('cancelled', onCancelled);
  };
  const finish = () => {
    cleanup();
    try { res.end(); } catch (e) {}
  };
  const onDone = d => { send('done', d); finish(); };
  const onError = msg => { send('error', { error: msg }); finish(); };
  const onCancelled = d => { send('cancelled', d || { reply: task.reply || '', aiId: task.aiId || null }); finish(); };

  task.emitter.on('delta', onDelta);
  task.emitter.on('state', onState);
  task.emitter.on('done', onDone);
  task.emitter.on('task-error', onError);
  task.emitter.on('cancelled', onCancelled);
  res.on('close', cleanup);
  res.on('error', cleanup);

  send('state', {
    status: task.status,
    position: task.position || 0,
    estWait: task.status === 'waiting' ? (task.estWait || 0) : 0
  });
  if (task.buffered) send('delta', { text: task.buffered });
  if (task.status === 'done') { send('done', { reply: task.reply, aiId: task.aiId }); finish(); }
  else if (task.status === 'cancelled') { send('cancelled', { reply: task.reply || '', aiId: task.aiId || null }); finish(); }
  else if (task.status === 'error') { send('error', { error: task.reply || '生成失败' }); finish(); }
});

app.get('/api/chat/status/:taskId', requireUser, (req, res) => {
  const task = activeTasks.get(req.params.taskId);
  if (!task) return res.status(404).json({ error: '任务不存在或已过期' });
  if (task.uid !== req.user.uid) return res.status(403).json({ error: '无权访问该任务' });

  const pos = task.status === 'waiting' ? (task.position || 1) : 0;
  const estWait = task.status === 'waiting' ? (task.estWait || 0) : 0;

  res.json({ status: task.status || 'waiting', position: pos, estWait: estWait, reply: task.reply, aiId: task.aiId });
});

/* 排队状态（公开只读，不含任何用户数据）：前端据此显示流畅 / 拥挤 / 繁忙 */
app.get('/api/chat/queue', (req, res) => {
  res.set('Cache-Control', 'no-store');
  res.json(taskQueue.stats());
});

app.get('/health', (req, res) => res.json({ ok: true }));
app.listen(process.env.PORT || 4000, '127.0.0.1', () => console.log(`🚀 Chat Service 已启动`));