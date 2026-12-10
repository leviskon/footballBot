"""End-to-end tests of the news and match pipelines with fake network clients."""

import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email.utils import formatdate
from html import escape
from types import SimpleNamespace

import pytest

from bot.access import Access
from bot.classifier import Classifier
from bot.config import MOSCOW_TZ
from bot.espn import Match, TeamScore
from bot.matches import MatchService
from bot.net import FeedResponse, FetchError
from bot.news import FeedError, MAX_DELIVERY_ATTEMPTS, NewsCollector, parse_feed, story_groups
from bot.settings import BotSettings, SettingsStore
from bot.sources import SOURCE_BY_KEY, Source
from bot.storage import NewsRecord, NewsStatus, Storage

RU = Source("ru1", "Тест RU", "https://ru.example/rss", "ru")
RU2 = Source("ru2", "Тест RU 2", "https://ru2.example/rss", "ru")
EN = Source("en1", "Test EN", "https://en.example/rss", "en")


def rss(*items: tuple[str, str, float]) -> bytes:
    body = "".join(
        f"<item><title>{escape(title)}</title><link>{link}</link>"
        f"<description>{escape(title)} — подробности.</description>"
        f"<pubDate>{formatdate(ts, usegmt=True)}</pubDate></item>"
        for title, link, ts in items
    )
    return f'<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>' \
           f"<title>t</title>{body}</channel></rss>".encode()


def telegram_post(post_id: int, content: str, stamp: float, *, channel="FabrizioRomanoTG") -> str:
    published = datetime.fromtimestamp(stamp, timezone.utc).isoformat()
    return (f'<div class="tgme_widget_message js-widget_message" data-post="{channel}/{post_id}">'
            f'<div class="tgme_widget_message_text">{content}</div>'
            f'<div><a class="tgme_widget_message_date"><time datetime="{published}">09:00</time>'
            '</a></div></div>')


class FakeHttp:
    def __init__(self) -> None:
        self.feeds: dict[str, bytes] = {}
        self.broken: set[str] = set()

    async def fetch_feed(self, url: str) -> FeedResponse:
        if url in self.broken:
            raise FetchError("HTTP 503")
        return FeedResponse(False, self.feeds.get(url, rss()), "application/rss+xml")


async def make_collector(db: Storage, http: FakeHttp) -> NewsCollector:
    settings = SettingsStore(db)
    return NewsCollector(http, db, settings, Classifier(), max_age_hours=3, interval=60,
                         sources=(RU, RU2, EN))


def run(coro):
    return asyncio.run(coro)


