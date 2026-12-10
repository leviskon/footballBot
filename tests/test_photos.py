import asyncio
import io
from urllib.parse import parse_qs, urlencode, urlsplit
from xml.sax.saxutils import escape

from PIL import Image

from bot.net import FetchError
from bot.photos import SEARCH_FEED, PhotoFinder
from bot.storage import NewsRecord, NewsStatus, Storage
from bot.textutil import title_fingerprint


def jpeg_source(size=(900, 600)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (40, 90, 30)).save(out, "PNG")
    return out.getvalue()


def story(news_id, source, title, *, entities=(), image="", offset=0):
    return NewsRecord(id=news_id, source=source, lang="ru", url=f"https://{source}.example/{news_id}",
                      title=title, summary="", published_at=1_000_000 + offset, fetched_at=0,
                      status=NewsStatus.SENT, entities=tuple(entities), relevant=True,
                      image=image, fingerprint=title_fingerprint(title))


class FakeHttp:
    def __init__(self, files=None, *, pages=None, results=()):
        self.files = files or {}
        self.pages = pages or {}
        self.results = results
        self.requested: list[str] = []
        self.pages_requested: list[str] = []
        self.searches: list[str] = []

    def _search(self, url):
        self.searches.append(parse_qs(urlsplit(url).query)["q"][0])
        items = "".join(
            f"<item><title>{escape(title)}</title><link>{escape(link)}</link></item>"
            for title, link in self.results
        )
        return f'<rss version="2.0"><channel>{items}</channel></rss>'

    async def fetch_bytes(self, url, *, timeout=None, headers=None):
        self.requested.append(url)
        if url not in self.files:
            raise FetchError("HTTP 404")
        return self.files[url]

    async def fetch_text(self, url, *, timeout=None):
        if url.startswith(SEARCH_FEED):
            return self._search(url)
        self.pages_requested.append(url)
        if url not in self.pages:
            raise FetchError("HTTP 403")
        return self.pages[url]


