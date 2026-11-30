# -*- coding: utf-8 -*-
"""v0.5.0 复审反例回归：预算、重试、截断、统计、投递、封面与字段约束。"""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR.parent))

from astrbot_plugin_onepercent_generator.ai_client import (  # noqa: E402
    API_FORMAT_ANTHROPIC_MESSAGES,
    API_FORMAT_CHAT_COMPLETIONS,
    API_FORMAT_RESPONSES,
    AIClient,
    AIClientAPIError,
    AIClientEmptyResponse,
    AIClientIncomplete,
    AIClientRefusal,
    AIClientTimeout,
)
from astrbot_plugin_onepercent_generator.config_center_api import (  # noqa: E402
    ConfigCenterAPI,
)
from astrbot_plugin_onepercent_generator.cover_image import (  # noqa: E402
    MAX_BYTES,
    download_cover,
)
from astrbot_plugin_onepercent_generator.message_delivery import (  # noqa: E402
    fallback_segments,
    is_unsupported_error,
    split_message,
    split_title_and_post,
)
from astrbot_plugin_onepercent_generator.model_service import (  # noqa: E402
    ModelService,
)
from astrbot_plugin_onepercent_generator.post_process import (  # noqa: E402
    EmptyArticleBody,
    build_final_message,
    count_article_chars,
    limit_field_value,
)
from astrbot_plugin_onepercent_generator.prompt import (  # noqa: E402
    WRITING_VARIANTS,
    article_output_tokens,
    build_main_prompt,
    normalize_article_length_level,
)
from astrbot_plugin_onepercent_generator.stats_store import StatsStore  # noqa: E402


