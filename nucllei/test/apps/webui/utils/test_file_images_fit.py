"""送信直前の inline が 1 枚のバイト上限 (`MODEL_IMAGE_MAX_BYTES`) を超える画像を image_url に
載せない回帰テスト(2026-12-24)。

上流はどれも 1 枚のバイト上限を持ち(TensorFold 10 MiB 等)、超えた data URL は 400
`image data URL exceeds the encoded byte limit` でターンごと止まる(2368×2368 の PNG 13〜16 MB)。
保証は `utils/file_images._materialize` 1 箇所:

- 上限以内の画像はバイト一致のまま送る
- 超えたら縮めて再エンコード(元が JPEG なら JPEG、それ以外は PNG → JPEG、長辺は 2048px から段階的に)
- アルファ付きも通る(JPEG に落とすときは白で平坦化)
- PDF の画像化・TIFF の変換の結果も同じ上限を通る。VLM 形式の data URL も上限を超えたら縮める
- 縮めても収まらなければ注記

上限は monkeypatch で小さくし、小さい画像で回す。
"""

import asyncio
import base64
import io
import os

from PIL import Image

from test.util.abstract_integration_test import AbstractPostgresTest


def _noise(size, mode="RGB", fmt="PNG", **params) -> bytes:
    """圧縮の効かない画像(バイト数が寸法に比例する)。"""
    image = Image.frombytes(mode, size, os.urandom(size[0] * size[1] * len(mode)))
    buf = io.BytesIO()
    image.save(buf, format=fmt, **params)
    return buf.getvalue()


def _image_urls(messages) -> list[str]:
    return [
        part["image_url"]["url"]
        for message in messages
        if isinstance(message.get("content"), list)
        for part in message["content"]
        if part.get("type") == "image_url"
    ]


def _payload(url: str) -> bytes:
    return base64.b64decode(url.split(",", 1)[1])


def _media_type(url: str) -> str:
    return url[5:].split(";", 1)[0]


