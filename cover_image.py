"""按游戏名解析并下载官方/许可封面。

来源顺序：
1. 预设游戏：已核对的固定官方封面；
2. Steam 官方：Store Search（中文/英文）→ appdetails 确认同名本体 game →
   优先使用 appdetails 返回的 header_image，旧 `steam/apps/<id>/header.jpg`
   作为有界回退；
3. Wikidata 精确 video game 实体 P18 → Wikimedia Commons 文件许可证校验，
   许可与来源信息随图片同一节点提供必要署名。

所有来源共用 12s 可取消全程时限、5 MiB 流式上限、真实解码/像素限制、
HTTPS 白名单与越权跳转拒绝。任一步失败都返回 None，由投递层显示
「配图暂不可用」，不影响正文。TapTap、小黑盒等论坛来源本轮不接入：
站外自动取图接口/权利方授权尚未核实，不抓用户帖子、登录页、私有接口，
也不绕反爬。
"""

import asyncio
import html
import io
import logging
import re
import time
from urllib.parse import quote, urlencode, urlparse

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

# Steam 官方图片 CDN（按实际公开响应有限扩充）：旧 `steam/apps` 与现代
# `store_item_assets/steam/apps` 路径都可能出现在 header_image 中。
STEAM_IMAGE_HOSTS = {
    "cdn.cloudflare.steamstatic.com",
    "shared.fastly.steamstatic.com",
    "shared.akamai.steamstatic.com",
    "cdn.akamai.steamstatic.com",
    "steamcdn-a.akamaihd.net",
}
COMMONS_IMAGE_HOST = "upload.wikimedia.org"

ALLOWED_HOSTS = {
    "upload-static.hoyoverse.com",
    "cdn.cloudflare.steamstatic.com",
    "assets.nintendo.com",
    COMMONS_IMAGE_HOST,
} | STEAM_IMAGE_HOSTS

# Wikimedia API 要求可识别的 User-Agent，否则返回 403/429。
USER_AGENT = (
    "astrbot_plugin_onepercent_generator/0.5.2 (AstrBot plugin; "
    "+https://github.com/[secret:ASTRBOT_SERVER_USER]/astrbot_plugin_onepercent_generator)"
)

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_SECONDS = 10.0
MAX_REDIRECTS = 2

STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
STEAM_APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAM_CDN_TEMPLATE = (
    "https://cdn.cloudflare.steamstatic.com/steam/apps/{appid}/header.jpg"
)
STEAM_SEARCH_MAX_ITEMS = 20

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
WIKIDATA_VIDEO_GAME_QID = "Q7889"
WIKIDATA_MAX_ENTITIES = 10
# 固定封面、Steam 搜索/appdetails/下载、Wikidata/Commons 共用同一全程时限。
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

# Commons 明确不可再分发的许可表述（防御性拒绝；Commons 本身应为自由许可）。
_NON_FREE_MARKERS = ("non-free", "nonfree", "fair use", "fair-use", "all rights reserved")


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
    """返回已收录的官方固定封面地址；未收录返回 None。"""
    normalized = normalize_game_name(game_name)
    for key, url in COVER_URLS.items():
        if normalize_game_name(key) == normalized:
            return url
    return None


def _is_allowed_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname in ALLOWED_HOSTS


def _is_steam_cover_url(url: str, appid: int) -> bool:
    """Steam 图片必须来自官方图片 CDN 且路径指向该 appid。"""
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in STEAM_IMAGE_HOSTS:
        return False
    return f"/steam/apps/{appid}/" in parsed.path


def _is_commons_image_url(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname == COMMONS_IMAGE_HOST
        and "/wikipedia/commons/" in parsed.path
    )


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
    """确认正文字节能被 Pillow 真正解码为图像，且像素数有界。"""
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


def _steam_search_request_url(game_name: str, language: str) -> str:
    query = urlencode({
        "term": str(game_name or "").strip(),
        "l": language,
        "cc": "CN",
    })
    return f"{STEAM_SEARCH_URL}?{query}"


def _steam_appdetails_url(appid: int) -> str:
    query = urlencode({"appids": str(appid), "l": "schinese"})
    return f"{STEAM_APPDETAILS_URL}?{query}"