def _chat_body(text="正文"):
    return {
        "choices": [
            {"message": {"content": text}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _responses_body(text="正文"):
    return {
        "status": "completed",
        "output": [{
            "type": "message",
            "status": "completed",
            "content": [{"type": "output_text", "text": text}],
        }],
        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
    }


def _anthropic_body(text="正文", stop_reason="end_turn"):
    return {
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


class ArticleLevelNormalizationTests(unittest.TestCase):
    def test_fractional_values_are_invalid_everywhere(self):
        for value in (500.9, 500.0, 1000.5, "500.9", True, None, "", 777):
            with self.subTest(value=value):
                self.assertEqual(normalize_article_length_level(value), 1000)

    def test_valid_integer_and_digit_string_keep_value(self):
        for value in (500, 1000, 1500, 2000, "500", " 2000 "):
            with self.subTest(value=value):
                self.assertEqual(normalize_article_length_level(value), int(value))

    def test_config_api_save_uses_same_rule(self):
        api = ConfigCenterAPI.__new__(ConfigCenterAPI)
        api.plugin = SimpleNamespace(config={"preset_games": ["原神"]})
        for raw, expected in ((500.9, 1000), (500, 500), ("1500", 1500)):
            with self.subTest(raw=raw):
                updates = asyncio.run(api._build_updates(
                    "advanced",
                    {"preset_games": ["原神"], "article_length_level": raw},
                ))
                self.assertEqual(
                    updates["article_length_level"], expected
                )


class OutputBudgetWiringTests(unittest.IsolatedAsyncioTestCase):
    """四档预算必须真正进入三种手动 API 的出站请求。"""

    async def _budgets(self, api_format):
        seen = []
        body = {
            API_FORMAT_CHAT_COMPLETIONS: _chat_body(),
            API_FORMAT_RESPONSES: _responses_body(),
            API_FORMAT_ANTHROPIC_MESSAGES: _anthropic_body(),
        }[api_format]
        key = (
            "max_output_tokens"
            if api_format == API_FORMAT_RESPONSES
            else "max_tokens"
        )

        async def handler(request):
            seen.append(json.loads(request.content)[key])
            return httpx.Response(200, json=body)

        service = ModelService(None, {"ai_config": {
            "base_url": "https://example.com/v1",
            "api_key": "test-key",
            "model": "m",
            "api_format": api_format,
        }})
        service.manual_client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        try:
            for level in (500, 1000, 1500, 2000):
                await service.generate(
                    "生成", max_tokens=article_output_tokens(level)
                )
        finally:
            await service.close()
        return seen

    async def test_pipeline_passes_level_budget_to_real_model_service(self):
        from tests.test_main_pipeline import FakeEvent, make_plugin, search_result

        seen = []

        async def handler(request):
            seen.append(json.loads(request.content)["max_tokens"])
            return httpx.Response(200, json=_chat_body("正文段落。"))

        service = ModelService(None, {"ai_config": {
            "base_url": "https://example.com/v1",
            "api_key": "test-key",
            "model": "m",
        }})
        service.manual_client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        plugin = make_plugin(search_result())
        plugin.ai_client = service
        plugin.article_length_level = 2000
        try:
            event = FakeEvent("小作文 测试游戏")
            _ = [item async for item in plugin.on_message(event)]
        finally:
            await service.close()
        self.assertEqual(seen, [4240])

    async def test_all_formats_receive_expected_budgets(self):
        expected = [1360, 2320, 3280, 4240]
        for api_format in (
            API_FORMAT_CHAT_COMPLETIONS,
            API_FORMAT_RESPONSES,
            API_FORMAT_ANTHROPIC_MESSAGES,
        ):
            with self.subTest(api_format=api_format):
                self.assertEqual(await self._budgets(api_format), expected)


class RetryDeadlineTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, handler):
        client = AIClient(
            base_url="https://example.com/v1",
            api_key="test-key",
            model="m",
        )
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        return client

    async def test_retry_after_beyond_budget_is_not_truncated(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(
                429, headers={"Retry-After": "60"},
                json={"error": {"code": "rate_limit_error"}},
            )

        client = self._client(handler)
        try:
            with patch(
                "astrbot_plugin_onepercent_generator.ai_client."
                "TOTAL_DEADLINE_SECONDS", 30
            ):
                with self.assertRaises(AIClientAPIError):
                    await client.generate("生成")
        finally:
            await client.close()
        # 60 秒等待放不进 30 秒预算：尊重 Retry-After，直接失败不提前重试。
        self.assertEqual(calls["count"], 1)

    async def test_retry_after_is_waited_in_full(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            if calls["count"] == 1:
                return httpx.Response(
                    429, headers={"Retry-After": "1"},
                    json={"error": {"code": "rate_limit_error"}},
                )
            return httpx.Response(200, json=_chat_body("重试成功"))

        client = self._client(handler)
        started = asyncio.get_running_loop().time()
        try:
            with patch(
                "astrbot_plugin_onepercent_generator.ai_client."
                "TOTAL_DEADLINE_SECONDS", 30
            ):
                result = await client.generate("生成")
        finally:
            await client.close()
        elapsed = asyncio.get_running_loop().time() - started
        self.assertEqual(result["content"], "重试成功")
        self.assertGreaterEqual(elapsed, 0.9)
        self.assertEqual(calls["count"], 2)

    async def test_two_slow_attempts_cannot_exceed_total_deadline(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            await asyncio.sleep(1.2)
            if calls["count"] == 1:
                return httpx.Response(200, json={
                    "choices": [{"message": {"content": ""}}],
                })
            return httpx.Response(200, json=_chat_body("迟到的正文"))

        client = self._client(handler)
        started = asyncio.get_running_loop().time()
        try:
            with patch(
                "astrbot_plugin_onepercent_generator.ai_client."
                "TOTAL_DEADLINE_SECONDS", 2.2
            ), patch(
                "astrbot_plugin_onepercent_generator.ai_client."
                "MIN_ATTEMPT_SECONDS", 0.1
            ):
                with self.assertRaises(AIClientTimeout):
                    await client.generate("生成")
        finally:
            await client.close()
        elapsed = asyncio.get_running_loop().time() - started
        # 两次慢请求都在总时限内被截断，不会拖到 2.4 秒之后还接受结果。
        self.assertLess(elapsed, 3.0)
        self.assertEqual(calls["count"], 2)


class FakeProviderMeta:
    id = "p1"
    model = "provider-model"
    type = "openai_chat_completion"
    provider_type = "chat_completion"


class FakeProvider:
    def meta(self):
        return FakeProviderMeta()


class FakeAstrBotContext:
    def __init__(self, texts):
        self.texts = list(texts)
        self.calls = 0

    def get_all_providers(self):
        return [FakeProvider()]

    async def llm_generate(self, **kwargs):
        self.calls += 1
        text = self.texts.pop(0) if self.texts else ""
        return SimpleNamespace(
            completion_text=text,
            usage=SimpleNamespace(input=1, output=1, total=2),
        )


class AstrBotRetryTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, context):
        return ModelService(context, {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})

    async def test_empty_then_valid_retries_once(self):
        context = FakeAstrBotContext(["", "有效正文"])
        attempts = []
        result = await self._service(context).generate(
            "写文章", request_id="req-1",
            on_attempt=lambda payload: attempts.append(payload),
        )
        self.assertEqual(result["content"], "有效正文")
        self.assertEqual(context.calls, 2)
        self.assertEqual([item["status"] for item in attempts],
                         ["failed", "success"])
        self.assertTrue(all(item["request_id"] == "req-1" for item in attempts))

    async def test_empty_twice_fails_after_one_retry(self):
        context = FakeAstrBotContext(["", ""])
        with self.assertRaises(AIClientEmptyResponse):
            await self._service(context).generate("写文章")
        self.assertEqual(context.calls, 2)


class TruncationAndRefusalTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_tool_call_only_is_not_body(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(200, json={"choices": [{
                "message": {
                    "content": "",
                    "tool_calls": [{"id": "1", "type": "function"}],
                },
                "finish_reason": "tool_calls",
            }]})

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientEmptyResponse):
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 2)

    async def test_structured_refusal_is_not_retried(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(200, json={"choices": [{
                "message": {"content": "", "refusal": "无法协助"},
                "finish_reason": "stop",
            }]})

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 1)

    async def test_anthropic_max_tokens_is_truncation(self):
        # Anthropic stop_reason=max_tokens 属于输出上限截断：首次触发一次
        # 统一重试并提高预算，第二次正常结束时返回正文。
        calls = {"n": 0}

        async def handler(request):
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(
                    200, json=_anthropic_body("半截正文", stop_reason="max_tokens")
                )
            return httpx.Response(200, json=_anthropic_body("完整正文"))

        client = self._client(handler, API_FORMAT_ANTHROPIC_MESSAGES)
        try:
            result = await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(result["content"], "完整正文")
        self.assertFalse(result["truncated"])
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(calls["n"], 2)

    async def test_explicit_refusal_text_is_not_retried(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(
                200, json=_chat_body("抱歉，我无法协助完成这个请求。")
            )

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 1)

    async def test_anthropic_refusal_is_not_retried(self):
        async def handler(request):
            return httpx.Response(
                200, json=_anthropic_body("", stop_reason="refusal")
            )

        client = self._client(handler, API_FORMAT_ANTHROPIC_MESSAGES)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("生成")
        finally:
            await client.close()


class AttemptStatisticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_attempts_share_one_request_id(self):
        calls = {"count": 0}
        attempts = []

        async def handler(request):
            calls["count"] += 1
            if calls["count"] == 1:
                return httpx.Response(200, json={
                    "choices": [{"message": {"content": ""}}],
                })
            return httpx.Response(200, json=_chat_body("正常正文"))

        client = AIClient(
            base_url="https://example.com/v1",
            api_key="test-key",
            model="m",
        )
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        try:
            result = await client.generate(
                "生成", request_id="req-9",
                on_attempt=lambda payload: attempts.append(payload),
            )
        finally:
            await client.close()

        self.assertEqual(result["content"], "正常正文")
        self.assertEqual(calls["count"], 2)
        self.assertEqual([item["status"] for item in attempts],
                         ["failed", "success"])
        self.assertEqual([item["attempt"] for item in attempts], [1, 2])
        for item in attempts:
            self.assertEqual(item["request_id"], "req-9")
        self.assertTrue(attempts[0]["will_retry"])

    async def test_pipeline_records_failed_and_success_attempts(self):
        from tests.test_main_pipeline import (
            FakeEvent, make_plugin, search_result,
        )
        from astrbot_plugin_onepercent_generator.ai_client import AIClient

        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            if calls["count"] == 1:
                return httpx.Response(200, json={
                    "choices": [{"message": {"content": ""}}],
                })
            return httpx.Response(
                200, json=_chat_body("正文段落。")
            )

        plugin = make_plugin(search_result())
        client = AIClient(
            base_url="https://example.com/v1",
            api_key="test-key",
            model="m",
        )
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        service = ModelService(None, {"ai_config": {
            "base_url": "https://example.com/v1",
            "api_key": "test-key",
            "model": "m",
        }})
        service.manual_client = client
        plugin.ai_client = service
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        plugin.stats_store = StatsStore(path=Path(tmp.name) / "stats.json")

        event = FakeEvent("小作文 测试游戏")
        _ = [item async for item in plugin.on_message(event)]
        await client.close()

        events = await plugin.stats_store.events()
        requests = [e for e in events if e.get("kind") == "request"]
        models = [
            e for e in events
            if e.get("kind") == "model" and e.get("model_kind") == "generate"
        ]
        self.assertEqual(len(requests), 1)
        request_id = requests[0]["request_id"]
        self.assertEqual(len(models), 2)
        self.assertEqual({e["request_id"] for e in models}, {request_id})
        self.assertEqual([e["status"] for e in models], ["failed", "success"])
        self.assertEqual([e["attempt"] for e in models], [1, 2])


class ShortArticleTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_short_article_is_delivered_without_padding(self):
        from tests.test_main_pipeline import FakeAIClient, FakeEvent, make_plugin

        plugin = make_plugin()
        plugin.ai_client = FakeAIClient(generate_content="正文。")
        event = FakeEvent("小作文 测试游戏")
        messages = [item async for item in plugin.on_message(event)]
        texts = [m["text"] for m in messages if m["type"] == "plain"]
        article = [t for t in texts if t.startswith("【我的百分之一】")]
        self.assertEqual(len(article), 1)
        self.assertIn("\n正文：正文。", article[0])
        self.assertNotIn("未返回有效正文", "".join(texts))


class PostProcessRevisionTests(unittest.TestCase):
    def test_body_count_excludes_punctuation_and_space(self):
        self.assertEqual(count_article_chars("第一段，第二句！\n\n 好。"), 7)

    def test_model_field_is_length_limited(self):
        long_reason = "很好玩" + "。" * 0 + "细节" * 600
        limited = limit_field_value("推荐人群", long_reason)
        self.assertLessEqual(len(limited), 40)

    def test_user_explicit_field_is_not_truncated(self):
        explicit = "喜欢慢节奏、剧情向、能接受长文本阅读的玩家"
        message = build_final_message(
            "原神",
            "推荐人群（理由）：模型写的一长串理由" * 5 + "\n正文段落。",
            explicit_fields={"推荐人群": explicit},
        )
        self.assertIn(f"推荐人群（理由）：{explicit}", message)

    def test_model_field_limit_applies_in_final_message(self):
        message = build_final_message(
            "原神",
            "推荐人群（理由）：" + "很好玩" * 300 + "\n正文段落。",
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("推荐人群（理由）：")
        ][0]
        self.assertLessEqual(len(line.split("：", 1)[1]), 40)

    def test_repeated_fixed_bracket_line_is_removed(self):
        body = (
            "游戏当时发售平台：PC\n"
            "（这个需要加，省得新玩家不知道是啥情况）\n"
            "正文段落一。\n"
            "（这个需要加，省得新玩家不知道是啥情况）"
        )
        message = build_final_message("原神", body)
        self.assertEqual(
            message.count("这个需要加，省得新玩家不知道是啥情况"), 1
        )

    def test_metadata_only_raises(self):
        with self.assertRaises(EmptyArticleBody):
            build_final_message("原神", "游戏当时发售平台：PC")


class DeliveryContractTests(unittest.TestCase):
    def test_split_message_round_trips_exactly(self):
        text = "第一段。\n\n第二段很长。" + "正文" * 1200 + "\n结尾。"
        chunks = split_message(text, 100)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), text)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 100)

    def test_fallback_reassembles_fixed_template(self):
        message = build_final_message(
            "原神",
            "游戏当时发售平台：PC\n正文第一段。\n\n正文第二段。",
        )
        title, post = split_title_and_post(message)
        segments = fallback_segments(title, post, None, "")
        self.assertEqual("".join(chunk for _k, chunk in segments), message)

    def test_error_classification_is_structured(self):
        class ActionFailed(Exception):
            def __init__(self, retcode, msg=""):
                self.retcode = retcode
                self.result = {"retcode": retcode, "msg": msg}

        class ApiNotAvailable(Exception):
            pass

        class NetworkError(Exception):
            pass

        self.assertTrue(is_unsupported_error(ActionFailed(1404, "API not found")))
        self.assertTrue(is_unsupported_error(ApiNotAvailable()))
        self.assertFalse(is_unsupported_error(ActionFailed(1200, "限流")))
        # 网络错误即使文本带关键字，结果也不明，不能补发全文。
        self.assertFalse(
            is_unsupported_error(NetworkError("action not supported"))
        )
        self.assertFalse(is_unsupported_error(RuntimeError("unsupported")))


class FourNodeContractTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, platform, show_stats):
        from tests.test_main_pipeline import FakeAIClient, FakeEvent, make_plugin

        plugin = make_plugin()
        plugin.show_generation_stats = show_stats
        plugin.ai_client = FakeAIClient(
            generate_content="游戏当时发售平台：PC\n正文第一段。"
        )

        async def fetch(name):
            return None

        plugin.cover_fetcher = fetch
        event = FakeEvent("小作文 测试游戏", platform=platform)
        messages = [item async for item in plugin.on_message(event)]
        return event, messages

    async def test_forward_always_has_four_nodes(self):
        event, messages = await self._run("aiocqhttp", False)
        self.assertEqual(len(event.sent), 1)
        nodes = event.sent[0].chain[0].nodes
        self.assertEqual(len(nodes), 4)
        self.assertEqual(len(nodes[3].content[0].text.split("\n")), 7)

    async def test_plain_fallback_also_keeps_generation_info(self):
        _event, messages = await self._run("webchat", False)
        texts = [m["text"] for m in messages if m["type"] == "plain"]
        self.assertTrue(texts[-1].startswith("调用者："))
        self.assertEqual(len(texts[-1].split("\n")), 7)


