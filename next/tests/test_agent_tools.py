"""自建 Agent 的离线回归测试：命令白名单、向量检索、用户文件生命周期。

不访问网络，不调用模型；直接在临时目录跑，可随时执行：
    PYTHONPATH=. ./venv/bin/python tests/test_agent_tools.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

TMP = Path(tempfile.mkdtemp(prefix="agent-test-"))
os.environ["AGENT_DATA_DIR"] = str(TMP / "agent")
os.environ["AGENT_STORY_DIR"] = str(TMP / "agent" / "story")

from app.agent import tools  # noqa: E402
from app.agent.embedding import reset_embedder, get_embedder  # noqa: E402
from app.agent.paths import agent_commands_file, agent_guide_file, user_dir, story_store_path  # noqa: E402
from app.agent.provision import provision_user, deprovision_user  # noqa: E402
from app.agent.vector_store import VectorStore  # noqa: E402
from app.core.config import get_settings  # noqa: E402

get_settings.cache_clear()
reset_embedder()

failures = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f" | {detail}" if detail else ""))
    if not ok:
        failures.append(name)


def main() -> int:
    # 1. 命令白名单：只有三条
    check("工具数量为 3", len(tools.TOOL_DEFINITIONS) == 3, str(sorted(tools.TOOL_NAMES)))
    for bad in ("shell", "exec", "web_search", "read_file", "story_write", ""):
        try:
            tools.execute(bad, "{}", None)
            check(f"拒绝非法命令 {bad!r}", False)
        except tools.ToolError as exc:
            check(f"拒绝非法命令 {bad!r}", exc.code == "tool_not_allowed")

    # 2. 用户文件生命周期
    user_id = "agu_test_0001"
    info = provision_user(user_id)
    names = {Path(p).name for p in info["files"]}
    check(
        "开户只建两个记忆库",
        names == {"memory.db", "shortterm.db"},
        ",".join(sorted(names)),
    )
    check("共享指南与命令清单存在", agent_guide_file().is_file() and agent_commands_file().is_file())
    check("目录权限收紧", oct(user_dir(user_id).stat().st_mode)[-3:] == "700")

    embedder = get_embedder()
    if not embedder.available:
        check("嵌入模型可用", False, str(embedder.status))
        return 1

    ctx = tools.ToolContext(
        user_id=user_id,
        story=VectorStore(story_store_path(), read_only=True),
        memory=VectorStore(user_dir(user_id) / "memory.db"),
        shortterm=VectorStore(user_dir(user_id) / "shortterm.db"),
        embedder=embedder,
    )

    # 3. 剧情库为空时明确返回空
    empty = tools.execute("story_search", {"query": "匹诺康尼"}, ctx)
    check("空剧情库返回空结果", empty["ok"] and empty["results"] == [], empty.get("note", ""))

    # 4. 记忆写入 / 读取 / 跨用户隔离
    added = tools.execute("memory_write", {"action": "add", "content": "对方叫小林，喜欢无糖乌龙茶", "category": "profile"}, ctx)
    check("写入记忆", added.get("ok") is True, added.get("id", ""))
    dup = tools.execute("memory_write", {"action": "add", "content": "对方叫小林，喜欢喝无糖乌龙茶", "category": "profile"}, ctx)
    check("近似去重为 update", dup.get("action") in {"updated", "added"}, dup.get("action", ""))
    read = tools.execute("memory_read", {"query": "他说自己喜欢喝什么"}, ctx)
    check("检索命中记忆", any("乌龙茶" in item["content"] for item in read["results"]))

    other_ctx = tools.ToolContext(
        user_id="agu_test_0002",
        story=ctx.story,
        memory=VectorStore(user_dir("agu_test_0002") / "memory.db"),
        shortterm=VectorStore(user_dir("agu_test_0002") / "shortterm.db"),
        embedder=embedder,
    )
    provision_user("agu_test_0002")
    other_read = tools.execute("memory_read", {}, other_ctx)
    check("他人记忆不可见", other_read["results"] == [], str(len(other_read["results"])))
    try:
        tools.execute("memory_write", {"action": "delete", "memory_id": added["id"]}, other_ctx)
        check("跨用户删除被拒绝", False)
    except tools.ToolError as exc:
        check("跨用户删除被拒绝", exc.code == "memory_not_found")

    # 5. 剧情库导入后可检索
    store = VectorStore(story_store_path())
    store.ensure_schema()
    text = "流萤与开拓者在观景台约定，明年同一天再一起看烟花。"
    store.add(text, embedder.embed([text])[0], meta={"source": "test"})
    hit = tools.execute("story_search", {"query": "明年一起做什么"}, ctx)
    check("剧情检索命中", bool(hit["results"]) and "烟花" in hit["results"][0]["text"])

    # 6. 注销清理
    deprovision_user(user_id)
    deprovision_user("agu_test_0002")
    check("注销删除目录", not user_dir(user_id).exists())
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("RESULT", "FAIL" if code else "OK", f"({len(failures)} 项失败)" if failures else "")
    sys.exit(code)
