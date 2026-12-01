"""生成结果的投递：QQ 合并转发四节点，其他平台或接口异常时降级。

节点顺序固定：标题、配图、完整帖文、生成信息。QQ 用 OneBot 的合并
转发（`event.send(MessageChain([Nodes(...)]))`）；非 QQ、适配器拒绝
合并转发或图片缺失时按普通消息返回，正文按平台长度拆段，避免重复
投递全文。
"""

import logging
import re

logger = logging.getLogger("astrbot")

FORWARD_PLATFORMS = {"aiocqhttp"}
MESSAGE_CHUNK_LIMIT = 1800
MISSING_IMAGE_TEXT = "配图暂不可用"
FORWARD_SENDER_NAME = "小作文生成器"
# 只有协议端明确表示“合并转发接口不存在/不支持”时才降级；泛化的
# “暂不支持查询”或网络错误不能触发补发，避免重复投递。
UNSUPPORTED_MARKERS = (
    "not supported",
    "unsupported",
    "不支持",
    "不存在",
    "未找到",
    "unknown action",
    "api not found",
    "action not found",
    "接口不存在",
    "接口未找到",
    "接口不支持",
    "动作不存在",
)
FORWARD_MARKERS = (
    "合并转发",
    "转发",
    "forward",
    "send_group_forward_msg",
    "send_private_forward_msg",
)
_UNSUPPORTED_INTERFACE_RE = re.compile(
    r"(?:接口|api|action)[ \t]*(?:不存在|未找到|不支持|"
    r"not\s+found|not\s+supported|unsupported)",
    re.IGNORECASE,
)
# OneBot 常见“接口不存在/参数不受支持”的返回码（NapCat、go-cqhttp）。
UNSUPPORTED_RETCODES = frozenset({100, 1400, 1404})
# 协议端明确表示“发送状态未知/无法查询”时，结果不确定，任何情况下都
# 不能补发全文；这个判断优先于“不支持查询”里的“不支持”字样。真实
# 适配器的文案可能用全角冒号分隔（「发送状态：未知」），也会把“不支持”
# 放在“查询接口”之后。
UNKNOWN_DELIVERY_RE = re.compile(
    r"(?:发送|投递|转发|合并转发)?(?:的)?(?:状态|结果)\s*[:：]?\s*"
    r"(?:未知|不明|不确定|无法确认|不能确认)"
    r"|(?:暂|尚|还)?不支持查询|无法查询|查询不到|查询失败"
    r"|查询接口不支持|查询功能不支持|不支持查询接口"
)


def split_title_and_post(final_message: str) -> tuple[str, str]:
    """把成品拆成标题行与其余帖文（标题单独作为节点 1）。

    其余帖文保留标题后的原始换行，普通消息降级时可以逐字拼回完整模板；
    合并转发节点 3 会在组装时去掉开头空行。
    """
    text = str(final_message or "")
    first_line, sep, rest = text.partition("\n")
    if first_line.startswith("【我的百分之一】"):
        return first_line.strip(), rest if sep else ""
    return "", text


def _components():
    """延迟导入 AstrBot 消息组件，便于无宿主环境下的单元测试。"""
    from astrbot.core.message.components import Image, Node, Nodes, Plain

    return Image, Node, Nodes, Plain


def build_forward_nodes(
    title: str,
    image_bytes: bytes | None,
    post_text: str,
    info_text: str = "",
    sender_name: str = "",
    sender_id: str = "",
    image_credit: str = "",
) -> object:
    """组装四节点合并转发：标题、配图（可带署名）、帖文、生成信息。"""
    Image, Node, Nodes, Plain = _components()
    if image_bytes:
        content_image = [Image.fromBytes(image_bytes)]
        # 许可图必须把许可与来源放在同一个图片节点内。
        if image_credit:
            content_image.append(Plain(text=image_credit))
    else:
        content_image = [Plain(text=MISSING_IMAGE_TEXT)]
    nodes = [
        Node(content=[Plain(text=title)], name=sender_name, uin=sender_id),
        Node(content=content_image, name=sender_name, uin=sender_id),
        Node(
            content=[Plain(text=str(post_text or "").lstrip("\n"))],
            name=sender_name,
            uin=sender_id,
        ),
    ]
    if info_text:
        nodes.append(
            Node(content=[Plain(text=info_text)], name=sender_name, uin=sender_id)
        )
    return Nodes(nodes=nodes)


def supports_forward(event) -> bool:
    """是否走合并转发：当前只对 OneBot（aiocqhttp）启用。"""
    try:
        platform = event.get_platform_name()
    except Exception:
        return False
    return str(platform or "").lower() in FORWARD_PLATFORMS


