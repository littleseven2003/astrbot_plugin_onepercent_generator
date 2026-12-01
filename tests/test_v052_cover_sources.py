# -*- coding: utf-8 -*-
"""v0.5.2 专项：Steam 动态封面优先/回退与 Wikidata-Commons 许可配图。

全部离线固定响应夹具；不访问真实网络。
"""

import io
import sys
import unittest
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR.parent))

from PIL import Image  # noqa: E402

from astrbot_plugin_onepercent_generator.cover_image import (  # noqa: E402
    fetch_cover,
)


def _make_image(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (30, 60, 90)).save(buf, format=fmt)
    return buf.getvalue()


IMG_PNG = _make_image("PNG")
IMG_JPEG = _make_image("JPEG")

STEAM_HEADER = (
    "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/"
    "1145360/header.jpg?t=1700000000"
)
LEGACY_HEADER = (
    "https://cdn.cloudflare.steamstatic.com/steam/apps/1145360/header.jpg"
)
COMMONS_URL = (
    "https://upload.wikimedia.org/wikipedia/commons/thumb/1/1a/Hades_cover.jpg"
)


class _Resp:
    def __init__(self, status=200, headers=None, content=b"", payload=None):
        self.status_code = status
        self.headers = headers or {}
        self.content = content
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Client:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get(self, url):
        self.calls.append(url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _image(content=IMG_PNG, ctype="image/png"):
    return _Resp(headers={"content-type": ctype}, content=content)


def _steam_search(items):
    return _Resp(payload={"items": items})


def _appdetails(appid, type_="game", header=None):
    data = {"type": type_}
    if header is not None:
        data["header_image"] = header
    return _Resp(payload={str(appid): {"success": True, "data": data}})


def _wikidata_search(*qids):
    return _Resp(payload={"search": [{"id": q} for q in qids]})


def _entity(label, p18=None, video_game=True):
    claims = {}
    if video_game:
        claims["P31"] = [{"mainsnak": {"datavalue": {"value": {"id": "Q7889"}}}}]
    if p18:
        claims["P18"] = [{"mainsnak": {"datavalue": {"value": p18}}}]
    return {
        "labels": {"zh": {"value": label}, "en": {"value": label}},
        "aliases": {},
        "claims": claims,
    }


def _wikidata_entities(**by_id):
    return _Resp(payload={"entities": by_id})


def _commons(license_name="CC0", artist="Example Author",
             descriptionurl=None, attribution=None):
    extmetadata = {
        "LicenseShortName": {"value": license_name},
        "Artist": {"value": artist},
    }
    if attribution is not None:
        extmetadata["AttributionRequired"] = {
            "value": "true" if attribution else "false"
        }
    info = {"url": COMMONS_URL, "extmetadata": extmetadata}
    if descriptionurl is not None:
        info["descriptionurl"] = descriptionurl
    return _Resp(payload={"query": {"pages": {"1": {"imageinfo": [info]}}}})


class SteamCoverTests(unittest.IsolatedAsyncioTestCase):
    async def test_header_image_from_appdetails_preferred(self):
        client = _Client([
            _steam_search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360, "game", STEAM_HEADER),
            _image(IMG_JPEG, "image/jpeg"),
        ])
        result = await fetch_cover("Hades", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["image"], IMG_JPEG)
        self.assertEqual(result["credit"], "")
        self.assertEqual(client.calls[0].split("?")[0],
                         "https://store.steampowered.com/api/storesearch/")
        self.assertIn("appdetails", client.calls[1])
        self.assertEqual(client.calls[2], STEAM_HEADER)

    async def test_header_image_failure_falls_back_to_legacy_cdn(self):
        client = _Client([
            _steam_search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360, "game", STEAM_HEADER),
            _Resp(status=404),
            _image(IMG_PNG),
        ])
        result = await fetch_cover("Hades", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["image"], IMG_PNG)
        self.assertEqual(client.calls[2], STEAM_HEADER)
        self.assertEqual(client.calls[3], LEGACY_HEADER)

    async def test_cross_appid_redirect_rejected_then_legacy(self):
        other = ("https://shared.fastly.steamstatic.com/store_item_assets/"
                 "steam/apps/9999/header.jpg")
        client = _Client([
            _steam_search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360, "game", STEAM_HEADER),
            _Resp(status=302, headers={"location": other}),
            _image(IMG_PNG),
        ])
        result = await fetch_cover("Hades", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["image"], IMG_PNG)
        # 跨 appid 跳转在发起请求前被拒绝，回退到本 appid 的旧 CDN。
        self.assertFalse(any("/9999/" in c for c in client.calls))
        self.assertEqual(client.calls[3], LEGACY_HEADER)

    async def test_cross_appid_redirect_on_both_candidates_returns_none(self):
        other = ("https://shared.fastly.steamstatic.com/store_item_assets/"
                 "steam/apps/9999/header.jpg")
        client = _Client([
            _steam_search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360, "game", STEAM_HEADER),
            _Resp(status=302, headers={"location": other}),
            _Resp(status=302, headers={"location": other}),
        ])
        self.assertIsNone(await fetch_cover("Hades", client=client))
        self.assertFalse(any("/9999/" in c for c in client.calls))

    async def test_dlc_appdetails_is_not_used(self):
        client = _Client([
            _steam_search([{"type": "app", "name": "Hades", "id": 1145360}]),
            _appdetails(1145360, "dlc", STEAM_HEADER),
        ])
        self.assertIsNone(await fetch_cover("Hades", client=client))
        # 不下载 DLC/非本体封面。
        self.assertFalse(any("header.jpg" in c for c in client.calls))

    async def test_near_name_not_matched(self):
        client = _Client([
            _steam_search([
                {"type": "app", "name": "Hades II", "id": 2},
                {"type": "app", "name": "Hades Soundtrack", "id": 3},
            ]),
            _wikidata_search(),
        ])
        self.assertIsNone(await fetch_cover("Hades", client=client))
        self.assertFalse(any("appdetails" in c for c in client.calls))