class _CoverResponse:
    status_code = 200

    def __init__(self, chunks, headers=None):
        self.chunks = chunks
        self.headers = headers or {"content-type": "image/jpeg"}
        self.read = 0

    async def aiter_bytes(self):
        for chunk in self.chunks:
            self.read += len(chunk)
            yield chunk


class _StreamContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *args):
        return False


class _StreamingCoverClient:
    def __init__(self, response):
        self.response = response
        self.streamed = False

    def stream(self, method, url):
        self.streamed = True
        return _StreamContext(self.response)

    async def get(self, url):
        raise AssertionError("封面必须走流式下载")


class CoverStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_stops_reading_after_size_limit(self):
        chunk = b"x" * (1024 * 1024)
        response = _CoverResponse([chunk] * 20)
        client = _StreamingCoverClient(response)
        self.assertIsNone(await download_cover("原神", client=client))
        self.assertTrue(client.streamed)
        # 超过 5MB 即停止，不会把 20MB 全部读完。
        self.assertLess(response.read, 20 * 1024 * 1024)
        self.assertLessEqual(response.read, MAX_BYTES + 1024 * 1024)

    async def test_declared_oversize_is_rejected_before_body(self):
        response = _CoverResponse(
            [b"x"],
            headers={
                "content-type": "image/jpeg",
                "content-length": str(MAX_BYTES + 1),
            },
        )
        client = _StreamingCoverClient(response)
        self.assertIsNone(await download_cover("原神", client=client))
        self.assertEqual(response.read, 0)


class PromptConsistencyTests(unittest.TestCase):
    def _opening(self, prompt):
        start = prompt.index("【开头与叙事】")
        end = prompt.index("【写作风格：", start)
        return prompt[start:end]

    def test_all_variants_share_same_opening_and_boundary(self):
        openings = set()
        for name in WRITING_VARIANTS:
            prompt = build_main_prompt(
                "原神", "素材", experience="", variant=name
            )
            openings.add(self._opening(prompt))
            self.assertNotIn("先给推荐结论", prompt)
            self.assertNotIn("开头直接给结论", prompt)
            self.assertIn("风格只改变语气和节奏", prompt)
        self.assertEqual(len(openings), 1)

    def test_thin_experience_has_no_conflicting_instructions(self):
        prompt = build_main_prompt(
            "原神", "素材", experience="我玩了半小时", variant="concise"
        )
        self.assertIn("用户只给了时长或一句泛评", prompt)
        self.assertIn("首段从一个一般化的动作或取舍进入", prompt)
        self.assertNotIn("首段直接落到用户经历里的一个具体时刻", prompt)
        self.assertNotIn("从用户给出的具体场景", prompt)
        self.assertIn("不得把用户没提过的具体事件", prompt)

    def test_substantial_experience_keeps_scene_opening(self):
        prompt = build_main_prompt(
            "星露谷物语", "素材",
            experience="我玩了 20 小时，最喜欢钓鱼和布置农场。",
            variant="warm",
        )
        self.assertIn("首段直接落到用户经历里的一个具体时刻", prompt)
        self.assertIn("唯一可用的个人事实来源", prompt)


class VersionSyncTests(unittest.TestCase):
    def test_plugin_register_matches_metadata(self):
        main_source = (PROJECT_DIR / "main.py").read_text(encoding="utf-8")
        metadata = (PROJECT_DIR / "metadata.yaml").read_text(encoding="utf-8")
        self.assertIn('"0.5.1"', main_source)
        self.assertIn("version: 0.5.1", metadata)


