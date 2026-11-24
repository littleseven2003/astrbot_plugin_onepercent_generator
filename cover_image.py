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
            resp = await client.get(url)
            status = getattr(resp, "status_code", 0)
            if status in (301, 302, 303, 307, 308):
                location = resp.headers.get("location", "")
                url = str(httpx.URL(url).join(location))
                continue
            if status != 200:
                return None
            content_type = str(resp.headers.get("content-type", "")).lower()
            if not content_type.startswith("image/"):
                return None
            length = resp.headers.get("content-length")
            if length:
                try:
                    if int(length) > MAX_BYTES:
                        return None
                except (TypeError, ValueError):
                    pass
            data = resp.content
            if not data or len(data) > MAX_BYTES:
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
