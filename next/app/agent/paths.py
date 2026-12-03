"""Agent 目录布局：固定位置、按用户隔离、路径只由服务端决定。

    data/agent/
      story/story.db            原作剧情向量库（共享、只读）
      models/...                本地嵌入模型
      guide.md                  使用指南（共享，所有用户同一份）
      commands.json             可用命令清单（共享，由代码生成）
      users/<user_id>/          每个用户独立目录（只放该用户的记忆）
        memory.db               用户记忆向量库（读写）
        shortterm.db            短期记忆向量库（压缩结果，读写）
"""
from __future__ import annotations

import re
from pathlib import Path

from app.core.config import get_settings

WORKSPACE_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
WORKSPACE_NAME_MAX = 64
DEFAULT_WORKSPACE_NAME = "default"


def workspace_name_for(user_id: str) -> str:
    """把 user_id 收敛成安全目录名：只保留字母、数字、下划线、短横线。"""
    name = WORKSPACE_NAME_UNSAFE.sub("", user_id or "")[:WORKSPACE_NAME_MAX].strip("-_")
    return name or DEFAULT_WORKSPACE_NAME


def agent_root() -> Path:
    return get_settings().agent_root


def story_store_path() -> Path:
    return get_settings().agent_story_root / "story.db"


def user_dir(user_id: str) -> Path:
    """用户目录必须落在 agent_root/users 下，越界直接报错。"""
    root = agent_root() / "users"
    target = (root / workspace_name_for(user_id)).resolve()
    base = root.resolve()
    if target == base or base not in target.parents:
        raise ValueError("agent user path escaped root")
    return target


def agent_guide_file() -> Path:
    return agent_root() / "guide.md"


def agent_commands_file() -> Path:
    return agent_root() / "commands.json"


def user_memory_store(user_id: str) -> Path:
    return user_dir(user_id) / "memory.db"


def user_shortterm_store(user_id: str) -> Path:
    return user_dir(user_id) / "shortterm.db"