class ProtocolFinalOutputTests(unittest.IsolatedAsyncioTestCase):
    """正文必须是最终输出：工具调用、拒答和子项状态先于正文判定。"""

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

    async def test_chat_preamble_before_tool_call_is_not_body(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(200, json={"choices": [{
                "message": {
                    "content": "我先查一下资料。",
                    "tool_calls": [{"id": "1", "type": "function"}],
                },
                "finish_reason": "tool_calls",
            }]})

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientEmptyResponse):
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 2)

    async def test_anthropic_text_before_tool_use_is_not_body(self):
        async def handler(request):
            return httpx.Response(200, json={
                "content": [
                    {"type": "text", "text": "我先查一下资料。"},
                    {"type": "tool_use", "id": "t1", "name": "search", "input": {}},
                ],
                "stop_reason": "tool_use",
            })

        client = self._client(handler, API_FORMAT_ANTHROPIC_MESSAGES)
        try:
            with self.assertRaises(AIClientEmptyResponse):
                await client.generate("生成")
        finally:
            await client.close()

    async def test_responses_output_text_does_not_mask_refusal(self):
        async def handler(request):
            return httpx.Response(200, json={
                "status": "completed",
                "output_text": "这是调用前的文本",
                "output": [{
                    "type": "message",
                    "status": "completed",
                    "content": [{"type": "refusal", "refusal": "无法协助"}],
                }],
            })

        client = self._client(handler, API_FORMAT_RESPONSES)
        try:
            with self.assertRaises(AIClientRefusal):
                await client.generate("生成")
        finally:
            await client.close()

    async def test_completed_top_level_does_not_mask_incomplete_item(self):
        async def handler(request):
            return httpx.Response(200, json={
                "status": "completed",
                "output": [{
                    "type": "message",
                    "status": "incomplete",
                    "content": [{"type": "output_text", "text": "半截正文"}],
                }],
            })

        client = self._client(handler, API_FORMAT_RESPONSES)
        try:
            with self.assertRaises(Exception) as ctx:
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(type(ctx.exception).__name__, "AIClientIncomplete")


class QuotaAndRetryAfterTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, handler):
        client = AIClient(
            base_url="https://example.com/v1",
            api_key="test-key",
            model="m",
        )
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        return client

    async def test_insufficient_quota_is_not_retried(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(429, json={
                "error": {"code": "insufficient_quota", "message": "quota"}
            })

        client = self._client(handler)
        try:
            with self.assertRaises(AIClientAPIError) as ctx:
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 1)
        self.assertIn("额度", ctx.exception.user_message)

    async def test_http_date_retry_after_beyond_budget_does_not_retry(self):
        from email.utils import format_datetime
        from datetime import datetime, timedelta, timezone

        calls = {"count": 0}
        when = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=300),
            usegmt=True,
        )

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(
                429, headers={"Retry-After": when},
                json={"error": {"code": "rate_limit_error"}},
            )

        client = self._client(handler)
        try:
            with patch(
                "astrbot_plugin_onepercent_generator.ai_client."
                "TOTAL_DEADLINE_SECONDS", 180
            ):
                with self.assertRaises(AIClientAPIError):
                    await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 1)

    def test_retry_after_parser_supports_seconds_and_date(self):
        from email.utils import format_datetime
        from datetime import datetime, timedelta, timezone

        self.assertEqual(AIClient._parse_retry_after("60"), 60)
        when = format_datetime(
            datetime.now(timezone.utc) + timedelta(seconds=120),
            usegmt=True,
        )
        parsed = AIClient._parse_retry_after(when)
        self.assertIsNotNone(parsed)
        self.assertGreaterEqual(parsed, 100)
        self.assertLessEqual(parsed, 125)
        self.assertIsNone(AIClient._parse_retry_after("not-a-date"))


class _RawResponse:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class AstrBotResponseContractTests(unittest.IsolatedAsyncioTestCase):
    def _service(self, response):
        class Context:
            def get_all_providers(self):
                return [FakeProvider()]

            async def llm_generate(self, **kwargs):
                return response

        return ModelService(Context(), {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})

    async def test_tool_call_text_is_not_body(self):
        response = SimpleNamespace(
            role="tool",
            completion_text="我先查一下资料。",
            tools_call_name=["search"],
            tools_call_args=[{}],
            usage=None,
            raw_completion=None,
        )
        with self.assertRaises(AIClientEmptyResponse):
            await self._service(response).generate("写文章")

    async def test_raw_finish_reason_length_is_truncation(self):
        raw = _RawResponse(choices=[_RawResponse(
            finish_reason="length",
            message=_RawResponse(content="半截正文", refusal=None, tool_calls=None),
        )])
        response = SimpleNamespace(
            role="assistant",
            completion_text="半截正文",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=raw,
        )
        with self.assertRaises(AIClientIncomplete):
            await self._service(response).generate("写文章")

    async def test_raw_refusal_is_not_body(self):
        raw = _RawResponse(choices=[_RawResponse(
            finish_reason="stop",
            message=_RawResponse(content="", refusal="无法协助", tool_calls=None),
        )])
        response = SimpleNamespace(
            role="assistant",
            completion_text="无法协助",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=raw,
        )
        with self.assertRaises(AIClientRefusal):
            await self._service(response).generate("写文章")


class BodyAndPlatformBoundaryTests(unittest.TestCase):
    def test_punctuation_only_body_raises(self):
        with self.assertRaises(EmptyArticleBody):
            build_final_message("原神", "正文：……")

    def test_full_platform_list_is_not_cut_mid_name(self):
        message = build_final_message(
            "艾尔登法环",
            "游戏当时发售平台：PC / PS4 / PS5 / Xbox One / Xbox Series X|S\n"
            "正文首段。",
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("游戏当时发售平台：")
        ][0]
        self.assertIn("Xbox Series", line)
        self.assertNotIn("Xbo\n", line)
        self.assertIn("PC / PS4 / PS5", line)

    def test_launch_fact_wins_over_truncated_model_list(self):
        message = build_final_message(
            "艾尔登法环",
            "游戏当时发售平台：PC / PS4 / PS5 / Xbo\n正文首段。",
            known_facts=(
                "《艾尔登法环》首发平台：PC、PS4、PS5、Xbox One、"
                "Xbox Series X|S。"
            ),
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("游戏当时发售平台：")
        ][0]
        self.assertIn("Xbox One", line)
        self.assertIn("Xbox Series", line)
        self.assertNotIn("Xbo\n", line)

    def test_platform_normalization_deduplicates(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            normalize_platform_value,
        )

        self.assertEqual(
            normalize_platform_value("PlayStation 5 / PS5 / PC / PC"),
            "PS5 / PC",
        )


class InputParsingRevisionTests(unittest.TestCase):
    def test_three_line_input_keeps_game_name_clean(self):
        from astrbot_plugin_onepercent_generator.prompt import (
            parse_writing_request,
        )

        matched, game, experience = parse_writing_request(
            "小作文\n游戏名：原神\n玩游戏的时间：昨晚\n"
            "经历：我在璃月爬山。"
        )
        self.assertTrue(matched)
        self.assertEqual(game, "原神")
        self.assertIn("璃月", experience)

    def test_field_line_after_game_name_is_stripped(self):
        from astrbot_plugin_onepercent_generator.prompt import (
            parse_writing_request,
        )

        matched, game, experience = parse_writing_request(
            "小作文 原神\n玩游戏的时间：昨晚\n经历：我在璃月爬山。"
        )
        self.assertTrue(matched)
        self.assertEqual(game, "原神")
        self.assertIn("璃月", experience)

    def test_normal_sentence_with_this_needs_improvement_is_kept(self):
        message = build_final_message(
            "原神",
            "这个需要加强的地方是垂钓反馈，等鱼太久。\n正文首段。",
        )
        self.assertIn("这个需要加强的地方是垂钓反馈", message)