def test_first_run_and_incremental_updates(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        http = FakeHttp()
        collector = await make_collector(db, http)
        now = time.time()

        titles = [
            "«Арсенал» продлил контракт с Сакой",
            "Райс пропустит матч с «Челси» из-за травмы",
            "Артета высказался о борьбе за титул",
            "«Арсенал» интересуется защитником «Бенфики»",
            "Одегор вернулся в общую группу",
            "Мерино признан игроком месяца в АПЛ",
        ]
        http.feeds[RU.url] = rss(*[
            (title, f"https://ru.example/a{i}", now - 900 + i) for i, title in enumerate(titles)
        ])
        report = await collector.collect()
        # English sources are off by default, so only the two Russian ones were fetched.
        assert report.sources_ok == 2
        assert report.queued == 3 and report.seeded == 3  # first-run sample of 3

        sent: list[str] = []

        async def send(record):
            sent.append(record.title)
            return True

        async def not_paused():
            return False

        assert await collector.deliver_pending(send, is_paused=not_paused) == 3
        assert len(sent) == 3

        # 2) Next cycle: relevant → queued, RPL → filtered, paraphrase → duplicate,
        #    old → expired, already known → ignored.
        http.feeds[RU2.url] = rss(
            ("«Барселона» обыграла «Бетис» со счётом 3:1", "https://ru2.example/1", now - 60),
            ("«Зенит» обыграл «Спартак» в РПЛ", "https://ru2.example/2", now - 50),
            ("«Реал» продлил контракт с Винисиусом до 2030 года", "https://ru2.example/3", now - 40),
            ("«Ливерпуль» уволил тренера", "https://ru2.example/old", now - 5 * 3600),
        )
        # RU2 was seeded in the first run (empty feed), so these are genuinely new.
        report = await collector.collect()
        statuses = {r.url.rsplit("/", 1)[1]: r.status for r in report.records}
        assert statuses == {"1": NewsStatus.PENDING, "2": NewsStatus.FILTERED,
                            "3": NewsStatus.PENDING, "old": NewsStatus.EXPIRED}

        http.feeds[RU.url] = rss(
            ("«Реал» и Винисиус продлили контракт до 2030 года", "https://ru.example/dup", now - 30),
        )
        report = await collector.collect()
        [record] = report.records
        assert record.status == NewsStatus.DUPLICATE and record.dup_of is not None

        # 3) Delivery failures: Telegram rejects → attempts grow → eventually «failed».
        async def reject(record):
            return False

        for _ in range(MAX_DELIVERY_ATTEMPTS):
            await collector.deliver_pending(reject, is_paused=not_paused)
        assert await db.count_news(status=NewsStatus.PENDING) == 0
        assert await db.count_news(status=NewsStatus.FAILED) == 2

        latest = await db.latest_news(10, {"laliga", "epl"})
        assert latest and all(r.relevant for r in latest)
        await db.close()

    run(scenario())


def test_enabling_a_language_seeds_its_sources(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        http = FakeHttp()
        collector = await make_collector(db, http)
        now = time.time()
        await collector.collect()  # first run with empty feeds

        http.feeds[EN.url] = rss(("Arsenal agree new deal with Saka", "https://en.example/1", now))
        await collector._settings.update(lambda s: s.langs.add("en"))
        await collector.forget_sources(lang="en")
        report = await collector.collect()
        [record] = report.records
        assert record.status == NewsStatus.SKIPPED  # old content of a new source is not sent

        http.feeds[EN.url] = rss(("Chelsea sack their manager", "https://en.example/2", now))
        report = await collector.collect()
        [record] = report.records
        assert record.status == NewsStatus.PENDING
        await db.close()

    run(scenario())


def test_failing_source_backs_off(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        http = FakeHttp()
        http.broken.add(RU.url)
        collector = await make_collector(db, http)
        report = await collector.collect()
        assert report.sources_failed == 1
        health = collector.health[RU.key]
        assert health.failures == 1 and health.retry_at > time.time()
        report = await collector.collect()  # still backing off → not even requested
        assert report.sources_failed == 0 and report.sources_ok == 1
        await db.close()

    run(scenario())


def test_romano_channel_uses_post_text_date_and_permalink():
    now = int(time.time())
    content = ('<b>🚨 Real Madrid &amp; Endrick</b><br/><br/>'
               'AC Milan asked about a loan. <a href="https://t.co/test">https://t.co/test</a><br/>'
               '— Fabrizio Romano (<a href="https://t.me/FabrizioRomano">@FabrizioRomano</a>)')
    page = telegram_post(21, content, now - 60)
    page += telegram_post(22, "📺 New YouTube Video Uploaded!<br>News from Barcelona", now)
    page += telegram_post(23, "Arsenal news", now, channel="AnotherChannel")
    page += telegram_post(24, "<a href='https://example.org'>https://example.org</a>", now)
    [item] = parse_feed(SOURCE_BY_KEY["romano"], page.encode(), "text/html", now)
    assert item.published_at == now - 60
    assert item.url == "https://t.me/FabrizioRomanoTG/21"
    assert item.title == "🚨 Real Madrid & Endrick"
    assert item.summary == "🚨 Real Madrid & Endrick\nAC Milan asked about a loan."
    [edited] = parse_feed(SOURCE_BY_KEY["romano"],
                          telegram_post(21, "Edited news", now).encode(), "text/html", now)
    assert edited.id == item.id
    with pytest.raises(FeedError):
        parse_feed(SOURCE_BY_KEY["romano"], b"<html>Service unavailable</html>", "text/html", now)


def test_record_keeps_football_entries_with_escaped_cdata():
    now = int(time.time())
    body = rss(
        ("<![CDATA[ Sporting bate o Benfica ]]> ", "https://www.record.pt/futebol/1", now),
        ("<![CDATA[ Lakers vencem Spurs ]]> ", "https://www.record.pt/basquetebol/2", now),
    )
    [item] = parse_feed(SOURCE_BY_KEY["record"], body, "application/rss+xml", now)
    assert item.title == "Sporting bate o Benfica"
    assert item.published_at == now


def test_bleacher_report_uses_its_world_football_tag():
    now = int(time.time())
    body = rss(("Chelsea sign a defender", "https://bleacherreport.com/articles/1", now),
               ("NFL Roundup", "https://bleacherreport.com/articles/2", now))
    body = body.replace(b"<item>", b"<item><category>World Football</category>", 1)
    [item] = parse_feed(SOURCE_BY_KEY["brfootball"], body, "application/rss+xml", now)
    assert item.title == "Chelsea sign a defender"


def test_news_sitemap_uses_publication_date_and_football_paths():
    now = int(time.time())
    stamp = datetime.fromtimestamp(now - 100, timezone.utc).isoformat()
    body = f'''<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
               xmlns:news="http://www.google.com/schemas/sitemap-news/0.9"
               xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">
      <url><loc>https://www.sport1.de/news/fussball/1</loc><news:news>
        <news:title>Bayern gewinnt</news:title><news:publication_date>{stamp}</news:publication_date>
        <news:keywords>Bundesliga, Bayern</news:keywords></news:news>
        <image:image><image:loc>https://images.example/1.jpg</image:loc></image:image></url>
      <url><loc>https://www.sport1.de/news/darts/2</loc><news:news><news:title>Darts</news:title>
        <news:publication_date>{stamp}</news:publication_date></news:news></url>
      <url><loc>https://www.sport1.de/news/fussball/3</loc><lastmod>{stamp}</lastmod></url>
    </urlset>'''
    [item] = parse_feed(SOURCE_BY_KEY["sport1"], body.encode(), "application/xml", now)
    assert item.title == "Bayern gewinnt" and item.published_at == now - 100
    assert item.image == "https://images.example/1.jpg" and item.tags == ("Bundesliga", "Bayern")


def test_espn_json_keeps_articles_and_skips_video():
    now = int(time.time())
    article = {
        "type": "Story", "headline": "Arsenal agree new deal with Saka",
        "description": "A five-year contract.",
        "published": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "links": {"web": {"href": "https://www.espn.com/soccer/story/_/id/1"}},
    }
    headline = {**article, "type": "HeadlineNews", "headline": "Arsenal confirm Saka's new deal"}
    body = json.dumps({"articles": [article, headline, {**article, "type": "Media"},
                                    {"type": "Story"}]}).encode()
    item, headline_item = parse_feed(SOURCE_BY_KEY["espn_news"], body, "application/json", now)
    assert item.summary == article["description"] and item.published_at == now
    assert headline_item.title == headline["headline"]
    with pytest.raises(FeedError):
        parse_feed(SOURCE_BY_KEY["espn_news"], b"{\"blocked\":true}", "application/json", now)


def test_featured_sources_seed_after_upgrade_and_respect_their_switch():
    async def scenario():
        db = await Storage.open(":memory:")
        try:
            await db.set_value("settings", {"langs": ["ru"]})
            await db.set_value("first_run_done", True)
            await db.set_value("seeded_sources", ["skysports"])
            sky = SOURCE_BY_KEY["skysports"]
            ornstein = SOURCE_BY_KEY["ornstein"]
            romano = SOURCE_BY_KEY["romano"]
            sources = (sky, ornstein, romano, EN)
            http = FakeHttp()
            settings = SettingsStore(db)
            collector = NewsCollector(http, db, settings, Classifier(), max_age_hours=3, interval=60,
                                      sources=sources)
            now = int(time.time())
            http.feeds = {
                sky.url: rss(("Arsenal agree new deal with Saka", "https://www.skysports.com/1", now)),
                ornstein.url: rss(("Chelsea appoint a new sporting director", "https://www.nytimes.com/1", now)),
                romano.url: telegram_post(21, "Real Madrid insist on keeping Endrick", now).encode(),
                EN.url: rss(("Liverpool confirm signing", "https://en.example/a", now)),
            }

            first = await collector.collect()
            assert first.sources_ok == 3 and first.seeded == 3 and first.queued == 0
            assert sky.seed_key in await db.get_value("seeded_sources")

            http.feeds[romano.url] += telegram_post(22, "Manchester United agree deal for Amorim", now).encode()
            second = await collector.collect()
            [record] = second.records
            assert record.source == "romano" and record.status == NewsStatus.PENDING
            assert (await collector.collect()).new == 0

            await settings.update(lambda s: setattr(s, "featured_news", False))
            reloaded = await SettingsStore(db).get()
            excluded = collector.inactive_sources(reloaded)
            assert excluded == {source.key for source in sources}
            assert (await collector.collect()).sources_ok == 0
            assert not await db.latest_news(5, reloaded.categories, excluded_sources=excluded)
            assert not await db.recent_fingerprints(0, excluded_sources=excluded)

            async def reject_unexpected_send(record):
                pytest.fail(f"Disabled source delivered news: {record.source}")

            async def not_paused():
                return False

            assert await collector.deliver_pending(reject_unexpected_send, is_paused=not_paused) == 0

            await collector.forget_sources(featured=True)
            await settings.update(lambda s: setattr(s, "featured_news", True))
            http.feeds[romano.url] = telegram_post(23, "Liverpool sign a new goalkeeper", now).encode()
            reenabled = await collector.collect()
            assert reenabled.seeded == 1 and reenabled.queued == 0
        finally:
            await db.close()

    run(scenario())


def test_settings_roundtrip_and_validation(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        store = SettingsStore(db)
        await store.update(lambda s: (s.categories.discard("epl"), s.langs.add("en")))
        fresh = SettingsStore(db)
        settings = await fresh.get()
        assert "epl" not in settings.categories and settings.langs == {"ru", "en"}
        await db.close()

    run(scenario())
    garbage = BotSettings.from_json({"categories": ["epl", "nope"], "langs": "ru", "paused": 1})
    assert garbage.categories == {"epl"} and garbage.langs == {"ru"} and garbage.paused is False


def test_owner_claim(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        access = Access(db, frozenset())
        await access.load()
        assert access.can_claim and access.recipients == ()
        assert await access.claim(111)
        assert not await access.claim(222)
        assert access.is_admin(111) and not access.is_admin(222)

        reloaded = Access(db, frozenset())
        await reloaded.load()
        assert reloaded.recipients == (111,)

        static = Access(db, frozenset({5, 3}))
        await static.load()
        assert static.recipients == (3, 5) and not static.can_claim
        await db.close()

    run(scenario())


# ---------------------------------------------------------------------- matches

def make_match(match_id: str, *, final: bool, kickoff: datetime) -> Match:
    return Match(
        id=match_id, league_code="eng.1", kickoff=kickoff,
        state="post" if final else "pre", status_name="STATUS_FULL_TIME" if final else "",
        completed=final, clock="90'",
        home=TeamScore("1", "Arsenal", 2 if final else None, None, final),
        away=TeamScore("2", "Chelsea", 1 if final else None, None, False),
    )


class FakeEspn:
    def __init__(self) -> None:
        self.matches: list[Match] = []

    async def matches_on(self, code, days):
        return [m for m in self.matches if m.league_code == code]

    async def scoreboard(self, code, day):
        return [m for m in self.matches if m.league_code == code]


def test_results_are_seeded_then_sent_once(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        settings = SettingsStore(db)
        await settings.update(lambda s: s.categories.intersection_update({"epl"}))
        espn = FakeEspn()
        service = MatchService(espn, db, settings, tz=timezone.utc, interval=60,
                               digest_time=datetime.now(timezone.utc).time())
        kickoff = datetime.now(timezone.utc) - timedelta(hours=2)
        espn.matches = [make_match("old", final=True, kickoff=kickoff)]

        sent: list[str] = []

        async def send(match, league):
            sent.append(f"{league.key}:{match.id}")
            return True

        assert await service.poll_results(send, force=True) == 0  # seeding
        espn.matches.append(make_match("new", final=True, kickoff=kickoff))
        espn.matches.append(make_match("later", final=False, kickoff=kickoff + timedelta(hours=3)))
        assert await service.poll_results(send, force=True) == 1
        assert await service.poll_results(send, force=True) == 0
        assert sent == ["epl:new"]
        assert await db.get_match("new") == ("epl", int(kickoff.timestamp()))
        found = await service.find_match("new")  # «✍️ Сделать пост» under the result
        assert found is not None and found[0].id == "new" and found[1].key == "epl"
        assert await service.find_match("unknown") is None

        # Digest: sent once per day, inside the window after DIGEST_TIME.
        digests: list[tuple] = []

        async def send_digest(day, groups):
            digests.append((day, [(league.key, len(matches)) for league, matches in groups]))
            return True

        assert await service.maybe_send_digest(send_digest)
        assert not await service.maybe_send_digest(send_digest)
        assert len(digests) == 1 and digests[0][1][0][0] == "epl"
        await db.close()

    run(scenario())


def test_live_match_polls_often_idle_rarely(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "t.sqlite3")
        service = MatchService(FakeEspn(), db, SettingsStore(db), tz=timezone.utc,
                               interval=60, digest_time=datetime.now(timezone.utc).time())
        now = time.time()
        live = replace(make_match("x", final=False, kickoff=datetime.now(timezone.utc)),
                       state="in")
        far = make_match("y", final=False,
                         kickoff=datetime.now(timezone.utc) + timedelta(days=2))
        assert service._next_delay([live], now) == 60
        assert service._next_delay([far], now) > 60
        await db.close()

    run(scenario())


def test_day_overview_keeps_partial_results_and_uses_the_local_midnight(tmp_path):
    async def scenario():
        db = await Storage.open(tmp_path / "schedule.sqlite3")
        try:
            settings = SettingsStore(db)
            await settings.update(lambda s: s.categories.intersection_update({"epl", "ligue1"}))
            local_tz = timezone(timedelta(hours=6))
            day = datetime(2026, 12, 5, tzinfo=local_tz)
            early = make_match("early", final=False, kickoff=day.astimezone(timezone.utc))
            later = make_match("later", final=False, kickoff=day + timedelta(hours=19))
            tomorrow = make_match("tomorrow", final=False, kickoff=day + timedelta(days=1))
            calls = set()

            class PartialEspn:
                async def scoreboard(self, code, query_day):
                    calls.add((code, query_day.day))
                    if code == "fra.1" and query_day.day == 4:
                        raise FetchError("HTTP 403")
                    if code == "fra.1":
                        return [replace(later, id="french", league_code=code)]
                    return [early, later, tomorrow]  # the same matches can appear on both pages

            service = MatchService(PartialEspn(), db, settings, tz=local_tz, interval=60,
                                   digest_time=day.time())
            actual_day, groups, failed = await service.day_overview(day.date())
            assert actual_day == day.date() and failed == ["Лига 1"]
            assert [(league.key, [m.id for m in matches]) for league, matches in groups] == [
                ("epl", ["early", "later"]), ("ligue1", ["french"]),
            ]
            assert calls == {("eng.1", 4), ("eng.1", 5), ("fra.1", 4), ("fra.1", 5)}

            actual_day, groups, failed = await service.day_overview(day.date(), tz=MOSCOW_TZ)
            assert actual_day == day.date() and failed == ["Лига 1"]
            assert [(league.key, [m.id for m in matches]) for league, matches in groups] == [
                ("epl", ["later", "tomorrow"]), ("ligue1", ["french"]),
            ]
        finally:
            await db.close()

    run(scenario())


def test_topic_pages_are_skipped():
    source = replace(RU, skip_urls=r"_DN-\d+\.html")
    now = int(time.time())
    body = rss(("Real Madrid", "https://site.example/football/real-madrid_DN-2023.html", now),
               ("«Реал» продлил контракт с Вальверде", "https://site.example/news/1", now))
    assert [c.title for c in parse_feed(source, body, "application/rss+xml", now)] == [
        "«Реал» продлил контракт с Вальверде"]


def test_latest_button_never_repeats_news(tmp_path):
    from datetime import time as dtime
    from pathlib import Path

    from bot.app import App
    from bot.config import Config

    class FakeNotifier:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, chat_id, text, *, keyboard=None, preview_url=None):
            self.sent.append(preview_url)
            return SimpleNamespace(chat=SimpleNamespace(id=chat_id), message_id=len(self.sent))

        async def broadcast(self, text, *, keyboard=None, preview_url=None):
            self.sent.append(preview_url)
            return True

    async def scenario():
        db = await Storage.open(tmp_path / "bot.sqlite3")
        config = Config(bot_token="", admin_ids=frozenset({1}), tz=timezone.utc, tz_name="UTC",
                        db_path=Path(tmp_path), log_dir=Path(tmp_path), log_level="INFO",
                        news_interval=60, matches_interval=60, max_news_age_hours=3,
                        digest_time=dtime(9), request_timeout=5)
        app = App(config, bot=None, db=db, http=FakeHttp())
        app.notifier = notifier = FakeNotifier()

        now = int(time.time())
        http = FakeHttp()
        http.feeds[RU.url] = rss(
            ("«Реал» продлил контракт с Вальверде до 2031 года", "https://ru.example/a", now - 60),
            ("«Барселона» обыграла «Севилью» в матче Ла Лиги", "https://ru.example/b", now - 50),
        )
        app.collector = await make_collector(db, http)
        await app.collector.collect()  # first run: stories are remembered (some queued as a sample)

        assert await app.send_latest(1, 5) == 2
        first = list(notifier.sent)
        assert sorted(first) == ["https://ru.example/a", "https://ru.example/b"]

        # Pressing the button again shows nothing, and regular delivery does not repeat them.
        assert await app.send_latest(1, 5) == 0
        await app.news_cycle()
        assert notifier.sent == first
        await db.close()

    run(scenario())


def test_disabling_source_hides_previously_collected_news():
    async def scenario():
        db = await Storage.open(":memory:")
        try:
            collector = NewsCollector(FakeHttp(), db, SettingsStore(db), Classifier(),
                                      max_age_hours=3, interval=60)
            assert {source.lang for source in collector.sources} == {"ru", "en", "es"}
            assert {source.key for source in collector.sources if source.lang == "ru"} == {
                "championat", "soccerru", "rambler",
            }

            enabled = NewsRecord("active", "championat", "ru", "https://championat.example/1",
                                 "Новость", "", 100, 100, NewsStatus.PENDING,
                                 categories=("epl",), relevant=True)
            disabled = [
                replace(enabled, id=source.key, source=source.key, lang=source.lang,
                        url=f"https://{source.key}.example/1")
                for source in SOURCE_BY_KEY.values() if not source.enabled
            ]
            delivered = replace(disabled[0], id="delivered", status=NewsStatus.SENT)
            await db.add_news([enabled, delivered, *disabled])

            assert [story.id for story in await db.pending_news(5)] == ["active"]
            assert [story.id for story in await db.latest_news(5, {"epl"})] == ["active"]
            assert [story.id for story in await db.news_between(0, 200)] == ["active"]
            assert await db.count_news(status=NewsStatus.PENDING) == 1
            assert {story_id for story_id, _, _ in await db.recent_fingerprints(0)} == {
                "active", "delivered",
            }
            assert await db.get_news("delivered") is not None
        finally:
            await db.close()

    run(scenario())


def test_feed_item_picture_is_kept():
    now = int(time.time())
    body = (
        '<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">'
        "<channel><title>t</title>"
        "<item><title>«Реал» продлил контракт</title><link>https://ru.example/a</link>"
        '<media:thumbnail url="https://img.example/small.jpg" width="240"/>'
        '<media:content url="https://img.example/big.jpg" medium="image" width="1200"/></item>'
        "<item><title>«Барселона» выиграла</title><link>https://ru.example/b</link>"
        '<enclosure url="https://img.example/enc.jpg" type="image/jpeg" length="1"/></item>'
        "<item><title>«Бавария» сыграла</title><link>https://ru.example/c</link>"
        "<description>&lt;p&gt;&lt;img src=\"/i/c.png\"&gt;Текст&lt;/p&gt;</description></item>"
        "<item><title>Без картинки</title><link>https://ru.example/d</link></item>"
        "</channel></rss>"
    ).encode()
    images = [c.image for c in parse_feed(RU, body, "application/rss+xml", now)]
    assert images == ["https://img.example/big.jpg", "https://img.example/enc.jpg",
                      "https://ru.example/i/c.png", ""]


def test_old_database_gets_the_image_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE news (id TEXT PRIMARY KEY, source TEXT NOT NULL, lang TEXT NOT NULL,"
                 " url TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',"
                 " categories TEXT NOT NULL DEFAULT '', entities TEXT NOT NULL DEFAULT '',"
                 " fingerprint TEXT NOT NULL DEFAULT '', relevant INTEGER NOT NULL DEFAULT 0,"
                 " status TEXT NOT NULL, dup_of TEXT, attempts INTEGER NOT NULL DEFAULT 0,"
                 " published_at INTEGER NOT NULL, fetched_at INTEGER NOT NULL, sent_at INTEGER)")
    conn.execute("INSERT INTO news(id, source, lang, url, title, status, published_at, fetched_at)"
                 " VALUES('x', 'ru1', 'ru', 'https://ru.example/x', 'Старая', 'sent', 1, 1)")
    conn.commit()
    conn.close()

    async def scenario():
        db = await Storage.open(path)
        record = await db.get_news("x")
        assert record is not None and record.title == "Старая" and record.image == ""
        await db.close()

    run(scenario())


def test_finished_match_comes_as_a_ready_post(tmp_path):
    from datetime import time as dtime
    from pathlib import Path
    from types import SimpleNamespace

    from bot.app import App
    from bot.config import Config
    from bot.catalog import EPL
    from bot.keyboards import NewsAction
    from bot.writer import LLMError

    class FakeNotifier:
        def __init__(self) -> None:
            self.photos: list[tuple] = []

        async def broadcast_photo(self, photo, caption=None, *, keyboard=None):
            self.photos.append((photo, caption, keyboard))
            return True

    class FakeWriter:
        def __init__(self, answer=None):
            self.answer, self.prompts = answer, []

        async def match_post(self, result_text):
            self.prompts.append(result_text)
            if self.answer is None:
                raise LLMError("HTTP 429", quota=True)
            return self.answer

    async def make_card(match, league):
        return b"card"

    async def scenario():
        db = await Storage.open(tmp_path / "bot.sqlite3")
        config = Config(bot_token="", admin_ids=frozenset({1}), tz=timezone.utc, tz_name="UTC",
                        db_path=Path(tmp_path), log_dir=Path(tmp_path), log_level="INFO",
                        news_interval=60, matches_interval=60, max_news_age_hours=3,
                        digest_time=dtime(9), request_timeout=5,
                        post_signature="[FUTERA](https://t.me/futeraball)")
        try:
            await check(App(config, bot=None, db=db, http=FakeHttp()))
        finally:
            await db.close()

    async def check(app):
        app.notifier = notifier = FakeNotifier()
        app.cards = SimpleNamespace(make=make_card)
        app.channel = object()
        match = make_match("401", final=True, kickoff=datetime.now(timezone.utc))

        app.writer = writer = FakeWriter("🏴 «АРСЕНАЛ» ВЫРВАЛ ПОБЕДУ — 2:1\n\n⚽️ Текст.")
        assert await app._send_result(match, EPL)
        photo, caption, keyboard = notifier.photos[-1]
        assert photo == b"card" and caption.startswith("<b>🏴 «АРСЕНАЛ» ВЫРВАЛ ПОБЕДУ — 2:1</b>")
        assert '<a href="https://t.me/futeraball">FUTERA</a>' in caption
        actions = [NewsAction.unpack(b.callback_data) for b in keyboard.inline_keyboard[0]]
        assert actions == [NewsAction(action="rempost", item="401"),
                           NewsAction(action="pub", item="-")]
        assert "Arsenal" in writer.prompts[0] or "Арсенал" in writer.prompts[0]

        app.writer = FakeWriter(None)  # the models are out of quota: the plain result
        assert await app._send_result(match, EPL)
        _, caption, keyboard = notifier.photos[-1]
        assert caption.startswith("🏁 <b>АПЛ</b> · финальный счёт")
        assert NewsAction.unpack(keyboard.inline_keyboard[0][0].callback_data).action == "mpost"

    run(scenario())


def test_story_groups_join_copies_transitively():
    groups = story_groups([("a", "s1", None), ("b", "s2", "a"), ("c", "s3", "b"),
                           ("d", "s2", "a"), ("e", "s1", None)])
    assert groups["c"] is groups["a"]
    assert groups["a"].ids == {"a", "b", "c", "d"} and groups["a"].sources == {"s1", "s2", "s3"}
    assert groups["e"].sources == {"s1"}


def test_a_story_becomes_hot_when_other_outlets_repeat_it(tmp_path):
    from datetime import time as dtime
    from pathlib import Path

    from bot.app import App
    from bot.config import Config

    class FakeNotifier:
        def __init__(self) -> None:
            self.sent: list[tuple[str, object]] = []
            self.edits: list[tuple[int, int, str, object]] = []

        async def broadcast_messages(self, text, *, keyboard=None, preview_url=None):
            self.sent.append((text, keyboard))
            return [SimpleNamespace(chat=SimpleNamespace(id=1), message_id=len(self.sent))]

        async def edit_text(self, chat_id, message_id, text, *, keyboard=None, preview_url=None):
            self.edits.append((chat_id, message_id, text, keyboard))
            return True

    async def scenario():
        db = await Storage.open(tmp_path / "hot.sqlite3")
        config = Config(bot_token="", admin_ids=frozenset({1}), tz=timezone.utc, tz_name="UTC",
                        db_path=Path(tmp_path), log_dir=Path(tmp_path), log_level="INFO",
                        news_interval=60, matches_interval=60, max_news_age_hours=3,
                        digest_time=dtime(9), request_timeout=5, hot_sources=2)
        try:
            app = App(config, bot=None, db=db, http=FakeHttp())
            app.notifier = notifier = FakeNotifier()
            http = FakeHttp()
            app.collector = await make_collector(db, http)
            await app.news_cycle()  # both feeds are empty: they are remembered as seen

            now = time.time()
            http.feeds[RU.url] = rss(
                ("«Реал» продлил контракт с Винисиусом до 2030 года", "https://ru.example/v", now - 60))
            await app.news_cycle()
            [(text, _)] = notifier.sent
            assert "Горячее" not in text
            await db.update_news_message(1, 1, taken=True)

            http.feeds[RU2.url] = rss(
                ("«Реал» и Винисиус продлили контракт до 2030 года", "https://ru2.example/v", now - 30))
            await app.news_cycle()
            assert len(notifier.sent) == 1  # the copy itself is not sent
            [(chat_id, message_id, text, keyboard)] = notifier.edits
            assert (chat_id, message_id) == (1, 1)
            assert text.startswith("🔥 <b>Горячее</b> · пишут 2 источника\n")
            assert keyboard.inline_keyboard[-1][0].text == "✅ Взято"

            await app.news_cycle()  # nothing new: the message is not edited again
            assert len(notifier.edits) == 1
        finally:
            await db.close()

    run(scenario())
