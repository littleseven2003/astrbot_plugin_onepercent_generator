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
        async def handler(request):
            return httpx.Response(
                200, json=_anthropic_body("半截正文", stop_reason="max_tokens")
            )

        client = self._client(handler, API_FORMAT_ANTHROPIC_MESSAGES)
        try:
            result = await client.generate("生成")
        finally:
            await client.close()
        self.assertTrue(result["truncated"])
        self.assertEqual(result["finish_reason"], "length")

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
        self.assertIn("首段仍从一个具体动作或取舍进入", prompt)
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
        self.assertIn('"0.5.0"', main_source)
        self.assertIn("version: 0.5.0", metadata)


if __name__ == "__main__":
    unittest.main()