def _wikidata_search_url(game_name: str, language: str) -> str:
    query = urlencode({
        "action": "wbsearchentities",
        "search": str(game_name or "").strip(),
        "language": language,
        "uselang": language,
        "type": "item",
        "limit": WIKIDATA_MAX_ENTITIES,
        "format": "json",
    })
    return f"{WIKIDATA_API}?{query}"


def _wikidata_entities_url(ids) -> str:
    query = urlencode({
        "action": "wbgetentities",
        "ids": "|".join(ids),
        "props": "labels|aliases|claims",
        "languages": "zh|en",
        "format": "json",
    })
    return f"{WIKIDATA_API}?{query}"


def _commons_imageinfo_url(filename: str) -> str:
    title = filename if filename.lower().startswith("file:") else f"File:{filename}"
    query = urlencode({
        "action": "query",
        "titles": title,
        "prop": "imageinfo",
        "iiprop": "url|extmetadata",
        "format": "json",
    })
    return f"{COMMONS_API}?{query}"


def _strip_html(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:160]


MAX_CREDIT_CHARS = 300


def _canonical_license(text: str):
    """把明确可复用的许可归一为 (名称, 许可链接, 是否需署名)。"""
    lowered = str(text or "").strip().lower()
    if not lowered or any(m in lowered for m in _NON_FREE_MARKERS):
        return None
    if "cc0" in lowered or "cc-0" in lowered or "cc zero" in lowered:
        return {
            "name": "CC0 1.0",
            "url": "https://creativecommons.org/publicdomain/zero/1.0/",
            "attribution": False,
        }
    if "public domain" in lowered or lowered in {"pd", "pd-us", "publicdomain"}:
        return {
            "name": "Public Domain",
            "url": "https://creativecommons.org/publicdomain/mark/1.0/",
            "attribution": False,
        }
    match = re.search(r"cc[\s-]*by([\s-]*sa)?[\s-]*(\d+\.\d+)", lowered)
    if not match:
        return None
    share_alike = bool(match.group(1))
    version = match.group(2)
    if share_alike:
        return {
            "name": f"CC BY-SA {version}",
            "url": f"https://creativecommons.org/licenses/by-sa/{version}/",
            "attribution": True,
        }
    return {
        "name": f"CC BY {version}",
        "url": f"https://creativecommons.org/licenses/by/{version}/",
        "attribution": True,
    }


def _commons_license(metadata: dict):
    """只接受明确可复用的许可；返回 {name,url,attribution} 或 None。"""
    if not isinstance(metadata, dict):
        return None

    def value(key: str) -> str:
        entry = metadata.get(key)
        if isinstance(entry, dict):
            return _strip_html(entry.get("value", ""))
        return ""

    short = value("LicenseShortName")
    full = value("License")
    usage = value("UsageTerms")
    license_info = _canonical_license(short or full or usage)
    if not license_info:
        return None
    if any(marker in " ".join([short, full, usage]).lower()
           for marker in _NON_FREE_MARKERS):
        return None
    attribution_flag = value("AttributionRequired").strip().lower()
    if attribution_flag in {"true", "1", "yes"}:
        license_info["attribution"] = True
    return license_info


def _commons_source_page(title: str, description_url) -> str:
    if (
        isinstance(description_url, str)
        and description_url.startswith("https://commons.wikimedia.org/wiki/File:")
    ):
        return description_url
    safe = quote(title.replace(" ", "_"), safe="()_,.-")
    return f"https://commons.wikimedia.org/wiki/File:{safe}"


def _format_credit(title: str, license_name: str, license_url: str,
                   artist: str, source_page: str) -> str:
    """署名同时带作者、许可链接与 Commons 文件说明页；不截断链接。"""
    suffix = f"｜{license_name}｜{license_url}｜来源：{source_page}"
    prefix = "配图："
    body = "｜".join(part for part in (title, artist) if part)
    room = MAX_CREDIT_CHARS - len(prefix) - len(suffix)
    if room < 0:
        room = 0
    if len(body) > room:
        body = body[:room].rstrip("｜")
    return prefix + body + suffix


