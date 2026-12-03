"""模型调用层（DeepSeek / OpenAI 兼容 Chat Completions）。

- 密钥只从环境变量读取，绝不进入响应或日志。
- 通过 BaseChatModel 抽象，后续更换供应商不影响人格、记忆、知识库模块。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx

from app.core.config import Settings, get_settings
from app.core.site_config import get_chat_targets

logger = logging.getLogger(__name__)


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # DeepSeek 前缀缓存命中的输入 token（命中部分单价约 1/10）
    cache_hit_tokens: int = 0

    def as_dict(self) -> Dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "cache_hit_tokens": self.cache_hit_tokens,
        }


@dataclass
class StreamChunk:
    delta: str = ""
    reasoning: str = ""
    usage: Optional[Usage] = None
    finish_reason: Optional[str] = None
    # 工具调用的增量片段：{"index":0,"id":"call_x","name":"...","arguments":"..."}
    tool_call: Optional[Dict[str, Any]] = None


class ModelError(Exception):
    """对外只用 code + 安全文案，避免泄漏上游响应中的敏感内容。"""

    def __init__(self, code: str, message: str, status_code: int = 502, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable


class BaseChatModel(ABC):
    name: str = "base"

    @abstractmethod
    async def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        api_key: str = "",
    ) -> AsyncIterator[StreamChunk]:
        ...

    @abstractmethod
    async def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        json_mode: bool = False,
    ) -> tuple[str, Usage, Optional[str]]:
        ...

    @abstractmethod
    async def list_models(self) -> List[str]:
        ...


class DeepSeekChatModel(BaseChatModel):
    name = "deepseek"

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()
        self.base_url = self.settings.deepseek_base_url.rstrip("/")
        self.fallback_base = (self.settings.deepseek_base_url_fallback or "").strip().rstrip("/") or self.base_url
        self.model = self.settings.deepseek_model
        self._key = ""  # 密钥只在后台维护，运行时从 site_config 读取

    def _current_targets(self) -> List[Dict[str, str]]:
        """后台「模型」页里的主力 + 全局兜底，按顺序返回。"""
        return get_chat_targets()

    def _targets_for(self, api_key: str = "") -> List[Dict[str, str]]:
        """用户自填 Key 时直连 DeepSeek 官方地址，不走平台中转，也不占平台额度。"""
        key = (api_key or "").strip()
        if key:
            return [
                {
                    "key": key,
                    "base": self.settings.deepseek_base_url.rstrip("/"),
                    "model": self.settings.deepseek_model,
                    "role": "user",
                }
            ]
        return self._current_targets()

    # ---------- 内部工具 ----------
    def _headers(self, key: str = "") -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {key or self._key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _payload(
        self,
        messages: List[Dict[str, Any]],
        *,
        stream: bool,
        temperature: Optional[float],
        max_tokens: Optional[int],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        model: Optional[str] = None,
        json_mode: bool = False,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": model or self.model,
            "messages": messages,
            "stream": stream,
            "temperature": self.settings.model_temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.settings.model_max_output_tokens,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        if json_mode:
            # DeepSeek 支持 JSON 输出模式；提示词里仍要出现 "json" 字样
            payload["response_format"] = {"type": "json_object"}
        if stream:
            payload["stream_options"] = {"include_usage": True}
        return payload

    @staticmethod
    def _map_status(status_code: int) -> tuple[str, str, bool]:
        if status_code == 401:
            return "invalid_api_key", "模型服务鉴权失败", False
        if status_code == 402:
            return "insufficient_balance", "模型服务余额不足", False
        if status_code == 429:
            return "upstream_rate_limited", "模型服务繁忙，请稍后重试", True
        if 400 <= status_code < 500:
            return "invalid_request", "模型请求参数有误", False
        return "upstream_error", "模型服务暂时不可用", True

    @staticmethod
    def _error_detail(body: str) -> str:
        """仅提取上游 error.message 文本，截断后写入日志，不含鉴权信息。"""
        try:
            data = json.loads(body)
            msg = (data.get("error") or {}).get("message") or data.get("message") or ""
            return str(msg)[:200]
        except Exception:
            return ""

    async def _raise_for_response(self, response: httpx.Response) -> None:
        body = ""
        try:
            body = (await response.aread()).decode("utf-8", "ignore")
        except Exception:
            pass
        code, message, retryable = self._map_status(response.status_code)
        detail = self._error_detail(body)
        logger.warning(
            "model upstream error status=%s code=%s detail=%s",
            response.status_code,
            code,
            detail or "-",
        )
        raise ModelError(code, message, status_code=502 if response.status_code >= 500 else response.status_code, retryable=retryable)

    @staticmethod
    def _usage_from(data: Dict[str, Any]) -> Optional[Usage]:
        raw = data.get("usage")
        if not raw:
            return None
        details = raw.get("prompt_tokens_details") or {}
        hit = raw.get("prompt_cache_hit_tokens")
        if hit is None:
            hit = details.get("cached_tokens") or 0
        return Usage(
            prompt_tokens=int(raw.get("prompt_tokens") or 0),
            completion_tokens=int(raw.get("completion_tokens") or 0),
            total_tokens=int(raw.get("total_tokens") or 0),
            cache_hit_tokens=int(hit or 0),
        )

    # ---------- 接口实现 ----------
    async def stream_chat(
        self,
        messages: List[Dict[str, Any]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        api_key: str = "",
    ) -> AsyncIterator[StreamChunk]:
        targets = self._targets_for(api_key)
        if not targets:
            raise ModelError("missing_api_key", "后台未配置聊天 API 密钥", status_code=503)

        if api_key:
            # 用户自己的 Key 失败就如实返回鉴权/余额问题，不切到平台 Key 替用户买单
            targets = targets[:1]

        timeout = httpx.Timeout(
            connect=10.0,
            read=self.settings.model_timeout_seconds,
            write=30.0,
            pool=10.0,
        )

        attempts = max(self.settings.model_max_retries + 1, len(targets))
        last_error: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            emitted = False
            target = targets[min(attempt - 1, len(targets) - 1)]
            key = target.get("key", "")
            base = target.get("base", "").rstrip("/")
            url = f"{base}/chat/completions"
            payload = self._payload(
                messages,
                stream=True,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=tools,
                tool_choice=tool_choice,
                model=target.get("model") or None,
            )
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    async with client.stream(
                        "POST", url, headers=self._headers(key), json=payload
                    ) as response:
                        if response.status_code != 200:
                            await self._raise_for_response(response)
                        async for line in response.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            data_str = line[5:].strip()
                            if not data_str or data_str == "[DONE]":
                                continue
                            try:
                                data = json.loads(data_str)
                            except json.JSONDecodeError:
                                continue
                            usage = self._usage_from(data)
                            choices = data.get("choices") or []
                            if not choices:
                                if usage:
                                    yield StreamChunk(usage=usage)
                                continue
                            choice = choices[0] or {}
                            delta_obj = choice.get("delta") or {}
                            delta = delta_obj.get("content") or ""
                            reasoning = delta_obj.get("reasoning_content") or ""
                            finish = choice.get("finish_reason")
                            if delta:
                                emitted = True
                                yield StreamChunk(delta=delta)
                            if reasoning:
                                yield StreamChunk(reasoning=reasoning)
                            for call in delta_obj.get("tool_calls") or []:
                                function = call.get("function") or {}
                                emitted = True
                                yield StreamChunk(
                                    tool_call={
                                        "index": call.get("index", 0),
                                        "id": call.get("id") or "",
                                        "name": function.get("name") or "",
                                        "arguments": function.get("arguments") or "",
                                    }
                                )
                            if usage:
                                yield StreamChunk(usage=usage)
                            if finish:
                                yield StreamChunk(finish_reason=finish)
                return
            except ModelError as exc:
                if emitted or attempt >= attempts:
                    raise
                logger.warning("model stream error %s attempt=%s/%s, switching to fallback", exc.code, attempt, attempts)
                continue
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = exc
                logger.warning("model stream network error attempt=%s/%s type=%s", attempt, attempts, type(exc).__name__)
                if emitted or attempt >= attempts:
                    raise ModelError("timeout", "模型响应超时，请稍后再试", retryable=True) from exc
                await asyncio.sleep(0.6 * attempt)
            except ModelError as exc:
                if emitted or attempt >= attempts:
                    raise
                logger.warning("model stream error %s attempt=%s/%s, switching to fallback", exc.code, attempt, attempts)
                continue
            except Exception as exc:  # pragma: no cover - 兜底
                logger.exception("model stream unexpected error: %s", type(exc).__name__)
                raise ModelError("internal_model_error", "模型调用出现异常", status_code=500) from exc
        if last_error:
            raise ModelError("timeout", "模型响应超时，请稍后再试", retryable=True)

    async def complete(
        self,
        messages: List[Dict[str, str]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        json_mode: bool = False,
    ) -> tuple[str, Usage, Optional[str]]:
        targets = self._current_targets()
        if not targets:
            raise ModelError("missing_api_key", "后台未配置聊天 API 密钥", status_code=503)
        timeout = httpx.Timeout(connect=10.0, read=self.settings.model_timeout_seconds, write=30.0, pool=10.0)
        data: Dict[str, Any] = {}
        for index, target in enumerate(targets):
            key = target.get("key", "")
            base = target.get("base", "").rstrip("/")
            url = f"{base}/chat/completions"
            payload = self._payload(
                messages,
                stream=False,
                temperature=temperature,
                max_tokens=max_tokens,
                model=target.get("model") or None,
                json_mode=json_mode,
            )
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url, headers=self._headers(key), json=payload)
                    if response.status_code != 200:
                        await self._raise_for_response(response)
                    data = response.json()
                break
            except ModelError as exc:
                if index + 1 >= len(targets):
                    raise
                logger.warning("model complete error %s, switching to fallback", exc.code)
            except httpx.TimeoutException as exc:
                if index + 1 >= len(targets):
                    raise ModelError("timeout", "模型响应超时，请稍后再试", retryable=True) from exc
                logger.warning("model complete timeout, switching to fallback")
            except httpx.HTTPError as exc:
                if index + 1 >= len(targets):
                    raise ModelError("network_error", "无法连接模型服务", retryable=True) from exc
                logger.warning("model complete network error, switching to fallback")

        choices = data.get("choices") or []
        choice = (choices[0] or {}) if choices else {}
        text = (choice.get("message") or {}).get("content") or ""
        usage = self._usage_from(data) or Usage()
        return text, usage, choice.get("finish_reason")

    async def list_models(self) -> List[str]:
        targets = self._current_targets()
        if not targets:
            raise ModelError("missing_api_key", "后台未配置聊天 API 密钥", status_code=503)
        first = targets[0]
        key = first.get("key", "")
        base = first.get("base", "").rstrip("/")
        url = f"{base}/models"
        timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(url, headers=self._headers(key))
                if response.status_code != 200:
                    await self._raise_for_response(response)
                data = response.json()
        except ModelError:
            raise
        except httpx.HTTPError as exc:
            raise ModelError("network_error", "无法连接模型服务", retryable=True) from exc
        return [item.get("id", "") for item in (data.get("data") or []) if item.get("id")]


_model_singleton: Optional[BaseChatModel] = None


def get_model_client() -> BaseChatModel:
    global _model_singleton
    if _model_singleton is None:
        settings = get_settings()
        provider = (settings.model_provider or "deepseek").lower()
        if provider == "deepseek":
            _model_singleton = DeepSeekChatModel(settings)
        else:  # 预留：其他 OpenAI 兼容供应商只需填 base_url 与 model
            _model_singleton = DeepSeekChatModel(settings)
    return _model_singleton
