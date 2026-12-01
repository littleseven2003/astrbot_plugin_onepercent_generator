"""
百分之一小作文生成器 - AstrBot 插件主入口
在 QQ 聊天中通过关键词触发，自动生成符合 TapTap《百分之一》活动格式的游戏推荐帖
"""

import asyncio
import inspect
import random
import time

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .ai_client import AIClientError
from .config_center import ConfigCenter, parse_umo
from .config_center_api import ConfigCenterAPI
from .model_config_api import ModelConfigAPI, _norm_base
from .migration import migrate_legacy_config
from .model_service import ModelService
from .stats_store import StatsStore
from .cover_image import fetch_cover
from .message_delivery import (
    FORWARD_SENDER_NAME,
    build_forward_nodes,
    fallback_segments,
    is_unsupported_error,
    send_forward,
    split_title_and_post,
    supports_forward,
)
from .post_process import (
    EmptyArticleBody,
    build_final_message,
    count_article_chars,
    split_article,
)
from .prompt import (
    DEFAULT_ARTICLE_LENGTH_LEVEL,
    GAME_REQUIRED_MESSAGE,
    article_output_tokens,
    build_main_prompt,
    choose_writing_variant,
    normalize_article_length_level,
    is_thin_experience,
    needs_explicit_game,
    parse_activity_fields,
    parse_optional_extras,
    parse_writing_request,
)
from .rate_limiter import RateLimiter
from .search_service import (
    BACKEND_LABELS,
    SearchService,
    build_material_block,
    build_search_summary,
    prepare_search_digest,
    search_groups_from_config,
)

