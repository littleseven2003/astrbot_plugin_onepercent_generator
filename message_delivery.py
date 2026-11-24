"""生成结果的投递：QQ 合并转发四节点，其他平台或接口异常时降级。

节点顺序固定：标题、配图、完整帖文、生成信息。QQ 用 OneBot 的合并
转发（`event.send(MessageChain([Nodes(...)]))`）；非 QQ、适配器拒绝
合并转发或图片缺失时按普通消息返回，正文按平台长度拆段，避免重复
投递全文。
"""

import logging

logger = logging.getLogger("astrbot")

FORWARD_PLATFORMS = {"aiocqhttp"}
MESSAGE_CHUNK_LIMIT = 1800
MISSING_IMAGE_TEXT = "配图暂不可用"
FORWARD_SENDER_NAME = "小作文生成器"
# 明确表示适配器不支持合并转发的错误关键字；命中才安全降级。
UNSUPPORTED_MARKERS = (
    "not supported",
    "unsupported",
    "不支持",
    "unknown action",
    "api not found",
    "retcode=100",
    "retcode=1400",
)


def split_title_and_post(final_message: str) -> tuple[str, str]:
    """把成品拆成标题行与其余帖文（标题单独作为节点 1）。"""
    text = str(final_message or "")
    first_line, sep, rest = text.partition("\n")
    if first_line.startswith("【我的百分之一】"):
        return first_line.strip(), rest.lstrip("\n") if sep else ""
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
) -> object:
    """组装四节点合并转发：标题、配图、帖文、生成信息。"""
    Image, Node, Nodes, Plain = _components()
    content_image = (
        Image.fromBytes(image_bytes)
        if image_bytes
        else Plain(text=MISSING_IMAGE_TEXT)
    )
    nodes = [
        Node(content=[Plain(text=title)], name=sender_name, uin=sender_id),
        Node(content=[content_image], name=sender_name, uin=sender_id),
        Node(content=[Plain(text=post_text)], name=sender_name, uin=sender_id),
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


def is_unsupported_error(exc: Exception) -> bool:
    """适配器明确拒绝合并转发时返回 True，可安全降级为普通消息。"""
    text = str(exc or "").lower()
    return any(marker.lower() in text for marker in UNSUPPORTED_MARKERS)


async def send_forward(event, nodes) -> None:
    """发送合并转发；由 OneBot 适配器按群聊/私聊选择接口。"""
    from astrbot.core.message.message_event_result import MessageChain

    await event.send(MessageChain([nodes]))


def split_message(text: str, limit: int = MESSAGE_CHUNK_LIMIT) -> list[str]:
    """按段落与长度拆消息，保留可复制正文。"""
    text = str(text or "")
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = line if not current else current + "\n" + line
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        current = line
    if current:
        chunks.append(current)
    return chunks


def fallback_segments(
    title: str, post_text: str, image_bytes: bytes | None, info_text: str
) -> list:
    """普通消息降级：完整模板、有图附图、末尾生成信息。"""
    full_text = f"{title}\n{post_text}" if title else post_text
    segments: list = [("text", chunk) for chunk in split_message(full_text)]
    if image_bytes:
        segments.append(("image", image_bytes))
    if info_text:
        segments.append(("text", info_text))
    return segments
