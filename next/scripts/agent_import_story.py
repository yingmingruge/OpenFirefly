"""导入原作剧情语料到共享只读向量库。

用法：
    PYTHONPATH=. ./venv/bin/python scripts/agent_import_story.py <文件或目录> [--title 标题] [--replace]
    PYTHONPATH=. ./venv/bin/python scripts/agent_import_story.py --stats

约定：
- 库固定在 data/agent/story/story.db，所有用户只读共享；
- 按空行分段、约 500 字切块（80 字重叠），每条保存来源与序号；
- 默认增量导入（同一段内容按哈希去重），--replace 先清空重建。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path
from typing import Iterable, List

from app.agent.embedding import get_embedder
from app.agent.paths import story_store_path
from app.agent.vector_store import VectorStore

CHUNK_CHARS = 500
OVERLAP_CHARS = 80
SUFFIXES = {".md", ".txt", ".text", ".markdown"}


def read_files(target: Path) -> Iterable[tuple[str, str]]:
    if target.is_file():
        yield target.name, target.read_text(encoding="utf-8", errors="ignore")
        return
    for path in sorted(target.rglob("*")):
        if path.is_file() and path.suffix.lower() in SUFFIXES:
            yield str(path.relative_to(target)), path.read_text(encoding="utf-8", errors="ignore")


def chunk_text(text: str, size: int = CHUNK_CHARS, overlap: int = OVERLAP_CHARS) -> List[str]:
    """先按空行分段，再合并到接近 size；超长段落硬切，块间保留 overlap。"""
    paragraphs = [p.strip() for p in text.replace("\r\n", "\n").split("\n\n") if p.strip()]
    chunks: List[str] = []
    buffer = ""
    for paragraph in paragraphs:
        if len(paragraph) > size:
            if buffer:
                chunks.append(buffer)
                buffer = ""
            start = 0
            while start < len(paragraph):
                chunks.append(paragraph[start : start + size])
                start += size - overlap
            continue
        if len(buffer) + len(paragraph) + 2 > size:
            chunks.append(buffer)
            tail = buffer[-overlap:] if overlap and len(buffer) > overlap else ""
            buffer = (tail + "\n\n" + paragraph).strip()
        else:
            buffer = (buffer + "\n\n" + paragraph).strip() if buffer else paragraph
    if buffer:
        chunks.append(buffer)
    return [c.strip() for c in chunks if len(c.strip()) >= 20]


def doc_id_for(source: str, index: int, content: str) -> str:
    digest = hashlib.sha256(f"{source}:{index}:{content}".encode("utf-8")).hexdigest()
    return "st_" + digest[:20]


def main() -> int:
    parser = argparse.ArgumentParser(description="导入原作剧情到共享向量库")
    parser.add_argument("target", nargs="?", help="文本/目录路径")
    parser.add_argument("--title", default="", help="来源标题（默认取文件名）")
    parser.add_argument("--replace", action="store_true", help="清空后重建")
    parser.add_argument("--stats", action="store_true", help="只统计当前库")
    args = parser.parse_args()

    path = story_store_path()
    store = VectorStore(path)
    if args.stats:
        print(f"story_db={path} chunks={store.count()}")
        return 0

    if not args.target:
        parser.print_help()
        return 2
    target = Path(args.target).expanduser()
    if not target.exists():
        print(f"路径不存在：{target}")
        return 2

    embedder = get_embedder()
    if not embedder.available:
        print(f"嵌入模型不可用：{embedder.status}")
        return 3

    if args.replace and path.exists():
        backup = path.with_suffix(".db.bak")
        path.replace(backup)
        print(f"已备份旧库到 {backup}")

    store = VectorStore(path)
    store.ensure_schema()
    existing = {item["id"] for item in store.all_items()}
    print(f"目标库：{path}，已有 {len(existing)} 条")

    added = 0
    for name, text in read_files(target):
        title = args.title or Path(name).stem
        chunks = chunk_text(text)
        vectors = embedder.embed(chunks) if chunks else []
        for index, chunk in enumerate(chunks):
            doc_id = doc_id_for(name, index, chunk)
            if doc_id in existing:
                continue
            store.add(
                chunk,
                vectors[index],
                meta={"source": name, "title": title, "index": index},
                doc_id=doc_id,
            )
            added += 1
        print(f"  {name}: 切块 {len(chunks)}，累计新增 {added}")
    print(f"完成：新增 {added} 条，当前共 {store.count()} 条")

    # 只读共享：切回 DELETE 日志模式后设为 0444，剩余 -wal/-shm 一并清理
    store.finalize_readonly()
    try:
        os.chmod(path, 0o444)
        for suffix in ("-wal", "-shm"):
            side = Path(str(path) + suffix)
            if side.exists():
                side.unlink()
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