@register(
    "astrbot_plugin_onepercent_generator",
    "littleseven2003",
    "百分之一小作文生成器",
    "在QQ聊天中通过关键词触发，自动生成符合TapTap《百分之一》活动格式的游戏推荐帖",
    "0.5.2",
)
class OnePercentGenerator(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.last_umo = ""
        # 身份映射切换（配置保存/计数迁移）与普通请求的身份解析/限流检查
        # 必须共用同一把锁；锁顺序固定为 shared -> RateLimiter._lock。
        self.identity_rate_lock = asyncio.Lock()

        # 必须在 ConfigCenter 归一化前执行：AstrBotConfig 已按 schema 补过
        # 默认值，不能再用“新字段不存在”判断旧配置。
        migrate_legacy_config(self.config)

        # 统一模型来源：AstrBot Provider 或手动 OpenAI 兼容配置。
        self.model_service = ModelService(self.context, self.config)
        self.ai_client = self.model_service
        self.model_config_api = ModelConfigAPI(self)

        # 搜索与频率运行时
        self.search_service = self._build_search_service()
        self.rate_limiter = self._build_rate_limiter()

        # 统计、迁移和统一配置中心
        self.stats_store = StatsStore()
        self.config_center = ConfigCenter(self)
        self.preset_games = self.config.get("preset_games", [
            "原神", "星露谷物语", "艾尔登法环", "塞尔达传说：王国之泪", "博德之门3",
        ])
        # 封面下载器可在测试中替换，避免真实网络请求。
        self.cover_fetcher = fetch_cover
        self.config_center_api = ConfigCenterAPI(self)
        plugin_name = "astrbot_plugin_onepercent_generator"
        routes = (
            ("state", self.config_center_api.state, ["GET"]),
            ("stats", self.config_center_api.stats, ["GET"]),
            ("save", self.config_center_api.save, ["POST"]),
            ("model/models", self.config_center_api.model_models, ["POST"]),
            ("model/test", self.config_center_api.model_test, ["POST"]),
            ("search/test", self.config_center_api.search_test, ["POST"]),
        )
        for suffix, handler, methods in routes:
            self.context.register_web_api(
                f"/{plugin_name}/config-center/{suffix}",
                handler,
                methods,
                f"配置中心 {suffix}",
            )
        logger.info("[小作文生成器] 插件已加载")

    def _build_search_service(self) -> "SearchService":
        search_cfg = self.config.get("search_config", {})
        self._sync_search_attrs(search_cfg)
        api_base_url = search_cfg.get(
            "api_base_url", "https://api.tavily.com"
        )
        api_key = str(search_cfg.get("api_key") or "").strip()
        key_origin = str(search_cfg.get("api_key_origin") or "").strip()
        if api_key:
            # 配置中心保存 Key 时记录绑定地址。原生配置页可以只改可见的
            # api_base_url；此时绝不能把旧地址的 Key 发往新地址。
            if not key_origin:
                logger.warning(
                    "[小作文生成器] 搜索 API Key 缺少绑定地址，已停止发送；"
                    "请在统一配置中心重新保存 Key"
                )
                api_key = ""
            elif _norm_base(key_origin) != _norm_base(api_base_url):
                logger.warning(
                    "[小作文生成器] 搜索服务地址已变更，旧地址的 API Key "
                    "不会发送；请在统一配置中心为新地址重新保存 Key"
                )
                api_key = ""
        return SearchService(
            enabled=search_cfg.get("enabled", True),
            timeout_ms=search_cfg.get("timeout_ms", 8000),
            per_backend_timeout_ms=search_cfg.get(
                "per_backend_timeout_ms", 0
            ),
            result_count=search_cfg.get("result_count", 3),
            mode=search_cfg.get("mode"),
            fallback_enabled=search_cfg.get("fallback_enabled", False),
            groups=search_groups_from_config(search_cfg),
            api_key=api_key,
            api_base_url=api_base_url,
            api_provider=search_cfg.get("api_provider", "tavily"),
            astrbot_context=self.context,
        )

    def _sync_search_attrs(self, search_cfg: dict) -> None:
        # 只走素材直传：每次生成只调用一次写作模型，不再有 AI 汇总层。
        self.article_length_level = normalize_article_length_level(
            self.config.get("article_length_level", DEFAULT_ARTICLE_LENGTH_LEVEL)
        )
        try:
            self.search_material_max_chars = max(
                1000, min(int(search_cfg.get("material_max_chars", 3000)), 6000)
            )
        except (TypeError, ValueError):
            self.search_material_max_chars = 3000
        try:
            self.search_material_max_items = max(
                1, min(int(search_cfg.get("material_max_items", 6)), 10)
            )
        except (TypeError, ValueError):
            self.search_material_max_items = 6
        try:
            self.search_material_snippet_chars = max(
                120,
                min(int(search_cfg.get("material_snippet_chars", 400)), 600),
            )
        except (TypeError, ValueError):
            self.search_material_snippet_chars = 400

    async def reload_search_service(self) -> None:
        old = getattr(self, "search_service", None)
        self.search_service = self._build_search_service()
        if old is not None:
            await old.close()
        self._sync_search_attrs(self.config.get("search_config", {}))

    def _build_rate_limiter(self) -> "RateLimiter":
        rate_cfg = self.config.get("rate_limit", {})
        return RateLimiter(
            window_minutes=rate_cfg.get("window_minutes", 10),
            max_requests=rate_cfg.get("max_requests_per_window", 3),
            daily_max=rate_cfg.get("daily_max", 20),
            timezone_name=rate_cfg.get("reset_timezone", ""),
        )

    def reload_rate_limiter(self) -> None:
        self.rate_limiter = self._build_rate_limiter()

    def _event_identity(self, event: AstrMessageEvent) -> tuple[str, str, str]:
        umo = self._get_umo(event)
        connector, _chat_type = parse_umo(umo)
        return connector, event.get_sender_id(), umo

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        """管理员按连接器作用域 + 发送者 UID 判断。"""
        connector, sender_id, _umo = self._event_identity(event)
        return self.config_center.is_admin(connector, sender_id)

    async def _authorize_request(
        self, connector: str, sender_id: str, umo: str,
        game_name: str, experience: str,
    ) -> dict:
        """在同一把锁内完成身份解析、会话授权与频率计数。

        返回 {"kind": "ok", "is_admin": bool, "identity_key": str}，
        或 {"kind": "message", "text": str}。
        """
        async with self.identity_rate_lock:
            # 配置与 KV 没有跨存储事务；持久化日志未重放完之前，
            # 不能用“新映射 + 旧计数”授权，否则已用额度会被重置。
            recovered, recovery_message = (
                await self.config_center_api.ensure_identity_recovered()
            )
            if not recovered:
                return {"kind": "message", "text": recovery_message}
            is_admin = self.config_center.is_admin(connector, sender_id)
            # 管理员不受会话白名单和频率限制；普通用户先拒绝。
            if not is_admin:
                allowed = self.config_center.is_session_allowed(umo)
                migration_pending = self.config_center.migration_required()
                # 旧版 QQ/群号限制无法可靠映射成 UMO 时，会话列表会保持
                # null（sessions_unset）。此时应告诉管理员旧限制仍在，
                # 而不是用泛化的“会话配置无效”盖掉可执行的修复路径。
                if self.config_center.config_error and not (
                    self.config_center.config_error == "sessions_unset"
                    and migration_pending
                ):
                    return {
                        "kind": "message",
                        "text": (
                            "⚠️ 会话配置无效（会话列表尚未设置、类型错误或"
                            "包含无效 UMO），已拒绝本次请求，"
                            "请管理员在配置中心会话页修正。"
                        ),
                    }
                # 明确的会话列表里已有精确命中时继续放行；空列表代表
                # “不限制”，绝不能在旧限制尚未处理时用它绕过旧版暂停。
                sessions = self.config_center.settings.get("sessions")
                unrestricted = isinstance(sessions, list) and not sessions
                if migration_pending and (not allowed or unrestricted):
                    return {
                        "kind": "message",
                        "text": (
                            "⚠️ 检测到旧版 QQ 号/群号白名单限制，旧授权已停用。"
                            "请管理员在统一配置中心的会话页添加明确的 UMO 会话；"
                            "旧版 QQ/群号限制不会自动恢复授权。"
                        ),
                    }
                if not allowed:
                    return {
                        "kind": "message",
                        "text": (
                            "🚫 当前会话不在白名单（会话 UMO 精确匹配），"
                            "无法使用小作文功能"
                        ),
                    }
            # 缺游戏名不消耗额度，也不搜索；保持在白名单检查之后。
            if needs_explicit_game(game_name, experience):
                return {"kind": "game"}
            identity_key = self.config_center.identity_key(connector, sender_id)
            if not is_admin:
                rate_check = await self.rate_limiter.check_and_record(
                    identity_key, self
                )
                if not rate_check["allowed"]:
                    return {"kind": "message", "text": rate_check["message"]}
            return {
                "kind": "ok",
                "is_admin": is_admin,
                "identity_key": identity_key,
            }

    @staticmethod
    def _get_umo(event: AstrMessageEvent) -> str:
        """安全读取统一消息来源；缺失/异常时返回空字符串。"""
        try:
            value = getattr(event, "unified_msg_origin", "")
        except Exception:
            return ""
        return value if isinstance(value, str) else ""

    def _chat_meta(self, umo: str) -> dict:
        connector, chat_type = parse_umo(umo)
        tail = str(umo or "").split(":")[-1][-8:] if umo else ""
        return {
            "key": umo or f"{connector}:{chat_type}:unknown",
            "connector": connector or "unknown",
            "type": chat_type,
            "umo": umo,
            "label": f"{connector or 'unknown'} · {chat_type} · {tail}",
        }

    async def _record_request_start(
        self, umo: str, connector: str, sender_id: str,
        identity_key: str, is_admin: bool,
    ) -> str:
        request_id = f"{int(time.time() * 1000)}-{random.randint(1000, 9999)}"
        source = self.model_service.source
        model = (
            self.model_service.provider_id
            if source == "astrbot"
            else self.model_service.cfg.get("model", "")
        )
        try:
            await self.stats_store.record({
                "kind": "request",
                "request_id": request_id,
                "status": "started",
                "chat": self._chat_meta(umo),
                "user": {
                    "connector": connector or "unknown",
                    "uid": sender_id,
                    "identity": identity_key,
                    "admin": is_admin,
                },
                "model_source": source,
                "model": model,
            })
        except Exception:
            logger.exception("[小作文生成器] 记录请求统计失败")
        return request_id

    async def _record_model(
        self, method: str, umo: str, result=None, error=None,
        duration_ms: int = 0, request_id: str = "", attempt=None,
        max_attempts=None, error_category: str = "",
        finish_reason: str = "", truncated: bool = False,
    ) -> None:
        kind = {
            "generate": "generate",
            "summarize_search": "summarize",
            "test_connection": "test",
        }.get(method, method)
        source = self.model_service.source
        model = (
            self.model_service.provider_id
            if source == "astrbot"
            else self.model_service.cfg.get("model", "")
        )
        usage = (result or {}).get("token_usage") if isinstance(result, dict) else None
        token_available = bool(
            isinstance(result, dict)
            and result.get("token_available", isinstance(usage, dict))
            and isinstance(usage, dict)
        )
        if token_available:
            usage = {
                "prompt_tokens": usage.get("prompt_tokens"),
                "completion_tokens": usage.get("completion_tokens"),
                "total_tokens": usage.get("total_tokens"),
            }
        else:
            usage = None
        # 聊天内的模型测试用返回值里的 success 表达失败（不抛异常）。
        # 只依据 error 会把这种失败误记为成功，必须一并判定。
        failed = error is not None or (
            isinstance(result, dict) and result.get("success") is False
        )
        try:
            await self.stats_store.record({
                "kind": "model",
                "status": "failed" if failed else "success",
                "model_kind": kind,
                "request_id": request_id,
                "attempt": attempt,
                "max_attempts": max_attempts,
                "chat": (
                    self._chat_meta(umo)
                    if umo or kind != "test" else None
                ),
                "model_source": source,
                "model": (result or {}).get("model", model) if isinstance(result, dict) else model,
                "token_usage": usage,
                "token_available": token_available,
                "duration_ms": int(duration_ms),
                "error_category": (
                    error_category or (type(error).__name__ if error else "")
                ),
                "finish_reason": finish_reason,
                "truncated": bool(truncated),
            })
        except Exception:
            logger.exception("[小作文生成器] 记录模型统计失败")

    async def _record_model_attempt(
        self, method: str, umo: str, payload: dict
    ) -> None:
        """尝试级统计：失败与成功都带同一个 request_id 落盘。"""
        success = str(payload.get("status") or "") == "success"
        usage = payload.get("token_usage") if success else None
        available = bool(payload.get("token_available")) if success else False
        if not isinstance(usage, dict):
            usage = None
        try:
            await self.stats_store.record({
                "kind": "model",
                "status": "success" if success else "failed",
                "model_kind": {
                    "generate": "generate",
                    "summarize_search": "summarize",
                    "test_connection": "test",
                }.get(method, method),
                "request_id": str(payload.get("request_id") or ""),
                "attempt": payload.get("attempt"),
                "max_attempts": payload.get("max_attempts"),
                "chat": self._chat_meta(umo) if umo else None,
                "model_source": self.model_service.source,
                "model": payload.get("model") or (
                    self.model_service.provider_id
                    if self.model_service.source == "astrbot"
                    else self.model_service.cfg.get("model", "")
                ),
                "token_usage": usage,
                "token_available": available and isinstance(usage, dict),
                "duration_ms": int(payload.get("duration_ms") or 0),
                "error_category": str(payload.get("error_category") or ""),
                "will_retry": bool(payload.get("will_retry")),
                "finish_reason": str(payload.get("finish_reason") or ""),
                "truncated": bool(payload.get("truncated")),
                # 截断诊断：只记终止原因、请求预算、预算能力与恢复动作，
                # 不记正文或任何密钥。
                "termination_reason": str(
                    payload.get("termination_reason") or ""
                ),
                "request_budget": payload.get("request_budget"),
                "budget_capability": str(
                    payload.get("budget_capability") or ""
                ),
                "recovery_action": str(
                    payload.get("recovery_action") or ""
                ),
            })
        except Exception:
            logger.exception("[小作文生成器] 记录模型尝试统计失败")

    async def _record_search(
        self, search_result: dict, umo: str, request_id: str = ""
    ) -> None:
        attempts = search_result.get("attempted") or []
        # 空 UMO 表示没有聊天归属（例如配置中心网页主动测试）。不能伪造
        # 一个 unknown 聊天，也不能借用“最后一次聊天”的上下文。
        chat = self._chat_meta(umo) if umo else None
        for index, item in enumerate(attempts):
            # 第一个真实尝试不是回退；只有它之后的尝试才计入回退次数。
            # search_result.degraded 描述整次请求，不能复制到每个 attempt，
            # 否则“首个失败、第二个成功”会被算成两次回退。
            fallback = index > 0
            try:
                await self.stats_store.record({
                    "kind": "search",
                    "attempted": True,
                    "request_id": request_id,
                    "status": item.get("status", ""),
                    "backend": item.get("backend", ""),
                    "reason": item.get("reason", ""),
                    "result_count": item.get("result_count", 0),
                    "duration_ms": item.get("duration_ms", 0),
                    "degraded": fallback,
                    "fallback": fallback,
                    "effective_backend": search_result.get(
                        "effective_backend", ""
                    ),
                    "search_mode": str(search_result.get("mode") or ""),
                    "chat": chat,
                })
            except Exception:
                logger.exception("[小作文生成器] 记录搜索统计失败")

    async def _record_article_stats(
        self, request_id: str, umo: str, model: str, body_chars: int,
        length_level: int | None = None, empty: bool = False,
    ) -> None:
        """记录正文计数与档位，便于核对篇幅是否进入生成链路。"""
        try:
            await self.stats_store.record({
                "kind": "article",
                "request_id": request_id,
                "status": "empty" if empty else "success",
                "length_level": (
                    self.article_length_level
                    if length_level is None else length_level
                ),
                "body_chars": int(body_chars),
                "chat": self._chat_meta(umo) if umo else None,
                "model": model,
            })
        except Exception:
            logger.exception("[小作文生成器] 记录正文统计失败")

    async def _call_model(
        self, method: str, *args, umo: str = "", max_tokens: int | None = None,
        request_id: str = "", length_level=None, **kwargs,
    ):
        """调用统一模型层；兼容测试中注入的旧 FakeAIClient 签名。

        支持尝试级回调时，由模型层按每次尝试记录统计（失败与成功共用
        request_id）；不支持回调的旧替身仍按一次调用记录最终结果。
        """
        fn = getattr(self.ai_client, method)
        try:
            signature = inspect.signature(fn)
        except (TypeError, ValueError):
            signature = None
        accepts_umo = False
        accepts_max_tokens = False
        accepts_request_id = False
        accepts_attempt = False
        accepts_length_level = False
        if signature is not None:
            params = signature.parameters
            has_kwargs = any(
                item.kind == inspect.Parameter.VAR_KEYWORD
                for item in params.values()
            )
            accepts_umo = "umo" in params or has_kwargs
            accepts_max_tokens = "max_tokens" in params or has_kwargs
            accepts_request_id = "request_id" in params or has_kwargs
            accepts_attempt = "on_attempt" in params or has_kwargs
            accepts_length_level = "length_level" in params
        started = time.monotonic()
        if max_tokens is not None and accepts_max_tokens:
            kwargs["max_tokens"] = max_tokens
        if request_id and accepts_request_id:
            kwargs["request_id"] = request_id
        if length_level is not None and accepts_length_level:
            kwargs["length_level"] = length_level
        if accepts_attempt:
            async def on_attempt(payload):
                await self._record_model_attempt(method, umo, payload)

            kwargs["on_attempt"] = on_attempt
        try:
            if accepts_umo:
                result = await fn(*args, umo=umo, **kwargs)
            else:
                result = await fn(*args, **kwargs)
        except Exception as exc:
            if not accepts_attempt:
                await self._record_model(
                    method, umo, error=exc,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    request_id=request_id,
                )
            raise
        if not accepts_attempt:
            await self._record_model(
                method, umo, result=result,
                duration_ms=int((time.monotonic() - started) * 1000),
                request_id=request_id,
            )
        return result

    def _get_random_game(self) -> str:
        """从预设列表中随机选择游戏"""
        if not self.preset_games:
            return "原神"
        return random.choice(self.preset_games)

    def _match_keyword(self, text: str) -> tuple[bool, str]:
        """兼容旧调用：只返回是否匹配和游戏名。"""
        matched, game_name, _experience = parse_writing_request(text)
        return matched, game_name

    # ========================================================================
    # 消息监听：关键词触发生成
    # ========================================================================

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """监听所有消息，匹配关键词触发"""
        text = event.message_str.strip()
        matched, game_name, experience = parse_writing_request(text)
        # 用户可能在消息里直接写「玩游戏的时间：半小时」这类固定字段，
        # 这些值优先于模型输出，且不能留在游戏名或故事里。
        explicit_fields = parse_activity_fields(text) if matched else {}

        if not matched:
            return
        self.last_umo = self._get_umo(event)
        connector, sender_id, umo = self._event_identity(event)

        decision = await self._authorize_request(
            connector, sender_id, umo, game_name, experience
        )
        if decision["kind"] == "message":
            yield event.plain_result(decision["text"])
            event.stop_event()
            return
        if decision["kind"] == "game":
            yield event.plain_result(GAME_REQUIRED_MESSAGE)
            event.stop_event()
            return

        is_admin = decision["is_admin"]
        identity_key = decision["identity_key"]
        # 一次请求内固定使用发起生成时的档位：模型调用期间即使管理页
        # 保存了新档位，旧请求的 Prompt、预算和正文统计也不能跟着变。
        request_length_level = self.article_length_level
        # 活动可选尾注（许愿卡/游戏 ID/账号 ID/区服/系统）只在用户明确
        # 写出时使用，并从经历里移除，避免被写成故事细节。
        experience, optional_extras = parse_optional_extras(experience)

        request_id = await self._record_request_start(
            umo, connector, sender_id, identity_key, is_admin
        )

        # 确定游戏名称
        is_random = not game_name
        if is_random:
            game_name = self._get_random_game()
            yield event.plain_result(f"正在为你随机选择游戏《{game_name}》并生成小作文...")
        else:
            yield event.plain_result(f"正在为《{game_name}》生成小作文...")

        # 联网搜索（多后端，统一总预算）
        search_result = await self.search_service.search_game_info(
            game_name, event=event
        )
        search_results = search_result.get("results") or []
        raw_summary = build_search_summary(
            search_results,
            self.search_material_max_chars,
        )
        if not raw_summary:
            raw_summary = prepare_search_digest(
                search_result.get("summary", ""),
                "",
                self.search_material_max_chars,
            )
        logger.info(
            "[小作文生成器] 搜索状态: %s, 后端: %s, 有效结果: %s, 游戏: %s",
            search_result.get("status"),
            search_result.get("effective_backend") or "none",
            len(search_result.get("results", [])),
            game_name,
        )
        await self._record_search(
            search_result, umo, request_id=request_id
        )

        # 默认素材直传：把清洗后的「标题、来源、链接、片段」直接交给生
        # 成模型，一次生成只调用一次写作模型。AI 汇总保留为高级显式选项。
        # 生成入模阶段区分查询方向：体验/剧情素材优先，机制/平台资料靠后，
        # 让搜索背景只服务故事，不容易把玩法介绍铺成正文主体。
        material_results = sorted(
            search_results,
            key=lambda item: 0 if item.get("query_index") == 1 else 1,
        )
        material_block = build_material_block(
            material_results,
            self.search_material_max_chars,
            self.search_material_max_items,
            self.search_material_snippet_chars,
        )
        if material_block:
            logger.info(
                "[小作文生成器] 素材直传: %s 条 / %s 字（预算 %s 字）",
                material_block.count("链接："),
                len(material_block),
                self.search_material_max_chars,
            )

        # 只有素材直传一条路径：清洗、去重、预算与后端顺序都在搜索层
        # 完成，生成模型只调用一次。
        search_digest = material_block
        material_budget = self.search_material_max_chars
        if not search_digest:
            # 链接放不下时退化为不含链接的素材块：标题与片段仍入模，
            # 字数、条数、单条片段同样受直传预算约束。
            search_digest = build_material_block(
                search_results,
                material_budget,
                self.search_material_max_items,
                self.search_material_snippet_chars,
                include_link=False,
            )
        if not search_digest:
            # 没有可用结构化条目时才退回文本摘要，兜底截断到素材预算。
            search_digest = prepare_search_digest(
                raw_summary, "", material_budget
            )

        # 组装 Prompt：使用已受预算约束的搜索汇总；真实经历由用户
        # 显式提供，写作风格随机选择，但不改变游戏名或事实边界。
        prompt = build_main_prompt(
            game_name,
            search_digest,
            experience=experience,
            variant=choose_writing_variant(random),
            length_level=request_length_level,
        )

        # 调用 AI 生成小作文
        try:
            ai_result = await self._call_model(
                "generate", prompt,
                umo=self._get_umo(event),
                max_tokens=article_output_tokens(request_length_level),
                request_id=request_id,
                length_level=request_length_level,
            )
        except AIClientError as e:
            logger.error(f"[小作文生成器] AI 调用失败: {e}")
            yield event.plain_result(e.user_message)
            event.stop_event()
            return

        # 空正文与明确截断按失败处理：不把半截稿当成品发出去。
        if ai_result.get("truncated"):
            logger.warning(
                "[小作文生成器] 模型输出达到长度上限被截断，按失败处理: %s",
                ai_result.get("finish_reason"),
            )
            yield event.plain_result(
                "❌ AI 回答达到最大输出长度而被截断，请重试或降低字数档位"
            )
            event.stop_event()
            return

        # 只有元信息、没有正文时按失败处理，不再用通用文案伪装成成品。
        article = split_article(
            ai_result["content"], has_experience=bool(experience)
        )
        body_chars = count_article_chars(article["body"])
        if not article["body"].strip() or body_chars <= 0:
            logger.warning(
                "[小作文生成器] 模型只返回元信息或标点，没有可用正文: "
                "request=%s body_chars=%s",
                request_id, body_chars,
            )
            await self._record_article_stats(
                request_id, umo, "", 0,
                length_level=request_length_level, empty=True,
            )
            yield event.plain_result(
                "❌ AI 未返回有效正文，请重试或调整输入"
            )
            event.stop_event()
            return

        # 后处理并返回可复制的小作文；不自动重试、不自动发布，也不在
        # 用户消息中追加缺失字段、长度不足或截断提示。
        ai_content = ai_result["content"]
        try:
            final_message = build_final_message(
                game_name,
                ai_content,
                experience=experience,
                extras=optional_extras,
                explicit_fields=explicit_fields,
                # 素材里的已知事实用于成文兜底：模型漏填平台时按素材写，
                # 模型时间早于已知发售年时换成「发售后不久」。
                known_facts=search_digest,
            )
        except EmptyArticleBody:
            await self._record_article_stats(
                request_id, umo, "", 0,
                length_level=request_length_level, empty=True,
            )
            yield event.plain_result(
                "❌ AI 未返回有效正文，请重试或调整输入"
            )
            event.stop_event()
            return
        await self._record_article_stats(
            request_id, umo, ai_result.get("model", ""), body_chars,
            length_level=request_length_level,
        )
        title, post_text = split_title_and_post(final_message)
        platform_name = ""
        try:
            platform_name = str(event.get_platform_name() or "")
        except Exception:
            platform_name = ""
        image_bytes = None
        image_credit = ""
        if platform_name:
            cover = await self.cover_fetcher(game_name)
            # 兼容旧注入：测试替身可能直接返回 bytes/None；新实现返回
            # {"image": bytes, "credit": 许可署名}。
            if isinstance(cover, dict):
                image_bytes = cover.get("image")
                image_credit = str(cover.get("credit") or "")
            elif isinstance(cover, (bytes, bytearray)):
                image_bytes = bytes(cover)

        # 生成信息固定七行：调用者、选定游戏、生成模型、Token消耗、
        # 搜索服务、搜索条目、限制窗口；详细诊断留在后台统计。
        sender_name = event.get_sender_name() or sender_id
        game_mode = f"随机-{game_name}" if is_random else game_name
        tokens = ai_result.get("token_usage") or {}
        token_available = ai_result.get("token_available") is True
        if token_available:
            token_line = (
                f"Token消耗：{tokens.get('total_tokens', 0)}"
                f"（输入{tokens.get('prompt_tokens', 0)} + "
                f"输出{tokens.get('completion_tokens', 0)}）"
            )
        else:
            token_line = "Token消耗：未知"
        search_backend = search_result.get("effective_backend", "")
        search_service_label = (
            BACKEND_LABELS.get(search_backend, search_backend)
            if search_backend
            else "未使用"
        )
        search_valid_count = len(search_result.get("results", []))

        usage = await self.rate_limiter.get_usage_status(
            identity_key, self
        )
        if is_admin:
            usage_str = "管理员（不受会话频率限制）"
        elif usage["window_minutes"] <= 0 and usage["daily_max"] <= 0:
            usage_str = "不限制"
        elif usage["window_minutes"] <= 0:
            usage_str = (
                f"窗口不限制，今日：{usage['daily_used']}/"
                f"{usage['daily_max']}"
            )
        elif usage["daily_max"] <= 0:
            usage_str = (
                f"窗口：{usage['window_used']}/{usage['window_max']}"
                f"（{usage['window_minutes']}分钟），今日不限制"
            )
        else:
            usage_str = (
                f"窗口：{usage['window_used']}/{usage['window_max']}"
                f"（{usage['window_minutes']}分钟），今日："
                f"{usage['daily_used']}/{usage['daily_max']}"
            )

        info_text = "\n".join([
            f"调用者：{sender_name}（{sender_id}）",
            f"选定游戏：{game_mode}",
            f"生成模型：{ai_result['model']}",
            token_line,
            f"搜索服务：{search_service_label}",
            f"搜索条目：{search_valid_count}",
            f"限制窗口：{usage_str}",
        ])

        # QQ 走四节点合并转发；其他平台或适配器明确拒绝时降级为普通消息。
        if supports_forward(event):
            try:
                sender_uin = ""
                try:
                    sender_uin = str(event.get_self_id() or "")
                except Exception:
                    sender_uin = ""
                await send_forward(
                    event,
                    build_forward_nodes(
                        title,
                        image_bytes,
                        post_text,
                        info_text,
                        sender_name=FORWARD_SENDER_NAME,
                        sender_id=sender_uin,
                        image_credit=image_credit,
                    ),
                )
                event.stop_event()
                return
            except Exception as exc:
                if not is_unsupported_error(exc):
                    # 发送结果不明时不重复投递全文，避免重复刷屏。
                    logger.error(
                        "[小作文生成器] 合并转发发送异常: %s",
                        type(exc).__name__,
                    )
                    yield event.plain_result(
                        "合并转发发送异常，未重复投递全文；请稍后重试。"
                    )
                    event.stop_event()
                    return
                logger.warning(
                    "[小作文生成器] 适配器不支持合并转发，降级为普通消息"
                )

        for kind, payload in fallback_segments(
            title, post_text, image_bytes, info_text,
            image_credit=image_credit,
        ):
            if kind == "image":
                from astrbot.core.message.components import Image

                yield event.chain_result([Image.fromBytes(payload)])
            else:
                yield event.plain_result(payload)
        event.stop_event()

    # ========================================================================
    # 管理员指令：模型测试
    # ========================================================================

    @filter.command("小作文模型测试")
    async def test_model(self, event: AstrMessageEvent):
        """管理员测试当前模型服务是否可用"""
        if not self._is_admin(event):
            yield event.plain_result("⚠️ 该指令仅管理员可用")
            event.stop_event()
            return

        yield event.plain_result("正在测试模型连接...")
        result = await self._call_model(
            "test_connection", umo=self._get_umo(event)
        )

        if result["success"]:
            yield event.plain_result(f"✅ {result['message']}")
        else:
            yield event.plain_result(f"❌ {result['message']}")
        event.stop_event()

    # ========================================================================
    # 管理员指令：搜索测试
    # ========================================================================

    @filter.command("小作文搜索测试")
    async def test_search(self, event: AstrMessageEvent, game_name: str = "原神"):
        """管理员测试联网搜索功能"""
        if not self._is_admin(event):
            yield event.plain_result("⚠️ 该指令仅管理员可用")
            event.stop_event()
            return

        yield event.plain_result(f"正在测试联网搜索（游戏：{game_name}）...")
        result = await self.search_service.test_search(game_name, event=event)
        # 聊天内主动测试归实际发起的聊天；与网页测试共用按后端尝试统计。
        await self._record_search(
            result,
            self._get_umo(event),
            request_id=f"search-test-{time.time_ns()}",
        )

        prefix = "✅" if result["success"] else "❌"
        lines = [f"{prefix} {result['message']}"]
        if result["summary"]:
            summary = result["summary"]
            preview = summary[:300] + ("..." if len(summary) > 300 else "")
            lines.append(f"\n搜索结果摘要：\n{preview}")
        yield event.plain_result("\n".join(lines))
        event.stop_event()

    # ========================================================================
    # 生命周期
    # ========================================================================

    async def terminate(self):
        """插件卸载时清理资源"""
        await self.model_service.close()
        await self.search_service.close()
        logger.info("[小作文生成器] 插件已卸载")
