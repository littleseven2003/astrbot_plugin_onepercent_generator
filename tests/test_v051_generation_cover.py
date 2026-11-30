# -*- coding: utf-8 -*-
"""v0.5.1 专项：输出上限截断分型/一次重试与 Steam 官方配图回退。

全部离线：截断用固定响应或假宿主，配图用固定响应夹具，不发真实网络请求。
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR.parent))

from astrbot_plugin_onepercent_generator import cover_image  # noqa: E402
from astrbot_plugin_onepercent_generator.ai_client import (  # noqa: E402
    API_FORMAT_ANTHROPIC_MESSAGES,
    API_FORMAT_CHAT_COMPLETIONS,
    API_FORMAT_RESPONSES,
    AIClient,
    AIClientIncomplete,
    AIClientTruncated,
    MAX_OUTPUT_TOKENS_CAP,
    raised_output_budget,
)
from astrbot_plugin_onepercent_generator.cover_image import (  # noqa: E402
    MAX_BYTES,
    download_cover,
)
from astrbot_plugin_onepercent_generator.model_service import ModelService  # noqa: E402


# --------------------------------------------------------------------------
# 手动 API：截断分型与一次重试 / 提预算
# --------------------------------------------------------------------------
class BudgetHelperTests(unittest.TestCase):
    def test_raised_budget_is_1_5x_capped(self):
        self.assertEqual(raised_output_budget(1000), 1500)
        self.assertEqual(raised_output_budget(2320), 3480)
        self.assertEqual(raised_output_budget(6000), MAX_OUTPUT_TOKENS_CAP)
        # 已到上限时绝不降低初始预算。
        self.assertEqual(raised_output_budget(8192), 8192)
        # 无效初始预算原样返回，不臆造数值。
        self.assertIsNone(raised_output_budget(None))
        self.assertEqual(raised_output_budget(0), 0)


class _HttpClientMixin:
    def _client(self, handler, api_format=API_FORMAT_CHAT_COMPLETIONS):
        client = AIClient(
            base_url="https://example.com/v1",
            api_key="test-key",
            model="m",
            api_format=api_format,
        )
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        return client


class ChatTruncationTests(_HttpClientMixin, unittest.IsolatedAsyncioTestCase):
    async def test_length_retries_with_raised_budget_then_succeeds(self):
        budgets = []

        async def handler(request):
            import json
            payload = json.loads(request.content)
            budgets.append(payload.get("max_tokens"))
            if len(budgets) == 1:
                return httpx.Response(200, json={
                    "model": "m",
                    "choices": [{
                        "message": {"content": "半截"},
                        "finish_reason": "length",
                    }],
                })
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{
                    "message": {"content": "完整正文"},
                    "finish_reason": "stop",
                }],
            })

        client = self._client(handler)
        try:
            result = await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(budgets, [1000, 1500])

    async def test_persistent_length_fails_after_one_retry(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{
                    "message": {"content": "半截"},
                    "finish_reason": "length",
                }],
            })

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientIncomplete):
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(calls["n"], 2)

    async def test_normal_short_draft_is_delivered_without_retry(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{
                    "message": {"content": "短稿正文"},
                    "finish_reason": "stop",
                }],
            })

        client = self._client(handler)
        try:
            result = await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(result["content"], "短稿正文")
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(calls["n"], 1)


class ProtocolTruncationTests(_HttpClientMixin, unittest.IsolatedAsyncioTestCase):
    async def test_responses_max_output_tokens_retries(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
            })

        client = self._client(handler, API_FORMAT_RESPONSES)
        try:
            with self.assertRaises(AIClientIncomplete):
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(calls["n"], 2)

    async def test_responses_generic_incomplete_not_retried(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "status": "incomplete",
                "incomplete_details": {"reason": "max_messages"},
            })

        client = self._client(handler, API_FORMAT_RESPONSES)
        try:
            with self.assertRaises(AIClientIncomplete):
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(calls["n"], 1)

    async def test_anthropic_context_window_is_not_truncation(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "半截"}],
                "stop_reason": "model_context_window_exceeded",
                "usage": {"input_tokens": 1, "output_tokens": 1},
            })

        client = self._client(handler, API_FORMAT_ANTHROPIC_MESSAGES)
        try:
            with self.assertRaises(AIClientIncomplete) as ctx:
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        # 上下文窗口不是输出上限截断，不重试，且不报“最大输出”。
        self.assertEqual(calls["n"], 1)
        self.assertNotIsInstance(ctx.exception, AIClientTruncated)


# --------------------------------------------------------------------------
# AstrBot Provider：可/不可调预算的恢复动作
# --------------------------------------------------------------------------
class _FakeProvider:
    def meta(self):
        return SimpleNamespace(
            id="p1", model="fake-model", type="openai",
            provider_type=SimpleNamespace(value="chat_completion"),
        )


def _astrbot_response(finish="stop", text="正文", usage=None):
    raw = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason=finish,
            message=SimpleNamespace(content=text, refusal=None, tool_calls=None),
        )]
    )
    return SimpleNamespace(
        role="assistant",
        completion_text=text,
        tools_call_name=[],
        tools_call_args=[],
        raw_completion=raw,
        usage=usage,
    )


class _ContextBudget:
    """llm_generate 显式接受 max_tokens（可调预算）。"""

    def __init__(self):
        self.calls = []

    def get_all_providers(self):
        return [_FakeProvider()]

    async def llm_generate(self, chat_provider_id=None, prompt=None,
                           system_prompt=None, max_tokens=None):
        self.calls.append({"prompt": prompt, "max_tokens": max_tokens})
        if len(self.calls) == 1:
            return _astrbot_response(finish="length", text="半截")
        return _astrbot_response(finish="stop", text="完整正文")


class _ContextNoBudget:
    """llm_generate 不接受 max_tokens（预算能力未知）。"""

    def __init__(self):
        self.calls = []

    def get_all_providers(self):
        return [_FakeProvider()]

    async def llm_generate(self, chat_provider_id=None, prompt=None,
                           system_prompt=None):
        self.calls.append({"prompt": prompt})
        if len(self.calls) == 1:
            return _astrbot_response(finish="length", text="半截")
        return _astrbot_response(finish="stop", text="完整正文")


class AstrBotTruncationTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, ctx):
        return ModelService(ctx, {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})

    async def test_supports_budget_raises_on_retry(self):
        ctx = _ContextBudget()
        attempts = []

        async def on_attempt(payload):
            attempts.append(payload)

        result = await self._service(ctx).generate(
            "写", max_tokens=1000, length_level=1000, on_attempt=on_attempt,
        )
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual(len(ctx.calls), 2)
        self.assertEqual(ctx.calls[0]["max_tokens"], 1000)
        self.assertEqual(ctx.calls[1]["max_tokens"], 1500)
        self.assertEqual(attempts[0]["recovery_action"], "raise_budget")
        self.assertEqual(attempts[0]["budget_capability"], "budget_supported")
        self.assertEqual(attempts[0]["termination_reason"], "max_output_tokens")

    async def test_unknown_budget_uses_concise_rewrite(self):
        ctx = _ContextNoBudget()
        attempts = []

        async def on_attempt(payload):
            attempts.append(payload)

        result = await self._service(ctx).generate(
            "原始提示", max_tokens=1000, length_level=1000,
            on_attempt=on_attempt,
        )
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual(len(ctx.calls), 2)
        # 预算不可调：不传 max_tokens，改用同档下限的精简重写提示。
        self.assertNotIn("max_tokens", ctx.calls[1])
        self.assertIn("更精简地重写", ctx.calls[1]["prompt"])
        self.assertIn("800", ctx.calls[1]["prompt"])  # 1000 档下限
        self.assertEqual(attempts[0]["recovery_action"], "concise_rewrite")
        self.assertEqual(attempts[0]["budget_capability"], "budget_unknown")

    async def test_generic_incomplete_not_retried(self):
        calls = {"n": 0}

        class _Ctx:
            def get_all_providers(self):
                return [_FakeProvider()]

            async def llm_generate(self, chat_provider_id=None, prompt=None,
                                   system_prompt=None, max_tokens=None):
                calls["n"] += 1
                raw = SimpleNamespace(
                    choices=[SimpleNamespace(
                        finish_reason="incomplete",
                        message=SimpleNamespace(
                            content="半截", refusal=None, tool_calls=None
                        ),
                    )]
                )
                return SimpleNamespace(
                    role="assistant", completion_text="半截",
                    tools_call_name=[], tools_call_args=[],
                    raw_completion=raw, usage=None,
                )

        with self.assertRaises(AIClientIncomplete):
            await self._service(_Ctx()).generate("写", max_tokens=1000)
        self.assertEqual(calls["n"], 1)


# --------------------------------------------------------------------------
# Steam 官方配图回退：固定响应夹具
# --------------------------------------------------------------------------
class _Resp:
    def __init__(self, status=200, headers=None, content=b"", payload=None):
        self.status_code = status
        self.headers = headers or {}
        self.content = content
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Client:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get(self, url):
        self.calls.append(url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class SteamCoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_preset_cover_used_directly(self):
        client = _Client([_Resp(
            headers={"content-type": "image/jpeg"}, content=b"img"
        )])
        data = await download_cover("原神", client=client)
        self.assertEqual(data, b"img")
        self.assertEqual(len(client.calls), 1)

    async def test_preset_failure_falls_back_to_steam(self):
        client = _Client([
            RuntimeError("down"),
            _Resp(payload={"items": [
                {"type": "app", "name": "原神", "id": 999},
            ]}),
            _Resp(headers={"content-type": "image/jpeg"}, content=b"steamimg"),
        ])
        data = await download_cover("原神", client=client)
        self.assertEqual(data, b"steamimg")

    async def test_steam_same_name_app_downloaded(self):
        client = _Client([
            _Resp(payload={"items": [
                {"type": "dlc", "name": "Hades", "id": 1},
                {"type": "app", "name": "Hades II", "id": 2},
                {"type": "app", "name": "Hades", "id": 1145360},
            ]}),
            _Resp(headers={"content-type": "image/jpeg"}, content=b"hades"),
        ])
        data = await download_cover("Hades", client=client)
        self.assertEqual(data, b"hades")
        self.assertIn("store.steampowered.com", client.calls[0])
        self.assertIn("/steam/apps/1145360/header.jpg", client.calls[1])

    async def test_rejects_dlc_and_fuzzy_first_result(self):
        client = _Client([
            _Resp(payload={"items": [
                {"type": "dlc", "name": "Hades", "id": 1},
                {"type": "app", "name": "Hades II", "id": 2},
                {"type": "app", "name": "Hades Soundtrack", "id": 3},
            ]}),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))
        # 只有搜索这一次调用，未误取其它同名候选去下载。
        self.assertEqual(len(client.calls), 1)

    async def test_steam_no_match_returns_none(self):
        client = _Client([_Resp(payload={"items": []})])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_steam_unreachable_returns_none(self):
        client = _Client([RuntimeError("net down")])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_steam_cover_redirect_to_unlisted_rejected(self):
        client = _Client([
            _Resp(payload={"items": [
                {"type": "app", "name": "Hades", "id": 1145360},
            ]}),
            _Resp(status=302, headers={"location": "https://evil.example/x.jpg"}),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_steam_cover_oversized_rejected(self):
        client = _Client([
            _Resp(payload={"items": [
                {"type": "app", "name": "Hades", "id": 1145360},
            ]}),
            _Resp(
                headers={
                    "content-type": "image/jpeg",
                    "content-length": str(MAX_BYTES + 1),
                },
                content=b"x",
            ),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))


if __name__ == "__main__":
    unittest.main()
