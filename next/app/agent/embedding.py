"""本地嵌入：bge-small-zh-v1.5（int8 ONNX，CPU 单线程）。

选它的原因：DeepSeek 没有 embeddings 接口；服务器仅 2G 内存，
本地量化模型常驻约 100MB、单条 3~5ms，零费用且不出网。
模型文件缺失或加载失败时 `available` 为 False，调用方必须降级为
关键词检索并明确告知，不允许伪造向量结果。
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Iterable, List, Optional

import numpy as np

logger = logging.getLogger(__name__)

MAX_SEQ_LEN = 512
DIM = 512


class EmbeddingUnavailable(RuntimeError):
    pass


class Embedder:
    def __init__(self, model_dir: Path) -> None:
        self.model_dir = Path(model_dir)
        self._session = None
        self._tokenizer = None
        self._inputs: set[str] = set()
        self._lock = threading.Lock()
        self._last_error = ""

    # ---------- 加载 ----------
    def _ensure(self) -> None:
        if self._session is not None:
            return
        with self._lock:
            if self._session is not None:
                return
            onnx_path = self.model_dir / "model_quantized.onnx"
            tok_path = self.model_dir / "tokenizer.json"
            if not onnx_path.is_file() or not tok_path.is_file():
                self._last_error = "embedding_model_missing"
                raise EmbeddingUnavailable(self._last_error)
            try:
                import onnxruntime as ort
                from tokenizers import Tokenizer

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 1
                opts.inter_op_num_threads = 1
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                session = ort.InferenceSession(
                    str(onnx_path), sess_options=opts, providers=["CPUExecutionProvider"]
                )
                tokenizer = Tokenizer.from_file(str(tok_path))
                tokenizer.enable_truncation(MAX_SEQ_LEN)
                tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
            except Exception as exc:  # pragma: no cover - 环境缺失
                self._last_error = f"embedding_load_failed:{type(exc).__name__}"
                logger.error("embedding load failed: %s", type(exc).__name__)
                raise EmbeddingUnavailable(self._last_error) from exc
            self._session = session
            self._tokenizer = tokenizer
            self._inputs = {item.name for item in session.get_inputs()}
            self._last_error = ""
            logger.info("embedding model loaded: %s", self.model_dir)

    @property
    def available(self) -> bool:
        try:
            self._ensure()
            return True
        except EmbeddingUnavailable:
            return False

    @property
    def status(self) -> dict:
        available = self.available  # 首次调用会触发加载，失败时带出真实原因
        return {
            "available": available,
            "model": "bge-small-zh-v1.5-int8",
            "dim": DIM,
            "error": self._last_error,
        }

    # ---------- 推理 ----------
    def embed(self, texts: Iterable[str], batch_size: int = 16) -> np.ndarray:
        self._ensure()
        items: List[str] = []
        for text in texts:
            cleaned = (text or "").strip()
            items.append(cleaned[:2000] if cleaned else "空")
        if not items:
            return np.zeros((0, DIM), dtype=np.float32)

        vectors: List[np.ndarray] = []
        for start in range(0, len(items), batch_size):
            batch = items[start : start + batch_size]
            encoded = self._tokenizer.encode_batch(batch)  # type: ignore[union-attr]
            ids = np.asarray([e.ids for e in encoded], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in encoded], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, feed)[0]  # type: ignore[union-attr]
            cls = hidden[:, 0, :].astype(np.float32)
            norm = np.linalg.norm(cls, axis=1, keepdims=True)
            norm[norm == 0] = 1.0
            vectors.append(cls / norm)
        return np.vstack(vectors).astype(np.float32)

    def embed_one(self, text: str) -> Optional[np.ndarray]:
        try:
            return self.embed([text])[0]
        except EmbeddingUnavailable:
            return None


_embedder: Optional[Embedder] = None


def get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        from app.core.config import get_settings

        _embedder = Embedder(get_settings().agent_embedding_path)
    return _embedder


def reset_embedder() -> None:
    """测试用：重新按当前配置加载。"""
    global _embedder
    _embedder = None
