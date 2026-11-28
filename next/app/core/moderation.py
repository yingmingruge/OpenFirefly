"""内容审核：输入拦截 + 输出打码。

与 `guard`（防破甲）分工不同：
- guard 防的是"让模型违背规则"的提示注入；
- moderation 管的是"内容本身不该出现"的违规词与引流广告。

词表文件（默认 data/moderation/blocked.txt）每行一个词，`#` 开头为注释，
按 mtime 热加载，改文件即生效，无需重启。词表为空时只保留内置的引流广告规则。
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import List, Optional, Tuple

from app.agent.guard import normalize
from app.core.config import get_settings

logger = logging.getLogger(__name__)

# 内置规则：只针对明确的引流/广告话术，避免误伤正常对话
_BUILTIN: List[Tuple[str, re.Pattern]] = [
    (
        "ad_contact",
        re.compile(
            r"(加|扫|私(聊|信)?|联系)\s*(微信|vx|weixin|qq|企鹅|电报|telegram|whatsapp)"
            r"\s*[:：]?\s*[A-Za-z0-9_\-]{3,}",
            re.I,
        ),
    ),
    (
        "ad_group",
        re.compile(r"(进|加)\s*(群|频道)\s*[:：]\s*[A-Za-z0-9_\-]{4,}", re.I),
    ),
]

MASK_CHAR = "＊"
MAX_WORD_LEN = 32


def _words_path() -> Path:
    return get_settings().moderation_words_file


_cache: Tuple[float, List[str]] = (0.0, [])


def load_words() -> List[str]:
    """按 mtime 缓存词表；文件不存在时返回空表。"""
    global _cache
    path = _words_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _cache = (0.0, [])
        return []
    if mtime == _cache[0]:
        return _cache[1]
    words: List[str] = []
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            line = normalize(line)
            if line and len(line) <= MAX_WORD_LEN:
                words.append(line)
    except OSError:
        logger.warning("审核词表读取失败：%s", path)
    # 长词优先，避免短词先替换导致长词漏检
    words.sort(key=len, reverse=True)
    _cache = (mtime, words)
    return words


def check_input(text: str) -> Optional[str]:
    """返回命中的类别；None 表示通过。"""
    settings = get_settings()
    if not settings.moderation_enabled or not text:
        return None
    body = normalize(text)
    for name, pattern in _BUILTIN:
        if pattern.search(body):
            return name
    for word in load_words():
        if word and word in body:
            return "blocked_word"
    return None


def mask(text: str) -> Tuple[str, int]:
    """把违规词替换成等长掩码，返回 (结果, 命中数)。"""
    settings = get_settings()
    if not settings.moderation_enabled or not text:
        return text, 0
    out = text
    hits = 0
    for word in load_words():
        if word and word in out:
            hits += out.count(word)
            out = out.replace(word, MASK_CHAR * len(word))
    return out, hits


class StreamMasker:
    """流式输出打码：词被 chunk 切开时也不漏出。

    扣住尾部最长词长度减一的字符，等后续 chunk 到齐再判定。
    """

    def __init__(self) -> None:
        self._buf = ""
        self._hold = max((len(w) for w in load_words()), default=1) - 1

    def feed(self, text: str) -> str:
        self._buf += text or ""
        if len(self._buf) <= self._hold:
            return ""
        cut = len(self._buf) - self._hold
        emit, self._buf = self._buf[:cut], self._buf[cut:]
        return mask(emit)[0]

    def flush(self) -> str:
        out = mask(self._buf)[0]
        self._buf = ""
        return out
