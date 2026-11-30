"""
AI API 调用模块
封装 OpenAI 格式的 API 调用
"""

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from .prompt import SYSTEM_PROMPT

logger = logging.getLogger("astrbot")

# AI 调用参数
TEMPERATURE = 0.8
MAX_TOKENS = 2048
TIMEOUT_SECONDS = 120
# 生成统一最多重试 1 次（首次 + 1 次），只针对空正文、可恢复超时、
# 429 与临时 5xx；总时限覆盖重试与等待，避免无限拉长一次指令。
MAX_ATTEMPTS = 2
TOTAL_DEADLINE_SECONDS = 180
# 重试必须给下一次调用留出最少时间；Retry-After 超过剩余预算时不重试。
MIN_ATTEMPT_SECONDS = 5.0

# 明确“达到输出上限”的截断只在一次统一重试里提高输出预算：以该档预算
# 乘 1.5 向上取整，上限 8192，且绝不把初始预算降低。仅在无法调整预算的
# 宿主改用同档下限的精简重写提示（不降低档位、不改配置）。
OUTPUT_BUDGET_MULTIPLIER = 1.5
MAX_OUTPUT_TOKENS_CAP = 8192


def raised_output_budget(initial, cap: int = MAX_OUTPUT_TOKENS_CAP):
    """截断重试用的更高输出预算；无法计算或已到上限时原样返回。"""
    if not isinstance(initial, int) or isinstance(initial, bool) or initial <= 0:
        return initial
    target = int(math.ceil(initial * OUTPUT_BUDGET_MULTIPLIER))
    return min(cap, max(initial, target))

API_FORMAT_CHAT_COMPLETIONS = "chat_completions"
API_FORMAT_RESPONSES = "responses"
API_FORMAT_ANTHROPIC_MESSAGES = "anthropic_messages"
SUPPORTED_API_FORMATS = {
    API_FORMAT_CHAT_COMPLETIONS,
    API_FORMAT_RESPONSES,
    API_FORMAT_ANTHROPIC_MESSAGES,
}

# Responses API 的 incomplete_details.reason 到用户可理解提示的映射。
# 仅使用官方枚举值，不拼接第三方响应中的原始文本。
INCOMPLETE_REASON_MESSAGES = {
    "max_output_tokens": "❌ AI 回答达到最大输出长度而被截断，请重试或缩短输入内容",
    "max_messages": "❌ AI 回答达到最大消息数限制而中断，请重试",
    "content_filter": "❌ AI 回答因内容安全过滤而中断，请调整输入后重试",
    "steered": "❌ AI 回答被中途调整而中断，请重试",
}

# 上游 status / error.code 均视为不可信数据。只有明确列入白名单的已知
# 枚举值才允许进入日志或异常，未知值统一替换为固定占位信息。
KNOWN_RESPONSE_STATUSES = frozenset({
    "completed",
    "incomplete",
    "failed",
    "cancelled",
    "canceled",
    "queued",
    "in_progress",
})
UNKNOWN_STATUS = "__unknown__"

# 明确的短拒答文本（结构化拒答字段之外的最后一道兜底）。只在整段
# 正文很短且以拒答开头时判定，避免误伤正常故事里的“抱歉”一词。
REFUSAL_PREFIXES = (
    "抱歉，我无法",
    "抱歉，我不能",
    "对不起，我无法",
    "对不起，我不能",
    "很抱歉，我无法",
    "很抱歉，我不能",
    "我无法协助",
    "无法为这条消息生成",
    "无法生成这条消息",
    "i'm sorry, but i can't",
    "i am sorry, but i can't",
    "i cannot assist",
    "i can't help with",
    "i'm unable to",
)

# 无法提高输出预算（已达上限、Provider 明确上限等）时，用同档下限的精简
# 重写提示重试，避免把唯一一次机会浪费在与上次完全相同的请求上。
CONCISE_RECOVERY_SUFFIX = (
    "\n\n补充要求：上一条回答因达到输出上限被截断。请在满足上面字数区间的"
    "前提下更精简地重写，把正文压缩到该档区间下限附近，删掉重复修饰与次要"
    "铺陈，保留全部必需字段和既定格式，直接输出完整成品。"
)
QUOTA_ERROR_CODES = frozenset({
    "insufficient_quota",
    "billing_hard_limit_reached",
    "quota_exceeded",
    "insufficient_balance",
    "billing_not_active",
})

KNOWN_ERROR_CODES = frozenset({
    "invalid_request_error",
    "authentication_error",
    "permission_error",
    "not_found_error",
    "rate_limit_error",
    "server_error",
    "api_error",
    "insufficient_quota",
    "invalid_api_key",
    "model_not_found",
    "context_length_exceeded",
    "content_filter",
    "billing_hard_limit_reached",
    "rate_limit_exceeded",
})


class AIClientError(Exception):
    """AI 客户端错误基类"""

    def __init__(self, message: str, user_message: str = ""):
        super().__init__(message)
        self.user_message = user_message or message


class AIClientNotConfigured(AIClientError):
    """未配置 AI 模型信息"""


class AIClientTimeout(AIClientError):
    """请求超时"""