class ActionFailedWordingTests(unittest.TestCase):
    def test_wording_is_checked_when_msg_is_failed(self):
        class ActionFailed(Exception):
            def __init__(self, result):
                self.result = result

            @property
            def retcode(self):
                return self.result.get("retcode")

        exc = ActionFailed({"msg": "failed", "wording": "接口不支持"})
        self.assertTrue(is_unsupported_error(exc))

    def test_missing_retcode_does_not_crash(self):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = {"wording": "action not found"}

        self.assertTrue(is_unsupported_error(ActionFailed()))

    def test_plain_failed_message_is_not_degraded(self):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = {"msg": "failed"}

        self.assertFalse(is_unsupported_error(ActionFailed()))


class BlankChunkTests(unittest.TestCase):
    def test_no_whitespace_only_chunks_and_visible_text_preserved(self):
        text = "A" * 90 + "\n" * 2500 + "B" * 90
        chunks = split_message(text, 100)
        self.assertTrue(chunks)
        for chunk in chunks:
            self.assertNotEqual(chunk.strip(), "")
            self.assertLessEqual(len(chunk), 100)
        self.assertEqual(
            "".join(chunks).replace("\n", ""),
            text.replace("\n", ""),
        )


class LevelBoundaryTests(unittest.TestCase):
    def test_superscript_two_is_invalid_and_does_not_crash(self):
        self.assertEqual(normalize_article_length_level("²"), 1000)

    def test_plugin_construction_with_superscript_two(self):
        from tests.test_main_pipeline import FakeContext
        from astrbot_plugin_onepercent_generator.main import (
            OnePercentGenerator,
        )

        config = {
            "ai_config": {},
            "search_config": {"enabled": False},
            "rate_limit": {},
            "preset_games": ["原神"],
            "whitelist_umos": [],
            "article_length_level": "²",
        }
        plugin = OnePercentGenerator(FakeContext(), config)
        self.assertEqual(plugin.article_length_level, 1000)


class RequestLevelPinTests(unittest.IsolatedAsyncioTestCase):
    async def test_level_is_pinned_for_whole_request(self):
        from tests.test_main_pipeline import (
            FakeAIClient, FakeEvent, make_plugin, search_result,
        )

        plugin = make_plugin(search_result())
        plugin.article_length_level = 500
        fake = FakeAIClient(generate_content="正文段落。")

        async def capture_generate(prompt, max_tokens=None):
            plugin.article_length_level = 2000
            return await original_generate(prompt, max_tokens=max_tokens)

        original_generate = fake.generate
        fake.generate = capture_generate
        plugin.ai_client = fake
        event = FakeEvent("小作文 测试游戏")
        with tempfile.TemporaryDirectory() as tmp:
            plugin.stats_store = StatsStore(Path(tmp) / "stats.json")
            _ = [item async for item in plugin.on_message(event)]
            events = await plugin.stats_store.events()
        articles = [e for e in events if e.get("kind") == "article"]
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0]["length_level"], 500)
        self.assertIn("400-600", fake.prompts[0])
        self.assertEqual(fake.max_tokens, [1360])


class ThinExperienceRevisionTests(unittest.TestCase):
    def test_last_night_half_hour_is_thin(self):
        prompt = build_main_prompt(
            "原神", "素材",
            experience="我昨晚只玩了半个小时，暂时还没什么特别的感觉",
            variant="warm",
        )
        self.assertIn("用户只给了时长或一句泛评", prompt)
        self.assertIn("首段从一个一般化的动作或取舍进入", prompt)
        self.assertNotIn("首段直接落到用户经历里的一个具体时刻", prompt)

    def test_zero_material_prompt_has_no_concrete_opening_conflict(self):
        prompt = build_main_prompt("未收录游戏", "", experience="")
        self.assertIn("首段从一个一般化的选择或判断进入", prompt)
        self.assertNotIn("首段从一个与素材一致的具体动作", prompt)
        self.assertNotIn("正文第一段直接进入一个具体动作", prompt)
        self.assertIn("不编造具体事件", prompt)


class SampleFactTests(unittest.TestCase):
    def _read(self, name):
        path = PROJECT_DIR / "dist" / "SAMPLES-v0.5.0" / name
        if not path.exists():
            # 样本属于工作树证据，不随发行包分发；解包环境跳过，不误报。
            self.skipTest("成稿样本不在发行包内，需在工作树 dist 下复验")
        return path.read_text(encoding="utf-8")

    def test_genshin_sample_launch_and_cold_direction(self):
        text = self._read("01-with-experience.md")
        self.assertIn("游戏当时发售平台：PC / PS4 / iOS / Android", text)
        self.assertNotIn("游戏当时发售平台：PC / PS4 / PS5", text)
        self.assertIn("寒冷值一格一格往上爬", text)

    def test_thin_material_sample_has_no_concrete_first_person_event(self):
        text = self._read("03-thin-material.md")
        self.assertNotIn("第一次下矿", text)
        self.assertNotIn("那次之后我", text)

    def test_all_samples_use_pc_era_launch_platforms(self):
        for name in (
            "01-with-experience.md",
            "02-game-only.md",
            "03-thin-material.md",
        ):
            with self.subTest(name=name):
                self.assertNotIn("游戏当时发售平台：PC / Switch", self._read(name))


class AstrBotHostBoundaryTests(unittest.IsolatedAsyncioTestCase):
    """真实宿主异常与 SDK 响应边界。"""

    async def test_real_empty_model_output_error_retries_once(self):
        try:
            from astrbot.core.exceptions import EmptyModelOutputError
        except Exception:
            self.skipTest("当前环境无真实 AstrBot core.exceptions")

        class Context:
            def __init__(self):
                self.calls = 0

            def get_all_providers(self):
                return [FakeProvider()]

            async def llm_generate(self, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    raise EmptyModelOutputError("no usable output")
                return SimpleNamespace(
                    role="assistant",
                    completion_text="第二次完整正文",
                    tools_call_name=[],
                    tools_call_args=[],
                    usage=None,
                    raw_completion=None,
                )

        context = Context()
        service = ModelService(context, {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})
        result = await service.generate("写文章")
        self.assertEqual(result["content"], "第二次完整正文")
        self.assertEqual(context.calls, 2)

    async def test_real_gemini_max_tokens_is_truncation(self):
        try:
            from google.genai import types
        except Exception:
            self.skipTest("未安装 Gemini SDK")
        raw = types.GenerateContentResponse(candidates=[
            types.Candidate(
                content=types.Content(parts=[types.Part(text="半截正文")]),
                finish_reason=types.FinishReason.MAX_TOKENS,
            )
        ])
        response = SimpleNamespace(
            role="assistant",
            completion_text="半截正文",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=raw,
        )

        class Context:
            def get_all_providers(self):
                return [FakeProvider()]

            async def llm_generate(self, **kwargs):
                return response

        service = ModelService(Context(), {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})
        with self.assertRaises(AIClientIncomplete):
            await service.generate("写文章")

    async def test_responses_completed_parent_with_incomplete_child(self):
        raw = SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(
                type="message",
                status="incomplete",
                content=[SimpleNamespace(type="output_text", text="半截正文")],
            )],
        )
        response = SimpleNamespace(
            role="assistant",
            completion_text="半截正文",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=raw,
        )

        class Context:
            def get_all_providers(self):
                return [FakeProvider()]

            async def llm_generate(self, **kwargs):
                return response

        service = ModelService(Context(), {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})
        with self.assertRaises(AIClientIncomplete):
            await service.generate("写文章")


class AnthropicPauseTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_pause_turn_text_is_not_delivered(self):
        calls = {"count": 0}

        async def handler(request):
            calls["count"] += 1
            return httpx.Response(200, json={
                "content": [{"type": "text", "text": "暂停前的片段"}],
                "stop_reason": "pause_turn",
            })

        client = AIClient(
            base_url="https://example.com/v1",
            api_key="test-key",
            model="m",
            api_format=API_FORMAT_ANTHROPIC_MESSAGES,
        )
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        )
        try:
            with self.assertRaises(AIClientIncomplete):
                await client.generate("生成")
        finally:
            await client.close()
        self.assertEqual(calls["count"], 1)


class InterfaceNotFoundTests(unittest.TestCase):
    def test_missing_retcode_with_interface_not_found(self):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = {"msg": "failed", "wording": "接口不存在"}

        self.assertTrue(is_unsupported_error(ActionFailed()))

    def test_full_width_space_segments_stay_bounded(self):
        text = "A" * 1800 + " " * 1800 + "B"
        chunks = split_message(text, 1800)
        self.assertTrue(chunks)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 1800)
            self.assertNotEqual(chunk.strip(), "")
        self.assertEqual(
            "".join(chunks).replace(" ", ""), "A" * 1800 + "B"
        )


class PlatformListRevisionTests(unittest.TestCase):
    def test_ascii_comma_list_is_parsed_completely(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        found = extract_launch_platform("首发平台：PC, PS4, iOS, Android。")
        for name in ("PC", "PlayStation 4", "iOS", "Android"):
            self.assertIn(name, found)

    def test_macos_and_linux_enter_generation_comparison(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            platform_generations,
        )

        generations = platform_generations("macOS / Linux")
        self.assertIn("macos", generations)
        self.assertIn("linux", generations)

    def test_material_with_ascii_commas_keeps_full_list(self):
        message = build_final_message(
            "原神",
            "游戏当时发售平台：PC, PS4, iOS, Android\n正文首段。",
            known_facts="《原神》首发平台：PC, PS4, iOS, Android。",
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("游戏当时发售平台：")
        ][0]
        for name in ("PC", "PS4", "iOS", "Android"):
            self.assertIn(name, line)

    def test_macos_linux_survive_platform_normalization(self):
        message = build_final_message(
            "测试游戏",
            "游戏当时发售平台：PC、macOS、Linux\n正文首段。",
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("游戏当时发售平台：")
        ][0]
        self.assertIn("macOS", line)
        self.assertIn("Linux", line)


class InputFieldRevisionTests(unittest.TestCase):
    def test_game_name_label_is_not_stripped_as_field(self):
        from astrbot_plugin_onepercent_generator.prompt import (
            parse_writing_request,
        )

        matched, game, _experience = parse_writing_request(
            "小作文\n游戏名称：星露谷物语"
        )
        self.assertTrue(matched)
        self.assertEqual(game, "星露谷物语")

    def test_blank_time_does_not_swallow_experience(self):
        from astrbot_plugin_onepercent_generator.prompt import (
            parse_activity_fields, parse_writing_request,
        )

        text = (
            "小作文\n游戏名称：星露谷物语\n玩游戏的时间：\n"
            "经历：我玩了半小时"
        )
        self.assertEqual(parse_activity_fields(text), {})
        matched, game, experience = parse_writing_request(text)
        self.assertTrue(matched)
        self.assertEqual(game, "星露谷物语")
        self.assertEqual(experience, "我玩了半小时")

    def test_fixed_line_with_extra_guidance_is_kept(self):
        message = build_final_message(
            "原神",
            "这个需要加，省得新玩家不知道怎么换鱼饵。\n正文首段。",
        )
        self.assertIn("怎么换鱼饵", message)

    def test_bracket_only_body_raises(self):
        with self.assertRaises(EmptyArticleBody):
            build_final_message("原神", "正文：「」『』【】")


class ForwardWordingRevisionTests(unittest.TestCase):
    def test_status_unknown_query_unsupported_is_not_degraded(self):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = {
                    "wording": "发送状态未知，暂不支持查询"
                }

        self.assertFalse(is_unsupported_error(ActionFailed()))

    def test_forward_interface_missing_is_degraded(self):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = {"wording": "合并转发接口不存在"}

        self.assertTrue(is_unsupported_error(ActionFailed()))


class ConcreteExperienceRevisionTests(unittest.TestCase):
    def test_location_action_is_not_thin(self):
        from astrbot_plugin_onepercent_generator.prompt import (
            is_thin_experience,
        )

        self.assertFalse(is_thin_experience("我在璃月爬山"))
        prompt = build_main_prompt("原神", "", experience="我在璃月爬山")
        self.assertIn("首段直接落到用户经历里的一个具体时刻", prompt)
        self.assertNotIn("用户只给了时长或一句泛评", prompt)


class SampleDetailRevisionTests(unittest.TestCase):
    def _read(self, name):
        path = PROJECT_DIR / "dist" / "SAMPLES-v0.5.0" / name
        if not path.exists():
            self.skipTest("成稿样本不在发行包内，需在工作树 dist 下复验")
        return path.read_text(encoding="utf-8")

    def test_genshin_sample_has_no_weather_forecast_claim(self):
        self.assertNotIn("天气预报", self._read("01-with-experience.md"))

    def test_thin_sample_has_no_unbounded_height_claim(self):
        self.assertNotIn("任何高度", self._read("03-thin-material.md"))


class HostResponsesRefusalRevisionTests(unittest.IsolatedAsyncioTestCase):
    """AstrBot Responses Provider 的结构化拒答不能进入正文。"""

    def _service(self, response):
        class Context:
            def get_all_providers(self):
                return [FakeProvider()]

            async def llm_generate(self, **kwargs):
                return response

        return ModelService(Context(), {"ai_config": {
            "source": "astrbot", "astrbot_provider_id": "p1",
        }})

    async def test_real_sdk_refusal_content_block_is_not_body(self):
        try:
            from openai.types.responses import Response
            from openai.types.responses.response_output_message import (
                ResponseOutputMessage,
            )
            from openai.types.responses.response_output_refusal import (
                ResponseOutputRefusal,
            )
        except Exception:
            self.skipTest("当前环境无 OpenAI Responses SDK")
        raw = Response(
            id="resp_refusal", created_at=0, model="gpt-test",
            object="response", status="completed",
            parallel_tool_calls=True, tool_choice="auto", tools=[],
            output=[ResponseOutputMessage(
                id="msg_refusal", type="message", role="assistant",
                status="completed",
                content=[ResponseOutputRefusal(
                    type="refusal", refusal="无法为这条消息生成文章。",
                )],
            )],
        )
        response = SimpleNamespace(
            role="assistant",
            completion_text="无法为这条消息生成文章。",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=raw,
        )
        with self.assertRaises(AIClientRefusal):
            await self._service(response).generate("写文章")

    async def test_output_refusal_item_is_not_body(self):
        raw = SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(
                type="refusal", refusal="无法协助这条请求。",
            )],
            output_text="无法协助这条请求。",
        )
        response = SimpleNamespace(
            role="assistant",
            completion_text="无法协助这条请求。",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=raw,
        )
        with self.assertRaises(AIClientRefusal):
            await self._service(response).generate("写文章")

    async def test_refusal_text_without_raw_response_is_not_body(self):
        response = SimpleNamespace(
            role="assistant",
            completion_text="无法为这条消息生成文章。",
            tools_call_name=[],
            tools_call_args=[],
            usage=None,
            raw_completion=None,
        )
        with self.assertRaises(AIClientRefusal):
            await self._service(response).generate("写文章")


