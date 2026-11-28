"""SQLite 向量库：语料切块 + 512 维归一化向量，余弦相似度暴力检索。

数据量级（单用户记忆 < 500 条、原作语料数千块）下，numpy 点积比引入
外部向量数据库更稳：无额外进程、无额外内存占用。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
  id TEXT PRIMARY KEY,
  text TEXT NOT NULL,
  meta TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS vecs (
  doc_id TEXT PRIMARY KEY,
  dim INTEGER NOT NULL,
  data BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_docs_created ON docs(created_at);
"""

_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9]{2,}")


def keyword_tokens(text: str) -> List[str]:
    """中文 2-gram + 英文单词：仅在嵌入不可用时兜底召回。"""
    tokens = _WORD.findall(text or "")
    for block in _CJK.findall(text or ""):
        tokens.extend(block[i : i + 2] for i in range(len(block) - 1))
    return tokens[:200]


class VectorStore:
    def __init__(self, path: Path, read_only: bool = False) -> None:
        self.path = Path(path)
        self.read_only = read_only

    # ---------- 连接 ----------
    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            if not self.path.is_file():
                raise FileNotFoundError(str(self.path))
            uri = f"file:{self.path}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def ensure_schema(self) -> None:
        if self.read_only:
            return
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def finalize_readonly(self) -> None:
        """把库切回 DELETE 日志模式并落盘，之后可以安全 chmod 0444 供只读打开。"""
        if self.read_only or not self.path.is_file():
            return
        conn = self._connect()
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.commit()
        finally:
            conn.close()

    def exists(self) -> bool:
        return self.path.is_file()

    # ---------- 写入 ----------
    def add(
        self,
        text: str,
        vector: np.ndarray,
        meta: Optional[Dict[str, Any]] = None,
        doc_id: Optional[str] = None,
    ) -> str:
        if self.read_only:
            raise PermissionError("store is read-only")
        doc_id = doc_id or uuid.uuid4().hex[:20]
        now = time.time()
        payload = np.asarray(vector, dtype=np.float32).tobytes()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO docs(id, text, meta, created_at, updated_at) VALUES(?,?,?,?,?)",
                (doc_id, text, json.dumps(meta or {}, ensure_ascii=False), now, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO vecs(doc_id, dim, data) VALUES(?,?,?)",
                (doc_id, int(np.asarray(vector).shape[0]), sqlite3.Binary(payload)),
            )
            conn.commit()
        finally:
            conn.close()
        return doc_id

    def update(self, doc_id: str, text: str, vector: np.ndarray, meta: Optional[Dict[str, Any]] = None) -> bool:
        if self.read_only:
            raise PermissionError("store is read-only")
        conn = self._connect()
        try:
            row = conn.execute("SELECT id FROM docs WHERE id=?", (doc_id,)).fetchone()
            if row is None:
                return False
            if meta is None:
                conn.execute(
                    "UPDATE docs SET text=?, updated_at=? WHERE id=?", (text, time.time(), doc_id)
                )
            else:
                conn.execute(
                    "UPDATE docs SET text=?, meta=?, updated_at=? WHERE id=?",
                    (text, json.dumps(meta, ensure_ascii=False), time.time(), doc_id),
                )
            conn.execute(
                "INSERT OR REPLACE INTO vecs(doc_id, dim, data) VALUES(?,?,?)",
                (doc_id, int(np.asarray(vector).shape[0]), sqlite3.Binary(np.asarray(vector, dtype=np.float32).tobytes())),
            )
            conn.commit()
            return True
        finally:
            conn.close()

    def delete(self, doc_id: str) -> bool:
        if self.read_only:
            raise PermissionError("store is read-only")
        conn = self._connect()
        try:
            cur = conn.execute("DELETE FROM docs WHERE id=?", (doc_id,))
            conn.execute("DELETE FROM vecs WHERE doc_id=?", (doc_id,))
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ---------- 读取 ----------
    def get(self, doc_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
        finally:
            conn.close()
        return self._row_to_dict(row) if row else None

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM docs ORDER BY updated_at DESC LIMIT ?", (max(1, limit),)
            ).fetchall()
        finally:
            conn.close()
        return [self._row_to_dict(r) for r in rows]

    def count(self) -> int:
        if not self.path.is_file():
            return 0
        try:
            conn = self._connect()
        except sqlite3.Error:
            return 0
        try:
            return int(conn.execute("SELECT COUNT(*) FROM docs").fetchone()[0])
        except sqlite3.Error:
            return 0
        finally:
            conn.close()

    def all_items(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM docs ORDER BY created_at").fetchall()
        finally:
            conn.close()
        return [self._row_to_dict(r) for r in rows]

    # ---------- 检索 ----------
    def search_vector(self, vector: np.ndarray, limit: int = 6) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        query = np.asarray(vector, dtype=np.float32).reshape(-1)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT d.id, d.text, d.meta, d.created_at, d.updated_at, v.data "
                "FROM docs d JOIN vecs v ON v.doc_id = d.id"
            ).fetchall()
        finally:
            conn.close()
        scored: List[tuple[float, Dict[str, Any]]] = []
        for row in rows:
            vec = np.frombuffer(row["data"], dtype=np.float32)
            if vec.shape[0] != query.shape[0]:
                continue
            score = float(np.dot(vec, query))
            scored.append((score, self._row_to_dict(row)))
        scored.sort(key=lambda item: item[0], reverse=True)
        hits: List[Dict[str, Any]] = []
        for score, item in scored[: max(1, limit)]:
            item["score"] = round(score, 4)
            hits.append(item)
        return hits

    def search_keyword(self, query: str, limit: int = 6) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        tokens = set(keyword_tokens(query))
        if not tokens:
            return []
        scored: List[tuple[float, Dict[str, Any]]] = []
        for item in self.all_items():
            text = item.get("text") or ""
            hit = sum(1 for token in tokens if token in text)
            if hit:
                scored.append((hit / len(tokens), item))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        hits: List[Dict[str, Any]] = []
        for score, item in scored[: max(1, limit)]:
            item["score"] = round(score, 4)
            hits.append(item)
        return hits

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            meta = json.loads(row["meta"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return {
            "id": row["id"],
            "text": row["text"],
            "meta": meta,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
