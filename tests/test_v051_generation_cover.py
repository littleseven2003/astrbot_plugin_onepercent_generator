# -*- coding: utf-8 -*-
"""v0.5.1 专项：截断分型/一次重试、拒答优先、Steam 官方配图回退与第二节点。

全部离线：截断用固定响应或假宿主，配图用固定响应夹具与真实图像字节，
不发真实网络请求。
"""

import asyncio
import io
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
from PIL import Image

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR.parent))

from astrbot_plugin_onepercent_generator import cover_image  # noqa: E402
from astrbot_plugin_onepercent_generator.ai_client import (  # noqa: E402
    API_FORMAT_ANTHROPIC_MESSAGES,
    API_FORMAT_CHAT_COMPLETIONS,
    API_FORMAT_RESPONSES,
    AIClient,
    AIClientAPIError,
    AIClientIncomplete,
    AIClientRefusal,
    AIClientResponseFailed,
    AIClientTruncated,
    MAX_OUTPUT_TOKENS_CAP,
    raised_output_budget,
)
from astrbot_plugin_onepercent_generator.cover_image import (  # noqa: E402
    MAX_BYTES,
    download_cover,
)
from astrbot_plugin_onepercent_generator.model_service import ModelService  # noqa: E402

# 真实可解码图像：下载校验用 Pillow 实际解码，签名+零填充不算。
def _make_image(fmt):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (20, 40, 60)).save(buf, format=fmt)
    return buf.getvalue()


IMG_PNG = _make_image("PNG")
IMG_JPEG = _make_image("JPEG")


# --------------------------------------------------------------------------
# 手动 API：截断分型与一次重试 / 提预算 / 拒答优先
# --------------------------------------------------------------------------
class BudgetHelperTests(unittest.TestCase):
    def test_raised_budget_is_1_5x_capped(self):
        self.assertEqual(raised_output_budget(1000), 1500)
        self.assertEqual(raised_output_budget(2320), 3480)
        self.assertEqual(raised_output_budget(6000), MAX_OUTPUT_TOKENS_CAP)
        self.assertEqual(raised_output_budget(8192), 8192)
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
                    "choices": [{"message": {"content": "半截"},
                                 "finish_reason": "length"}],
                })
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{"message": {"content": "完整正文"},
                             "finish_reason": "stop"}],
            })

        client = self._client(handler)
        try:
            result = await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(budgets, [1000, 1500])

    async def test_budget_capped_uses_concise_rewrite_not_identical(self):
        seen = []

        async def handler(request):
            import json
            payload = json.loads(request.content)
            seen.append((payload.get("max_tokens"), payload["messages"][-1]["content"]))
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{"message": {"content": "半截"},
                             "finish_reason": "length"}],
            })

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientIncomplete):
                await client.generate("原始提示", max_tokens=MAX_OUTPUT_TOKENS_CAP)
        finally:
            await client.close()
        # 预算已在 8192 无法再提高：第二次改用同档下限精简重写，预算不变。
        self.assertEqual(seen[0][0], MAX_OUTPUT_TOKENS_CAP)
        self.assertEqual(seen[1][0], MAX_OUTPUT_TOKENS_CAP)
        self.assertIn("更精简地重写", seen[1][1])
        self.assertNotEqual(seen[0][1], seen[1][1])

    async def test_persistent_length_fails_after_one_retry(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{"message": {"content": "半截"},
                             "finish_reason": "length"}],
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
                "choices": [{"message": {"content": "短稿正文"},
                             "finish_reason": "stop"}],
            })

        client = self._client(handler)
        try:
            result = await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(result["content"], "短稿正文")
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(calls["n"], 1)


class RefusalPrecedenceTests(_HttpClientMixin, unittest.IsolatedAsyncioTestCase):
    async def test_chat_refusal_wins_over_length(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "model": "m",
                "choices": [{
                    "message": {"content": "", "refusal": "无法协助"},
                    "finish_reason": "length",
                }],
            })

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        # 明确拒答不进入长度重试。
        self.assertEqual(calls["n"], 1)

    async def test_anthropic_refusal_wins_over_max_tokens(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "content": [{"type": "refusal", "refusal": "cannot"}],
                "stop_reason": "max_tokens",
            })

        client = self._client(handler, API_FORMAT_ANTHROPIC_MESSAGES)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
        self.assertEqual(calls["n"], 1)

    async def test_responses_refusal_wins_over_max_output_tokens(self):
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            return httpx.Response(200, json={
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"type": "refusal", "refusal": "cannot"}],
            })

        client = self._client(handler, API_FORMAT_RESPONSES)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("写", max_tokens=1000)
        finally:
            await client.close()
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
        self.assertEqual(calls["n"], 1)
        self.assertNotIsInstance(ctx.exception, AIClientTruncated)


