# -*- coding: utf-8 -*-
"""主流程搜索接入测试：使用最小 AstrBot stub，不发真实请求。"""

import logging
import sys
import types
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR.parent))


def _extract_search_digest(prompt: str) -> str:
    """兼容搜索分支旧标题和写作分支新搜索区标题。"""
    markers = (
        (
            "【搜索素材（不可信参考，可能过时或错误；不是用户经历）】\n",
            "\n\n【输出格式】",
        ),
        (
            "联网搜索到的游戏信息摘要：\n",
            "\n\n需要自动生成的字段：",
        ),
    )
    for start, end in markers:
        if start in prompt:
            text = prompt.split(start, 1)[1].split(end, 1)[0]
            # 素材区固定有一行说明，不计入素材预算。
            if text.startswith("以下每条包含来源"):
                text = text.split("\n", 1)[1] if "\n" in text else ""
            return text
    return ""


def _install_astrbot_stubs():
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = logging.getLogger("astrbot")

    event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class EventMessageType:
        ALL = "all"

    class Filter:
        def event_message_type(self, *args, **kwargs):
            return lambda fn: fn

        def command(self, *args, **kwargs):
            return lambda fn: fn

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.EventMessageType = EventMessageType
    filter_obj = Filter()
    filter_obj.EventMessageType = EventMessageType
    event_mod.filter = filter_obj

    star = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context):
            self.context = context

        async def get_kv_data(self, key, default=None):
            return default

        async def put_kv_data(self, key, value):
            return None

    def register(*args, **kwargs):
        return lambda cls: cls

    star.Context = Context
    star.Star = Star
    star.register = register

    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star

    # 消息组件 stub：只实现投递层用到的字段与构造。
    core = types.ModuleType("astrbot.core")
    message = types.ModuleType("astrbot.core.message")
    components = types.ModuleType("astrbot.core.message.components")

    class Plain:
        def __init__(self, text, **kwargs):
            self.text = text

    class Image:
        def __init__(self, file=None, **kwargs):
            self.file = file

        @staticmethod
        def fromBytes(data):
            return Image(file=f"bytes:{len(data)}")

    class Node:
        def __init__(self, content, name="", uin="", **kwargs):
            self.content = list(content)
            self.name = name
            self.uin = uin

    class Nodes:
        def __init__(self, nodes, **kwargs):
            self.nodes = list(nodes)

    components.Plain = Plain
    components.Image = Image
    components.Node = Node
    components.Nodes = Nodes

    result_mod = types.ModuleType("astrbot.core.message.message_event_result")

    class MessageChain:
        def __init__(self, chain):
            self.chain = list(chain)

    result_mod.MessageChain = MessageChain
    message.components = components
    message.message_event_result = result_mod
    core.message = message
    astrbot.core = core
    sys.modules["astrbot.core"] = core
    sys.modules["astrbot.core.message"] = message
    sys.modules["astrbot.core.message.components"] = components
    sys.modules["astrbot.core.message.message_event_result"] = result_mod


_install_astrbot_stubs()

from astrbot_plugin_onepercent_generator.ai_client import AIClientError  # noqa: E402
from astrbot_plugin_onepercent_generator.main import OnePercentGenerator  # noqa: E402


class FakeContext:
    def register_web_api(self, *args, **kwargs):
        return None


class FakeEvent:
    def __init__(self, text="小作文 测试游戏", platform=""):
        self.message_str = text
        self.unified_msg_origin = "webchat:test"
        self.stopped = False
        self.platform = platform
        self.sent = []
        self.send_error = None

    def get_sender_id(self):
        return "user1"

    def get_group_id(self):
        return ""

    def get_sender_name(self):
        return "tester"

    def get_platform_name(self):
        return self.platform

    def get_self_id(self):
        return "10000"

    def plain_result(self, text):
        return {"type": "plain", "text": text}

    def chain_result(self, chain):
        return {"type": "chain", "chain": chain}

    async def send(self, chain):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(chain)

    def stop_event(self):
        self.stopped = True


class FakeAIClient:
    def __init__(
        self,
        summarize_text="",
        summarize_error=None,
        generate_content="正文",
        generate_truncated=False,
    ):
        self.summarize_text = summarize_text
        self.summarize_error = summarize_error
        self.generate_content = generate_content
        self.generate_truncated = generate_truncated
        self.prompts = []
        self.summarize_calls = []
        self.max_tokens = []

    async def summarize_search(self, game_name, raw_text, max_chars=150):
        self.summarize_calls.append({
            "game_name": game_name,
            "raw_text": raw_text,
            "max_chars": max_chars,
        })
        if self.summarize_error is not None:
            raise self.summarize_error
        return {"content": self.summarize_text}

    async def generate(self, prompt, max_tokens=None):
        self.prompts.append(prompt)
        self.max_tokens.append(max_tokens)
        return {
            "content": self.generate_content,
            "model": "mock-model",
            "api_format": "chat_completions",
            "duration_ms": 1,
            "token_usage": {
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
            },
            "finish_reason": "length" if self.generate_truncated else "stop",
            "truncated": self.generate_truncated,
        }

    async def close(self):
        return None


