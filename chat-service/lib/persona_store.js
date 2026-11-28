'use strict';
/**
 * 全局人格档案读取。
 * 文件：data/persona/firefly_persona.md（可直接编辑，按 mtime 热加载）
 * 文件缺失时使用内置兜底人格。
 */
const fs = require('fs');
const path = require('path');

const PERSONA_FILE = path.join(__dirname, '..', 'data', 'persona', 'firefly_persona.md');

const FALLBACK = '你是「流萤」（Firefly），来自《崩坏：星穹铁道》的角色。请用亲切自然的语气回答，默认使用简体中文；回答保持简洁，不要编造事实。';

let cache = { mtime: 0, text: FALLBACK };

function loadPersona() {
  try {
    const st = fs.statSync(PERSONA_FILE);
    if (st.mtimeMs !== cache.mtime) {
      const raw = fs.readFileSync(PERSONA_FILE, 'utf8').trim();
      cache = { mtime: st.mtimeMs, text: raw || FALLBACK };
    }
    return cache.text;
  } catch (e) {
    return FALLBACK;
  }
}

module.exports = { loadPersona, PERSONA_FILE, FALLBACK };