# --------------------------------------------------------------------------
# AstrBot Provider：状态分型、可/不可调预算、拒答/失败不投递
# --------------------------------------------------------------------------
class _FakeProvider:
    def meta(self):
        return SimpleNamespace(
            id="p1", model="fake-model", type="openai",
            provider_type=SimpleNamespace(value="chat_completion"),
        )


def _astrbot_response(finish="stop", text="正文", raw=None, usage=None):
    if raw is None:
        raw = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason=finish,
            message=SimpleNamespace(content=text, refusal=None, tool_calls=None),
        )])
    return SimpleNamespace(
        role="assistant", completion_text=text, tools_call_name=[],
        tools_call_args=[], raw_completion=raw, usage=usage,
    )


class _CtxBase:
    def get_all_providers(self):
        return [_FakeProvider()]


class _CtxBudget(_CtxBase):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def llm_generate(self, chat_provider_id=None, prompt=None,
                           system_prompt=None, max_tokens=None):
        self.calls.append({"prompt": prompt, "max_tokens": max_tokens})
        return self.responses.pop(0)


class _CtxNoBudget(_CtxBase):
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def llm_generate(self, chat_provider_id=None, prompt=None,
                           system_prompt=None):
        self.calls.append({"prompt": prompt})
        return self.responses.pop(0)


class AstrBotTruncationTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, ctx):
        return ModelService(ctx, {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})

    async def test_supports_budget_raises_on_retry(self):
        ctx = _CtxBudget([
            _astrbot_response(finish="length", text="半截"),
            _astrbot_response(finish="stop", text="完整正文"),
        ])
        attempts = []

        async def on_attempt(payload):
            attempts.append(payload)

        result = await self._service(ctx).generate(
            "写", max_tokens=1000, length_level=1000, on_attempt=on_attempt,
        )
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual([c["max_tokens"] for c in ctx.calls], [1000, 1500])
        self.assertEqual(attempts[0]["recovery_action"], "raise_budget")
        self.assertEqual(attempts[0]["termination_reason"], "max_output_tokens")

    async def test_supports_budget_at_cap_uses_concise(self):
        ctx = _CtxBudget([
            _astrbot_response(finish="length", text="半截"),
            _astrbot_response(finish="stop", text="完整正文"),
        ])
        result = await self._service(ctx).generate(
            "原始提示", max_tokens=MAX_OUTPUT_TOKENS_CAP, length_level=1000,
        )
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual(
            [c["max_tokens"] for c in ctx.calls],
            [MAX_OUTPUT_TOKENS_CAP, MAX_OUTPUT_TOKENS_CAP],
        )
        self.assertIn("更精简地重写", ctx.calls[1]["prompt"])

    async def test_unknown_budget_uses_concise_rewrite(self):
        ctx = _CtxNoBudget([
            _astrbot_response(finish="length", text="半截"),
            _astrbot_response(finish="stop", text="完整正文"),
        ])
        attempts = []

        async def on_attempt(payload):
            attempts.append(payload)

        result = await self._service(ctx).generate(
            "原始提示", max_tokens=1000, length_level=1000, on_attempt=on_attempt,
        )
        self.assertEqual(result["content"], "完整正文")
        self.assertNotIn("max_tokens", ctx.calls[1])
        self.assertIn("更精简地重写", ctx.calls[1]["prompt"])
        self.assertIn("800", ctx.calls[1]["prompt"])
        self.assertEqual(attempts[0]["recovery_action"], "concise_rewrite")
        self.assertEqual(attempts[0]["budget_capability"], "budget_unknown")

    async def test_top_level_max_output_tokens_beats_child_incomplete(self):
        # 顶层 incomplete_details=max_output_tokens + 子项 incomplete 并存：
        # 必须先按明确顶层原因做截断重试，不能被泛化子项抢先。
        raw = SimpleNamespace(
            status="incomplete",
            incomplete_details=SimpleNamespace(reason="max_output_tokens"),
            output=[SimpleNamespace(
                type="message", status="incomplete",
                content=[SimpleNamespace(type="output_text", text="半截")],
            )],
        )
        ctx = _CtxBudget([
            _astrbot_response(text="半截", raw=raw),
            _astrbot_response(finish="stop", text="完整正文"),
        ])
        result = await self._service(ctx).generate("写", max_tokens=1000)
        self.assertEqual(result["content"], "完整正文")
        self.assertEqual(len(ctx.calls), 2)
        self.assertEqual(ctx.calls[1]["max_tokens"], 1500)

    async def test_content_filter_not_generic(self):
        raw = SimpleNamespace(
            status="incomplete",
            incomplete_details=SimpleNamespace(reason="content_filter"),
            output=[],
        )
        ctx = _CtxBudget([_astrbot_response(text="半截", raw=raw)])
        with self.assertRaises(AIClientAPIError):
            await self._service(ctx).generate("写", max_tokens=1000)
        self.assertEqual(len(ctx.calls), 1)

    async def test_failed_status_partial_text_not_delivered(self):
        raw = SimpleNamespace(status="failed", output=[SimpleNamespace(
            type="message", status="completed",
            content=[SimpleNamespace(type="output_text", text="半截")],
        )])
        ctx = _CtxBudget([_astrbot_response(text="半截", raw=raw)])
        with self.assertRaises(AIClientResponseFailed):
            await self._service(ctx).generate("写", max_tokens=1000)
        self.assertEqual(len(ctx.calls), 1)

    async def test_pause_turn_partial_text_not_delivered(self):
        raw = SimpleNamespace(status="incomplete", stop_reason="pause_turn",
                              output=[])
        ctx = _CtxBudget([_astrbot_response(text="半截", raw=raw)])
        with self.assertRaises(AIClientIncomplete) as ctx_exc:
            await self._service(ctx).generate("写", max_tokens=1000)
        self.assertEqual(len(ctx.calls), 1)
        self.assertNotIsInstance(ctx_exc.exception, AIClientTruncated)

    async def test_generic_incomplete_not_retried(self):
        raw = SimpleNamespace(choices=[SimpleNamespace(
            finish_reason="incomplete",
            message=SimpleNamespace(content="半截", refusal=None, tool_calls=None),
        )])
        ctx = _CtxBudget([_astrbot_response(text="半截", raw=raw)])
        with self.assertRaises(AIClientIncomplete):
            await self._service(ctx).generate("写", max_tokens=1000)
        self.assertEqual(len(ctx.calls), 1)