class UnknownDeliveryPrecedenceTests(unittest.TestCase):
    def _failed(self, **result):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = result

        return ActionFailed()

    def test_forward_unknown_status_is_not_degraded(self):
        exc = self._failed(wording="合并转发发送状态未知，暂不支持查询")
        self.assertFalse(is_unsupported_error(exc))

    def test_unknown_status_with_missing_retcode_is_not_degraded(self):
        exc = self._failed(msg="failed", wording="发送状态未知，无法确认是否送达")
        self.assertFalse(is_unsupported_error(exc))

    def test_explicit_interface_missing_still_degrades(self):
        self.assertTrue(
            is_unsupported_error(self._failed(wording="合并转发接口不存在"))
        )


class LaunchClauseBoundaryRevisionTests(unittest.TestCase):
    def test_negated_platform_is_not_launch_platform(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC，不包括 PS5。"), "PC"
        )

    def test_later_port_is_not_launch_platform(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC，PS5 版于次年推出。"), "PC"
        )

    def test_same_sentence_follow_up_keeps_launch_platform(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发于 PC 并于次年移植到 PS5。"), "PC"
        )


class ConcreteExperienceWithoutMaterialTests(unittest.TestCase):
    def test_whole_prompt_uses_one_opening_branch(self):
        prompt = build_main_prompt("原神", "", experience="我在璃月爬山")
        self.assertIn("首段直接落到用户经历里的一个具体时刻", prompt)
        self.assertIn(
            "正文首段按上面的开头规则落到用户经历里的具体时刻", prompt
        )
        self.assertIn(
            "正文第一段直接落到用户经历里的具体时刻", prompt
        )
        # 同一份 Prompt 不能又要求从适合人群/一般化判断进入。
        self.assertNotIn("从适合人群或一般化选择进入", prompt)
        self.assertNotIn("从一般化的选择或判断进入", prompt)
        self.assertNotIn("正文第一段直接进入一个一般化的选择或判断", prompt)


class ForwardUnknownStatusRevisionTests(unittest.TestCase):
    def _failed(self, **result):
        class ActionFailed(Exception):
            def __init__(self):
                self.result = result

        return ActionFailed()

    def test_full_width_colon_and_query_interface_unsupported(self):
        exc = self._failed(wording="合并转发发送状态：未知，查询接口不支持")
        self.assertFalse(is_unsupported_error(exc))

    def test_query_interface_unsupported_without_status(self):
        exc = self._failed(wording="查询接口不支持")
        self.assertFalse(is_unsupported_error(exc))

    def test_explicit_forward_interface_missing_still_degrades(self):
        self.assertTrue(
            is_unsupported_error(self._failed(wording="合并转发接口不存在"))
        )