async def _get_json(client, url: str, deadline: float):
    """限定在全程时限内的 JSON GET；失败返回 None（不吞取消）。"""
    if _remaining(deadline) <= 0:
        return None
    try:
        resp = await client.get(url)
    except Exception:
        return None
    if getattr(resp, "status_code", 0) != 200 or _remaining(deadline) <= 0:
        return None
    try:
        return resp.json()
    except Exception:
        return None


def _steam_appid_of(item) -> int | None:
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


async def _steam_match_appids(game_name: str, client, deadline: float) -> list[int]:
    """中文/英文 Store Search 精确同名 app 候选；双语都查，去重。"""
    key = _match_key(game_name)
    appids: list[int] = []
    for language in ("schinese", "english"):
        payload = await _get_json(
            client, _steam_search_request_url(game_name, language), deadline
        )
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            continue
        for item in items[:STEAM_SEARCH_MAX_ITEMS]:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").strip().lower() != "app":
                continue
            name = item.get("name")
            if not isinstance(name, str) or _match_key(name) != key:
                continue
            appid = _steam_appid_of(item)
            if appid is not None and appid not in appids:
                appids.append(appid)
        if appids:
            # 已找到精确同名候选，不必再查另一种语言。
            break
    return appids


async def _steam_appdetails(client, appid: int, deadline: float):
    payload = await _get_json(client, _steam_appdetails_url(appid), deadline)
    if not isinstance(payload, dict):
        return None
    entry = payload.get(str(appid)) or payload.get(appid)
    if not isinstance(entry, dict) or not entry.get("success"):
        return None
    data = entry.get("data")
    return data if isinstance(data, dict) else None


async def _steam_cover_candidates(game_name: str, client, deadline: float):
    """返回 (候选图片地址列表, appid, 原因)。ID 必须经 appdetails 确认本体。"""
    appids = await _steam_match_appids(game_name, client, deadline)
    if len(appids) != 1:
        return [], None, "no_same_name"
    appid = appids[0]
    data = await _steam_appdetails(client, appid, deadline)
    if not isinstance(data, dict):
        return [], appid, "request_failed"
    if str(data.get("type") or "").strip().lower() != "game":
        return [], appid, "no_same_name"
    urls: list[str] = []
    header = data.get("header_image")
    if isinstance(header, str) and _is_steam_cover_url(header, appid):
        urls.append(header)
    legacy = STEAM_CDN_TEMPLATE.format(appid=appid)
    if _is_steam_cover_url(legacy, appid) and legacy not in urls:
        urls.append(legacy)
    if not urls:
        return [], appid, "no_valid_image"
    return urls[:2], appid, ""


def _wikidata_claim_ids(entity: dict, prop: str) -> list[str]:
    claims = entity.get("claims") if isinstance(entity, dict) else None
    if not isinstance(claims, dict):
        return []
    ids: list[str] = []
    for claim in claims.get(prop) or []:
        try:
            value = claim["mainsnak"]["datavalue"]["value"]
        except (KeyError, TypeError):
            continue
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            ids.append(value["id"])
    return ids


def _wikidata_p18(entity: dict) -> str:
    claims = entity.get("claims") if isinstance(entity, dict) else None
    if not isinstance(claims, dict):
        return ""
    for claim in claims.get("P18") or []:
        try:
            value = claim["mainsnak"]["datavalue"]["value"]
        except (KeyError, TypeError):
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _entity_name_matches(entity: dict, key: str) -> bool:
    labels = entity.get("labels") if isinstance(entity, dict) else None
    aliases = entity.get("aliases") if isinstance(entity, dict) else None
    names: list[str] = []
    if isinstance(labels, dict):
        for lang in ("zh", "en"):
            item = labels.get(lang)
            if isinstance(item, dict) and isinstance(item.get("value"), str):
                names.append(item["value"])
    if isinstance(aliases, dict):
        for lang in ("zh", "en"):
            for item in aliases.get(lang) or []:
                if isinstance(item, dict) and isinstance(item.get("value"), str):
                    names.append(item["value"])
    return any(_match_key(name) == key for name in names)