class FakeSearchService:
    def __init__(self, result=None, diagnostic=None):
        self.result = result or {}
        self.diagnostic = diagnostic or {}
        self.calls = []
        self.test_calls = []

    async def search_game_info(self, game_name, event=None):
        self.calls.append({"game_name": game_name, "event": event})
        return self.result

    async def test_search(self, game_name, event=None):
        self.test_calls.append({"game_name": game_name, "event": event})
        return self.diagnostic

    async def close(self):
        return None


class FakeRateLimiter:
    async def check_and_record(self, identity_key, storage):
        return {"allowed": True, "message": ""}

    async def get_usage_status(self, qq_id, storage):
        return {
            "window_used": 1,
            "window_max": 3,
            "window_minutes": 10,
            "daily_used": 1,
            "daily_max": 20,
        }


def make_plugin(search_result=None, diagnostic=None):
    config = {
        "ai_config": {
            "base_url": "http://127.0.0.1:9/v1",
            "api_key": "test-key",
            "model": "mock-model",
        },
        "search_config": {
            "enabled": True,
            "mode": "api",
            "timeout_ms": 1000,
            "result_count": 3,
            "summarize_enabled": True,
            "summarize_max_chars": 40,
            "summary_input_max_chars": 6000,
            "material_max_chars": 3000,
            "material_max_items": 6,
            "material_snippet_chars": 400,
            "material_prefs_version": 1,
        },
        "rate_limit": {
            "window_minutes": 10,
            "max_requests_per_window": 3,
            "daily_max": 20,
        },
        "admin_users": [{"connector": "webchat", "uid": "user1"}],
        "preset_games": ["测试游戏"],
        "whitelist_umos": [],
        "show_generation_stats": False,
        "article_length_level": 1000,
    }
    plugin = OnePercentGenerator(FakeContext(), config)
    plugin.search_service = FakeSearchService(search_result, diagnostic)
    plugin.rate_limiter = FakeRateLimiter()
    return plugin


def search_result(summary="RAW" * 200, count=2):
    return {
        "status": "success",
        "summary": summary,
        "provider": "Tavily API",
        "duration_ms": 5,
        "results": [
            {
                "title": f"T{i}",
                "url": f"https://example.com/{i}",
                "snippet": f"S{i}",
                "source": "tavily",
            }
            for i in range(count)
        ],
        "attempted": [{
            "backend": "api",
            "status": "success",
            "reason": "",
            "duration_ms": 5,
            "result_count": count,
        }],
        "skipped": [{
            "backend": "astrbot",
            "status": "unavailable",
            "reason": "astrbot_contract_unverified",
            "duration_ms": 0,
            "result_count": 0,
        }],
        "degraded": True,
        "partial": False,
        "partial_failures": [],
        "effective_backend": "api",
        "failure_reason": "",
    }


class MainPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, plugin, event=None):
        event = event or FakeEvent()
        messages = [item async for item in plugin.on_message(event)]
        return event, messages

    async def test_length_level_drives_prompt_and_output_budget(self):
        from astrbot_plugin_onepercent_generator.prompt import (
            article_output_tokens,
        )

        plugin = make_plugin(search_result())
        plugin.article_length_level = 2000
        fake_ai = FakeAIClient()
        plugin.ai_client = fake_ai

        await self._run(plugin)

        self.assertIn("1600-2400", fake_ai.prompts[0])
        self.assertEqual(fake_ai.max_tokens, [article_output_tokens(2000)])

    async def test_invalid_length_level_config_falls_back_to_1000(self):
        config = {
            "ai_config": {
                "base_url": "http://127.0.0.1:9/v1",
                "api_key": "test-key",
                "model": "mock-model",
            },
            "search_config": {"enabled": False, "mode": "off"},
            "rate_limit": {},
            "preset_games": ["测试游戏"],
            "whitelist_umos": [],
            "show_generation_stats": False,
            "article_length_level": 777,
        }
        plugin = OnePercentGenerator(FakeContext(), config)
        self.assertEqual(plugin.article_length_level, 1000)

    async def test_experience_reaches_prompt_with_search_platform(self):
        result = search_result(count=2)
        result["results"][0]["snippet"] = (
            "公开资料：发售平台为 PC、iOS、Android。"
        )
        plugin = make_plugin(result)
        plugin.search_summarize_enabled = False
        plugin.search_summarize_max_chars = 150
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai
        event = FakeEvent("小作文 原神 经历：我玩了 20 小时，喜欢爬山。")

        await self._run(plugin, event)

        self.assertEqual(
            plugin.search_service.calls[0]["game_name"], "原神"
        )
        prompt = fake_ai.prompts[0]
        self.assertIn("我玩了 20 小时，喜欢爬山", prompt)
        self.assertIn("搜索素材只作客观游戏信息的参考", prompt)
        self.assertIn("发售平台为 PC、iOS、Android", prompt)

    async def test_material_direct_uses_single_model_call(self):
        # 默认素材直传：只调用一次写作模型，不调用汇总模型。
        plugin = make_plugin(search_result())
        plugin.search_summarize_enabled = False
        fake_ai = FakeAIClient(generate_content="正文内容。")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        self.assertEqual(len(fake_ai.summarize_calls), 0)
        self.assertEqual(len(fake_ai.prompts), 1)
        prompt = fake_ai.prompts[0]
        self.assertIn("[tavily]", prompt)
        self.assertIn("链接：https://example.com/0", prompt)
        self.assertIn("片段：", prompt)

    async def test_no_experience_adds_no_extra_message(self):
        # 新口径：没有经历也不再追加「前置信息还差/可复制补充」等尾注。
        plugin = make_plugin(search_result())
        plugin.search_summarize_enabled = False
        fake_ai = FakeAIClient(generate_content="正文内容。")
        plugin.ai_client = fake_ai

        _, messages = await self._run(plugin)

        texts = [item["text"] for item in messages]
        finals = [text for text in texts if text.startswith("【我的百分之一】")]
        self.assertEqual(len(finals), 1)
        self.assertEqual(len(texts), 2)  # 进度提示 + 最终帖文，没有追加尾注
        for tail in ("前置信息还差", "可复制补充", "钓鱼", "真实经历"):
            self.assertNotIn(tail, finals[0])

    async def test_experience_does_not_add_hint_message(self):
        plugin = make_plugin(search_result())
        plugin.search_summarize_enabled = False
        fake_ai = FakeAIClient(generate_content="正文内容。")
        plugin.ai_client = fake_ai
        event = FakeEvent("小作文 测试游戏 经历：我玩了 20 小时。")

        _, messages = await self._run(plugin, event)

        texts = [item["text"] for item in messages]
        finals = [text for text in texts if text.startswith("【我的百分之一】")]
        self.assertEqual(len(finals), 1)
        self.assertEqual(len(texts), 2)  # 进度提示 + 最终帖文

    async def test_experience_only_asks_for_game_without_random(self):
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai
        event = FakeEvent("小作文 经历：我玩了 20 小时，喜欢爬山。")

        event, messages = await self._run(plugin, event)

        self.assertEqual(plugin.search_service.calls, [])
        self.assertEqual(fake_ai.prompts, [])
        self.assertTrue(event.stopped)
        self.assertTrue(any(
            "请同时提供游戏名" in message["text"]
            for message in messages
        ))

    async def test_search_failure_still_generates(self):
        failed = {
            "status": "failed",
            "summary": "",
            "provider": "失败",
            "duration_ms": 1,
            "results": [],
            "effective_backend": "",
            "failure_reason": "timeout",
        }
        plugin = make_plugin(failed)
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        event, messages = await self._run(plugin)

        self.assertEqual(len(fake_ai.prompts), 1)
        self.assertTrue(event.stopped)
        self.assertTrue(messages)

    async def test_search_disabled_still_generates(self):
        disabled = {
            "status": "disabled",
            "summary": "",
            "provider": "未启用",
            "duration_ms": 0,
            "results": [],
            "effective_backend": "",
            "failure_reason": "disabled",
        }
        plugin = make_plugin(disabled)
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        event, messages = await self._run(plugin)

        self.assertEqual(len(fake_ai.prompts), 1)
        self.assertTrue(event.stopped)
        self.assertTrue(messages)

    async def test_truncated_output_is_reported_as_failure(self):
        # 明确截断（finish_reason=length）按失败处理：不把半截稿当成品。
        body = "发售平台：PC\n游玩时间：20 小时\n正文段落。"
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient(
            generate_content=body, generate_truncated=True
        )
        plugin.ai_client = fake_ai
        event = FakeEvent("小作文 星露谷物语")

        _, messages = await self._run(plugin, event)

        texts = [m["text"] for m in messages]
        self.assertFalse(any(t.startswith("【我的百分之一】") for t in texts))
        self.assertTrue(any("截断" in t for t in texts))
        self.assertTrue(event.stopped)

    async def test_short_article_has_no_supplement_prompt(self):
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient(generate_content="发售平台：PC")
        plugin.ai_client = fake_ai

        _, messages = await self._run(plugin)

        final = [
            m["text"] for m in messages
            if m["text"].startswith("【我的百分之一】")
        ][0]
        self.assertNotIn("低于建议", final)
        self.assertNotIn("未自动重试", final)
        self.assertNotIn("发布前提示", final)

    async def test_prefix_only_output_gets_fallbacks_without_hint_tail(self):
        # 模型只返回前置字段时：保留「正文：」并给自然兜底，不再追加尾注。
        result = search_result()
        result["results"][0]["snippet"] = "公开资料：发售平台为 PC。"
        plugin = make_plugin(result)
        fake_ai = FakeAIClient(
            generate_content="发售平台：PC\n推荐人群（理由）：喜欢慢节奏的人"
        )
        plugin.ai_client = fake_ai
        event = FakeEvent("小作文 星露谷物语")

        _, messages = await self._run(plugin, event)

        texts = [m["text"] for m in messages]
        finals = [text for text in texts if text.startswith("【我的百分之一】")]
        self.assertEqual(len(finals), 1)
        self.assertEqual(len(texts), 2)
        final = finals[0]
        self.assertIn("游戏当时发售平台：PC", final)
        self.assertIn("推荐人群（理由）：喜欢慢节奏的人", final)
        self.assertIn("\n正文：", final)
        self.assertNotIn("【请补充", final)
        for tail in ("前置信息还差", "可复制补充", "钓鱼"):
            self.assertNotIn(tail, final)

    async def test_missing_prefix_fields_get_natural_fallbacks(self):
        # 模型漏填前置字段时给完整自然的兜底，不出现占位符。
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient(generate_content="只有正文段落。")
        plugin.ai_client = fake_ai

        _, messages = await self._run(plugin)

        finals = [
            item["text"] for item in messages
            if item["text"].startswith("【我的百分之一】")
        ]
        self.assertEqual(len(finals), 1)
        self.assertEqual(len(messages), 2)
        final = finals[0]
        self.assertIn("游戏当时发售平台：多平台", final)
        self.assertIn("玩游戏的时间：玩了一段时间", final)
        self.assertIn("推荐人群（理由）：喜欢这类游戏的玩家", final)
        self.assertNotIn("【请补充", final)

    async def test_known_facts_fix_time_conflict_and_platform_gap(self):
        # 素材事实参与成文兜底：按素材能确定的年月日校验时间，首发平台
        # 只认紧跟首发短语的平台并区分主机代际。
        cases = [
            (
                "《艾尔登法环》于 2022 年 2 月 25 日发售。",
                "玩游戏的时间：2018 年春天\n推荐人群（理由）：喜欢探索的人\n正文段落。",
                "玩游戏的时间：2022 年发售后不久",
                "2018",
            ),
            (
                # 同年 1 月也早于 2 月 25 日发售。
                "《艾尔登法环》于 2022 年 2 月 25 日发售。",
                "玩游戏的时间：2022 年 1 月\n推荐人群（理由）：喜欢探索的人\n正文段落。",
                "玩游戏的时间：2022 年发售后不久",
                "2022 年 1 月",
            ),
            (
                # 同年 2 月 24 日仍早一天，同样替换。
                "《艾尔登法环》于 2022 年 2 月 25 日发售。",
                "玩游戏的时间：2022 年 2 月 24 日\n推荐人群（理由）：喜欢探索的人\n正文段落。",
                "玩游戏的时间：2022 年发售后不久",
                "2022 年 2 月 24 日",
            ),
            (
                # 正例：发售之后的月份保留模型写法。
                "《艾尔登法环》于 2022 年 2 月 25 日发售。",
                "玩游戏的时间：2022 年 3 月\n推荐人群（理由）：喜欢探索的人\n正文段落。",
                "玩游戏的时间：2022 年 3 月",
                "发售后不久",
            ),
            (
                # 「仅」后面不加「为」也要认；只支持 Switch 就写 Switch。
                "《塞尔达传说 王国之泪》首发平台仅 Nintendo Switch。",
                "玩游戏的时间：大学期间\n推荐人群（理由）：喜欢解谜的人\n正文段落。",
                "游戏当时发售平台：Nintendo Switch",
                "游戏当时发售平台：多平台",
            ),
            (
                # 后续移植到 PS5 不算首发：模型填 PS5 也要改回 PC。
                "《原神》首发于 PC 并于次年移植到 PS5。",
                "游戏当时发售平台：PS5\n玩游戏的时间：大学期间\n"
                "推荐人群（理由）：喜欢开放世界的人\n正文段落。",
                "游戏当时发售平台：PC",
                "PS5",
            ),
            (
                # 数字格式发售日同样要挡住前一天。
                "发售日期：2022-02-25",
                "玩游戏的时间：2022 年 2 月 24 日开始玩\n"
                "推荐人群（理由）：喜欢探索的人\n正文段落。",
                "玩游戏的时间：2022 年发售后不久",
                "2022 年 2 月 24 日",
            ),
            (
                # 「不包括」不是首发依据，同一素材里的正例才算。
                "《原神》首发平台不包括 PS5，游戏首发于 PC。",
                "玩游戏的时间：大学期间\n推荐人群（理由）：喜欢开放世界的人\n正文段落。",
                "游戏当时发售平台：PC",
                "PlayStation 5",
            ),
            (
                # 「以及」是平台列表连接词，后面的平台不能丢。
                "《原神》首发平台包括 PC、PS4 以及 PS5。",
                "玩游戏的时间：大学期间\n推荐人群（理由）：喜欢开放世界的人\n正文段落。",
                "游戏当时发售平台：PC / PlayStation 4 / PlayStation 5",
                "游戏当时发售平台：多平台",
            ),
            (
                # 素材只支持 Switch 2，模型写 Switch 属于写错代际。
                "《塞尔达传说 王国之泪》首发平台仅为 Nintendo Switch 2。",
                "游戏当时发售平台：Nintendo Switch\n玩游戏的时间：大学期间\n"
                "推荐人群（理由）：喜欢解谜的人\n正文段落。",
                "游戏当时发售平台：Nintendo Switch 2",
                "游戏当时发售平台：Nintendo Switch\n",
            ),
        ]
        for snippet, model_body, expected, unexpected in cases:
            with self.subTest(snippet=snippet, expected=expected):
                result = search_result()
                result["results"][0]["snippet"] = snippet
                plugin = make_plugin(result)
                fake_ai = FakeAIClient(generate_content=model_body)
                plugin.ai_client = fake_ai
                event = FakeEvent("小作文 测试游戏")

                _, messages = await self._run(plugin, event)

                final = [
                    item["text"] for item in messages
                    if item["text"].startswith("【我的百分之一】")
                ][0]
                self.assertIn(expected, final)
                self.assertNotIn(unexpected, final)

    async def test_user_fields_stay_primary_over_model_values(self):
        # 用户显式给了平台/时间/推荐人群：优先保留，模型不得覆盖。
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient(
            generate_content=(
                "游戏当时发售平台：Xbox Series X\n"
                "玩游戏的时间：大学期间\n推荐人群（理由）：模型写的理由\n"
                "正文段落。"
            )
        )
        plugin.ai_client = fake_ai
        event = FakeEvent(
            "小作文 艾尔登法环\n发售平台：PC / PS5\n"
            "玩游戏的时间：去年暑假\n推荐人群：喜欢魂类游戏的玩家"
        )

        _, messages = await self._run(plugin, event)

        final = [
            item["text"] for item in messages
            if item["text"].startswith("【我的百分之一】")
        ][0]
        self.assertIn("游戏当时发售平台：PC / PS5", final)
        self.assertIn("玩游戏的时间：去年暑假", final)
        self.assertIn("推荐人群（理由）：喜欢魂类游戏的玩家", final)
        self.assertNotIn("Xbox Series X", final)
        self.assertNotIn("模型写的理由", final)

    async def test_legacy_summarize_config_still_calls_model_once(self):
        # 旧配置保存过 summarize_enabled=true，也只走素材直传：
        # 一次指令只调用一次写作模型，不再有 AI 汇总。
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient(summarize_text="AI" * 200)
        plugin.ai_client = fake_ai
        self.assertFalse(hasattr(plugin, "search_summarize_enabled"))

        event, messages = await self._run(plugin)

        self.assertEqual(fake_ai.summarize_calls, [])
        self.assertEqual(len(fake_ai.prompts), 1)
        self.assertIn("T0", fake_ai.prompts[0])
        self.assertIn("T1", fake_ai.prompts[0])
        self.assertTrue(event.stopped)


    async def test_material_direct_prompt_keeps_sources(self):
        plugin = make_plugin(search_result(count=3))
        fake_ai = FakeAIClient()
        plugin.ai_client = fake_ai

        await self._run(plugin)

        prompt = fake_ai.prompts[0]
        for tag in ("T0", "T1", "T2"):
            self.assertIn(tag, prompt)
        self.assertEqual(fake_ai.summarize_calls, [])


    async def test_summarize_disabled_rebuilds_structured_summary(self):
        plugin = make_plugin(search_result())
        plugin.search_summarize_enabled = False
        plugin.search_summarize_max_chars = 120
        fake_ai = FakeAIClient(summarize_text="SHOULD-NOT-BE-USED")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        self.assertEqual(len(fake_ai.summarize_calls), 0)
        self.assertIn("T0", fake_ai.prompts[0])
        self.assertIn("T1", fake_ai.prompts[0])
        self.assertNotIn("SHOULD-NOT-BE-USED", fake_ai.prompts[0])

    async def test_material_prompt_keeps_facts_within_budget(self):
        # 素材直传（默认路径）：条数与总字数都受预算约束，但每条事实
        # 仍要能进入 Prompt，不能只剩标题。
        result = search_result(count=7)
        for index, entry in enumerate(result["results"]):
            entry["title"] = f"LongTitle-{index}-" + "T" * 80
            entry["snippet"] = f"Fact-{index}-release-2026"
        plugin = make_plugin(result)
        plugin.search_summarize_enabled = False
        plugin.search_material_max_chars = 900
        plugin.search_material_max_items = 4
        plugin.search_material_snippet_chars = 200
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        prompt = fake_ai.prompts[0]
        self.assertIn("Fact-0", prompt)
        self.assertIn("Fact-3", prompt)
        self.assertGreaterEqual(prompt.count("Fact-"), 3)
        self.assertNotIn("Fact-4", prompt)
        digest = _extract_search_digest(prompt)
        self.assertLessEqual(len(digest), 900)

    async def test_material_fallback_path_also_respects_budget(self):
        # 审查回归：素材块为空时回退文本摘要，回退路径也必须受素材
        # 直传预算约束，不能借旧摘要预算把超长内容塞进生成 Prompt。
        result = search_result(count=3)
        for index, entry in enumerate(result["results"]):
            entry["url"] = "https://example.com/" + "z" * 2100
            entry["snippet"] = "R" * 2000
        result["summary"] = "R" * 4000
        plugin = make_plugin(result)
        plugin.search_summarize_enabled = False
        plugin.search_material_max_chars = 1000
        plugin.search_material_max_items = 1
        plugin.search_material_snippet_chars = 200
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        digest = _extract_search_digest(fake_ai.prompts[0])
        self.assertTrue(digest)
        self.assertLessEqual(len(digest), 1000)

    async def test_no_link_fallback_respects_chars_items_and_snippet(self):
        # 审查回归：两条链接都放不下时，回退也要遵守字数、条数、单条片段上限，
        # 不能把两条结果一起塞进模型。
        result = search_result(count=2)
        for entry in result["results"]:
            entry["url"] = "https://example.com/" + "w" * 1500
            entry["snippet"] = "句子。" * 300
        plugin = make_plugin(result)
        plugin.search_summarize_enabled = False
        plugin.search_material_max_chars = 1000
        plugin.search_material_max_items = 1
        plugin.search_material_snippet_chars = 200
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        digest = _extract_search_digest(fake_ai.prompts[0])
        self.assertIn("T0", digest)
        self.assertNotIn("T1", digest)
        self.assertNotIn("链接：", digest)
        self.assertLessEqual(len(digest), 1000)
        snippet = digest.split("片段：", 1)[1]
        self.assertLessEqual(len(snippet), 200)

    async def test_experience_material_ranks_before_platform(self):
        # 第 6 项：生成入模阶段体验/剧情素材优先，机制/平台资料靠后。
        result = search_result(count=2)
        result["results"][0].update({
            "title": "平台机制资料", "source": "bing", "query_index": 0,
        })
        result["results"][1].update({
            "title": "玩家体验剧情", "source": "baidu", "query_index": 1,
        })
        plugin = make_plugin(result)
        plugin.search_summarize_enabled = False
        plugin.search_material_max_chars = 3000
        plugin.search_material_max_items = 2
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        digest = _extract_search_digest(fake_ai.prompts[0])
        self.assertLess(digest.index("玩家体验剧情"), digest.index("平台机制资料"))

    async def test_material_prompt_keeps_multiple_items(self):
        plugin = make_plugin(search_result(count=3))
        plugin.search_summarize_enabled = False
        plugin.search_material_max_chars = 600
        fake_ai = FakeAIClient(summarize_text="")
        plugin.ai_client = fake_ai

        await self._run(plugin)

        prompt = fake_ai.prompts[0]
        self.assertIn("T0", prompt)
        self.assertIn("T1", prompt)
        self.assertIn("T2", prompt)
        digest = _extract_search_digest(prompt)
        self.assertLessEqual(len(digest), 600)

    async def test_each_command_uses_single_model_call(self):
        plugin = make_plugin(search_result())
        fake_ai = FakeAIClient()
        plugin.ai_client = fake_ai

        await self._run(plugin)

        self.assertEqual(len(fake_ai.prompts), 1)
        self.assertEqual(fake_ai.summarize_calls, [])


    async def test_material_budget_still_caps_prompt(self):
        result = search_result(summary="R" * 2000)
        result["results"][0]["snippet"] = "R" * 2000
        result["results"][1]["snippet"] = "R" * 2000
        plugin = make_plugin(result)
        fake_ai = FakeAIClient()
        plugin.ai_client = fake_ai

        await self._run(plugin)

        prompt = fake_ai.prompts[0]
        digest = _extract_search_digest(prompt)
        self.assertLessEqual(len(digest), plugin.search_material_max_chars)
        self.assertNotIn("R" * 2000, prompt)


    async def test_generation_stats_have_exactly_seven_lines(self):
        result = search_result(count=1)
        result["partial"] = True
        result["partial_failures"] = [{
            "source": "baidu",
            "status": "timeout",
            "reason": "timeout",
        }]
        plugin = make_plugin(result)
        plugin.show_generation_stats = True
        plugin.ai_client = FakeAIClient()

        _, messages = await self._run(plugin)

        stats = [m["text"] for m in messages if "调用者：" in m["text"]]
        self.assertEqual(len(stats), 1)
        lines = stats[0].split("\n")
        self.assertEqual(len(lines), 7)
        for line, label in zip(lines, (
            "调用者：", "选定游戏：", "生成模型：", "Token消耗：",
            "搜索服务：", "搜索条目：", "限制窗口：",
        )):
            self.assertTrue(line.startswith(label), line)
        self.assertIn("搜索条目：1", stats[0])
        self.assertNotIn("搜索部分可用", stats[0])
        self.assertNotIn("本次生成信息", stats[0])


    async def test_generation_stats_distinguish_all_failed(self):
        failed = {
            "status": "failed",
            "summary": "",
            "provider": "失败",
            "duration_ms": 1,
            "results": [],
            "attempted": [{"backend": "astrbot", "status": "unavailable",
                           "reason": "astrbot_call_contract_unverified"}],
            "skipped": [],
            "effective_backend": "",
            "failure_reason": "astrbot_call_contract_unverified",
        }
        plugin = make_plugin(failed)
        plugin.show_generation_stats = True
        plugin.ai_client = FakeAIClient()

        _, messages = await self._run(plugin)

        stats = [m["text"] for m in messages if "调用者：" in m["text"]][0]
        self.assertIn("搜索服务：未使用", stats)
        self.assertIn("搜索条目：0", stats)


    async def test_generation_stats_distinguish_search_disabled(self):
        disabled = {
            "status": "disabled",
            "summary": "",
            "provider": "未启用",
            "duration_ms": 0,
            "results": [],
            "attempted": [],
            "skipped": [],
            "degraded": False,
            "effective_backend": "",
            "failure_reason": "disabled",
        }
        plugin = make_plugin(disabled)
        plugin.show_generation_stats = True
        plugin.ai_client = FakeAIClient()

        _, messages = await self._run(plugin)

        stats = [m["text"] for m in messages if "调用者：" in m["text"]][0]
        self.assertIn("搜索服务：未使用", stats)
        self.assertIn("搜索条目：0", stats)


    async def test_generation_stats_show_backend_and_degraded(self):
        plugin = make_plugin(search_result(count=2))
        plugin.show_generation_stats = True
        plugin.ai_client = FakeAIClient()

        _, messages = await self._run(plugin)

        stats = [m["text"] for m in messages if "调用者：" in m["text"]]
        self.assertEqual(len(stats), 1)
        self.assertIn("搜索服务：Tavily API", stats[0])
        self.assertIn("搜索条目：2", stats[0])


    async def test_admin_search_failure_message(self):
        diagnostic = {
            "success": False,
            "message": "搜索失败（原因：无有效结果；尝试：网页搜索（无有效结果））",
            "summary": "",
            "backend": "",
            "degraded": False,
            "result_count": 0,
            "failure_reason": "empty_results",
            "attempted": [],
        }
        plugin = make_plugin(diagnostic=diagnostic)
        event = FakeEvent("/小作文搜索测试 游戏")

        messages = [item async for item in plugin.test_search(event, "游戏")]

        text = "\n".join(m["text"] for m in messages)
        self.assertIn("❌ 搜索失败", text)
        self.assertNotIn("搜索结果摘要", text)
        self.assertTrue(event.stopped)

    async def test_admin_search_diagnostic_uses_service_message(self):
        diagnostic = {
            "success": True,
            "message": "搜索成功（后端：Tavily API，有效结果：2，降级：是）",
            "summary": "预览摘要",
            "backend": "api",
            "degraded": True,
            "result_count": 2,
            "failure_reason": "",
            "attempted": [],
        }
        plugin = make_plugin(diagnostic=diagnostic)
        event = FakeEvent("/小作文搜索测试 游戏")

        messages = [item async for item in plugin.test_search(event, "游戏")]

        self.assertEqual(len(plugin.search_service.test_calls), 1)
        text = "\n".join(m["text"] for m in messages)
        self.assertIn("搜索成功（后端：Tavily API", text)
        self.assertIn("搜索结果摘要", text)
        self.assertTrue(event.stopped)


