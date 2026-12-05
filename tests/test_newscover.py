import asyncio
import base64
import io
from pathlib import Path

from PIL import Image

from bot.newscover import NewsCoverMaker, _named_art
from bot.storage import NewsRecord


RECORD = NewsRecord("cover", "sportsru", "ru", "https://sports.ru/news/1",
                    "«Барселона» интересуется Нико Пасом", "О переходе пока не договорились.",
                    0, 0, "sent")


class FakeGemini:
    def __init__(self, status=200, response=None):
        self.status = status
        self.response = response
        self.requests = []

    async def post_json(self, url, payload, **kwargs):
        self.requests.append((url, payload, kwargs))
        return self.status, self.response


def test_news_cover_uses_an_image_response_only_when_enabled(tmp_path):
    buffer = io.BytesIO()
    Image.new("RGB", (512, 512), "#45586a").save(buffer, "PNG")
    image = {"mimeType": "image/png", "data": base64.b64encode(buffer.getvalue()).decode()}
    http = FakeGemini(response={"candidates": [{"content": {"parts": [
        {"thought": True, "inlineData": {**image, "data": "ignored"}},
        {"inlineData": image},
    ]}}]})
    maker = NewsCoverMaker(http, token="test", model="image-model", brand="FUTERA", assets=tmp_path)

    async def scenario():
        plain = await maker.make(RECORD, "Трансфер обсуждают", generate=False)
        assert http.requests == []
        illustrated = await maker.make(RECORD, "Трансфер обсуждают", generate=True)
        assert illustrated != plain
        with Image.open(io.BytesIO(illustrated)) as cover:
            assert cover.size == (1200, 1200)
            assert cover.format == "JPEG"
            red, green, blue = cover.getpixel((12, 1100))
            assert red > 200 and green < 35 and blue < 65

    asyncio.run(scenario())
    [(_, payload, kwargs)] = http.requests
    assert payload["generationConfig"]["responseModalities"] == ["IMAGE"]
    assert payload["generationConfig"]["imageConfig"]["aspectRatio"] == "1:1"
    assert RECORD.title in payload["contents"][0]["parts"][0]["text"]
    assert kwargs["headers"] == {"x-goog-api-key": "test"}


def test_quota_error_reuses_the_static_cover(tmp_path):
    http = FakeGemini(status=429)
    maker = NewsCoverMaker(http, token="test", model="image-model", brand="FUTERA", assets=tmp_path)

    async def scenario():
        expected = await maker.make(RECORD, "Новости «Барселоны»", generate=False)
        assert await maker.make(RECORD, "Новости «Барселоны»", generate=True) == expected
        assert await maker.make(RECORD, "Новости «Барселоны»", generate=True) == expected

    asyncio.run(scenario())
    assert len(http.requests) == 1


def test_named_art_requires_one_exact_title_match(tmp_path: Path):
    (tmp_path / "Nico Paz.png").write_bytes(b"paz")
    (tmp_path / "Theo Hernandez.png").write_bytes(b"hernandez")
    assert _named_art(tmp_path, "Barcelona target NICO PAZ") == b"paz"
    assert _named_art(tmp_path, "Barcelona target Nico Pazienza") is None
    assert _named_art(tmp_path, "Barcelona target Nico Paz and Theo Hernandez") is None
