"""校验模型服务连通性与可用模型列表（不输出密钥）。"""
from __future__ import annotations

import asyncio
import sys

from app.core.config import get_settings
from app.core.model_client import DeepSeekChatModel, ModelError


async def main() -> int:
    settings = get_settings()
    print(f"base_url={settings.deepseek_base_url}")
    print(f"configured_model={settings.deepseek_model}")
    print(f"key_configured={settings.has_api_key}")
    if not settings.has_api_key:
        print("RESULT=NO_KEY")
        return 2
    client = DeepSeekChatModel(settings)
    try:
        models = await client.list_models()
    except ModelError as exc:
        print(f"RESULT=ERROR code={exc.code} message={exc.message}")
        return 1
    print("available_models=" + ",".join(models))
    if settings.deepseek_model in models:
        print("RESULT=MODEL_AVAILABLE")
        return 0
    print("RESULT=MODEL_NOT_IN_LIST")
    return 3


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
