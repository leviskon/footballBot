import asyncio
import io
from pathlib import Path

from PIL import Image

from bot.newscover import NewsCoverMaker, _named_art
from bot.storage import NewsRecord


RECORD = NewsRecord("cover", "sportsru", "ru", "https://sports.ru/news/1",
                    "«Барселона» интересуется Нико Пасом", "О переходе пока не договорились.",
                    0, 0, "sent")


def test_news_cover_keeps_photo_and_adds_the_source_bar(tmp_path):
    buffer = io.BytesIO()
    Image.new("RGB", (1000, 500), "#198a37").save(buffer, "JPEG")
    maker = NewsCoverMaker(brand="FUTERA", assets=tmp_path)
    result = asyncio.run(maker.make(RECORD, "Трансфер обсуждают", buffer.getvalue()))

    with Image.open(io.BytesIO(result)) as cover:
        assert cover.size == (1200, 1200)
        assert cover.format == "JPEG"
        red, green, blue = cover.getpixel((400, 420))
        assert green > 125 and red < 35 and blue < 65
        assert cover.getpixel((12, 822))[1] < green
        red, green, blue = cover.getpixel((12, 1100))
        assert red > 200 and green < 35 and blue < 65


def test_corrupt_photo_does_not_produce_a_cover(tmp_path):
    maker = NewsCoverMaker(brand="FUTERA", assets=tmp_path)
    assert asyncio.run(maker.make(RECORD, "Новости «Барселоны»", b"bad image")) is None


def test_named_art_requires_one_exact_title_match(tmp_path: Path):
    (tmp_path / "Nico Paz.png").write_bytes(b"paz")
    (tmp_path / "Theo Hernandez.png").write_bytes(b"hernandez")
    assert _named_art(tmp_path, "Barcelona target NICO PAZ") == b"paz"
    assert _named_art(tmp_path, "Barcelona target Nico Pazienza") is None
    assert _named_art(tmp_path, "Barcelona target Nico Paz and Theo Hernandez") is None