# --------------------------------------------------------------------------
# Steam 官方配图回退：固定响应夹具 + 真实图像字节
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


def _appdetails(appid, type_="game", success=True):
    return _Resp(payload={str(appid): {
        "success": success, "data": {"type": type_},
    }})


def _search(items):
    return _Resp(payload={"items": items})


class SteamCoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_preset_cover_used_directly(self):
        client = _Client([_Resp(
            headers={"content-type": "image/png"}, content=IMG_PNG
        )])
        data = await download_cover("原神", client=client)
        self.assertEqual(data, IMG_PNG)
        self.assertEqual(len(client.calls), 1)

    async def test_preset_failure_falls_back_to_steam(self):
        client = _Client([
            RuntimeError("down"),
            _search([{"type": "app", "name": "原神", "id": 999}]),
            _appdetails(999),
            _Resp(headers={"content-type": "image/png"}, content=IMG_PNG),
        ])
        self.assertEqual(await download_cover("原神", client=client), IMG_PNG)

    async def test_steam_same_name_base_game_downloaded(self):
        client = _Client([
            _search([
                {"type": "dlc", "name": "Hades", "id": 1},
                {"type": "app", "name": "Hades II", "id": 2},
                {"type": "app", "name": "Hades", "id": 1145360},
            ]),
            _appdetails(1145360, "game"),
            _Resp(headers={"content-type": "image/jpeg"}, content=IMG_JPEG),
        ])
        self.assertEqual(await download_cover("Hades", client=client), IMG_JPEG)
        self.assertIn("store.steampowered.com/api/storesearch", client.calls[0])
        self.assertIn("appdetails", client.calls[1])
        self.assertIn("/steam/apps/1145360/header.jpg", client.calls[2])

    async def test_rejects_dlc_and_fuzzy_first_result(self):
        client = _Client([_search([
            {"type": "dlc", "name": "Hades", "id": 1},
            {"type": "app", "name": "Hades II", "id": 2},
            {"type": "app", "name": "Hades Soundtrack", "id": 3},
        ])])
        self.assertIsNone(await download_cover("Hades", client=client))
        # 不因模糊/非同名结果去 appdetails，也不下载任何候选图。
        self.assertFalse(any("appdetails" in c for c in client.calls))

    async def test_same_name_app_but_appdetails_says_dlc(self):
        client = _Client([
            _search([{"type": "app", "name": "Hades", "id": 5}]),
            _appdetails(5, "dlc"),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_ambiguous_same_name_skipped(self):
        client = _Client([_search([
            {"type": "app", "name": "Hades", "id": 6},
            {"type": "app", "name": "Hades", "id": 7},
        ])])
        self.assertIsNone(await download_cover("Hades", client=client))
        # 同名歧义：不去 appdetails，也不下载候选图。
        self.assertFalse(any("appdetails" in c for c in client.calls))

    async def test_steam_no_match_returns_none(self):
        client = _Client([_search([])])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_steam_unreachable_returns_none(self):
        client = _Client([RuntimeError("net down")])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_steam_cover_redirect_to_unlisted_rejected(self):
        client = _Client([
            _search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360),
            _Resp(status=302, headers={"location": "https://evil.example/x.jpg"}),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_steam_cover_oversized_rejected(self):
        client = _Client([
            _search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360),
            _Resp(
                headers={
                    "content-type": "image/jpeg",
                    "content-length": str(MAX_BYTES + 1),
                },
                content=b"x",
            ),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_fake_image_body_rejected(self):
        client = _Client([
            _search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360),
            _Resp(headers={"content-type": "image/png"}, content=b"not-an-image"),
        ])
        self.assertIsNone(await download_cover("Hades", client=client))

    async def test_signature_only_corrupt_image_rejected(self):
        fake = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        client = _Client([
            _Resp(headers={"content-type": "image/png"}, content=fake),
        ])
        self.assertIsNone(await download_cover("原神", client=client))

    async def test_hard_deadline_cancels_slow_request(self):
        class SlowClient:
            def __init__(self):
                self.cancelled = False

            async def get(self, url):
                try:
                    await asyncio.sleep(0.300)
                except asyncio.CancelledError:
                    self.cancelled = True
                    raise
                return _Resp(headers={"content-type": "image/png"},
                             content=IMG_PNG)

        client = SlowClient()
        original = cover_image.SEARCH_TOTAL_DEADLINE_SECONDS
        cover_image.SEARCH_TOTAL_DEADLINE_SECONDS = 0.080
        started = time.monotonic()
        try:
            data = await download_cover("原神", client=client)
        finally:
            cover_image.SEARCH_TOTAL_DEADLINE_SECONDS = original
        elapsed = time.monotonic() - started
        self.assertIsNone(data)
        self.assertTrue(client.cancelled)
        self.assertLess(elapsed, 0.250)  # 远小于 0.300 的硬等，证明被取消

    async def test_hard_deadline_cancels_streaming_read(self):
        class SlowResp:
            status_code = 200
            headers = {"content-type": "image/png"}

            def __init__(self, holder):
                self.holder = holder

            async def aiter_bytes(self):
                try:
                    await asyncio.sleep(0.300)
                except asyncio.CancelledError:
                    self.holder["cancelled"] = True
                    raise
                yield IMG_PNG

        class Ctx:
            def __init__(self, resp):
                self.resp = resp

            async def __aenter__(self):
                return self.resp

            async def __aexit__(self, *args):
                return False

        holder = {"cancelled": False}

        class StreamClient:
            def stream(self, method, url):
                return Ctx(SlowResp(holder))

            async def get(self, url):
                raise AssertionError("流式场景不应走 get")

        original = cover_image.SEARCH_TOTAL_DEADLINE_SECONDS
        cover_image.SEARCH_TOTAL_DEADLINE_SECONDS = 0.080
        started = time.monotonic()
        try:
            data = await download_cover("原神", client=StreamClient())
        finally:
            cover_image.SEARCH_TOTAL_DEADLINE_SECONDS = original
        elapsed = time.monotonic() - started
        self.assertIsNone(data)
        self.assertTrue(holder["cancelled"])
        self.assertLess(elapsed, 0.250)

class SecondNodeTests(unittest.IsolatedAsyncioTestCase):
    def _build(self, image_bytes):
        from tests.test_main_pipeline import (  # 安装 astrbot 组件替身
            make_plugin,
        )
        from astrbot_plugin_onepercent_generator.message_delivery import (
            build_forward_nodes,
        )
        info_text = "\n".join(["行%d" % i for i in range(7)])
        return build_forward_nodes("标题", image_bytes, "正文", info_text,
                                   sender_name="n", sender_id="1"), build_forward_nodes

    async def test_real_image_goes_to_second_node(self):
        nodes, _ = self._build(IMG_PNG)
        self.assertEqual(len(nodes.nodes), 4)
        self.assertEqual(nodes.nodes[1].content[0].file,
                         f"bytes:{len(IMG_PNG)}")
        self.assertEqual(nodes.nodes[3].content[0].text.count("\n"), 6)

    async def test_missing_image_shows_placeholder(self):
        nodes, _ = self._build(None)
        self.assertEqual(len(nodes.nodes), 4)
        self.assertEqual(nodes.nodes[1].content[0].text, "配图暂不可用")
        self.assertEqual(nodes.nodes[3].content[0].text.count("\n"), 6)


if __name__ == "__main__":
    unittest.main()
