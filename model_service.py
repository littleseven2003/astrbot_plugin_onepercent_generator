"""
模型来源与调用统一层。

支持：
- astrbot：使用 AstrBot 已配置的聊天 Provider，不复制 Key/Base URL；
- manual：使用插件内的 OpenAI 兼容配置（Chat Completions / Responses）。

文章生成、搜索汇总和模型测试均经过本层，避免界面配置与实际调用分叉。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("astrbot")

try:  # 真实宿主异常；测试替身环境允许缺失。
    from astrbot.core.exceptions import EmptyModelOutputError
except Exception:  # pragma: no cover - 仅无宿主环境
    class EmptyModelOutputError(Exception):
        """AstrBot 无可用模型输出（兼容替身）。"""


from .ai_client import (
    AIClient,
    AIClientAPIError,
    AIClientEmptyResponse,
    AIClientError,
    AIClientIncomplete,
    AIClientNotConfigured,
    AIClientRefusal,
    AIClientResponseFailed,
    AIClientTimeout,
    AIClientTruncated,
    MAX_ATTEMPTS,
    MAX_OUTPUT_TOKENS_CAP,
    MIN_ATTEMPT_SECONDS,
    TOTAL_DEADLINE_SECONDS,
    is_retryable_error,
    raised_output_budget,
)
from .prompt import SYSTEM_PROMPT, article_length_range

MODEL_SOURCE_ASTRBOT = "astrbot"
MODEL_SOURCE_MANUAL = "manual"
MODEL_SOURCES = (MODEL_SOURCE_ASTRBOT, MODEL_SOURCE_MANUAL)

API_FORMAT_CHOICES = (
    "chat_completions",
    "responses",
    "anthropic_messages",
)

# 只列 Base URL 与接口格式；不内置“最新模型清单”或未经核实的上下文长度。
MANUAL_PRESETS = [
    {
        "id": "custom",
        "label": "自定义（OpenAI 兼容）",
        "base_url": "",
        "api_format": "chat_completions",
        "context_length": None,
    },
    {
        "id": "deepseek",
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "api_format": "chat_completions",
        "context_length": None,
    },
    {
        "id": "mimo",
        "label": "Xiaomi MiMo",
        "base_url": "https://api.xiaomimimo.com/v1",
        "api_format": "chat_completions",
        "context_length": None,
    },
    {
        "id": "openai",
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "api_format": "chat_completions",
        "context_length": None,
    },
    {
        "id": "claude",
        "label": "Claude / Anthropic",
        "base_url": "https://api.anthropic.com",
        "api_format": "anthropic_messages",
        "context_length": None,
    },
    {
        "id": "siliconflow",
        "label": "硅基流动 SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "api_format": "chat_completions",
        "context_length": None,
    },
    {
        "id": "openrouter",
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_format": "chat_completions",
        "context_length": None,
    },
]


class ModelServiceError(AIClientError):
    """模型配置/调用错误，user_message 可直接展示给用户。"""


def _safe_base_url(value: str) -> str:
    text = str(value or "").strip().rstrip("/")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ModelServiceError(
            "模型 Base URL 无效",
            "❌ 模型 Base URL 无效，请填写 http(s) 地址",
        )
    return text


def _is_loopback(host: str | None) -> bool:
    return str(host or "").lower() in {"localhost", "127.0.0.1", "::1"}


async def fetch_manual_models(
    base_url: str,
    api_key: str = "",
    timeout: float = 20.0,
    api_format: str = "chat_completions",
) -> list[str]:
    """请求各协议真实支持的模型列表；失败时明确报错，不伪造模型。"""
    base = _safe_base_url(base_url)
    parsed = urlparse(base)
    if parsed.scheme == "http" and not _is_loopback(parsed.hostname):
        raise ModelServiceError(
            "模型 Base URL 必须使用 HTTPS",
            "❌ 非本机模型地址必须使用 HTTPS，避免 Key 明文传输",
        )
    api_format = str(api_format or "chat_completions").lower()
    headers = {"Accept": "application/json"}
    if api_format == "anthropic_messages":
        if api_key:
            headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
        url = (
            f"{base}/models"
            if base.rstrip("/").endswith("/v1")
            else f"{base}/v1/models"
        )
    else:
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        url = f"{base}/models"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise ModelServiceError(
            "获取模型列表超时",
            "❌ 获取模型列表超时，请检查 Base URL 或稍后重试",
        ) from exc
    except httpx.RequestError as exc:
        raise ModelServiceError(
            "获取模型列表网络失败",
            "❌ 无法连接模型服务，请检查 Base URL、代理和网络",
        ) from exc
    if resp.status_code in (401, 403):
        raise ModelServiceError(
            f"获取模型列表未授权 HTTP {resp.status_code}",
            "❌ 获取模型列表失败：API Key 无效或无权限",
        )
    if resp.status_code == 404:
        raise ModelServiceError(
            "模型列表接口不存在",
            "❌ 该服务未提供 /models 接口，请手动填写模型名称",
        )
    if resp.status_code == 429:
        raise ModelServiceError(
            "获取模型列表限流",
            "❌ 获取模型列表被限流，请稍后重试",
        )
    if resp.status_code >= 500:
        raise ModelServiceError(
            f"模型列表服务异常 HTTP {resp.status_code}",
            "❌ 模型服务异常，请稍后重试",
        )
    if resp.status_code != 200:
        raise ModelServiceError(
            f"模型列表 HTTP {resp.status_code}",
            f"❌ 获取模型列表失败（HTTP {resp.status_code}）",
        )
    try:
        data = resp.json()
    except Exception as exc:
        raise ModelServiceError(
            "模型列表响应不是 JSON",
            "❌ 模型服务返回内容无法解析",
        ) from exc
    raw_items = data.get("data") if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        raise ModelServiceError(
            "模型列表响应格式异常",
            "❌ 模型服务返回格式异常，未找到模型列表",
        )
    models: list[str] = []
    seen = set()
    for item in raw_items:
        model_id = item.get("id") if isinstance(item, dict) else item
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        models.append(model_id)
    if not models:
        raise ModelServiceError(
            "模型列表为空",
            "❌ 接口返回了空模型列表，请检查服务或手动填写模型名称",
        )
    return models


def _raw_attr(raw, name):
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw.get(name)
    return getattr(raw, name, None)


def _item_attr(item, name):
    return _raw_attr(item, name)


def _enum_reason(value) -> str:
    """把 SDK 枚举/字符串终止原因归一为大写名称。"""
    if value is None:
        return ""
    name = getattr(value, "name", None) or str(value)
    return str(name).rsplit(".", 1)[-1].strip().upper()


def _astrbot_raw_finish_reason(raw) -> str:
    """从 AstrBot 原始响应提取终止原因（Chat/Anthropic/Responses/Gemini）。"""
    candidates = _raw_attr(raw, "candidates")
    if isinstance(candidates, (list, tuple)) and candidates:
        candidate = candidates[0]
        reason = _item_attr(candidate, "finish_reason")
        name = _enum_reason(reason)
        if name == "MAX_TOKENS":
            return "length"
        if name in {
            "SAFETY", "PROHIBITED_CONTENT", "SPII", "BLOCKLIST",
            "IMAGE_SAFETY", "RECITATION",
        }:
            return "content_filter"
        if name in {"STOP", "FINISH_REASON_UNSPECIFIED"}:
            return "stop"
        if name:
            return name.lower()
    choices = _raw_attr(raw, "choices")
    if isinstance(choices, (list, tuple)) and choices:
        reason = _item_attr(choices[0], "finish_reason")
        if isinstance(reason, str):
            return reason.strip().lower()
    stop_reason = _raw_attr(raw, "stop_reason")
    if isinstance(stop_reason, str):
        candidate = stop_reason.strip().lower()
        if candidate == "max_tokens":
            return "length"
        return candidate
    incomplete = _raw_attr(raw, "incomplete_details")
    if incomplete is not None:
        # 明确原因优先：max_output_tokens 才是输出上限截断；content_filter
        # 要单独分类，不能降级成泛化 incomplete；其余按泛化 incomplete。
        reason = _enum_reason(_item_attr(incomplete, "reason"))
        if reason in {"MAX_OUTPUT_TOKENS", "MAX_TOKENS", "LENGTH"}:
            return "length"
        if reason in {"CONTENT_FILTER", "SAFETY", "PROHIBITED_CONTENT"}:
            return "content_filter"
        if reason in {"PAUSE", "PAUSE_TURN"}:
            return "pause_turn"
        return "incomplete"
    status = _raw_attr(raw, "status")
    if isinstance(status, str):
        return status.strip().lower()
    return ""


def _astrbot_output_child_state(raw) -> str:
    """Responses 父响应 completed 时，检查 output 子项是否明确未完成。"""
    output = _raw_attr(raw, "output")
    if not isinstance(output, (list, tuple)):
        return ""
    for item in output:
        status = _raw_attr(item, "status")
        if isinstance(status, str):
            candidate = status.strip().lower()
            if candidate in {"incomplete", "failed", "cancelled", "canceled"}:
                return candidate
    return ""


def _astrbot_raw_refusal(raw) -> bool:
    """原始响应是否带结构化拒答。"""
    if _raw_attr(raw, "stop_reason") == "refusal":
        return True
    choices = _raw_attr(raw, "choices")
    if isinstance(choices, (list, tuple)) and choices:
        message = _item_attr(choices[0], "message")
        if _raw_attr(message, "refusal"):
            return True
        content = _raw_attr(message, "content")
        if _has_block_type(content, "refusal"):
            return True
    content = _raw_attr(raw, "content")
    if _has_block_type(content, "refusal"):
        return True
    # Responses API 的拒答位于 output 子项：既可能是独立的 refusal 项，
    # 也可能是 message 项里的 refusal 内容块。必须在取 output_text 之前
    # 判定，否则拒答会被当成正文。
    output = _raw_attr(raw, "output")
    if isinstance(output, (list, tuple)):
        for item in output:
            if _raw_attr(item, "refusal"):
                return True
            if _has_block_type(_raw_attr(item, "content"), "refusal"):
                return True
    return False


def _astrbot_raw_tool_call(raw) -> bool:
    """原始响应或 LLMResponse 是否带工具调用。"""
    choices = _raw_attr(raw, "choices")
    if isinstance(choices, (list, tuple)) and choices:
        message = _item_attr(choices[0], "message")
        if _raw_attr(message, "tool_calls"):
            return True
    stop_reason = _raw_attr(raw, "stop_reason")
    if isinstance(stop_reason, str) and stop_reason.strip().lower() == "tool_use":
        return True
    return _has_block_type(_raw_attr(raw, "content"), "tool_use")


def _has_block_type(blocks, block_type: str) -> bool:
    if isinstance(blocks, str) or not isinstance(blocks, (list, tuple)):
        return False
    for block in blocks:
        candidate = _item_attr(block, "type")
        if candidate == block_type:
            return True
    return False


class ModelService:
    def __init__(self, context, config):
        self.context = context
        self.config = config
        self.manual_client: AIClient | None = None
        self.reload()

    async def reload_async(self) -> None:
        """重新读取配置，并关闭替换下来的手动 HTTP 客户端。"""
        previous = self.manual_client
        self.reload()
        if previous is not None:
            await previous.close()

    def reload(self) -> None:
        cfg = self.config.get("ai_config", {})
        if not isinstance(cfg, dict):
            cfg = {}
        self.cfg = dict(cfg)
        source = str(cfg.get("source") or "").strip().lower()
        self.source = (
            source if source in MODEL_SOURCES else MODEL_SOURCE_MANUAL
        )
        self.provider_id = str(
            cfg.get("astrbot_provider_id") or ""
        ).strip()
        base_url = str(cfg.get("base_url") or "")
        key = str(cfg.get("api_key") or "")
        origin = str(cfg.get("api_key_origin") or base_url)
        provider = str(cfg.get("provider_preset") or "custom")
        origin_provider = str(cfg.get("api_key_provider") or "")
        # 路径区分大小写；换了供应商也不能把旧 Key 发到新目标。
        scope_ok = (
            origin.rstrip("/") == base_url.rstrip("/")
            and (not origin_provider or origin_provider == provider)
        )
        effective_key = key if scope_ok else ""
        self.manual_client = AIClient(
            base_url=base_url,
            api_key=effective_key,
            model=cfg.get("model", "deepseek-chat"),
            api_format=cfg.get("api_format", "chat_completions"),
            send_temperature=cfg.get("send_temperature", True),
        )

    @property
    def is_configured(self) -> bool:
        if self.source == MODEL_SOURCE_ASTRBOT:
            # 必须显式选择已配置 Provider；不回退到“当前会话模型”。
            return bool(self.provider_id)
        return self.manual_client is not None and self.manual_client.is_configured

    def public_state(self) -> dict:
        key = str(self.cfg.get("api_key") or "")
        key_origin = str(
            self.cfg.get("api_key_origin") or self.cfg.get("base_url") or ""
        )
        provider = str(self.cfg.get("provider_preset") or "custom")
        origin_provider = str(self.cfg.get("api_key_provider") or "")
        key_usable = (
            bool(key)
            and key_origin.rstrip("/") == str(
                self.cfg.get("base_url") or ""
            ).rstrip("/")
            and (not origin_provider or origin_provider == provider)
        )
        manual = {
            "base_url": self.cfg.get("base_url", ""),
            "model": self.cfg.get("model", ""),
            "api_format": self.cfg.get("api_format", "chat_completions"),
            "send_temperature": self.cfg.get("send_temperature", True),
            "provider_preset": self.cfg.get("provider_preset", "custom"),
            "key_configured": bool(key),
            "key_masked": "••••••••" if key else "",
            "key_usable": key_usable,
            "key_origin": key_origin,
            "context_length": None,
        }
        return {
            "source": self.source,
            "astrbot_provider_id": self.provider_id,
            "manual": manual,
            "providers": self.list_providers(),
            "presets": MANUAL_PRESETS,
            "api_formats": list(API_FORMAT_CHOICES),
            "context_length": None,
        }

    def list_providers(self) -> list[dict]:
        if self.context is None:
            return []
        try:
            providers = self.context.get_all_providers()
        except Exception:
            return []
        items = []
        for provider in providers:
            try:
                meta = provider.meta()
                provider_type = str(
                    getattr(meta.provider_type, "value", meta.provider_type)
                )
                if provider_type != "chat_completion":
                    continue
                items.append({
                    "id": str(meta.id),
                    "model": str(meta.model or ""),
                    "type": str(meta.type or ""),
                    "label": f"{meta.model or meta.id}（{meta.id}）",
                })
            except Exception:
                continue
        return sorted(items, key=lambda item: item["id"])

    def _provider_by_id(self, provider_id: str):
        providers = self.context.get_all_providers() if self.context else []
        for provider in providers:
            try:
                if str(provider.meta().id) == provider_id:
                    return provider
            except Exception:
                continue
        return None

    async def _astrbot_provider(self, umo: str = ""):
        if self.context is None:
            raise ModelServiceError(
                "AstrBot 上下文不可用",
                "❌ 当前无法读取 AstrBot 模型，请检查插件运行环境",
            )
        if not self.provider_id:
            raise ModelServiceError(
                "未选择 AstrBot 模型",
                "❌ 请到模型配置页选择一个已配置的 AstrBot 模型",
            )
        provider = self._provider_by_id(self.provider_id)
        if provider is None:
            raise ModelServiceError(
                "AstrBot Provider 不存在或已停用",
                "❌ 所选 AstrBot 模型不存在或已停用，请到模型配置页重新选择",
            )
        return provider

    def _astrbot_supports_budget(self) -> bool:
        """AstrBot 的 llm_generate 是否显式接受 max_tokens 输出预算。

        只有签名里明确有 max_tokens 才认为“可调预算”；能力未知的宿主不能
        强塞参数，改用同档下限的精简重写提示重试。
        """
        try:
            params = inspect.signature(self.context.llm_generate).parameters
        except (AttributeError, TypeError, ValueError):
            return False
        return "max_tokens" in params

    async def _astrbot_generate(
        self, prompt: str, umo: str = "", system_prompt: str = "",
        max_tokens: int | None = None,
    ) -> dict:
        """单次调用 AstrBot Provider；空正文按可重试错误抛出。"""
        start = time.monotonic()
        provider = await self._astrbot_provider(umo)
        kwargs = {
            "chat_provider_id": provider.meta().id,
            "prompt": prompt,
            "system_prompt": system_prompt or None,
        }
        # 只在 Provider 明确支持时传输出预算，避免给不兼容接口强塞参数。
        if (
            isinstance(max_tokens, int) and max_tokens > 0
            and self._astrbot_supports_budget()
        ):
            kwargs["max_tokens"] = max_tokens
        try:
            response = await self.context.llm_generate(**kwargs)
        except AIClientError:
            raise
        except EmptyModelOutputError as exc:
            # 宿主已确认没有可用输出：与空正文同一条重试契约。
            raise AIClientEmptyResponse(
                "AstrBot 模型未返回可用输出",
                "❌ AstrBot 模型未返回有效内容",
            ) from exc
        except asyncio.TimeoutError as exc:
            raise AIClientTimeout(
                "AstrBot 模型调用超时",
                "❌ AstrBot 模型生成超时，请稍后重试",
            ) from exc
        except Exception as exc:
            raise ModelServiceError(
                f"AstrBot 模型调用失败: {type(exc).__name__}",
                "❌ AstrBot 模型调用失败，请检查模型是否启用或稍后重试",
            ) from exc

        raw = getattr(response, "raw_completion", None)
        role = str(getattr(response, "role", "") or "").strip().lower()
        if role == "err":
            raise ModelServiceError(
                "AstrBot 模型返回错误角色",
                "❌ AstrBot 模型调用失败，请检查模型配置",
            )
        # 工具调用、拒答与终止状态必须先于正文判定：调用前的引导文本
        # 不是最终成稿。
        if (
            role == "tool"
            or getattr(response, "tools_call_name", None)
            or getattr(response, "tools_call_args", None)
            or _astrbot_raw_tool_call(raw)
        ):
            raise AIClientEmptyResponse(
                "AstrBot 模型返回工具调用，不是最终正文",
                "❌ AstrBot 模型未返回有效内容",
            )
        if _astrbot_raw_refusal(raw):
            raise AIClientRefusal(
                "AstrBot 模型返回明确拒答",
                "❌ AstrBot 模型拒绝了本次请求，请调整输入后重试",
            )
        finish_reason = _astrbot_raw_finish_reason(raw)
        # 先处理明确的顶层终止原因（max_output_tokens / content_filter /
        # 上下文窗口 / failed / cancelled / pending / pause），再处理没有
        # 明确原因的子项状态；否则顶层 max_output_tokens 会被子项
        # incomplete 抢先误判成泛化未完成。
        if finish_reason == "content_filter":
            raise AIClientAPIError(
                "AstrBot 模型响应被内容过滤",
                "❌ AI 回答因内容安全过滤而中断，请调整输入后重试",
                status=400,
            )
        if finish_reason in {"length", "max_tokens"}:
            # 明确达到输出上限：可证实属于最大输出截断，进入一次统一重试。
            raise AIClientTruncated(
                f"AstrBot 模型响应达到输出上限（{finish_reason}）",
                "❌ AI 回答达到最大输出长度而被截断，请重试或降低字数档位",
                termination_reason="max_output_tokens",
            )
        if finish_reason in {"context_window", "model_context_window_exceeded"}:
            raise AIClientIncomplete(
                "AstrBot 模型输入超出上下文窗口",
                "❌ AI 输入超出模型上下文窗口，请缩短输入后重试",
                termination_reason="context_window",
            )
        if finish_reason in {
            "failed", "cancelled", "canceled", "queued", "in_progress",
        }:
            # 显式失败/取消/未完成状态：即使 completion_text 有片段也不能
            # 当成稿，且不重试。
            raise AIClientResponseFailed(
                f"AstrBot 模型响应状态 {finish_reason}",
                "❌ AI 回答未完成或失败，请稍后重试",
            )
        if finish_reason in {"pause_turn", "pause"}:
            raise AIClientIncomplete(
                "AstrBot 模型响应暂停（pause_turn）",
                "❌ AI 回答未完成，请稍后重试",
                termination_reason="pause",
            )
        # 无明确顶层原因时，再看子项明确未完成状态；两者都是泛化
        # incomplete，不按最大输出截断重试。
        child_state = _astrbot_output_child_state(raw)
        if finish_reason == "incomplete" or child_state:
            raise AIClientIncomplete(
                "AstrBot 模型响应未完成"
                f"（{child_state or finish_reason or 'incomplete'}）",
                "❌ AI 回答未完成，请稍后重试",
                termination_reason=child_state or "incomplete",
            )

        content = str(getattr(response, "completion_text", "") or "")
        if AIClient._looks_like_refusal(content):
            raise AIClientRefusal(
                "AstrBot 模型返回明确拒答文本",
                "❌ AstrBot 模型拒绝了本次请求，请调整输入后重试",
            )
        if not content.strip():
            # 首次空正文允许重试一次；由 generate() 统一控制尝试次数。
            raise AIClientEmptyResponse(
                "AstrBot 模型返回空正文",
                "❌ AstrBot 模型未返回有效内容",
            )
        usage = getattr(response, "usage", None)
        prompt_tokens = int(getattr(usage, "input", 0) or 0) if usage else 0
        completion_tokens = int(getattr(usage, "output", 0) or 0) if usage else 0
        total_tokens = (
            int(getattr(usage, "total", 0) or 0) if usage else 0
        )
        return {
            "content": content,
            "model": str(provider.meta().model or provider.meta().id),
            "api_format": "astrbot",
            "duration_ms": int((time.monotonic() - start) * 1000),
            "token_usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            },
            "token_available": usage is not None,
            "finish_reason": "",
            "truncated": False,
        }

    @staticmethod
    def _concise_recovery_prompt(prompt: str, length_level) -> str:
        """预算不可调时用的同档下限精简重写提示（不改档位、不改配置）。"""
        low = 0
        try:
            if length_level is not None:
                low, _high = article_length_range(length_level)
        except Exception:
            low = 0
        target = f"约 {low} 字（该档区间下限）" if low else "该档字数区间下限附近"
        return (
            f"{prompt}\n\n补充要求：上一条回答因达到输出上限被截断。请在满足"
            f"上面字数区间的前提下更精简地重写，把正文压缩到{target}，删掉"
            "重复修饰与次要铺陈，保留全部必需字段和既定格式，直接输出完整成品。"
        )

    async def _astrbot_generate_with_retry(
        self, prompt: str, umo: str = "", max_tokens: int | None = None,
        request_id: str = "", on_attempt=None, length_level=None,
    ) -> dict:
        """AstrBot Provider 与手动 API 共用同一套重试契约。

        输出上限截断：可调预算的宿主按 1.5 倍提高预算重试；预算不可调或
        能力未知的宿主用同档下限的精简重写提示重试。两类都只重试一次。
        """
        deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
        last_error: Exception | None = None
        supports_budget = self._astrbot_supports_budget()
        budget_capability = (
            "budget_supported" if supports_budget else "budget_unknown"
        )
        current_max_tokens = max_tokens
        current_prompt = prompt
        for attempt in range(1, MAX_ATTEMPTS + 1):
            started = time.monotonic()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = AIClientTimeout(
                    "AstrBot 模型调用超出总时限",
                    "❌ AstrBot 模型生成超时，请稍后重试",
                )
                break
            try:
                result = await asyncio.wait_for(
                    self._astrbot_generate(
                        current_prompt, umo=umo, max_tokens=current_max_tokens
                    ),
                    timeout=remaining,
                )
            except (AIClientError, asyncio.TimeoutError) as exc:
                if isinstance(exc, asyncio.TimeoutError):
                    exc = AIClientTimeout(
                        "AstrBot 模型调用超时",
                        "❌ AstrBot 模型生成超时，请稍后重试",
                    )
                last_error = exc
                retryable = is_retryable_error(exc) and attempt < MAX_ATTEMPTS
                exc_remaining = deadline - time.monotonic()
                can_retry = retryable and exc_remaining > MIN_ATTEMPT_SECONDS
                next_budget = current_max_tokens
                next_prompt = current_prompt
                recovery_action = "none"
                if can_retry and isinstance(exc, AIClientTruncated):
                    candidate = (
                        raised_output_budget(current_max_tokens)
                        if supports_budget else current_max_tokens
                    )
                    if supports_budget and candidate != current_max_tokens:
                        next_budget = candidate
                        recovery_action = "raise_budget"
                    else:
                        # 预算不可调或已达上限：用同档下限精简重写，
                        # 不把唯一一次机会浪费在完全相同的请求上。
                        next_prompt = self._concise_recovery_prompt(
                            prompt, length_level
                        )
                        recovery_action = "concise_rewrite"
                await self._emit_attempt(on_attempt, {
                    "request_id": request_id,
                    "attempt": attempt,
                    "max_attempts": MAX_ATTEMPTS,
                    "status": "failed",
                    "error_category": type(exc).__name__,
                    "termination_reason": getattr(
                        exc, "termination_reason", ""
                    ),
                    "request_budget": current_max_tokens,
                    "budget_capability": budget_capability,
                    "recovery_action": recovery_action,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "will_retry": can_retry,
                })
                if not can_retry:
                    if isinstance(exc, AIClientTruncated):
                        logger.warning(
                            "[小作文生成器] AstrBot 输出上限截断已重试仍失败"
                            "（budget=%s, capability=%s），建议用户降低一档或"
                            "检查 Provider 输出上限",
                            current_max_tokens, budget_capability,
                        )
                    raise exc
                current_max_tokens = next_budget
                current_prompt = next_prompt
                continue
            result["request_id"] = request_id
            result["attempts"] = attempt
            if current_max_tokens != max_tokens:
                success_recovery = "raise_budget"
            elif current_prompt is not prompt:
                success_recovery = "concise_rewrite"
            else:
                success_recovery = "none"
            await self._emit_attempt(on_attempt, {
                "request_id": request_id,
                "attempt": attempt,
                "max_attempts": MAX_ATTEMPTS,
                "status": "success",
                "error_category": "",
                "termination_reason": "",
                "request_budget": current_max_tokens,
                "budget_capability": budget_capability,
                "recovery_action": success_recovery,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "will_retry": False,
                "model": result.get("model", ""),
                "token_usage": result.get("token_usage"),
                "token_available": bool(result.get("token_available")),
            })
            return result
        raise last_error or AIClientError("AstrBot 模型调用失败")

    @staticmethod
    async def _emit_attempt(on_attempt, payload: dict) -> None:
        if on_attempt is None:
            return
        try:
            outcome = on_attempt(payload)
            if hasattr(outcome, "__await__"):
                await outcome
        except Exception:
            pass

    async def generate(
        self, prompt: str, umo: str = "", max_tokens: int | None = None,
        request_id: str = "", on_attempt=None, length_level=None,
    ) -> dict:
        if self.source == MODEL_SOURCE_ASTRBOT:
            return await self._astrbot_generate_with_retry(
                prompt,
                umo=umo,
                max_tokens=max_tokens,
                request_id=request_id,
                on_attempt=on_attempt,
                length_level=length_level,
            )
        if self.manual_client is None:
            raise AIClientNotConfigured(
                "手动模型未初始化",
                "❌ 手动模型配置不可用，请到模型配置页检查",
            )
        return await self.manual_client.generate(
            prompt,
            max_tokens=max_tokens,
            request_id=request_id,
            on_attempt=on_attempt,
        )

    async def summarize_search(
        self, game_name: str, raw_text: str, max_chars: int = 150,
        umo: str = "",
    ) -> dict:
        if self.source == MODEL_SOURCE_ASTRBOT:
            system = (
                "你是一个游戏资讯编辑。请根据提供的搜索资料，用中文写一段"
                f"简短的游戏信息汇总（{max_chars}字以内），包括游戏类型、"
                "开发商、平台、特色等关键信息。直接输出汇总内容，不要加标题或前缀。"
            )
            user = (
                f"以下是关于游戏「{game_name}」的搜索结果，请整理为一段简短的信息汇总："
                f"\n\n{raw_text}"
            )
            return await self._astrbot_generate(
                user, umo=umo, system_prompt=system
            )
        if self.manual_client is None:
            raise AIClientNotConfigured(
                "手动模型未初始化",
                "❌ 手动模型配置不可用，请到模型配置页检查",
            )
        return await self.manual_client.summarize_search(
            game_name, raw_text, max_chars
        )

    async def test_connection(self, umo: str = "") -> dict:
        if self.source == MODEL_SOURCE_ASTRBOT:
            try:
                result = await self._astrbot_generate(
                    "请只回复：连接正常",
                    umo=umo,
                    system_prompt="你是一个连接测试助手。",
                )
                return {
                    "success": True,
                    "message": f"模型服务正常，当前模型：{result['model']}（AstrBot）",
                    "model": result["model"],
                    "token_usage": result.get("token_usage"),
                    "token_available": bool(result.get("token_available")),
                }
            except AIClientError as exc:
                return {
                    "success": False,
                    "message": exc.user_message.removeprefix("❌ "),
                    "model": self.provider_id or "AstrBot 当前模型",
                }
        if self.manual_client is None:
            return {
                "success": False,
                "message": "手动模型未初始化",
                "model": "",
            }
        return await self.manual_client.test_connection()

    async def close(self) -> None:
        if self.manual_client is not None:
            await self.manual_client.close()
