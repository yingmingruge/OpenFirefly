"""用户自填 API Key 的加密存储。

环境里没有 cryptography 依赖，这里用标准库实现：
- 密钥由 `WALLET_KEY_SECRET`（缺省时退回内部令牌）经 SHA-256 派生；
- 每份密文随机 16 字节 nonce，HMAC-SHA256 作计数器生成密钥流（PRF-CTR），异或加密；
- 附 16 字节 HMAC 校验标签，解密前先比对，密文被改动直接失败。

只用于本机落库，密钥不会写日志、不会进接口响应。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os

from app.core.config import get_settings

PREFIX = "v1:"
NONCE_LEN = 16
TAG_LEN = 16


def _master_key() -> bytes:
    settings = get_settings()
    raw = (settings.wallet_key_secret or "").strip() or (settings.agent_internal_token or "").strip()
    if not raw:
        raise RuntimeError("wallet_key_secret_missing")
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(key, b"enc" + nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt(plain: str) -> str:
    key = _master_key()
    nonce = os.urandom(NONCE_LEN)
    data = plain.encode("utf-8")
    stream = _keystream(key, nonce, len(data))
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(key, b"mac" + nonce + cipher, hashlib.sha256).digest()[:TAG_LEN]
    return PREFIX + base64.b64encode(nonce + tag + cipher).decode("ascii")


def decrypt(token: str) -> str:
    if not token.startswith(PREFIX):
        raise ValueError("unsupported cipher text")
    raw = base64.b64decode(token[len(PREFIX) :].encode("ascii"))
    if len(raw) < NONCE_LEN + TAG_LEN:
        raise ValueError("cipher text too short")
    key = _master_key()
    nonce, tag, cipher = raw[:NONCE_LEN], raw[NONCE_LEN : NONCE_LEN + TAG_LEN], raw[NONCE_LEN + TAG_LEN :]
    expected = hmac.new(key, b"mac" + nonce + cipher, hashlib.sha256).digest()[:TAG_LEN]
    if not hmac.compare_digest(tag, expected):
        raise ValueError("cipher text damaged")
    stream = _keystream(key, nonce, len(cipher))
    return bytes(a ^ b for a, b in zip(cipher, stream)).decode("utf-8")


def hint_of(plain: str) -> str:
    """只保留尾部 4 位用于提示，形如 ...abcd。"""
    text = (plain or "").strip()
    return ("..." + text[-4:]) if len(text) >= 12 else "..."