class AIClientAPIError(AIClientError):
    """API 返回错误"""

    def __init__(
        self, message: str, user_message: str = "",
        status: int | None = None, error_code: str = "",
    ):
        super().__init__(message, user_message)
        self.status = status
        self.error_code = error_code


class AIClientIncomplete(AIClientError):
    """Responses API 明确返回 incomplete，正文不完整"""

    def __init__(self, message: str, user_message: str = "",
                 termination_reason: str = "incomplete"):
        super().__init__(message, user_message)
        self.termination_reason = termination_reason


class AIClientTruncated(AIClientIncomplete):
    """明确达到输出上限（length / max_tokens / max_output_tokens）。

    与泛化的 incomplete 区分：只有这类截断进入“一次统一重试”，并可在
    可调预算的宿主上提高输出预算重试。已明确不完整的文本始终不投递。
    """

    def __init__(self, message: str, user_message: str = "",
                 termination_reason: str = "max_output_tokens"):
        super().__init__(message, user_message, termination_reason)


class AIClientResponseFailed(AIClientError):
    """Responses API 返回 failed、取消或未完成等不可用状态"""


class AIClientEmptyResponse(AIClientError):
    """请求成功但服务未返回可用正文"""


class AIClientRefusal(AIClientError):
    """服务明确返回拒答（不是正文，也不重试）"""


def is_retryable_error(exc: Exception) -> bool:
    """是否属于可重试类别：空正文、可恢复传输超时、429、临时 5xx。

    鉴权、配置、额度耗尽、内容过滤与明确的失败状态都不重试。
    """
    if isinstance(exc, AIClientEmptyResponse):
        return True
    # 明确达到输出上限的截断允许一次统一重试；其余 incomplete（内容过滤、
    # 暂停、通用未完成、context window）不重试。
    if isinstance(exc, AIClientTruncated):
        return True
    if isinstance(exc, AIClientTimeout):
        return True
    if isinstance(exc, AIClientAPIError):
        if str(getattr(exc, "error_code", "") or "").strip().lower() in QUOTA_ERROR_CODES:
            # 额度耗尽与限流都可能是 429，但前者不能重试。
            return False
        if exc.status is None:
            # 连接失败、连接被重置等传输错误，可重试一次。
            return True
        return exc.status == 429 or 500 <= exc.status <= 599
    # 明确拒答、鉴权、配置、额度与内容过滤都不重试。
    return False