def test_news_search_downloads_a_photo_from_matching_coverage(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        title = "Мадридский «Реал» продлил контракт с Винисиусом до 2030 года"
        record = story("c", "championat", title)
        other = story("r", "sportsru", "Винисиус указал на ошибку судьи",
                      image="https://img.example/other.jpg")
        await db.add_news([record, other])
        article = "https://news.example/contract"
        blocked = "https://blocked.example/contract"
        wrapper = "https://www.bing.com/news/apiclick.aspx?" + urlencode({"url": article})
        found = "https://img.example/contract.jpg"
        unavailable = "https://source.example/blocked.jpg"
        http = FakeHttp(
            files={found: jpeg_source(), other.image: jpeg_source()},
            pages={article: f'<meta property="og:image" content="{found}">'},
            results=[(title, record.url), (other.title, other.url), (title, blocked),
                     (title, wrapper), (title, article)],
        )

        picture = await PhotoFinder(http, db).for_news(record, (unavailable,))

        assert picture is not None and picture.credit == "📷 Фото: news.example"
        assert http.searches == [title, "Мадридский Реал Винисиусом"]
        assert http.pages_requested == [blocked, article]
        assert http.requested == [unavailable, found]
        await db.close()

    asyncio.run(scenario())


def test_matching_photo_in_database_takes_priority_over_web_search(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        title = "Ливерпуль продлил контракт с Мохамедом Салахом"
        record = story("c", "championat", title)
        other = story("r", "soccerru", title, image="https://img.example/salah.jpg")
        await db.add_news([record, other])
        http = FakeHttp({other.image: jpeg_source()})
        assert await PhotoFinder(http, db).for_news(record, ()) is not None
        assert http.requested == [other.image]
        assert http.searches == []
        await db.close()

    asyncio.run(scenario())


def test_no_picture_anywhere(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        record = story("c", "championat", "Головин пропустит еще 2-3 недели")
        await db.add_news([record])
        assert await PhotoFinder(FakeHttp(), db).for_news(record, ("https://img.example/x.jpg",)) \
            is None
        await db.close()

    asyncio.run(scenario())


def test_blocked_site_is_skipped_next_time(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        blocked = story("x", "championat", "Моуринью о Винисиусе",
                        image="https://championat.example/1x1.gif")
        http = FakeHttp(files={blocked.image: b"GIF89a"})
        finder = PhotoFinder(http, db)
        for _ in range(3):
            assert await finder.story_photo(blocked) is None
        # The image and the page fail on the first attempt, so the host is skipped.
        assert http.requested == [blocked.image]
        await db.close()

    asyncio.run(scenario())


def test_one_glitch_does_not_block_a_host(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        finder = PhotoFinder(FakeHttp(), db)
        url = "https://www.sports.ru/a.jpg"
        finder._host_failed(url)
        assert finder._host_ok(url)
        finder._host_failed(url)
        assert not finder._host_ok(url) and finder._host_ok("https://other.example/b.jpg")
        await db.close()

    asyncio.run(scenario())


def test_article_page_picture_comes_first(tmp_path):
    class PageHttp(FakeHttp):
        async def fetch_text(self, url, *, timeout=None):
            return '<meta property="og:image" content="https://img.example/page.jpg">'

    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        record = story("a", "sportsru", "«Реал» продлил контракт", image="https://img.example/rss.jpg")
        http = PageHttp({"https://img.example/page.jpg": jpeg_source(),
                         "https://img.example/rss.jpg": jpeg_source()})
        assert await PhotoFinder(http, db).for_news(record) is not None
        assert http.requested == ["https://img.example/page.jpg"]
        await db.close()

    asyncio.run(scenario())


def test_a_quote_without_a_picture_gets_a_photo_of_the_speaker(tmp_path):
    from bot.photos import subjects

    async def scenario():
        db = await Storage.open(tmp_path / "romano.sqlite3")
        try:
            quote = NewsRecord(
                id="q", source="romano", lang="en", url="https://t.me/s/FabrizioRomanoTG/1",
                title="🚨 José Mourinho on criticism: “I don't understand, we won 12 of 14”",
                summary="", published_at=1_000_000, fetched_at=0, status=NewsStatus.SENT,
                entities=("Моуринью",), relevant=True)
            assert subjects(quote) == ["José Mourinho", "Моуринью"]
            about_him = story("m", "championat", "Моуринью ответил на критику болельщиков",
                              image="https://img.example/mourinho.jpg", offset=-3600)
            unrelated = story("u", "championat", "«Реал» обыграл «Бетис»",
                              image="https://img.example/real.jpg", offset=-60)
            await db.add_news([quote, about_him, unrelated])
            http = FakeHttp(files={"https://img.example/mourinho.jpg": jpeg_source(),
                                   "https://img.example/real.jpg": jpeg_source()})
            picture = await PhotoFinder(http, db).for_news(quote, ())
            assert picture is not None
            assert http.requested == ["https://img.example/mourinho.jpg"]
            assert http.searches == []  # the quote itself is not searched for

            # Nothing stored about him: a news search by the name.
            nobody = NewsRecord(
                id="y", source="romano", lang="en", url="https://t.me/s/FabrizioRomanoTG/2",
                title="🔴⚪️🐝 Yehor Yarmoliuk signs new long term deal at Brentford until 2033.",
                summary="", published_at=1_000_000, fetched_at=0, status=NewsStatus.SENT)
            article = "https://news.example/yarmoliuk"
            photo = "https://img.example/yarmoliuk.jpg"
            http = FakeHttp(files={photo: jpeg_source((1000, 700))},
                            pages={article: f'<meta property="og:image" content="{photo}">'},
                            results=[("Yarmoliuk extends Brentford stay", article),
                                     ("Brentford beat Fulham", "https://news.example/other")])
            picture = await PhotoFinder(http, db).subject_photo(nobody)
            assert picture is not None and picture.credit == "📷 Фото: news.example"
            assert http.searches == ["Yehor Yarmoliuk"]
            assert "https://news.example/other" not in http.pages_requested
        finally:
            await db.close()

    asyncio.run(scenario())


def test_a_photo_is_not_reused_for_the_next_post(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "used.sqlite3")
        try:
            def quote(news_id, title):
                return NewsRecord(id=news_id, source="romano", lang="ru",
                                  url=f"https://t.me/s/FabrizioRomanoTG/{news_id}", title=title,
                                  summary="", published_at=1_000_000, fetched_at=0,
                                  status=NewsStatus.SENT, entities=("Моуринью",), relevant=True)
            first = story("a", "championat", "Моуринью ответил на критику",
                          image="https://img.example/one.jpg", offset=-60)
            second = story("b", "soccerru", "Моуринью: «Мы можем выиграть ЛЧ»",
                           image="https://img.example/two.jpg", offset=-3600)
            aside = story("c", "soccerru", "Беллингем раскрыл прогноз Моуринью",
                          image="https://img.example/three.jpg", offset=-10)
            await db.add_news([first, second, aside])
            http = FakeHttp(files={"https://img.example/one.jpg": jpeg_source((900, 600)),
                                   "https://img.example/two.jpg": jpeg_source((1000, 700)),
                                   "https://img.example/three.jpg": jpeg_source((800, 600))})
            finder = PhotoFinder(http, db)
            one = await finder.for_news(quote("q1", "Моуринью: «Я не понимаю критики»"), ())
            two = await finder.for_news(quote("q2", "Моуринью: «Спасибо, мне не нужны лавры»"), ())
            assert one is not None and two is not None and one.data != two.data
            assert "https://img.example/three.jpg" not in http.requested  # a side mention
            # A new PhotoFinder (after a restart) still knows what was used.
            three = await PhotoFinder(http, db).for_news(quote("q3", "Моуринью: «Мы сильнее»"), ())
            assert three is None
        finally:
            await db.close()

    asyncio.run(scenario())