class TestInlineFitsImageBytes(AbstractPostgresTest):
    BASE_PATH = "/api/v1/files"

    def setup_method(self):
        super().setup_method()
        from nucllei.config import UPLOAD_DIR
        from nucllei.models.users import Users
        from nucllei.models.files import Files, FileForm

        self.Files = Files
        self.FileForm = FileForm
        self.alice = Users.insert_new_user(
            id="alice", name="alice", email="alice@h.example", role="user"
        )
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        self.upload_dir = UPLOAD_DIR

    def _file(self, file_id, filename, raw, content_type=None):
        path = f"{self.upload_dir}/{file_id}_{filename}"
        with open(path, "wb") as f:
            f.write(raw)
        meta = {"name": filename, "size": len(raw)}
        if content_type:
            meta["content_type"] = content_type
        self.Files.insert_new_file(
            "alice",
            self.FileForm(id=file_id, filename=filename, path=path, meta=meta, data={}),
        )

    def _messages(self, *urls):
        return [
            {
                "role": "user",
                "content": [{"type": "text", "text": "これは何?"}]
                + [{"type": "image_url", "image_url": {"url": u}} for u in urls],
            }
        ]

    def _convert(self, messages, cache=None):
        from nucllei.utils.file_images import inline_internal_image_urls

        return asyncio.run(
            inline_internal_image_urls(messages, self.alice, cache=cache)
        )

    def _limit(self, monkeypatch, value):
        from nucllei.utils import file_images

        monkeypatch.setattr(file_images, "MODEL_IMAGE_MAX_BYTES", value)

    def _assert_fits(self, url, limit):
        from nucllei.utils.image_refs import sniff_vlm_image_type

        raw = _payload(url)
        assert len(raw) <= limit, (len(raw), limit)
        assert sniff_vlm_image_type(raw) == _media_type(url)
        return Image.open(io.BytesIO(raw))

    # ---- 上限以内は無加工 ----

    def test_image_within_the_limit_is_sent_byte_for_byte(self, monkeypatch):
        png = _noise((64, 64))
        self._limit(monkeypatch, len(png))
        self._file("f-a", "a.png", png, "image/png")
        messages = self._convert(self._messages("/api/v1/files/f-a/content"))
        assert _image_urls(messages) == [
            f"data:image/png;base64,{base64.b64encode(png).decode()}"
        ]

    # ---- 超えたら縮める ----

    def test_png_over_the_limit_is_shrunk_long_side_first(self, monkeypatch):
        """長辺を 2048px に縮めて PNG のまま収まるなら PNG で送る。"""
        png = _noise((3000, 30))
        limit = len(png) * 3 // 4
        self._limit(monkeypatch, limit)
        self._file("f-wide", "wide.png", png, "image/png")
        messages = self._convert(self._messages("/api/v1/files/f-wide/content"))
        url = _image_urls(messages)[0]
        assert _media_type(url) == "image/png"
        assert self._assert_fits(url, limit).size == (2048, 20)

    def test_png_that_stays_over_as_png_falls_back_to_jpeg(self, monkeypatch):
        png = _noise((256, 256))
        limit = len(png) // 2
        self._limit(monkeypatch, limit)
        self._file("f-b", "b.png", png, "image/png")
        messages = self._convert(self._messages("/api/v1/files/f-b/content"))
        url = _image_urls(messages)[0]
        assert _media_type(url) == "image/jpeg"
        assert self._assert_fits(url, limit).size == (256, 256)

    def test_jpeg_over_the_limit_stays_jpeg(self, monkeypatch):
        jpeg = _noise((256, 256), fmt="JPEG", quality=100)
        limit = len(jpeg) - 1
        self._limit(monkeypatch, limit)
        self._file("f-j", "photo.jpg", jpeg, "image/jpeg")
        messages = self._convert(self._messages("/api/v1/files/f-j/content"))
        url = _image_urls(messages)[0]
        assert _media_type(url) == "image/jpeg"
        self._assert_fits(url, limit)

    def test_rgba_png_is_flattened_on_white_when_it_falls_back_to_jpeg(
        self, monkeypatch
    ):
        image = Image.frombytes("RGBA", (256, 256), os.urandom(256 * 256 * 4))
        image.paste((0, 0, 0, 0), (0, 0, 64, 64))  # 左上は透明
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        png = buf.getvalue()
        limit = len(png) // 3
        self._limit(monkeypatch, limit)
        self._file("f-rgba", "alpha.png", png, "image/png")
        messages = self._convert(self._messages("/api/v1/files/f-rgba/content"))
        url = _image_urls(messages)[0]
        assert _media_type(url) == "image/jpeg"
        out = self._assert_fits(url, limit).convert("RGB")
        assert all(c >= 245 for c in out.getpixel((20, 20)))

    def test_side_is_lowered_step_by_step_until_it_fits(self, monkeypatch):
        from nucllei.utils import image_refs

        monkeypatch.setattr(image_refs, "FIT_IMAGE_SIDES", (256, 128, 64))
        png = _noise((256, 256))
        jpeg_at_64 = _noise((64, 64), fmt="JPEG", quality=85)
        limit = len(jpeg_at_64) * 2
        self._limit(monkeypatch, limit)
        self._file("f-s", "s.png", png, "image/png")
        messages = self._convert(self._messages("/api/v1/files/f-s/content"))
        url = _image_urls(messages)[0]
        assert max(self._assert_fits(url, limit).size) < 256

    def test_animated_gif_is_sent_as_its_first_frame(self, monkeypatch):
        frames = [
            Image.frombytes("RGB", (128, 128), os.urandom(128 * 128 * 3)).convert("P")
            for _ in range(3)
        ]
        buf = io.BytesIO()
        frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:])
        gif = buf.getvalue()
        limit = len(gif) // 2
        self._limit(monkeypatch, limit)
        self._file("f-gif", "anim.gif", gif, "image/gif")
        messages = self._convert(self._messages("/api/v1/files/f-gif/content"))
        assert self._assert_fits(_image_urls(messages)[0], limit).size == (128, 128)

    # ---- 変換経路・data URL も同じ上限 ----

    def test_pdf_page_and_tiff_conversion_results_go_through_the_limit(
        self, monkeypatch
    ):
        from nucllei.utils.image_refs import PDF_RASTER_DPI, rasterize_pdf_page

        noise = Image.frombytes("RGB", (200, 200), os.urandom(200 * 200 * 3))
        buf = io.BytesIO()
        noise.save(buf, format="PDF", resolution=72)
        pdf = buf.getvalue()
        page_png = rasterize_pdf_page(pdf, 1)
        tiff = _noise((400, 400), fmt="TIFF")
        limit = len(page_png) // 2
        assert limit < len(_noise((400, 400)))  # TIFF → PNG も上限を超える大きさ
        self._limit(monkeypatch, limit)
        self._file("f-pdf", "doc.pdf", pdf, "application/pdf")
        self._file("f-tif", "scan.tif", tiff, "image/tiff")
        messages = self._convert(
            self._messages(
                "/api/v1/files/f-pdf/content#page=1", "/api/v1/files/f-tif/content"
            )
        )
        urls = _image_urls(messages)
        assert len(urls) == 2
        side = round(200 * PDF_RASTER_DPI / 72)
        assert max(self._assert_fits(urls[0], limit).size) <= side
        self._assert_fits(urls[1], limit)

    def test_vlm_data_url_over_the_limit_is_shrunk(self, monkeypatch):
        png = _noise((256, 256))
        limit = len(png) // 2
        self._limit(monkeypatch, limit)
        url = "data:image/png;base64," + base64.b64encode(png).decode()
        messages = self._convert(self._messages(url))
        self._assert_fits(_image_urls(messages)[0], limit)

    # ---- 収まらなければ注記 ----

    def test_image_that_cannot_fit_becomes_a_note(self, monkeypatch):
        self._limit(monkeypatch, 100)
        self._file("f-big", "big.png", _noise((256, 256)), "image/png")
        messages = self._convert(self._messages("/api/v1/files/f-big/content"))
        assert _image_urls(messages) == []
        assert messages[0]["content"][1] == {
            "type": "text",
            "text": "(big.png: 画像に変換できなかった (形式 image/png))",
        }

    # ---- ターン内キャッシュ ----

    def test_shrunk_result_is_reused_from_the_turn_cache(self, monkeypatch):
        """tool ループの追撃は同じ cache を渡す — 縮めるのは 1 回。"""
        from nucllei.utils import file_images

        calls = []
        real = file_images.fit_image_bytes

        def counting(data, max_bytes):
            calls.append(len(data))
            return real(data, max_bytes)

        monkeypatch.setattr(file_images, "fit_image_bytes", counting)
        png = _noise((256, 256))
        limit = len(png) // 2
        self._limit(monkeypatch, limit)
        self._file("f-c", "c.png", png, "image/png")
        cache = {}
        first = self._convert(self._messages("/api/v1/files/f-c/content"), cache)
        second = self._convert(self._messages("/api/v1/files/f-c/content"), cache)
        assert _image_urls(first) == _image_urls(second)
        assert len(calls) == 1
        self._assert_fits(_image_urls(second)[0], limit)
