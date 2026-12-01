# -*- coding: utf-8 -*-
"""封面解析与下载限制测试：不发真实网络请求。"""

import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR.parent))

from astrbot_plugin_onepercent_generator import cover_image  # noqa: E402
from astrbot_plugin_onepercent_generator.cover_image import (  # noqa: E402
    MAX_BYTES,
    cover_url_for,
    download_cover,
    normalize_game_name,
)

# 真实可解码图像：下载校验用 Pillow 实际解码，不能用 b"img" 或仅签名填充。
def _make_image(fmt):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (20, 40, 60)).save(buf, format=fmt)
    return buf.getvalue()


IMG_PNG = _make_image("PNG")
IMG_JPEG = _make_image("JPEG")


class FakeResponse:
    def __init__(self, status=200, headers=None, content=b"", error=None):
        self.status_code = status
        self.headers = headers or {}
        self.content = content
        self.error = error


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get(self, url):
        self.calls.append(url)
        response = self.responses.pop(0)
        if response.error is not None:
            raise response.error
        return response


class CoverUrlTests(unittest.TestCase):
    def test_normalize_and_alias(self):
        self.assertEqual(normalize_game_name("《原神》"), "原神")
        self.assertEqual(
            cover_url_for("塞尔达传说 王国之泪"),
            cover_image.COVER_URLS["塞尔达传说：王国之泪"],
        )
        self.assertEqual(cover_url_for("《原神》"), cover_image.COVER_URLS["原神"])

    def test_unknown_game_has_no_cover(self):
        self.assertIsNone(cover_url_for("不存在的游戏"))
        self.assertIsNone(cover_url_for(""))


class CoverDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_downloads_allowed_image(self):
        client = FakeClient([
            FakeResponse(headers={"content-type": "image/png"}, content=IMG_PNG)
        ])

        data = await download_cover("原神", client=client)

        self.assertEqual(data, IMG_PNG)
        self.assertEqual(len(client.calls), 1)

    async def test_rejects_non_whitelisted_host(self):
        with patch.dict(
            cover_image.COVER_URLS, {"原神": "https://evil.example/x.jpg"}
        ):
            client = FakeClient([])
            self.assertIsNone(await download_cover("原神", client=client))
            # 配置的固定地址越权时不会被请求；允许回退去查其它官方来源。
            self.assertNotIn("https://evil.example/x.jpg", client.calls)

    async def test_rejects_http_source(self):
        with patch.dict(
            cover_image.COVER_URLS,
            {"原神": "http://assets.nintendo.com/x.jpg"},
        ):
            client = FakeClient([])
            self.assertIsNone(await download_cover("原神", client=client))

    async def test_rejects_oversized_content_length(self):
        client = FakeClient([FakeResponse(
            headers={
                "content-type": "image/jpeg",
                "content-length": str(MAX_BYTES + 1),
            },
            content=b"img",
        )])

        self.assertIsNone(await download_cover("原神", client=client))

    async def test_rejects_non_image_content_type(self):
        client = FakeClient([FakeResponse(
            headers={"content-type": "text/html"}, content=b"<html>"
        )])

        self.assertIsNone(await download_cover("原神", client=client))

    async def test_rejects_redirect_to_unlisted_host(self):
        client = FakeClient([FakeResponse(
            status=302,
            headers={"location": "https://evil.example/x.jpg"},
        )])

        self.assertIsNone(await download_cover("原神", client=client))

    async def test_follows_allowed_redirect_then_downloads(self):
        client = FakeClient([
            FakeResponse(
                status=302,
                headers={"location": "https://cdn.cloudflare.steamstatic.com/a.jpg"},
            ),
            FakeResponse(headers={"content-type": "image/jpeg"}, content=IMG_JPEG),
        ])

        self.assertEqual(await download_cover("原神", client=client), IMG_JPEG)
        self.assertEqual(len(client.calls), 2)

    async def test_rejects_signature_only_corrupt_image(self):
        # 仅 PNG 签名 + 零填充：Pillow 拒绝解析，必须回落缺图。
        fake = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        client = FakeClient([FakeResponse(
            headers={"content-type": "image/png"}, content=fake
        )])
        self.assertIsNone(await download_cover("原神", client=client))

    async def test_rejects_fake_image_body(self):
        # Content-Type 声称 image/png，但正文不是真实图像：必须拒绝。
        client = FakeClient([FakeResponse(
            headers={"content-type": "image/png"}, content=b"not-an-image"
        )])
        self.assertIsNone(await download_cover("原神", client=client))

    async def test_network_error_returns_none(self):
        client = FakeClient([FakeResponse(error=RuntimeError("boom"))])

        self.assertIsNone(await download_cover("原神", client=client))


if __name__ == "__main__":
    unittest.main()