def _retcode_of(exc: Exception):
    try:
        return int(getattr(exc, "retcode"))
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


def _action_message(exc: Exception) -> str:
    """收集协议端所有结构化说明，不因 msg=failed 掩盖 wording。"""
    result = getattr(exc, "result", None)
    parts: list[str] = []
    if isinstance(result, dict):
        for key in ("msg", "message", "wording", "error"):
            value = result.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
        data = result.get("data")
        if isinstance(data, dict):
            for key in ("msg", "message", "wording"):
                value = data.get(key)
                if isinstance(value, str) and value:
                    parts.append(value)
    return " ".join(parts)


def is_unsupported_error(exc: Exception) -> bool:
    """适配器是否明确拒绝合并转发；只有明确拒绝才允许降级补发全文。

    按异常类型分流：
    - ApiNotAvailable：接口不可用，可降级；
    - HttpFailed 404/405/501：接口不存在，可降级；
    - ActionFailed：只有 retcode 或协议消息明确表示“不支持/接口不存在”
      才降级；其他 ActionFailed（例如限流、权限）结果不明，不补发；
    - NetworkError 及其他异常：投递结果不明，绝不补发全文。
    """
    name = type(exc).__name__
    if name == "ApiNotAvailable":
        return True
    if name == "HttpFailed":
        return getattr(exc, "status_code", 0) in {404, 405, 501}
    if name != "ActionFailed":
        return False
    message = _action_message(exc)
    # 投递结果明确未知时必须先排除：即使同时出现“不支持查询”之类的
    # 字样，也不能当接口被拒而补发全文。
    if UNKNOWN_DELIVERY_RE.search(message):
        return False
    if _retcode_of(exc) in UNSUPPORTED_RETCODES:
        return True
    lowered = message.lower()
    # 明确指向接口/动作不存在或不支持。
    if _UNSUPPORTED_INTERFACE_RE.search(lowered):
        return True
    # 必须同时提到“合并转发/转发”和不支持类词，单独的“暂不支持查询”
    # 不能当作转发接口被拒。
    has_forward = any(marker in lowered for marker in FORWARD_MARKERS)
    has_unsupported = any(
        marker.lower() in lowered for marker in UNSUPPORTED_MARKERS
    )
    return has_forward and has_unsupported


async def send_forward(event, nodes) -> None:
    """发送合并转发；由 OneBot 适配器按群聊/私聊选择接口。"""
    from astrbot.core.message.message_event_result import MessageChain

    await event.send(MessageChain([nodes]))


def split_message(text: str, limit: int = MESSAGE_CHUNK_LIMIT) -> list[str]:
    """按段落与长度拆消息，所有分段按顺序拼接后与原文逐字一致。"""
    text = str(text or "")
    if not text:
        return []
    limit = max(1, int(limit))
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            # 优先在换行处断开，但断点之后的换行必须留在下一段，
            # 保证 "".join(chunks) == text。
            newline = text.rfind("\n", start, end)
            if newline >= start:
                end = newline + 1
        chunks.append(text[start:end])
        start = end
    # 宿主会丢弃纯空白分段：把超长空白段压成一个换行分隔，既不让
    # 分段超长，也不产生只有空白的消息或把相邻段落粘在一起。
    merged: list[str] = []
    for chunk in chunks:
        if not chunk.strip():
            if merged and not merged[-1].endswith("\n"):
                merged[-1] += "\n"
            continue
        merged.append(chunk)
    # 压缩空白可能让换行追加到恰好满额的一段：再做一次硬切，保证
    # 每段不超过 limit，并丢掉硬切产生的纯空白段。
    bounded: list[str] = []
    for chunk in merged:
        while len(chunk) > limit:
            bounded.append(chunk[:limit])
            chunk = chunk[limit:]
        if chunk.strip():
            bounded.append(chunk)
    return bounded


def fallback_segments(
    title: str, post_text: str, image_bytes: bytes | None, info_text: str,
    image_credit: str = "",
) -> list:
    """普通消息降级：完整模板、有图附图与署名、末尾生成信息。"""
    # post_text 保留标题后的原始换行，直接拼接即可逐字还原完整帖文。
    full_text = f"{title}\n{post_text}" if title else post_text
    segments: list = [("text", chunk) for chunk in split_message(full_text)]
    if image_bytes:
        segments.append(("image", image_bytes))
        if image_credit:
            segments.append(("text", image_credit))
    if info_text:
        segments.append(("text", info_text))
    return segments