def _commons_image_from_payload(payload, filename: str):
    pages = payload.get("query", {}).get("pages") if isinstance(payload, dict) else None
    if not isinstance(pages, dict):
        return None
    for page in pages.values():
        if not isinstance(page, dict):
            continue
        infos = page.get("imageinfo")
        if not isinstance(infos, list) or not infos:
            continue
        info = infos[0] if isinstance(infos[0], dict) else {}
        url = info.get("url")
        metadata = info.get("extmetadata") or {}
        if not isinstance(url, str) or not _is_commons_image_url(url):
            return None
        license_info = _commons_license(metadata)
        if not license_info:
            return None
        artist = ""
        artist_entry = metadata.get("Artist") if isinstance(metadata, dict) else None
        if isinstance(artist_entry, dict):
            artist = _strip_html(artist_entry.get("value", ""))
        artist = html.unescape(artist).strip()
        if license_info["attribution"] and not artist:
            # 需要署名的许可缺作者：不能履行署名，跳过。
            return None
        title = filename
        if title.lower().startswith("file:"):
            title = title[5:].strip()
        source_page = _commons_source_page(title, info.get("descriptionurl"))
        credit = _format_credit(
            title, license_info["name"], license_info["url"], artist, source_page
        )
        return {
            "url": url,
            "credit": credit,
            "license": license_info["name"],
            "license_url": license_info["url"],
            "source_page": source_page,
        }
    return None


async def _wikidata_cover(game_name: str, client, deadline: float):
    """精确 video game 实体 P18 → Commons 许可图；歧义/非游戏/无许可跳过。"""
    key = _match_key(game_name)
    if not key:
        return {"reason": "no_same_name"}
    candidate_ids: list[str] = []
    for language in ("zh", "en"):
        payload = await _get_json(
            client, _wikidata_search_url(game_name, language), deadline
        )
        hits = payload.get("search") if isinstance(payload, dict) else None
        if isinstance(hits, list):
            for hit in hits:
                qid = hit.get("id") if isinstance(hit, dict) else None
                if isinstance(qid, str) and qid.startswith("Q") and qid not in candidate_ids:
                    candidate_ids.append(qid)
    if not candidate_ids:
        return {"reason": "no_same_name"}
    entities_payload = await _get_json(
        client, _wikidata_entities_url(candidate_ids[:WIKIDATA_MAX_ENTITIES]), deadline
    )
    entities = (
        entities_payload.get("entities")
        if isinstance(entities_payload, dict) else None
    )
    if not isinstance(entities, dict):
        return {"reason": "request_failed"}
    matched: list[dict] = []
    for entity in entities.values():
        if not isinstance(entity, dict):
            continue
        if WIKIDATA_VIDEO_GAME_QID not in _wikidata_claim_ids(entity, "P31"):
            continue
        if not _entity_name_matches(entity, key):
            continue
        matched.append(entity)
    if len(matched) != 1:
        # 无精确同名 game 实体，或存在同名歧义：不选图。
        return {"reason": "no_same_name"}
    filename = _wikidata_p18(matched[0])
    if not filename:
        return {"reason": "no_valid_image"}
    payload = await _get_json(
        client, _commons_imageinfo_url(filename), deadline
    )
    if not isinstance(payload, dict):
        return {"reason": "request_failed"}
    image = _commons_image_from_payload(payload, filename)
    if not image:
        return {"reason": "no_license"}
    return {"url": image["url"], "credit": image["credit"]}


async def _read_limited_body(response, max_bytes: int):
    """边读边计数；超过上限立即停止，不把整包读进内存。"""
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


def _steam_download_validator(appid: int):
    """Steam 每一跳都必须仍是该 appid 的官方应用封面路径。"""
    return lambda candidate: _is_steam_cover_url(candidate, appid)


def _preset_download_validator(url: str):
    parsed = urlparse(url)
    if parsed.hostname in STEAM_IMAGE_HOSTS:
        match = re.search(r"/steam/apps/(\d+)/", parsed.path)
        if match:
            return _steam_download_validator(int(match.group(1)))
    return _is_allowed_url