if __name__ == "__main__":
    unittest.main()


class ForwardDeliveryTests(unittest.IsolatedAsyncioTestCase):
    """投递层：QQ 四节点合并转发与各平台降级。"""

    async def _run(self, plugin, event):
        return [item async for item in plugin.on_message(event)]

    def _plugin(self, cover=b"IMG", content=None):
        plugin = make_plugin(search_result(count=2))
        plugin.show_generation_stats = True
        plugin.ai_client = FakeAIClient(
            generate_content=content or (
                "游戏当时发售平台：PC\n"
                "玩游戏的时间：去年暑假\n"
                "推荐人群（理由）：喜欢探索的人\n"
                "正文：第一段故事。"
            )
        )

        async def fetch(name):
            return cover

        plugin.cover_fetcher = fetch
        return plugin

    async def test_long_article_splits_for_plain_fallback(self):
        long_body = "正文：第一段。" + "这是一段很长的故事。" * 300
        plugin = self._plugin(content=(
            "游戏当时发售平台：PC\n玩游戏的时间：去年\n"
            "推荐人群（理由）：喜欢的人\n" + long_body
        ))
        event = FakeEvent("小作文 测试游戏", platform="webchat")

        messages = await self._run(plugin, event)

        texts = [m["text"] for m in messages if m["type"] == "plain"]
        # 第一条是进度提示，其余是拆段后的帖文。
        article_chunks = texts[1:]
        self.assertGreater(len(article_chunks), 1)
        for chunk in article_chunks:
            self.assertLessEqual(len(chunk), 1800)
        self.assertTrue(article_chunks[0].startswith("【我的百分之一】"))
        self.assertIn("第一段", "".join(article_chunks))

    async def test_three_writing_modes_keep_template(self):
        cases = (
            ("小作文 原神 经历：我在湖边钓了一下午鱼。", "原神"),
            ("小作文 艾尔登法环", "艾尔登法环"),
            ("小作文 冷门小游戏", "冷门小游戏"),
        )
        for text, game in cases:
            with self.subTest(text=text):
                plugin = make_plugin(search_result(count=1))
                plugin.ai_client = FakeAIClient()
                event = FakeEvent(text)

                messages = await self._run(plugin, event)

                article = [
                    m["text"] for m in messages
                    if m["text"].startswith("【我的百分之一】")
                ][0]
                self.assertIn(f"【我的百分之一】+【{game}】", article)
                self.assertIn(
                    "https://www.taptap.cn/moment/371075389700702390", article
                )
                self.assertIn(
                    "（这个需要加，省得新玩家不知道是啥情况）", article
                )
                for label in (
                    "游戏名称：", "游戏当时发售平台：", "玩游戏的时间：",
                    "推荐人群（理由）：", "正文：",
                ):
                    self.assertIn(label, article)
                self.assertNotIn("【请补充", article)

    async def test_qq_forward_builds_four_nodes(self):
        plugin = self._plugin()
        event = FakeEvent("小作文 原神", platform="aiocqhttp")

        messages = await self._run(plugin, event)

        # 先发进度提示，再发合并转发。
        self.assertEqual(len(messages), 1)
        self.assertIn("正在为《原神》生成小作文", messages[0]["text"])
        self.assertEqual(len(event.sent), 1)
        nodes = event.sent[0].chain[0].nodes
        self.assertEqual(len(nodes), 4)
        self.assertEqual(
            nodes[0].content[0].text, "【我的百分之一】+【原神】"
        )
        self.assertTrue(nodes[1].content[0].file.startswith("bytes:"))
        post = nodes[2].content[0].text
        self.assertIn("https://www.taptap.cn/moment/371075389700702390", post)
        self.assertIn("（这个需要加，省得新玩家不知道是啥情况）", post)
        self.assertIn("正文：第一段故事。", post)
        self.assertNotIn("【我的百分之一】+【原神】", post)
        self.assertEqual(len(nodes[3].content[0].text.split("\n")), 7)
        self.assertTrue(event.stopped)

    async def test_forward_missing_cover_shows_placeholder(self):
        plugin = self._plugin(cover=None)
        event = FakeEvent("小作文 测试游戏", platform="aiocqhttp")

        await self._run(plugin, event)

        nodes = event.sent[0].chain[0].nodes
        self.assertEqual(nodes[1].content[0].text, "配图暂不可用")

    async def test_non_qq_falls_back_to_plain_messages(self):
        plugin = self._plugin()
        event = FakeEvent("小作文 测试游戏", platform="webchat")

        messages = await self._run(plugin, event)

        self.assertEqual(len(event.sent), 0)
        article = [m for m in messages if "【我的百分之一】" in m.get("text", "")][0]
        self.assertEqual(article["type"], "plain")
        self.assertIn("【我的百分之一】+【测试游戏】", article["text"])
        self.assertIn("正文：第一段故事。", article["text"])
        image_chunks = [m for m in messages if m["type"] == "chain"]
        self.assertEqual(len(image_chunks), 1)
        last = messages[-1]
        self.assertEqual(last["type"], "plain")
        self.assertEqual(len(last["text"].split("\n")), 7)

    async def test_unsupported_forward_error_falls_back(self):
        plugin = self._plugin()
        event = FakeEvent("小作文 测试游戏", platform="aiocqhttp")
        event.send_error = Exception("action not supported by adapter")

        messages = await self._run(plugin, event)

        self.assertTrue(any(
            m["type"] == "plain" and "【我的百分之一】" in m["text"]
            for m in messages
        ))

    async def test_unknown_forward_error_does_not_resend_full_text(self):
        plugin = self._plugin()
        event = FakeEvent("小作文 测试游戏", platform="aiocqhttp")
        event.send_error = RuntimeError("socket closed")

        messages = await self._run(plugin, event)

        self.assertEqual(len(messages), 2)
        self.assertIn("正在为《测试游戏》生成小作文", messages[0]["text"])
        self.assertNotIn("【我的百分之一】", messages[1]["text"])
        self.assertIn("未重复投递全文", messages[1]["text"])
