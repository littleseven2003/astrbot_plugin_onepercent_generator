"""按游戏名解析并下载官方封面。

只允许白名单内的官方 HTTPS 来源；限制跳转次数、响应大小、真实图像格式
与整体耗时。预设游戏直接使用已核对的固定封面；没有固定图或下载失败时，
按最终选定的游戏名查询 Steam 官方 Store Search，只采用「明确同名且经
appdetails 确认为本体 game」的条目，再从 Steam 官方 CDN 下载。固定封面、
Steam 搜索、候选下载与跳转共用同一个 12s 全程时限。任一步失败或超时都
返回 None，由投递层显示「配图暂不可用」，不影响正文发送。
"""

import asyncio
import io
import logging
import time
from urllib.parse import urlparse

import httpx

try:  # AstrBot 自身依赖 Pillow；缺失时按“无法确认图像”处理，宁缺勿错。
    from PIL import Image as _PILImage
except Exception:  # pragma: no cover - 无 Pillow 环境
    _PILImage = None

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

# Steam 官方接口：只查询游戏名，不发送经历、身份或正文，也不需要额外 key。
# Store Search 的 type 只是条目类别，本体/DLC 需再用 appdetails 的 data.type
# 确认；同名歧义直接跳过，绝不误配。
STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_CDN_TEMPLATE = (
    "https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg"
)
STEAM_SEARCH_MAX_ITEMS = 20
# 固定封面、搜索、候选下载/跳转共用同一全程时限。
SEARCH_TOTAL_DEADLINE_SECONDS = 12.0

# 真实图像魔数：先做廉价签名预筛；最终以 Pillow 解码为准。
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)
# 解码前先限制像素数，避免只签名合法但超大/炸弹图占用内存。
MAX_IMAGE_PIXELS = 25_000_000


def normalize_game_name(name: str) -> str:
    """归一游戏名：去掉书名号、空白，统一冒号。"""
    text = str(name or "").strip()
    text = text.strip("《》【】\"'“”")
    text = text.replace(" ", "").replace("\u3000", "")
    # 全角/半角冒号在游戏名里常被省略，查询时一并去掉。
    text = text.replace("：", "").replace(":", "")
    return text


def _match_key(name: str) -> str:
    """同名比较用的键：在归一基础上忽略大小写。"""
    return normalize_game_name(name).casefold()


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


def _has_image_signature(data: bytes) -> bool:
    """廉价签名预筛（不能证明可解码）。"""
    if not data:
        return False
    for signature, _name in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    return False


def _is_decodable_image(data: bytes) -> bool:
    """确认正文字节能被 Pillow 真正解码为图像，且像素数有界。

    签名合法但只填零、截断或损坏的字节会被拒绝；无 Pillow 时按无法确认
    图像处理（宁缺勿错，返回 False）。
    """
    if not _has_image_signature(data):
        return False
    if _PILImage is None:
        logger.warning("[小作文生成器] 缺少 Pillow，无法确认图像可解码，按缺图处理")
        return False
    try:
        with _PILImage.open(io.BytesIO(data)) as image:
            width, height = image.size
            if width <= 0 or height <= 0:
                return False
            if width * height > MAX_IMAGE_PIXELS:
                return False
            image.verify()
        # verify() 后对象不可复用；再完整解码一次确认真实可用。
        with _PILImage.open(io.BytesIO(data)) as image:
            image.load()
        return True
    except Exception:
        return False


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _steam_search_request_url(game_name: str) -> str:
    from urllib.parse import urlencode

    query = urlencode({
        "term": str(game_name or "").strip(),
        "l": "schinese",
        "cc": "CN",
    })
    return f"{STEAM_SEARCH_URL}?{query}"


def _steam_appdetails_url(appid: int) -> str:
    from urllib.parse import urlencode

    query = urlencode({"appids": str(appid), "l": "schinese"})
    return f"{STEAM_APPDETAILS_URL}?{query}"


def _steam_appid_of(item) -> int | None:
    """从搜索结果取 appid；只接受整数或纯数字字符串。"""
    if not isinstance(item, dict):
        return None
    raw = item.get("id")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
        return value if value > 0 else None
    return None


async def _json_or_none(resp):
    try:
        return resp.json()
    except Exception:
        return None


async def _is_base_game(client, appid: int, deadline: float) -> bool:
    """用官方 appdetails 确认该 appid 是本体 game（非 DLC/demo 等）。"""
    if _remaining(deadline) <= 0:
        return False
    try:
        resp = await client.get(_steam_appdetails_url(appid))
    except Exception:
        return False
    if getattr(resp, "status_code", 0) != 200 or _remaining(deadline) <= 0:
        return False
    payload = await _json_or_none(resp)
    if not isinstance(payload, dict):
        return False
    entry = payload.get(str(appid)) or payload.get(appid)
    if not isinstance(entry, dict) or not entry.get("success"):
        return False
    data = entry.get("data")
    if not isinstance(data, dict):
        return False
    return str(data.get("type") or "").strip().lower() == "game"