class AIClient:
    """AI API 客户端，兼容 OpenAI Chat Completions 与 Responses 格式"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        api_format: str = API_FORMAT_CHAT_COMPLETIONS,
        send_temperature: bool = True,
    ):
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or "deepseek-chat"
        normalized_format = str(
            api_format or API_FORMAT_CHAT_COMPLETIONS
        ).strip().lower()
        if normalized_format not in SUPPORTED_API_FORMATS:
            logger.warning(
                "[小作文生成器] 未知 API 格式 %r，回退到 Chat Completions",
                api_format,
            )
            normalized_format = API_FORMAT_CHAT_COMPLETIONS
        self.api_format = normalized_format
        # 默认发送 temperature，保持旧配置行为；非布尔值回退为 True。
        # 部分推理模型不接受 temperature，可由配置显式关闭。
        self.send_temperature = (
            send_temperature if isinstance(send_temperature, bool) else True
        )
        self._client: httpx.AsyncClient | None = None

    @property
    def is_configured(self) -> bool:
        """是否已配置 API Key 和 Base URL"""
        return bool(self.api_key and self.base_url)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
        return self._client

    def _build_request(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
    ) -> tuple[str, dict]:
        """根据配置构造 API 地址与请求体。

        send_temperature 为 False 时，两种 API 格式都不发送 temperature，
        其余字段保持不变。
        """
        if self.api_format == API_FORMAT_ANTHROPIC_MESSAGES:
            base = self.base_url
            url = (
                f"{base}/messages"
                if base.rstrip("/").endswith("/v1")
                else f"{base}/v1/messages"
            )
            payload = {
                "model": self.model,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_prompt}],
                "max_tokens": max_tokens,
            }
            if self.send_temperature:
                payload["temperature"] = temperature
            return url, payload

        if self.api_format == API_FORMAT_RESPONSES:
            payload = {
                "model": self.model,
                "instructions": system_prompt,
                "input": user_prompt,
                "max_output_tokens": max_tokens,
                "store": False,
            }
            if self.send_temperature:
                payload["temperature"] = temperature
            return f"{self.base_url}/responses", payload

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "max_tokens": max_tokens,
        }
        if self.send_temperature:
            payload["temperature"] = temperature
        return f"{self.base_url}/chat/completions", payload

    @staticmethod
    def _looks_like_refusal(text: str) -> bool:
        """短正文且以明确拒答开头时按拒答处理。"""
        stripped = str(text or "").strip().lower()
        if not stripped or len(stripped) > 200:
            return False
        return any(
            stripped.startswith(prefix.lower())
            for prefix in REFUSAL_PREFIXES
        )

    @staticmethod
    def _has_refusal_block(blocks) -> bool:
        """响应内容里是否有结构化拒答块（不能当正文）。"""
        if not isinstance(blocks, list):
            return False
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "refusal":
                return True
        return False

    def _has_structured_refusal(self, data: dict) -> bool:
        """三种协议统一识别结构化拒答，须先于截断判定。

        明确拒答不是“不完整正文”，不能进入输出上限重试：即使同时带
        finish_reason=length / max_output_tokens，也按拒答直接返回。
        """
        if not isinstance(data, dict):
            return False
        if self.api_format == API_FORMAT_CHAT_COMPLETIONS:
            choices = data.get("choices")
            if (
                isinstance(choices, list) and choices
                and isinstance(choices[0], dict)
            ):
                message = choices[0].get("message")
                if isinstance(message, dict):
                    if message.get("refusal"):
                        return True
                    if self._has_refusal_block(message.get("content")):
                        return True
            return False
        if self.api_format == API_FORMAT_ANTHROPIC_MESSAGES:
            return self._has_refusal_block(data.get("content"))
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "refusal" or item.get("refusal"):
                return True
            if self._has_refusal_block(item.get("content")):
                return True
        return False

    @staticmethod
    def _has_tool_use_block(blocks) -> bool:
        """Anthropic 内容里是否有工具调用块（调用前的文本不是成稿）。"""
        if not isinstance(blocks, list):
            return False
        for block in blocks:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                return True
        return False

    @staticmethod
    def _has_tool_output_item(data: dict) -> bool:
        """Responses 输出里是否有工具调用/函数调用项。"""
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") in {"function_call", "tool_call", "tool_use"}:
                return True
        return False

    @staticmethod
    def _text_from_blocks(blocks) -> str:
        """拼接最终文本块；推理、工具调用等非正文块一律忽略。"""
        if isinstance(blocks, str):
            return blocks
        if not isinstance(blocks, list):
            return ""
        texts = []
        for block in blocks:
            if isinstance(block, str):
                texts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            if block.get("type") not in {"text", "output_text"}:
                continue
            text = block.get("text")
            if isinstance(text, str) and text:
                texts.append(text)
        return "\n".join(texts)

    def _extract_content(self, data: dict) -> str:
        """从不同 API 格式的响应中提取最终正文。

        兼容 Chat Completions 的字符串与文本块数组；只取最终文本块，
        reasoning、工具调用、拒答与明确截断的片段都不作为成稿。正文
        为空时抛出 ValueError，由上层按空响应重试。
        """
        if self.api_format == API_FORMAT_CHAT_COMPLETIONS:
            choices = data.get("choices")
            if not isinstance(choices, list) or not choices:
                raise ValueError("Chat Completions 响应缺少 choices")
            first = choices[0] if isinstance(choices[0], dict) else None
            message = first.get("message") if first else None
            if not isinstance(message, dict):
                raise ValueError("Chat Completions 响应缺少 message")
            # 明确的拒答字段/拒答块不是正文，也不能靠重试碰运气。
            if message.get("refusal"):
                raise AIClientRefusal(
                    "Chat Completions 返回明确拒答",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )
            if self._has_refusal_block(message.get("content")):
                raise AIClientRefusal(
                    "Chat Completions 返回拒答块",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )
            # 带工具调用的响应不是最终成稿：调用前可能有引导文本，也
            # 不能把这段文本当正文交付。
            if message.get("tool_calls"):
                raise AIClientEmptyResponse(
                    "Chat Completions 返回工具调用，不是最终正文",
                    "❌ AI 服务未返回有效内容，请稍后重试",
                )
            content = self._text_from_blocks(message.get("content"))
            if not content.strip():
                raise ValueError("Chat Completions 响应正文为空")
            return content

        if self.api_format == API_FORMAT_ANTHROPIC_MESSAGES:
            if self._has_refusal_block(data.get("content")):
                raise AIClientRefusal(
                    "Anthropic Messages 返回拒答块",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )
            if self._has_tool_use_block(data.get("content")):
                raise AIClientEmptyResponse(
                    "Anthropic Messages 返回 tool_use，不是最终正文",
                    "❌ AI 服务未返回有效内容，请稍后重试",
                )
            text_parts = []
            for item in data.get("content") or []:
                if not isinstance(item, dict) or item.get("type") != "text":
                    continue
                text = item.get("text")
                if isinstance(text, str) and text:
                    text_parts.append(text)
            content = "\n".join(text_parts).strip()
            if not content:
                raise ValueError("Anthropic Messages 响应中没有可用文本")
            return content

        # 工具调用项与拒答项必须先判定：即使同时存在 output_text，
        # 也不能把工具调用前的文本当成最终正文。
        if self._has_tool_output_item(data):
            raise AIClientEmptyResponse(
                "Responses API 返回工具调用，不是最终正文",
                "❌ AI 服务未返回有效内容，请稍后重试",
            )
        for item in data.get("output") or []:
            if isinstance(item, dict) and item.get("type") == "refusal":
                raise AIClientRefusal(
                    "Responses API 返回拒答项",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )
            if (
                isinstance(item, dict)
                and item.get("type") == "message"
                and self._has_refusal_block(item.get("content"))
            ):
                raise AIClientRefusal(
                    "Responses API 返回拒答块",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )

        # 部分兼容服务会直接返回 SDK 风格的 output_text。
        output_text = data.get("output_text")
        if isinstance(output_text, str) and output_text.strip():
            return output_text

        text_parts = []
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "message":
                continue
            text = self._text_from_blocks(item.get("content"))
            if text.strip():
                text_parts.append(text)
        content = "\n".join(text_parts).strip()
        if not content:
            raise ValueError("Responses API 响应中没有可用的文本输出")
        return content

    @staticmethod
    def _response_status(data: dict) -> str:
        """返回白名单内的顶层 status。

        缺失返回空字符串；未知值返回 UNKNOWN_STATUS 占位，原始值不会进入
        日志、异常或用户提示。
        """
        raw = data.get("status")
        if raw is None:
            return ""
        if not isinstance(raw, str):
            # 非字符串状态属于未知/异常值，安全拒绝，不回显原值。
            return UNKNOWN_STATUS
        status = raw.strip().lower()
        if not status:
            return ""
        if status in KNOWN_RESPONSE_STATUSES:
            return status
        return UNKNOWN_STATUS

    @classmethod
    def _incomplete_reason(cls, data: dict) -> str:
        """返回白名单内的 incomplete_details.reason，缺失或未知返回空字符串。"""
        details = data.get("incomplete_details")
        if not isinstance(details, dict):
            return ""
        raw = details.get("reason")
        if not isinstance(raw, str):
            return ""
        reason = raw.strip()
        return reason if reason in INCOMPLETE_REASON_MESSAGES else ""

    @staticmethod
    def _has_incomplete_details(data: dict) -> bool:
        """是否存在 incomplete_details.reason（无论是否已知）。"""
        details = data.get("incomplete_details")
        return isinstance(details, dict) and bool(details.get("reason"))

    def _check_message_item_statuses(self, data: dict) -> None:
        """顶层无 status 时，校验 message 子项的明确状态。

        规则：
        - 缺少 status：视为未提供状态，保持兼容；
        - status 为 null：明确按未提供状态处理，保持兼容；
        - status 为空白字符串：按未提供状态处理，保持既有兼容行为；
        - status 为非字符串（对象、数组、数字、布尔等）：安全拒绝；
        - status 为未知字符串：安全拒绝；
        - 已知的失败/未完成/取消状态：整条响应拒绝。

        任一 message 子项不可用时，整个响应按不可用处理，不返回任何部分
        正文；只有所有 message 子项都未提供状态或为 completed 时，才允许
        拼接正文。
        """
        for item in data.get("output") or []:
            if not isinstance(item, dict) or item.get("type") != "message":
                continue
            if "status" not in item:
                continue
            raw = item["status"]
            if raw is None:
                continue
            if not isinstance(raw, str):
                # 不对异常类型的原始值做任何格式化，避免敏感内容回显。
                self._raise_response_unknown_status()
            status = raw.strip().lower()
            if not status or status == "completed":
                continue
            if status == "incomplete":
                self._raise_response_incomplete(data)
            elif status == "failed":
                self._raise_response_failed(data)
            elif status in {"cancelled", "canceled"}:
                self._raise_response_cancelled()
            elif status in {"queued", "in_progress"}:
                self._raise_response_pending(status)
            else:
                self._raise_response_unknown_status()

    def _check_response_status(self, data: dict) -> None:
        """校验 Responses API 响应状态，避免把不完整正文当作成功。

        兼容行为：部分兼容服务不返回顶层 status。此时保持旧行为，只要正文
        可解析即视为成功；但若存在显式 error、incomplete_details，或 message
        子项明确标记为失败/未完成/取消/未知状态，仍按不可用处理。
        """
        if self.api_format != API_FORMAT_RESPONSES:
            return

        status = self._response_status(data)
        if not status:
            if data.get("error"):
                self._raise_response_failed(data)
            if self._has_incomplete_details(data):
                self._raise_response_incomplete(data)
            self._check_message_item_statuses(data)
            return

        if status == "completed":
            # 顶层 completed 不能掩盖子项的明确 incomplete/failed；同时
            # 显式的 error / incomplete_details 仍然优先。
            if data.get("error"):
                self._raise_response_failed(data)
            if self._has_incomplete_details(data):
                self._raise_response_incomplete(data)
            self._check_message_item_statuses(data)
            return
        if status == "incomplete":
            self._raise_response_incomplete(data)
        if status == "failed":
            self._raise_response_failed(data)
        if status in {"cancelled", "canceled"}:
            self._raise_response_cancelled()
        if status in {"queued", "in_progress"}:
            self._raise_response_pending(status)
        self._raise_response_unknown_status()

    def _raise_response_incomplete(self, data: dict) -> None:
        reason = self._incomplete_reason(data)
        user_message = INCOMPLETE_REASON_MESSAGES.get(
            reason,
            "❌ AI 回答不完整，请重试",
        )
        logger.warning(
            "[小作文生成器] Responses API 返回 incomplete，原因: %s",
            reason or "unknown",
        )
        # 只有明确的 max_output_tokens 才算“输出上限截断”；content_filter、
        # max_messages、steered 及未知原因都按泛化的 incomplete 处理，
        # 不能误报为最大输出截断。
        if reason == "max_output_tokens":
            raise AIClientTruncated(
                "Responses API incomplete (reason=max_output_tokens)",
                user_message,
                termination_reason="max_output_tokens",
            )
        raise AIClientIncomplete(
            f"Responses API incomplete (reason={reason or 'unknown'})",
            user_message,
            termination_reason=reason or "incomplete",
        )

    def _raise_response_failed(self, data: dict) -> None:
        # error.message 一律不读取；error.code 仅白名单值可进入日志/异常。
        code = ""
        error = data.get("error")
        if isinstance(error, dict):
            raw = error.get("code")
            if isinstance(raw, str):
                candidate = raw.strip()
                if candidate in KNOWN_ERROR_CODES:
                    code = candidate
        logger.warning(
            "[小作文生成器] Responses API 返回 failed，错误码: %s",
            code or "unknown",
        )
        raise AIClientResponseFailed(
            f"Responses API failed (code={code or 'unknown'})",
            "❌ AI 服务返回失败，请稍后重试",
        )

    def _raise_response_cancelled(self) -> None:
        logger.warning("[小作文生成器] Responses API 返回状态: cancelled")
        raise AIClientResponseFailed(
            "Responses API status=cancelled",
            "❌ AI 回答已被取消，请稍后重试",
        )

    def _raise_response_pending(self, status: str) -> None:
        # 调用方只传入白名单内的 queued / in_progress。
        logger.warning("[小作文生成器] Responses API 返回状态: %s", status)
        raise AIClientResponseFailed(
            f"Responses API status={status}",
            "❌ AI 回答尚未完成，请稍后重试",
        )

    def _raise_response_unknown_status(self) -> None:
        logger.warning("[小作文生成器] Responses API 返回未知状态")
        raise AIClientResponseFailed(
            "Responses API status=unknown",
            "❌ AI 服务返回未知状态，请稍后重试",
        )

    def _extract_token_usage(self, data: dict) -> dict:
        """将不同 API 格式的 Token 统计归一化。"""
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            usage = {}
        if self.api_format == API_FORMAT_RESPONSES:
            prompt_tokens = usage.get("input_tokens", 0)
            completion_tokens = usage.get("output_tokens", 0)
        elif self.api_format == API_FORMAT_ANTHROPIC_MESSAGES:
            prompt_tokens = usage.get("input_tokens", 0)
            completion_tokens = usage.get("output_tokens", 0)
        else:
            prompt_tokens = usage.get("prompt_tokens", 0)
            completion_tokens = usage.get("completion_tokens", 0)

        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": usage.get(
                "total_tokens",
                prompt_tokens + completion_tokens,
            ),
        }

    async def generate(
        self,
        prompt: str,
        max_tokens: int | None = None,
        request_id: str = "",
        on_attempt=None,
    ) -> dict:
        """
        调用 AI 生成内容（通用方法）

        Args:
            prompt: 用户 prompt
            max_tokens: 输出预算；为空时使用默认值（字数档位由调用方换算）
            request_id: 同一次用户指令的标识，用于把失败与成功尝试关联起来
            on_attempt: 每次尝试结束后的回调（同步或异步），用于尝试级统计

        Returns:
            {
                "content": str,
                "model": str,
                "api_format": str,
                "duration_ms": int,
                "token_usage": {...},
                "finish_reason": str,
                "truncated": bool,
                "request_id": str,
                "attempts": int,
            }
        """
        budget = max_tokens if isinstance(max_tokens, int) and max_tokens > 0 else MAX_TOKENS
        return await self._call_ai(
            system_prompt=SYSTEM_PROMPT,
            user_prompt=prompt,
            temperature=TEMPERATURE,
            max_tokens=budget,
            request_id=request_id,
            on_attempt=on_attempt,
        )

    async def summarize_search(self, game_name: str, raw_text: str, max_chars: int = 150) -> dict:
        """
        调用 AI 对搜索结果进行分析整理，生成简短的搜索汇总

        Args:
            game_name: 游戏名称
            raw_text: 搜索引擎返回的原始文本
            max_chars: 汇总最大字数

        Returns:
            同 generate() 返回结构，content 为整理后的搜索汇总
        """
        system = f"你是一个游戏资讯编辑。请根据提供的搜索资料，用中文写一段简短的游戏信息汇总（{max_chars}字以内），包括游戏类型、开发商、平台、特色等关键信息。直接输出汇总内容，不要加标题或前缀。"
        user = f"以下是关于游戏「{game_name}」的搜索结果，请整理为一段简短的信息汇总：\n\n{raw_text}"

        return await self._call_ai(
            system_prompt=system,
            user_prompt=user,
            temperature=0.3,
            max_tokens=300,
        )

    @staticmethod
    def _parse_retry_after(value) -> float | None:
        """解析 Retry-After：秒数或 HTTP 日期（IMF-fixdate）。"""
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            return max(0.0, float(text))
        except (TypeError, ValueError):
            pass
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if moment is None:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())

    def _retry_wait_seconds(self, exc: Exception, deadline: float) -> float | None:
        """重试前等待：完整遵守 Retry-After，并给下一次调用留出预算。

        服务端要求等待多久就等多久，不再截断成固定上限；如果等待后剩余
        时间不足以完成一次调用，则不重试，直接把错误交给上层。
        """
        remaining = deadline - time.monotonic()
        retry_after = getattr(exc, "retry_after", None)
        wait = 0.0
        if isinstance(retry_after, (int, float)) and retry_after > 0:
            wait = float(retry_after)
        if wait + MIN_ATTEMPT_SECONDS > remaining:
            return None
        return wait

    @staticmethod
    async def _emit_attempt(on_attempt, payload: dict) -> None:
        """通知尝试级统计回调；回调失败不能影响本次生成。"""
        if on_attempt is None:
            return
        try:
            outcome = on_attempt(payload)
            if hasattr(outcome, "__await__"):
                await outcome
        except Exception:
            logger.exception("[小作文生成器] 记录模型尝试统计失败")

    async def _call_ai(self, system_prompt: str, user_prompt: str,
                       temperature: float = 0.8, max_tokens: int = 2048,
                       request_id: str = "", on_attempt=None) -> dict:
        """带一次重试的模型调用。

        只对空正文、可恢复超时、429、临时 5xx 以及明确的输出上限截断
        （length / max_tokens / max_output_tokens）重试一次；鉴权、配置、
        额度、内容过滤、明确拒答与明确失败状态直接抛出。输出上限截断在
        可调预算的手动 API 上按 1.5 倍提高预算重试（不降低初始值，上限
        8192）。重试不改变频率额度，而是复用同一次用户指令；每次尝试都
        通过 on_attempt 记录终止原因、请求预算与恢复动作。
        """
        deadline = time.monotonic() + TOTAL_DEADLINE_SECONDS
        last_error: Exception | None = None
        # 手动 API 三种协议都在请求体里显式发送输出预算，因此“可调预算”
        # 能力确定；截断重试时按 1.5 倍提高预算（不降低初始值，上限 8192）。
        current_max_tokens = max_tokens
        current_user_prompt = user_prompt
        for attempt in range(1, MAX_ATTEMPTS + 1):
            started = time.monotonic()
            try:
                result = await self._call_ai_once(
                    system_prompt, current_user_prompt, temperature,
                    current_max_tokens,
                    deadline=deadline,
                )
            except AIClientError as exc:
                last_error = exc
                retryable = is_retryable_error(exc) and attempt < MAX_ATTEMPTS
                wait = self._retry_wait_seconds(exc, deadline) if retryable else None
                recovery_action = "none"
                next_budget = current_max_tokens
                next_prompt = current_user_prompt
                if can_truncate_recover := (
                    retryable and isinstance(exc, AIClientTruncated)
                ):
                    candidate = raised_output_budget(current_max_tokens)
                    if candidate != current_max_tokens:
                        next_budget = candidate
                        recovery_action = "raise_budget"
                    else:
                        # 预算已到上限/无法再提高：改用同档下限精简重写，
                        # 不把唯一一次机会浪费在完全相同的请求上。
                        next_prompt = current_user_prompt + CONCISE_RECOVERY_SUFFIX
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
                    "budget_capability": "budget_supported",
                    "recovery_action": recovery_action,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "will_retry": wait is not None,
                    "retry_after": getattr(exc, "retry_after", None),
                })
                if not retryable:
                    if isinstance(exc, AIClientTruncated):
                        logger.warning(
                            "[小作文生成器] 输出上限截断已重试仍失败 "
                            "(reach=%s, budget=%s)，建议用户降低一档或检查 "
                            "Provider 输出上限",
                            getattr(exc, "termination_reason", ""),
                            current_max_tokens,
                        )
                    raise
                if wait is None:
                    logger.warning(
                        "[小作文生成器] AI 重试超出总时限，放弃重试: %s",
                        type(exc).__name__,
                    )
                    raise
                logger.warning(
                    "[小作文生成器] AI 调用失败（第 %s/%s 次，%s），%.1fs 后重试",
                    attempt, MAX_ATTEMPTS, type(exc).__name__, wait,
                )
                current_max_tokens = next_budget
                current_user_prompt = next_prompt
                if wait > 0:
                    await asyncio.sleep(wait)
                continue
            result["request_id"] = request_id
            result["attempts"] = attempt
            await self._emit_attempt(on_attempt, {
                "request_id": request_id,
                "attempt": attempt,
                "max_attempts": MAX_ATTEMPTS,
                "status": "success",
                "error_category": "",
                "termination_reason": "",
                "request_budget": current_max_tokens,
                "budget_capability": "budget_supported",
                "recovery_action": (
                    "raise_budget" if current_max_tokens != max_tokens
                    else ("concise_rewrite"
                          if current_user_prompt is not user_prompt else "none")
                ),
                "duration_ms": int((time.monotonic() - started) * 1000),
                "will_retry": False,
                "model": result.get("model", self.model),
                "token_usage": result.get("token_usage"),
                "token_available": bool(result.get("token_available")),
                "finish_reason": result.get("finish_reason", ""),
                "truncated": bool(result.get("truncated")),
            })
            return result
        raise last_error or AIClientError("AI 调用失败")

    async def _call_ai_once(self, system_prompt: str, user_prompt: str,
                       temperature: float = 0.8, max_tokens: int = 2048,
                       deadline: float | None = None) -> dict:
        """
        单次 AI 调用；单次耗时也受总时限约束，不能靠两次长请求拖过总预算。
        """
        deadline = deadline or (time.monotonic() + TOTAL_DEADLINE_SECONDS)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AIClientTimeout(
                "AI 调用超出总时限",
                "❌ AI 生成超时，请稍后重试",
            )
        attempt_timeout = max(0.1, min(float(TIMEOUT_SECONDS), remaining))
        if not self.is_configured:
            msg = "未配置 AI 模型信息（Base URL 或 API Key 为空）"
            logger.error(f"[小作文生成器] {msg}")
            raise AIClientNotConfigured(
                msg,
                "❌ 小作文功能未配置 AI 模型，请在插件配置页面填写 API Base URL 和 API Key",
            )

        client = await self._get_client()
        if self.api_format == API_FORMAT_ANTHROPIC_MESSAGES:
            headers = {
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        else:
            headers = {
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            }
        url, payload = self._build_request(
            system_prompt,
            user_prompt,
            temperature,
            max_tokens,
        )

        logger.info(
            f"[小作文生成器] 调用 AI API: {self.model} "
            f"({self.api_format}) @ {self.base_url}"
        )
        start_time = time.time()

        try:
            resp = await asyncio.wait_for(
                client.post(url, json=payload, headers=headers),
                timeout=attempt_timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            if time.monotonic() >= deadline:
                # 响应在总时限之后才回来：按超时失败处理，不把迟到的正文
                # 当作成功交付。
                raise AIClientTimeout(
                    "AI 调用超出总时限",
                    "❌ AI 生成超时，请稍后重试",
                )

            # 结构化拒答优先于截断判定：明确拒答即使伴随 length /
            # max_output_tokens 也不是“不完整可重试”，不能进入重试。
            if self._has_structured_refusal(data):
                raise AIClientRefusal(
                    "AI 返回结构化拒答（优先于截断判定）",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )

            self._check_response_status(data)
            finish_reason = ""
            truncated = False
            if self.api_format == API_FORMAT_CHAT_COMPLETIONS:
                choices = data.get("choices")
                choice = (
                    choices[0]
                    if isinstance(choices, list) and choices
                    and isinstance(choices[0], dict)
                    else None
                )
                raw_reason = choice.get("finish_reason") if choice else None
                if isinstance(raw_reason, str):
                    candidate = raw_reason.strip().lower()
                    if candidate == "content_filter":
                        raise AIClientAPIError(
                            "AI 响应被内容过滤",
                            "❌ AI 回答因内容安全过滤而中断，请调整输入后重试",
                            status=400,
                        )
                    if candidate in {"tool_calls", "function_call"}:
                        raise AIClientEmptyResponse(
                            "Chat Completions 以工具调用结束，不是最终正文",
                            "❌ AI 服务未返回有效内容，请稍后重试",
                        )
                    if candidate in {"stop", "length"}:
                        finish_reason = candidate
                        truncated = candidate == "length"
            elif self.api_format == API_FORMAT_ANTHROPIC_MESSAGES:
                raw_reason = data.get("stop_reason")
                if isinstance(raw_reason, str):
                    candidate = raw_reason.strip().lower()
                    if candidate == "refusal":
                        raise AIClientRefusal(
                            "Anthropic Messages 明确拒答",
                            "❌ AI 拒绝了本次请求，请调整输入后重试",
                        )
                    if candidate == "tool_use":
                        raise AIClientEmptyResponse(
                            "Anthropic Messages 以工具调用结束，不是最终正文",
                            "❌ AI 服务未返回有效内容，请稍后重试",
                        )
                    if candidate == "pause_turn":
                        # 服务端暂停（如内置工具未完成），暂停前的文本
                        # 不是最终成稿，不能投递，也不按最大输出截断处理。
                        raise AIClientIncomplete(
                            "Anthropic Messages stop_reason=pause_turn",
                            "❌ AI 回答未完成，请稍后重试",
                            termination_reason="pause",
                        )
                    if candidate == "max_tokens":
                        finish_reason = "length"
                        truncated = True
                    elif candidate == "model_context_window_exceeded":
                        # 上下文窗口超限是输入侧问题，不是输出上限截断，
                        # 不能计入“最大输出”类别，也不能靠重试解决。
                        raise AIClientIncomplete(
                            "Anthropic Messages 超出上下文窗口",
                            "❌ AI 输入超出模型上下文窗口，请缩短输入后重试",
                            termination_reason="context_window",
                        )
                    elif candidate in {"end_turn", "stop_sequence"}:
                        finish_reason = "stop"
            if truncated:
                # 已明确达到输出上限：正文不完整，绝不投递；交给上层做
                # 一次统一重试（可调预算的宿主会提高输出预算）。
                raise AIClientTruncated(
                    f"AI 响应达到输出上限（finish_reason={finish_reason or 'length'}）",
                    "❌ AI 回答达到最大输出长度而被截断，请重试或降低字数档位",
                    termination_reason="max_output_tokens",
                )
            try:
                content = self._extract_content(data)
            except ValueError as e:
                logger.error("[小作文生成器] AI 响应没有可用正文: %s", e)
                raise AIClientEmptyResponse(
                    f"AI 响应正文为空: {e}",
                    "❌ AI 服务未返回有效内容，请稍后重试",
                )
            if self._looks_like_refusal(content):
                raise AIClientRefusal(
                    "AI 返回明确拒答文本",
                    "❌ AI 拒绝了本次请求，请调整输入后重试",
                )
            duration_ms = int((time.time() - start_time) * 1000)

            token_usage = self._extract_token_usage(data)
            usage_raw = data.get("usage")
            token_available = isinstance(usage_raw, dict) and bool(usage_raw)

            logger.info(
                f"[小作文生成器] AI 响应成功，长度: {len(content)} 字符，"
                f"耗时: {duration_ms}ms，tokens: {token_usage['total_tokens']}，"
                f"finish_reason: {finish_reason or 'unknown'}"
            )
            return {
                "content": content,
                "model": data.get("model", self.model),
                "api_format": self.api_format,
                "duration_ms": duration_ms,
                "token_usage": token_usage,
                "token_available": token_available,
                "finish_reason": finish_reason,
                "truncated": truncated,
            }

        except (asyncio.TimeoutError, httpx.TimeoutException):
            msg = f"AI 请求超时（单次上限 {attempt_timeout:.0f}s）: {self.model}"
            logger.error(f"[小作文生成器] {msg}")
            raise AIClientTimeout(
                msg,
                "❌ AI 生成超时，请稍后重试",
            )

        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            msg = (
                f"AI API 返回 HTTP {status}: {self.model} "
                f"({self.api_format}) @ {self.base_url}"
            )
            logger.error(f"[小作文生成器] {msg}")
            # 只读取结构化错误码白名单，不回显上游错误文本。
            error_code = ""
            try:
                payload = e.response.json()
            except Exception:
                payload = None
            if isinstance(payload, dict):
                candidates = []
                error_body = payload.get("error")
                if isinstance(error_body, dict):
                    candidates.extend([error_body.get("code"), error_body.get("type")])
                candidates.extend([payload.get("code"), payload.get("type")])
                for raw in candidates:
                    if not isinstance(raw, str):
                        continue
                    candidate = raw.strip().lower()
                    if candidate in QUOTA_ERROR_CODES:
                        error_code = candidate
                        break
            detail = ""
            if error_code:
                detail = "额度已用尽，请检查账户余额或配额"
            elif status == 401:
                detail = "API Key 无效，请检查配置"
            elif status == 403:
                detail = "API 访问被拒绝，请检查 API Key 权限"
            elif status == 429:
                detail = "API 请求频率超限，请稍后重试"
            elif status >= 500:
                detail = "AI 服务端异常，请稍后重试"
            else:
                detail = f"HTTP {status} 错误"
            error = AIClientAPIError(
                msg,
                f"❌ AI 调用失败：{detail}",
                status=status,
                error_code=error_code,
            )
            raw_retry_after = e.response.headers.get("Retry-After")
            if raw_retry_after is not None:
                error.retry_after = self._parse_retry_after(raw_retry_after)
            raise error

        except AIClientError:
            raise

        except httpx.RequestError as e:
            msg = (
                f"AI 连接失败: {type(e).__name__} "
                f"{self.model} @ {self.base_url}"
            )
            logger.error("[小作文生成器] %s", msg)
            raise AIClientAPIError(
                msg,
                "❌ 无法连接模型服务，请检查 Base URL、网络或服务状态",
                status=None,
            )

        except Exception as e:
            # 不拼接异常原文：响应体解析等异常可能携带上游数据。
            msg = f"AI 调用异常: {type(e).__name__}"
            logger.error(f"[小作文生成器] {msg}")
            raise AIClientError(
                msg,
                "❌ AI 生成失败，请稍后重试",
            )

    async def test_connection(self) -> dict:
        """
        测试 API 连接是否正常

        Returns:
            {"success": bool, "message": str, "model": str}
        """
        if not self.is_configured:
            return {
                "success": False,
                "message": "未配置 API Key 或 Base URL",
                "model": self.model,
            }

        try:
            result = await self._call_ai(
                system_prompt="你是一个连接测试助手。",
                user_prompt="请回复'连接正常'四个字",
                temperature=0,
                max_tokens=20,
            )

            return {
                "success": True,
                "message": (
                    f"模型服务正常，当前模型：{self.model}，"
                    f"API 格式：{self.api_format}"
                ),
                "model": self.model,
                "token_usage": result.get("token_usage"),
                "token_available": bool(result.get("token_available")),
            }
        except AIClientError as e:
            return {
                "success": False,
                "message": e.user_message.removeprefix("❌ "),
                "model": self.model,
            }

    async def close(self):
        """关闭 HTTP 客户端"""
        if self._client and not self._client.is_closed:
            await self._client.aclose()
