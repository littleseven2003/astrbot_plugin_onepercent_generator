"""按游戏名解析并下载官方封面。

只允许白名单内的官方 HTTPS 来源；限制跳转次数、响应大小与耗时。
下载失败、来源未收录或格式不符时返回 None，由投递层显示
「配图暂不可用」，不影响正文发送。
"""

import logging
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("astrbot")

# 先覆盖默认预设游戏；只收录已核对的官方 HTTPS 来源。
COVER_URLS = {
    "原神": "https://upload-static.hoyoverse.com/hk4e/upload/fb/common.jpg",
    "星露谷物语": (
        "https://cdn.cloudflare.steamstatic.com/steam/apps/413150/header.jpg"
    ),
    "艾尔登法环": (
        "https://cdn.cloudflare.steamstatic.com/steam/apps/1245620/header.jpg"
    ),
    "塞尔达传说：王国之泪": (
        "https://assets.nintendo.com/image/upload/c_fill,w_1200/q_auto/f_auto/"
        "dpr_2.0/store/software/switch/70010000063714/"
        "fb30eab428df3fc993b41c76e20f72e4d76d49734d17d31996b5ab61c414b117"
    ),
    "博德之门3": (
        "https://cdn.cloudflare.steamstatic.com/steam/apps/1086940/header.jpg"
    ),
}

ALLOWED_HOSTS = {
    "upload-static.hoyoverse.com",
    "cdn.cloudflare.steamstatic.com",
    "assets.nintendo.com",
}
MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 2


def normalize_game_name(name: str) -> str:
    """归一游戏名：去掉书名号、空白，统一冒号。"""
    text = str(name or "").strip()
    text = text.strip("《》【】\"'“”")
    text = text.replace(" ", "").replace("\u3000", "")
    # 全角/半角冒号在游戏名里常被省略，查询时一并去掉。
    text = text.replace("：", "").replace(":", "")
    return text


def cover_url_for(game_name: str) -> str | None:
    """返回已收录的官方封面地址；未收录返回 None。"""
    normalized = normalize_game_name(game_name)
    for key, url in COVER_URLS.items():
        if normalize_game_name(key) == normalized:
            return url
    return None


def _is_allowed_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname in ALLOWED_HOSTS


async def _read_limited_body(response, max_bytes: int):
    """边读边计数；超过上限立即停止，不把整包读进内存。

    返回 (data, too_large)。兼容实现了 aiter_bytes 的流式响应与只有
    content 的简单替身。
    """
    aiter = getattr(response, "aiter_bytes", None)
    if callable(aiter):
        data = bytearray()
        async for chunk in aiter():
            data.extend(chunk)
            if len(data) > max_bytes:
                return None, True
        return bytes(data), False
    data = getattr(response, "content", b"") or b""
    if len(data) > max_bytes:
        return None, True
    return bytes(data), False


def _declared_too_large(headers) -> bool:
    """Content-Length 已声明超限时直接拒绝，不开始读正文。"""
    length = headers.get("content-length") if headers else None
    if not length:
        return False
    try:
        return int(length) > MAX_BYTES
    except (TypeError, ValueError):
        return False


async def _fetch_once(client, url: str):
    """请求一次，返回 (status, headers, data, too_large)。"""
    stream = getattr(client, "stream", None)
    if callable(stream):
        async with stream("GET", url) as response:
            status = getattr(response, "status_code", 0)
            headers = getattr(response, "headers", {}) or {}
            if status != 200:
                return status, headers, b"", False
            if _declared_too_large(headers):
                return status, headers, b"", True
            data, too_large = await _read_limited_body(response, MAX_BYTES)
            return status, headers, data or b"", too_large
    response = await client.get(url)
    status = getattr(response, "status_code", 0)
    headers = getattr(response, "headers", {}) or {}
    if status != 200:
        return status, headers, b"", False
    if _declared_too_large(headers):
        return status, headers, b"", True
    data, too_large = await _read_limited_body(response, MAX_BYTES)
    return status, headers, data or b"", too_large


async def download_cover(game_name: str, client=None) -> bytes | None:
    """下载封面；任何限制不满足或失败都返回 None。"""
    url = cover_url_for(game_name)
    if not url or not _is_allowed_url(url):
        return None
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if not _is_allowed_url(url):
                logger.warning("[小作文生成器] 封面地址不在白名单: %s", url)
                return None
            status, headers, data, too_large = await _fetch_once(client, url)
            if status in (301, 302, 303, 307, 308):
                location = headers.get("location", "")
                url = str(httpx.URL(url).join(location))
                continue
            if status != 200:
                return None
            content_type = str(headers.get("content-type", "")).lower()
            if not content_type.startswith("image/"):
                return None
            length = headers.get("content-length")
            if length:
                try:
                    if int(length) > MAX_BYTES:
                        return None
                except (TypeError, ValueError):
                    pass
            if too_large:
                logger.warning("[小作文生成器] 封面超过大小上限，已中止下载")
                return None
            if not data:
                return None
            return data
        return None
    except Exception as exc:  # 下载失败一律按缺图处理
        logger.warning(
            "[小作文生成器] 封面下载失败: %s", type(exc).__name__
        )
        return None
    finally:
        if owns_client:
            await client.aclose()