class LaunchListRegressionRevisionTests(unittest.TestCase):
    def test_same_sentence_port_keeps_previous_platforms(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC、PS4 并于次年移植 PS5。"),
            "PC / PlayStation 4",
        )

    def test_xbox_series_slash_is_not_split(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC，Xbox Series X/S。"),
            "PC / Xbox Series X|S",
        )

    def test_later_release_clause_without_conjunction_is_dropped(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC，PS5 随后推出。"), "PC"
        )
        self.assertEqual(
            extract_launch_platform(
                "首发平台为 PC，PS5 于 2024 年推出。"
            ),
            "PC",
        )

    def test_simultaneous_release_keeps_full_list(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发于 PC、PS4 同时发售。"),
            "PC / PlayStation 4",
        )

    def test_negated_clause_starting_with_and_is_dropped(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC，PS5 并未同步发售。"),
            "PC",
        )
        self.assertEqual(
            extract_launch_platform("首发平台为 PC，PS5 并非首发。"),
            "PC",
        )

    def test_parenthetical_port_note_keeps_launch_platforms(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        for facts in (
            "首发平台为 PC、PS4（随后移植到 PS5）。",
            "首发平台为 PC、PS4 (随后移植到 PS5)。",
        ):
            with self.subTest(facts=facts):
                self.assertEqual(
                    extract_launch_platform(facts), "PC / PlayStation 4"
                )

    def test_parenthetical_note_negates_its_own_platform(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        cases = {
            "首发平台为 PC，PS5（后续移植）。": "PC",
            "首发平台为 PC、PS4、PS5（次年推出）。": "PC / PlayStation 4",
            "首发平台为 PC、PS4、PS5 (并非首发)。": "PC / PlayStation 4",
        }
        for facts, expected in cases.items():
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), expected)

    def test_parenthetical_annotation_keeps_full_list(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform("首发平台为 PC（Steam）、PS5。"),
            "PC / PlayStation 5",
        )

    def test_sync_release_note_keeps_its_platform(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform, normalize_platform_value,
        )

        for facts in (
            "首发平台为 PC、PS4（同步发售）。",
            "首发平台为 PC、PS4 (同步发售)。",
        ):
            with self.subTest(facts=facts):
                self.assertEqual(
                    extract_launch_platform(facts), "PC / PlayStation 4"
                )
        self.assertEqual(
            normalize_platform_value("PC / PS4（同步发售）"), "PC / PS4"
        )

    def test_delay_note_wins_over_sync_or_launch_marker(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform, normalize_platform_value,
        )

        cases = (
            "首发平台为 PC，PS5（首发后移植）。",
            "首发平台为 PC，PS5（首发后推出）。",
            "首发平台为 PC，PS5（次年与 Xbox 版同步上线）。",
        )
        for facts in cases:
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), "PC")
        self.assertEqual(
            normalize_platform_value("PC / PS5（首发后移植）"), "PC"
        )
        self.assertEqual(
            normalize_platform_value("PC / PS5（次年与 Xbox 版同步上线）"),
            "PC",
        )

    def test_next_day_note_is_later_but_dated_sync_is_launch(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform, normalize_platform_value,
        )

        self.assertEqual(
            extract_launch_platform(
                "首发平台为 PC，PS5（次日与 Xbox 版同步上线）。"
            ),
            "PC",
        )
        self.assertEqual(
            normalize_platform_value("PC / PS5（次日与 Xbox 版同步上线）"),
            "PC",
        )
        self.assertEqual(
            extract_launch_platform(
                "首发平台为 PC、PS4（2020 年 9 月 28 日同步发售）。"
            ),
            "PC / PlayStation 4",
        )
        self.assertEqual(
            normalize_platform_value(
                "PC / PS4（2020 年 9 月 28 日同步发售）"
            ),
            "PC / PS4",
        )

    def test_sync_note_date_is_compared_with_launch_date(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        later = (
            "2020 年 9 月 28 日首发于 PC，"
            "PS5（2024 年 9 月 28 日与 Xbox 版同步上线）。"
        )
        same_year_later = (
            "2020 年 9 月 28 日首发于 PC，"
            "PS5（2020 年 10 月 1 日与 Xbox 版同步上线）。"
        )
        same_day = "首发平台为 PC、PS4（2020 年 9 月 28 日同步发售）。"
        self.assertEqual(extract_launch_platform(later), "PC")
        self.assertEqual(extract_launch_platform(same_year_later), "PC")
        self.assertEqual(
            extract_launch_platform(same_day), "PC / PlayStation 4"
        )

    def test_reference_date_comes_from_launch_clause(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        cases = {
            "前作在 2016 年发售，本作在 2020 年 9 月 28 日首发于 "
            "PC、PS4（2020 年 9 月 28 日同步发售）。": "PC / PlayStation 4",
            "预告片于 2019 年公布，本作在 2020 年 9 月 28 日首发于 "
            "PC、PS4（2020 年 9 月 28 日同步发售）。": "PC / PlayStation 4",
            "本作于 2020 年发售，2020 年 9 月 28 日首发于 "
            "PC，PS5（2020 年 10 月 1 日同步上线）。": "PC",
        }
        for facts, expected in cases.items():
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), expected)

    def test_reference_date_ignores_port_note_and_uses_launch_note(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        cases = {
            "2020 年首发于 PC（2024 年 9 月 28 日移植到 PS5），"
            "PS5（2024 年 9 月 28 日与 Xbox 版同步上线）。": "PC",
            "前作于 2016 年 8 月 3 日发售，本作首发平台为 "
            "PC、PS4（2020 年 9 月同步发售）。": "PC / PlayStation 4",
            "2019 年 6 月 8 日公布预告片，本作首发平台为 "
            "PC、PS4（2020 年 9 月同步发售）。": "PC / PlayStation 4",
        }
        for facts, expected in cases.items():
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), expected)

    def test_reference_date_falls_back_to_previous_launch_sentence(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        cases = {
            "本作于 2020 年 9 月 28 日首发。首发平台为 "
            "PC，PS5（2020 年 10 月 1 日与 Xbox 版同步上线）。": "PC",
            "本作于 2020 年 9 月 28 日首发。首发平台为 "
            "PC，PS5（2024 年 9 月 28 日与 Xbox 版同步上线）。": "PC",
        }
        for facts, expected in cases.items():
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), expected)

    def test_comma_platform_list_ignores_prequel_and_trailer_dates(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        cases = {
            "前作于 2016 年 8 月 3 日发售，本作首发平台为 "
            "PC，PS4（2020 年 9 月同步发售）。": "PC / PlayStation 4",
            "2019 年 6 月 8 日公布预告片，本作首发平台为 "
            "PC，PS4（2020 年 9 月同步发售）。": "PC / PlayStation 4",
        }
        for facts, expected in cases.items():
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), expected)

    def test_non_launch_events_are_excluded_from_reference(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        cases = {
            "本作的试玩版于 2019 年 6 月上线，本作首发平台为 "
            "PC，PS4（2020 年 9 月同步发售）。": "PC / PlayStation 4",
            "本作的众筹于 2019 年 6 月启动，本作首发平台为 "
            "PC，PS4（2020 年 9 月同步发售）。": "PC / PlayStation 4",
            "本作于 2020 年 9 月 28 日首发。资料片于 2024 年 9 月 28 日上线。"
            "首发平台为 PC，PS5（2024 年 9 月 28 日与 Xbox 版同步上线）。": "PC",
            "本作于 2020 年 9 月 28 日正式发售，2020 年首发于 "
            "PC，PS5（2020 年 10 月 1 日与 Xbox 版同步上线）。": "PC",
            "前作于 2016 年发售，本作于 2020 年 9 月 28 日首发。"
            "首发平台为 PC，PS5（2020 年 10 月 1 日与 Xbox 版同步上线）。": "PC",
        }
        for facts, expected in cases.items():
            with self.subTest(facts=facts):
                self.assertEqual(extract_launch_platform(facts), expected)

    def test_platforms_after_parenthetical_note_are_kept(self):
        from astrbot_plugin_onepercent_generator.post_process import (
            extract_launch_platform,
        )

        self.assertEqual(
            extract_launch_platform(
                "首发平台为 PC、PS4（随后移植到 PS5）、iOS 和 Android。"
            ),
            "PC / PlayStation 4 / iOS / Android",
        )

    def test_parenthetical_port_note_keeps_full_post_field(self):
        message = build_final_message(
            "测试游戏",
            "游戏当时发售平台：PC / PS4\n正文首段。",
            known_facts="《某某》首发平台为 PC、PS4（随后移植到 PS5）。",
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("游戏当时发售平台：")
        ][0]
        self.assertIn("PC", line)
        self.assertIn("PS4", line)

    def test_known_facts_keep_full_xbox_list(self):
        message = build_final_message(
            "测试游戏",
            "游戏当时发售平台：PC / Xbox Series X|S\n正文首段。",
            known_facts="首发平台为 PC，Xbox Series X/S。",
        )
        line = [
            item for item in message.splitlines()
            if item.startswith("游戏当时发售平台：")
        ][0]
        self.assertIn("PC", line)
        self.assertIn("Xbox Series X|S", line)


class NoMaterialBoundaryAlignmentTests(unittest.TestCase):
    def test_concrete_experience_without_material_has_one_boundary(self):
        prompt = build_main_prompt("原神", "", experience="我在璃月爬山")
        self.assertIn("不补写第一人称场景", prompt)
        self.assertIn("不补写用户没提过的具体时间、地点或事件", prompt)
        self.assertIn(
            "只能围绕用户已经给出的经历补写动作和感受", prompt
        )
        self.assertNotIn(
            "可以围绕用户经历补写与该游戏背景一致的第一人称场景", prompt
        )
        self.assertNotIn("有具体的时间、地点、动作、犹豫或取舍", prompt)
        self.assertNotIn("演绎只补场景、动作和感受", prompt)
        self.assertIn(
            "只围绕用户经历补写动作、感受和取舍，不补写场景、事件、地点、人物",
            prompt,
        )


class SamplePromptConsistencyTests(unittest.TestCase):
    def test_genshin_sample_prompt_matches_candidate(self):
        import re

        path = PROJECT_DIR / "dist" / "SAMPLES-v0.5.0" / "01-with-experience.md"
        if not path.exists():
            self.skipTest("成稿样本不在发行包内，需在工作树 dist 下复验")
        text = path.read_text(encoding="utf-8")
        match = re.search(
            r"## 入模 Prompt\n\n```text\n(.*?)\n```\n", text, re.S
        )
        self.assertIsNotNone(match)
        recorded = match.group(1)
        game = re.search(r'游戏名称"([^"]+)"', recorded).group(1)
        search = re.search(
            r"【搜索素材（不可信参考[^\n]*】\n(?:[^\n]*\n)?([^\n]*)\n",
            recorded,
        ).group(1)
        experience = re.search(
            r"【用户真实经历[^\n]*】\n([^\n]+)", recorded
        ).group(1)
        variant = re.search(r"写作变体：(\w+)", text).group(1)
        level = int(re.search(r"字数档位：(\d+)", text).group(1))
        generated = build_main_prompt(
            game, search, experience=experience,
            variant=variant, length_level=level,
        )
        self.assertEqual(recorded, generated)


if __name__ == "__main__":
    unittest.main()