def _commons_download_validator(expected_url: str):
    """Commons 下载不接受任何重定向到其它文件/站点。"""
    return lambda candidate: candidate == expected_url and _is_commons_image_url(candidate)


async def _download_url(client, url: str, deadline: float,
                        validator=None) -> bytes | None:
    """按跳转与大小/类型/真实图像限制下载；validator 逐跳校验来源身份。"""
    check = validator or _is_allowed_url
    for _ in range(MAX_REDIRECTS + 1):
        if _remaining(deadline) <= 0:
            logger.info("[小作文生成器] 配图下载超出全程时限，放弃")
            return None
        if not check(url):
            logger.warning("[小作文生成器] 配图跳转后来源不符，已拒绝: %s", url)
            return None
        status, headers, data, too_large = await _fetch_once(client, url)
        if _remaining(deadline) <= 0:
            logger.info("[小作文生成器] 配图下载超出全程时限，放弃")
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
            logger.info("[小作文生成器] 配图超过大小上限，已中止下载")
            return None
        if not data:
            return None
        if not _is_decodable_image(data):
            logger.info("[小作文生成器] 配图正文不是可解码图像，已拒绝")
            return None
        return data
    return None


async def _safe_download(client, url: str, deadline: float, validator=None):
    """单个候选下载失败不影响后续来源；取消异常照常向上传播。"""
    try:
        return await _download_url(client, url, deadline, validator=validator)
    except Exception as exc:
        logger.info("[小作文生成器] 配图下载异常（%s）", type(exc).__name__)
        return None


async def fetch_cover(game_name: str, client=None) -> dict | None:
    """解析并下载封面，返回 {"image": bytes, "credit": str} 或 None。

    预设 → Steam（appdetails header_image 优先、旧 CDN 回退）→ Wikidata P18/
    Commons 许可图；所有来源共用同一 12s 可取消硬时限。
    """
    deadline = time.monotonic() + SEARCH_TOTAL_DEADLINE_SECONDS
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(
            timeout=SEARCH_TOTAL_DEADLINE_SECONDS,
            follow_redirects=False,
            headers={"User-Agent": USER_AGENT},
        )

    async def _query():
        preset = cover_url_for(game_name)
        if preset:
            if not _is_allowed_url(preset):
                logger.warning("[小作文生成器] 预设封面不在白名单: %s", preset)
            else:
                data = await _safe_download(
                    client, preset, deadline,
                    validator=_preset_download_validator(preset),
                )
                if data is not None:
                    return {"image": data, "credit": ""}
        # Steam 官方
        steam_urls, steam_appid, reason = await _steam_cover_candidates(
            game_name, client, deadline
        )
        if not steam_urls:
            logger.info("[小作文生成器] Steam 未取到可用封面（%s）", reason)
        steam_validator = (
            _steam_download_validator(steam_appid)
            if steam_appid is not None else None
        )
        for url in steam_urls:
            data = await _safe_download(
                client, url, deadline, validator=steam_validator
            )
            if data is not None:
                return {"image": data, "credit": ""}
            logger.info("[小作文生成器] Steam 封面下载失败，尝试下一候选")
        # Wikidata/Commons 许可图
        commons = await _wikidata_cover(game_name, client, deadline)
        if not isinstance(commons, dict) or not commons.get("url"):
            logger.info(
                "[小作文生成器] 许可图未取到（%s）",
                (commons or {}).get("reason", "no_valid_image"),
            )
            return None
        data = await _safe_download(
            client, commons["url"], deadline,
            validator=_commons_download_validator(commons["url"]),
        )
        if data is None:
            return None
        return {"image": data, "credit": str(commons.get("credit") or "")}

    try:
        return await asyncio.wait_for(
            _query(), timeout=SEARCH_TOTAL_DEADLINE_SECONDS
        )
    except (asyncio.TimeoutError, TimeoutError):
        logger.info("[小作文生成器] 配图查询超出全程时限，已取消")
        return None
    finally:
        if owns_client:
            await client.aclose()


async def download_cover(game_name: str, client=None) -> bytes | None:
    """兼容旧调用：只返回图片字节；无图或失败返回 None。"""
    result = await fetch_cover(game_name, client=client)
    if not result:
        return None
    return result.get("image")