class CommonsCoverTests(unittest.IsolatedAsyncioTestCase):
    def _steam_blocked(self):
        return [_Resp(status=503), _steam_search([])]

    async def test_steam_blocked_uses_licensed_commons_image(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "Hades_cover.jpg")),
                _commons(),
                _image(IMG_JPEG, "image/jpeg"),
            ]
        )
        result = await fetch_cover("Hades", client=client)
        self.assertIsNotNone(result)
        self.assertEqual(result["image"], IMG_JPEG)
        self.assertIn("CC0", result["credit"])
        self.assertIn("来源：", result["credit"])
        self.assertIn("Hades_cover.jpg", result["credit"])

    async def test_ambiguous_video_game_entities_skipped(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1", "Q2"),
                _wikidata_search(),
                _wikidata_entities(
                    Q1=_entity("Hades", "a.jpg"),
                    Q2=_entity("Hades", "b.jpg"),
                ),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))

    async def test_non_game_entity_skipped(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "a.jpg", video_game=False)),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))

    async def test_unknown_license_skipped(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "a.jpg")),
                _commons(license_name=""),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))

    async def test_commons_redirect_rejected(self):
        other = ("https://upload.wikimedia.org/wikipedia/commons/9/9b/"
                 "Other_file.jpg")
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "a.jpg")),
                _commons(),
                _Resp(status=302, headers={"location": other}),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))
        self.assertFalse(any("Other_file" in c for c in client.calls))

    async def test_custom_license_rejected(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "a.jpg")),
                _commons(license_name="Custom license"),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))

    async def test_cc_by_sa_without_author_rejected(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "a.jpg")),
                _commons(license_name="CC BY-SA 4.0", artist="",
                         attribution=True),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))

    async def test_cc_by_sa_credit_has_author_license_and_file_page(self):
        page = "https://commons.wikimedia.org/wiki/File:Hades_cover.jpg"
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search("Q1"),
                _wikidata_search(),
                _wikidata_entities(Q1=_entity("Hades", "a.jpg")),
                _commons(license_name="CC BY-SA 4.0",
                         artist="Maddy Makes Games",
                         descriptionurl=page, attribution=True),
                _image(IMG_JPEG, "image/jpeg"),
            ]
        )
        result = await fetch_cover("Hades", client=client)
        self.assertIsNotNone(result)
        credit = result["credit"]
        self.assertIn("Maddy Makes Games", credit)
        self.assertIn("https://creativecommons.org/licenses/by-sa/4.0/", credit)
        self.assertIn(page, credit)

    async def test_both_sources_fail_returns_none(self):
        client = _Client(
            self._steam_blocked() + [
                _wikidata_search(),
            ]
        )
        self.assertIsNone(await fetch_cover("Hades", client=client))


class CreditFormatTests(unittest.TestCase):
    def test_truncation_keeps_required_links(self):
        from astrbot_plugin_onepercent_generator.cover_image import (
            _format_credit,
        )
        page = "https://commons.wikimedia.org/wiki/File:" + "a" * 200
        credit = _format_credit(
            "t" * 200, "CC BY-SA 4.0",
            "https://creativecommons.org/licenses/by-sa/4.0/",
            "a" * 200, page,
        )
        self.assertIn("https://creativecommons.org/licenses/by-sa/4.0/", credit)
        self.assertIn(page, credit)


class AttributionDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def _stubs(self):
        from tests.test_main_pipeline import (  # 安装 astrbot 组件替身
            FakeAIClient, FakeEvent, make_plugin,
        )
        return FakeAIClient, FakeEvent, make_plugin

    async def test_commons_credit_in_same_image_node(self):
        self._stubs()  # 安装 astrbot 组件替身
        from astrbot_plugin_onepercent_generator.message_delivery import (
            build_forward_nodes,
        )
        info = "\n".join(["行%d" % i for i in range(7)])
        credit = "配图：Hades_cover.jpg｜CC0｜Example Author｜来源：https://x"
        nodes = build_forward_nodes(
            "标题", IMG_PNG, "正文", info,
            sender_name="n", sender_id="1", image_credit=credit,
        )
        self.assertEqual(len(nodes.nodes), 4)
        self.assertEqual(len(nodes.nodes[1].content), 2)
        self.assertEqual(nodes.nodes[1].content[0].file, f"bytes:{len(IMG_PNG)}")
        self.assertEqual(nodes.nodes[1].content[1].text, credit)
        self.assertEqual(nodes.nodes[3].content[0].text.count("\n"), 6)

    async def test_missing_image_still_delivers_body_and_placeholder(self):
        FakeAIClient, FakeEvent, make_plugin = self._stubs()
        plugin = make_plugin()
        plugin.ai_client = FakeAIClient(
            generate_content="游戏当时发售平台：PC\n正文第一段。"
        )

        async def fetch(_name):
            return None

        plugin.cover_fetcher = fetch
        event = FakeEvent("小作文 测试游戏", platform="aiocqhttp")
        [item async for item in plugin.on_message(event)]
        nodes = event.sent[0].chain[0].nodes
        self.assertEqual(len(nodes), 4)
        self.assertEqual(nodes[1].content[0].text, "配图暂不可用")
        self.assertTrue(nodes[2].content[0].text.strip())
        self.assertEqual(nodes[3].content[0].text.count("\n"), 6)


if __name__ == "__main__":
    unittest.main()
