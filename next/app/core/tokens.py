"""Token 估算工具。

未使用第三方 tokenizer：按中日韩字符 1 token、其他字符约 4 字符 1 token 估算，
结果偏保守（预算不会被突破），但不等同于官方计费口径。
"""
from __future__ import annotations

import math

_CJK_RANGES = (
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x3040, 0x30FF),
    (0xAC00, 0xD7AF),
    (0xFF00, 0xFFEF),
)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = 0
    other = 0
    for ch in text:
        if _is_cjk(ch):
            cjk += 1
        elif ch.isspace():
            other += 1
        else:
            other += 1
    return cjk + math.ceil(other / 4)


def estimate_messages_tokens(messages: list[dict]) -> int:
    # 每条消息额外 4 token 的结构开销
    return sum(estimate_tokens(str(m.get("content", ""))) + 4 for m in messages)
