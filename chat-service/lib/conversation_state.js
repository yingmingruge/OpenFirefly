'use strict';
/**
 * 对话状态管理（独立模块）。
 * 状态以 JSON 存在 chat_session_states，按会话维护，不依赖无限增长的历史消息。
 * 当前实现为确定性规则（话题、阶段、情绪、疑问、指代对象），不做模型摘要。
 */
const STATE_VERSION = 1;

const EMOTION_LEXICON = [
  ['开心', ['开心', '高兴', '太好了', '哈哈', '笑', '棒', '喜欢']],
  ['难过', ['难过', '伤心', '想哭', '失落', '委屈', '低落']],
  ['生气', ['生气', '气死', '烦', '讨厌', '火大']],
  ['焦虑', ['焦虑', '紧张', '担心', '害怕', '不安']],
  ['疲惫', ['累', '困', '疲惫', '熬夜', '撑不住']],
  ['害羞', ['害羞', '不好意思', '脸红']],
  ['认真', ['认真', '说实话', '重要', '必须', '请你']]
];

const QUESTION_HINTS = ['？', '?', '吗', '呢', '怎么', '为什么', '如何', '哪', '谁', '什么'];
const GREETING_HINTS = ['你好', '在吗', 'hi', 'hello', '早上好', '晚上好', '嗨'];

function emptyState() {
  return {
    version: STATE_VERSION,
    turn_count: 0,
    topic: '',
    recent_topics: [],
    stage: 'greeting',
    emotion: 'neutral',
    open_questions: [],
    answered_questions: [],
    entities: [],
    last_user_message: '',
    last_assistant_message: '',
    summary: null,
    updated_at: null
  };
}

function getState(db, sessionId) {
  try {
    const row = db.prepare('SELECT state_json FROM chat_session_states WHERE session_id = ?').get(sessionId);
    if (!row) return emptyState();
    return Object.assign(emptyState(), JSON.parse(row.state_json));
  } catch (e) {
    return emptyState();
  }
}

function saveState(db, sessionId, state) {
  try {
    db.prepare(`INSERT INTO chat_session_states (session_id, state_json, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(session_id) DO UPDATE SET
                  state_json = excluded.state_json,
                  updated_at = CURRENT_TIMESTAMP`)
      .run(sessionId, JSON.stringify(state));
  } catch (e) {
    console.log('[state] save failed:', e.message);
  }
}

function snippet(text, limit) {
  return String(text || '').replace(/\s+/g, ' ').trim().slice(0, limit || 30);
}

function similar(a, b) {
  if (!a || !b) return false;
  const sa = new Set(a);
  const sb = new Set(b);
  if (!sa.size || !sb.size) return false;
  let hit = 0;
  sa.forEach(ch => { if (sb.has(ch)) hit++; });
  return hit / Math.min(sa.size, sb.size) >= 0.3;
}

function detectEmotion(text) {
  for (const pair of EMOTION_LEXICON) {
    if (pair[1].some(w => text.includes(w))) return pair[0];
  }
  return null;
}

function extractQuestions(text) {
  return String(text || '')
    .split(/(?<=[。！？!?])/)
    .map(s => s.trim())
    .filter(s => s && s.length <= 120 && QUESTION_HINTS.some(h => s.includes(h)))
    .slice(0, 3);
}

function extractEntities(text) {
  const found = [];
  const patterns = [/「([^」]{1,20})」/g, /《([^》]{1,20})》/g, /“([^”]{1,20})”/g, /"([^"]{1,20})"/g, /\b([A-Z][A-Za-z0-9]{2,19})\b/g];
  for (const re of patterns) {
    let m;
    while ((m = re.exec(text)) !== null) {
      const v = String(m[1]).trim();
      if (v && !found.includes(v)) found.push(v);
    }
  }
  return found.slice(0, 10);
}

function updateState(state, userMessage, assistantMessage) {
  const next = Object.assign(emptyState(), state || {});
  const user = String(userMessage || '');
  const prevTopic = next.topic || '';
  const newLabel = snippet(user, 30);

  const switched = !!(prevTopic && newLabel && !similar(prevTopic, newLabel));
  if (switched) {
    const recent = Array.isArray(next.recent_topics) ? next.recent_topics.slice() : [];
    if (!recent.includes(prevTopic)) recent.unshift(prevTopic);
    next.recent_topics = recent.slice(0, 6);
  }
  next.topic = newLabel || prevTopic;

  next.turn_count = (parseInt(next.turn_count, 10) || 0) + 1;

  const lowered = user.toLowerCase();
  if (next.turn_count <= 1 || (user.length <= 12 && GREETING_HINTS.some(h => lowered.includes(h)))) {
    next.stage = 'greeting';
  } else if (QUESTION_HINTS.some(h => user.includes(h)) || user.length >= 80) {
    next.stage = 'discussion';
  } else {
    next.stage = 'daily';
  }

  const emotion = detectEmotion(user);
  if (emotion) next.emotion = emotion;

  const answered = Array.isArray(next.answered_questions) ? next.answered_questions.slice() : [];
  (next.open_questions || []).forEach(q => {
    if (!answered.includes(q)) answered.unshift(q);
  });
  next.answered_questions = answered.slice(0, 10);
  next.open_questions = extractQuestions(user);

  const entities = Array.isArray(next.entities) ? next.entities.slice() : [];
  extractEntities(user).forEach(e => {
    if (!entities.includes(e)) entities.unshift(e);
  });
  next.entities = entities.slice(0, 10);

  next.last_user_message = snippet(user, 200);
  next.last_assistant_message = snippet(assistantMessage, 200);
  next.version = STATE_VERSION;
  next.updated_at = new Date().toISOString();
  return next;
}

function summaryText(state) {
  if (!state) return '';
  const lines = [];
  if (state.topic) lines.push('当前话题：' + state.topic);
  const recent = (state.recent_topics || []).slice(0, 3);
  if (recent.length) lines.push('之前聊过：' + recent.join('；'));
  const stageMap = { greeting: '刚开始打招呼', daily: '日常闲聊', discussion: '认真讨论' };
  lines.push('对话阶段：' + (stageMap[state.stage] || '日常闲聊'));
  const emotionMap = { neutral: '平稳', 开心: '开心', 难过: '有些低落', 生气: '有点生气', 焦虑: '担心', 疲惫: '疲惫', 害羞: '有点害羞', 认真: '认真' };
  lines.push('对方当前情绪：' + (emotionMap[state.emotion] || '平稳'));
  if ((state.open_questions || []).length) lines.push('对方刚问：' + state.open_questions.slice(0, 2).join('；'));
  if ((state.entities || []).length) lines.push('本轮涉及的对象：' + state.entities.slice(0, 5).join('、'));
  if (state.last_user_message) lines.push('上一句对方说：' + state.last_user_message.slice(0, 80));
  return lines.join('\n');
}

module.exports = {
  emptyState,
  getState,
  saveState,
  updateState,
  summaryText
};