async def _search_steam_cover(game_name: str, client, deadline: float) -> str | None:
    """查询 Steam Store Search + appdetails，返回同名本体官方 CDN 地址。"""
    key = _match_key(game_name)
    if not key or _remaining(deadline) <= 0:
        return None
    try:
        resp = await client.get(_steam_search_request_url(game_name))
        if getattr(resp, "status_code", 0) != 200 or _remaining(deadline) <= 0:
            return None
        payload = await _json_or_none(resp)
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return None
        candidates = []
        seen = set()
        for item in items[:STEAM_SEARCH_MAX_ITEMS]:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").strip().lower() != "app":
                continue
            name = item.get("name")
            if not isinstance(name, str) or _match_key(name) != key:
                continue
            appid = _steam_appid_of(item)
            if appid is None or appid in seen:
                continue
            seen.add(appid)
            candidates.append(appid)
        if len(candidates) != 1:
            # 没有同名本体，或存在同名歧义（无法区分本体与同名 DLC）时跳过。
            return None
        appid = candidates[0]
        if not await _is_base_game(client, appid, deadline):
            return None
        url = STEAM_CDN_TEMPLATE.format(appid=appid)
        return url if _is_allowed_url(url) else None
    except Exception as exc:  # 搜索失败一律按缺图处理
        logger.warning(
            "[小作文生成器] Steam 配图搜索失败: %s", type(exc).__name__
        )
        return None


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


async def _download_url(client, url: str, deadline: float) -> bytes | None:
    """按跳转与大小/类型/真实图像限制下载一个白名单地址；失败返回 None。"""
    for _ in range(MAX_REDIRECTS + 1):
        if _remaining(deadline) <= 0:
            logger.warning("[小作文生成器] 配图下载超出全程时限，放弃")
            return None
        if not _is_allowed_url(url):
            logger.warning("[小作文生成器] 封面地址不在白名单: %s", url)
            return None
        status, headers, data, too_large = await _fetch_once(client, url)
        if _remaining(deadline) <= 0:
            logger.warning("[小作文生成器] 配图下载超出全程时限，放弃")
            return None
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
        if not _is_decodable_image(data):
            # Content-Type/签名声称是图片但正文无法真正解码：拒绝，
            # 避免把损坏或伪装的字节塞进第二节点。
            logger.warning("[小作文生成器] 封面正文不是可解码图像，已拒绝")
            return None
        return data
    return None


async def download_cover(game_name: str, client=None) -> bytes | None:
    """下载封面；预设缺失或下载失败时回退 Steam 官方同名本体封面。

    固定封面、Steam 搜索、appdetails、候选下载与跳转共用同一 12s 全程
    硬时限：用 `asyncio.wait_for` 包住整条查询链，超时会取消进行中的请求
    与流式读取（不是等返回后再标废）。任一步失败或超时返回 None，由投递
    层显示「配图暂不可用」。
    """
    deadline = time.monotonic() + SEARCH_TOTAL_DEADLINE_SECONDS
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(
            timeout=SEARCH_TOTAL_DEADLINE_SECONDS, follow_redirects=False
        )

    async def _query() -> bytes | None:
        preset = cover_url_for(game_name)
        if preset:
            if not _is_allowed_url(preset):
                # 固定封面地址被改动为白名单外：属于配置问题，不再外呼。
                logger.warning("[小作文生成器] 封面地址不在白名单: %s", preset)
                return None
            try:
                data = await _download_url(client, preset, deadline)
            except Exception as exc:
                logger.warning(
                    "[小作文生成器] 封面下载失败: %s", type(exc).__name__
                )
                data = None
            if data is not None:
                return data
        # 没有固定图或固定图下载失败：按最终游戏名查 Steam 官方同名本体。
        steam_url = await _search_steam_cover(game_name, client, deadline)
        if steam_url and _is_allowed_url(steam_url):
            try:
                return await _download_url(client, steam_url, deadline)
            except Exception as exc:
                logger.warning(
                    "[小作文生成器] Steam 封面下载失败: %s",
                    type(exc).__name__,
                )
                return None
        return None

    try:
        return await asyncio.wait_for(
            _query(), timeout=SEARCH_TOTAL_DEADLINE_SECONDS
        )
    except (asyncio.TimeoutError, TimeoutError):
        # 等待硬上限：取消进行中的请求/流式读取，按缺图返回。
        logger.warning("[小作文生成器] 配图查询超出全程时限，已取消")
        return None
    finally:
        if owns_client:
            await client.aclose()
