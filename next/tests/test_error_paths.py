"""模型调用层异常路径测试（不经过正在运行的服务，不产生有效计费请求）。"""
from __future__ import annotations

import asyncio
import sys

from app.core.config import Settings
from app.core.model_client import DeepSeekChatModel, ModelError


async def expect_error(label: str, client: DeepSeekChatModel, want: str) -> bool:
    try:
        await client.complete([{"role": "user", "content": "hi"}], max_tokens=8)
        print(f"[FAIL] {label}: 未抛出异常")
        return False
    except ModelError as exc:
        ok = exc.code == want
        print(f"[{'PASS' if ok else 'FAIL'}] {label}: code={exc.code} message={exc.message}")
        if "sk-" in exc.message:
            print("  [FAIL] 错误文案泄漏密钥")
            return False
        return ok


async def main() -> int:
    base = Settings()
    key = base.deepseek_api_key

    no_key = DeepSeekChatModel(Settings(deepseek_api_key=""))
    ok1 = await expect_error("未配置密钥", no_key, "missing_api_key")

    bad_key = DeepSeekChatModel(Settings(deepseek_api_key="sk-invalid-for-test-000000000000"))
    ok2 = await expect_error("无效密钥", bad_key, "invalid_api_key")

    bad_model = DeepSeekChatModel(Settings(deepseek_api_key=key, deepseek_model="model-does-not-exist"))
    ok3 = await expect_error("不存在的模型", bad_model, "invalid_request")

    print(f"RESULT={'PASS' if all([ok1, ok2, ok3]) else 'FAIL'}")
    return 0 if all([ok1, ok2, ok3]) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
