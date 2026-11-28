"""人格档案加载器。

人格内容存放在 data/persona/firefly_persona.md，业务代码只负责读取与组装，
不硬编码人格规则。文件按 mtime 缓存，修改后无需重启即可生效。
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.core.config import get_settings

logger = logging.getLogger(__name__)


@dataclass
class PersonaProfile:
    name: str
    content: str
    path: str
    checksum: str
    version: str
    is_draft: bool
    loaded: bool


_cache: dict[str, tuple[float, PersonaProfile]] = {}


def _parse_version(text: str) -> str:
    m = re.search(r"<!--\s*version:\s*([\w.\-]+)\s*-->", text)
    return m.group(1) if m else "unknown"


def load_persona() -> PersonaProfile:
    settings = get_settings()
    path: Path = settings.persona_file
    if not path.exists():
        logger.error("persona file missing: %s", path)
        return PersonaProfile(
            name="Firefly",
            content="你正在扮演《崩坏：星穹铁道》中的流萤。人格档案缺失，请以自然、克制的语气回应，不要编造原作设定。",
            path=str(path),
            checksum="",
            version="fallback",
            is_draft=True,
            loaded=False,
        )

    mtime = path.stat().st_mtime
    cached = _cache.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]

    text = path.read_text(encoding="utf-8")
    if len(text) > settings.persona_max_chars:
        text = text[: settings.persona_max_chars] + "\n\n[人格档案超出长度上限，已截断]"
    profile = PersonaProfile(
        name="Firefly",
        content=text,
        path=str(path),
        checksum=hashlib.sha256(text.encode("utf-8")).hexdigest()[:12],
        version=_parse_version(text),
        is_draft="待完善" in text or "待审核" in text,
        loaded=True,
    )
    _cache[str(path)] = (mtime, profile)
    return profile


def persona_meta() -> dict:
    p = load_persona()
    return {
        "name": p.name,
        "version": p.version,
        "checksum": p.checksum,
        "status": "draft" if p.is_draft else "reviewed",
        "loaded": p.loaded,
    }
