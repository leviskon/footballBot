"""The «✍️ Сделать пост» flow with fake Telegram objects."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.cardmaker import DayPost
from bot.catalog import EPL, UCL
from bot.config import MOSCOW_TZ
from bot.espn import Match, TeamScore
from bot.handlers import _publish, _tweak_post, _write_post, show_today
from bot.keyboards import NewsAction
from bot.photos import Picture
from bot.storage import NewsRecord, NewsStatus
from bot.writer import LLMError, Post


class FakeMessage:
    _next_id = 100

    def __init__(self, text="", photo=None, reply_to=None):
        FakeMessage._next_id += 1
        self.message_id = FakeMessage._next_id
        self.chat = SimpleNamespace(id=1)
        self.text, self.caption, self.photo = text, None, photo
        self.reply_to_message = reply_to
        self.replies: list[FakeMessage] = []
        self.deleted = False
        self.markup = None
        self.albums: list[list[FakeMessage]] = []

    @property
    def html_text(self):
        return self.caption if self.caption is not None else self.text

    @property
    def reply_markup(self):
        return self.markup

    async def reply(self, text, **kwargs):
        message = FakeMessage(text, reply_to=self)
        self.replies.append(message)
        return message

    async def reply_photo(self, photo, caption=None, reply_markup=None, **kwargs):
        message = FakeMessage(photo=[SimpleNamespace(file_id="f")], reply_to=self)
        message.caption, message.markup, message.sent_photo = caption, reply_markup, photo
        self.replies.append(message)
        return message

    async def edit_text(self, text, reply_markup=None, **kwargs):
        self.text, self.markup = text, reply_markup

    async def edit_caption(self, caption=None, reply_markup=None, **kwargs):
        self.caption, self.markup = caption, reply_markup

    async def delete(self):
        self.deleted = True

    async def answer(self, text, **kwargs):
        message = FakeMessage(text)
        message.markup = kwargs.get("reply_markup")
        self.replies.append(message)

    async def answer_photo(self, photo, **kwargs):
        return await self.reply_photo(photo, **kwargs)

    async def answer_media_group(self, media, **kwargs):
        album = []
        for item in media:
            message = FakeMessage(photo=[SimpleNamespace(file_id="f")])
            message.caption, message.sent_photo = item.caption, item.media
            album.append(message)
        self.albums.append(album)
        return album

    async def edit_reply_markup(self, reply_markup=None, **kwargs):
        self.markup = reply_markup


class FakeCallback:
    def __init__(self):
        self.answers: list[str] = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text or "")


def today_app(groups, posts, failed=(), channel=True):
    day = datetime(2026, 12, 5, tzinfo=timezone.utc).date()
    calls = []

    async def overview(*, tz):
        assert tz == MOSCOW_TZ
        return day, groups, list(failed)

    async def day_posts(actual_day, actual_groups, tz, *, signature):
        calls.append((actual_day, actual_groups, tz, signature))
        return posts

    return SimpleNamespace(matches=SimpleNamespace(day_overview=overview),
                           cards=SimpleNamespace(day_posts=day_posts, calls=calls),
                           channel=object() if channel else None,
                           config=SimpleNamespace(tz=timezone.utc, post_signature="FUTERA"))


FIXTURE = Match("1", "eng.1", datetime(2026, 12, 4, 21, 30, tzinfo=timezone.utc),
                "post", "STATUS_FULL_TIME", True, "",
                TeamScore("1", "Chelsea", 2, None, True), TeamScore("2", "Liverpool", 1, None, False))


def test_today_sends_a_card_per_competition_with_the_channel_button():
    groups = [(UCL, [FIXTURE]), (EPL, [FIXTURE])]
    posts = [DayPost(UCL, b"ucl-card", "🏆 <b>Лига чемпионов</b>\n\nсписок\n\nFUTERA"),
             DayPost(EPL, b"epl-card", "🏴 <b>АПЛ</b>\n\nFUTERA")]
    app = today_app(groups, posts)
    request = FakeMessage("📅 Матчи сегодня")
    asyncio.run(show_today(request, app))

    ucl, epl = request.replies
    assert ucl.sent_photo.filename == "futera-ucl-2026-12-05.jpg"
    assert ucl.caption.startswith("🏆 <b>Лига чемпионов</b>")
    assert epl.sent_photo.filename == "futera-epl-2026-12-05.jpg"
    publish = NewsAction.unpack(ucl.markup.inline_keyboard[0][0].callback_data)
    assert publish.action == "pub" and epl.markup is not None
    assert app.cards.calls[0][2:] == (MOSCOW_TZ, "FUTERA")


def test_today_missing_card_and_partial_failure():
    posts = [DayPost(EPL, b"card", "🏴 <b>Расписание АПЛ на 5 декабря</b>"),
             DayPost(UCL, None, "🏆 <b>Лига чемпионов</b>\n\n<code>23:00</code> C — D")]
    request = FakeMessage("📅 Матчи сегодня")
    asyncio.run(show_today(request, today_app([(EPL, [FIXTURE])], posts, ["Бундеслига"],
                                              channel=False)))

    card, text_only, warning = request.replies
    assert card.caption == "🏴 <b>Расписание АПЛ на 5 декабря</b>"
    assert card.markup is None  # no channel configured
    assert text_only.text.endswith("C — D") and not hasattr(text_only, "sent_photo")
    assert "Расписание загружено не полностью: Бундеслига" in warning.text


def test_today_without_matches():
    request = FakeMessage("📅 Матчи сегодня")
    asyncio.run(show_today(request, today_app([], [])))
    assert request.replies[0].text == "📅 Сегодня матчей отслеживаемых турниров нет."


RECORD = NewsRecord(id="n1", source="sportsru", lang="ru", url="https://ru.example/1",
                    title="«Реал» продлил контракт", summary="", published_at=0, fetched_at=0,
                    status=NewsStatus.SENT, image="https://img.example/feed.jpg")


def make_app(*, fail=False, photo=b"\xff\xd8jpeg", channel=None):
    class Writer:
        calls = 0
        tweaks: list = []
        sources: list = []

        async def tweak_post(self, post, *, shorter, source="", record=None):
            self.tweaks.append((post, shorter))
            self.sources.append(source)
            if fail:
                raise LLMError("HTTP 429")
            return "✂️ НОВЫЙ ЗАГОЛОВОК\n\nКороче." if shorter else "🔥 ОСТРЕЕ\n\nОстро."

        async def news_post(self, record):
            Writer.calls += 1
            if fail:
                raise LLMError("HTTP 429")
            return Post(f"🚨 ВАРИАНТ {Writer.calls}\n\nТекст {Writer.calls}.", (record.image,))

    class Db:
        async def get_news(self, news_id):
            return RECORD if news_id == "n1" else None

    class Photos:
        def __init__(self):
            self.calls = []

        async def for_news(self, record, images):
            self.calls.append((record, images))
            return Picture(photo, "📷 Фото: news.example") if photo else None

    class Covers:
        def __init__(self):
            self.calls = []

        async def make(self, record, headline, photo):
            self.calls.append((record, headline, photo))
            return b"cover-jpeg"

    return SimpleNamespace(writer=Writer(), db=Db(), news_covers=Covers(), photos=Photos(),
                           cards=None, matches=None,
                           channel=channel,
                           config=SimpleNamespace(post_signature="⚽️ FUTERA"))


def test_news_post_is_sent_as_a_photo_and_rewritten_in_place():
    app = make_app()
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app))
    placeholder, post = news.replies
    assert placeholder.deleted
    assert post.sent_photo.filename == "futera-cover.jpg"
    assert post.caption.startswith("<b>🚨 ВАРИАНТ 1</b>")
    assert post.caption.endswith("⚽️ FUTERA\n📷 Фото: news.example\n\u2800")
    rewrite = NewsAction.unpack(post.markup.inline_keyboard[0][0].callback_data)
    assert rewrite == NewsAction(action="repostcov", item="n1")

    asyncio.run(_write_post(FakeCallback(), post, rewrite, app))
    assert post.caption.startswith("<b>🚨 ВАРИАНТ 1</b>") and "Текст 2." in post.caption
    assert post.caption.endswith("📷 Фото: news.example\n\u2800")
    assert app.news_covers.calls == [(RECORD, "🚨 ВАРИАНТ 1", b"\xff\xd8jpeg")]
    assert app.photos.calls == [(RECORD, (RECORD.image,))]


def test_tweak_rewrites_the_post_in_place():
    app = make_app()
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app))
    post = news.replies[1]
    markup = post.markup
    tweak_row = [NewsAction.unpack(b.callback_data).action for b in markup.inline_keyboard[1]]
    assert tweak_row == ["cut", "spice"]

    asyncio.run(_tweak_post(FakeCallback(), post, "cut", app))
    assert app.writer.tweaks[-1] == ("🚨 ВАРИАНТ 1\n\nТекст 1.", True)
    # The headline is drawn on the cover, so it stays; the credit and buttons stay too.
    assert post.caption.startswith("<b>🚨 ВАРИАНТ 1</b>\n\nКороче.")
    assert post.caption.endswith("⚽️ FUTERA\n📷 Фото: news.example\n\u2800")
    assert post.markup is markup
    assert app.writer.sources[-1] == "Заголовок: «Реал» продлил контракт"

    text_post = FakeMessage("<b>⚽️ ЗАГОЛОВОК</b>\n\nТекст с <b>фактом</b>.\n\n"
                            "<blockquote>«Цитата»\n— Автор</blockquote>\n\n⚽️ FUTERA\n\u2800")
    asyncio.run(_tweak_post(FakeCallback(), text_post, "spice", app))
    assert app.writer.tweaks[-1] == (
        "⚽️ ЗАГОЛОВОК\n\nТекст с **фактом**.\n\n> «Цитата»\n> — Автор", False)
    assert text_post.text == "<b>🔥 ОСТРЕЕ</b>\n\nОстро.\n\n⚽️ FUTERA\n\u2800"


def test_tweak_failure_keeps_the_post():
    app = make_app(fail=True)
    post = FakeMessage("<b>⚽️ ЗАГОЛОВОК</b>\n\nТекст.\n\n⚽️ FUTERA\n\u2800")
    asyncio.run(_tweak_post(FakeCallback(), post, "cut", app))
    assert post.text.startswith("<b>⚽️ ЗАГОЛОВОК</b>")
    assert post.replies[0].text.startswith("⚠️ Нейросети сейчас перегружены")


def test_post_written_without_the_article_comes_with_a_warning():
    app = make_app()

    async def thin_post(record):
        return Post("🚨 ЗАГОЛОВОК\n\nТекст.", (record.image,), thin=True,
                    problems=("цитата не на русском",))

    app.writer.news_post = thin_post
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app))
    post = news.replies[1]
    [warning] = post.replies
    assert warning.text.startswith("⚠️ Статья не скачалась")
    assert "не смогла исправить: цитата не на русском" in warning.text
    assert "Статья не скачалась" not in post.caption


def test_without_a_photo_the_post_is_text():
    app = make_app(photo=None)
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app))
    [placeholder] = news.replies
    assert not placeholder.deleted and placeholder.text.startswith("<b>🚨 ВАРИАНТ 1</b>")


def test_llm_failure_is_reported():
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"),
                            make_app(fail=True)))
    assert news.replies[0].text.startswith("⚠️ Не получилось написать пост")


def test_missing_news_and_missing_writer():
    callback = FakeCallback()
    asyncio.run(_write_post(callback, FakeMessage(), NewsAction(action="post", item="gone"),
                            make_app()))
    assert "удалена из базы" in callback.answers[0]
    app = make_app()
    app.writer = None
    callback = FakeCallback()
    asyncio.run(_write_post(callback, FakeMessage(), NewsAction(action="post", item="n1"), app))
    assert "Нейросеть не подключена" in callback.answers[0]


def test_text_post_retries_photo_search_on_another_version():
    app = make_app(photo=None)
    news = FakeMessage("новость")

    async def scenario():
        await _write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app)
        [draft] = news.replies
        rewrite = NewsAction.unpack(draft.markup.inline_keyboard[0][0].callback_data)
        await _write_post(FakeCallback(), draft, rewrite, app)
        assert draft.text.startswith("<b>🚨 ВАРИАНТ 2</b>")

    asyncio.run(scenario())
    assert app.photos.calls == [(RECORD, (RECORD.image,))] * 2
    assert app.news_covers.calls == []


def test_double_tap_during_news_lookup_creates_one_cover():
    app = make_app()
    news = FakeMessage("новость")
    action = NewsAction(action="post", item="n1")
    lookup = app.db.get_news
    make_cover = app.news_covers.make

    async def delayed_lookup(item):
        await asyncio.sleep(0)
        return await lookup(item)

    async def delayed_cover(*args, **kwargs):
        await asyncio.sleep(0)
        return await make_cover(*args, **kwargs)

    app.db.get_news = delayed_lookup
    app.news_covers.make = delayed_cover

    async def scenario():
        await asyncio.gather(_write_post(FakeCallback(), news, action, app),
                             _write_post(FakeCallback(), news, action, app))

    asyncio.run(scenario())
    assert app.news_covers.calls == [(RECORD, "🚨 ВАРИАНТ 1", b"\xff\xd8jpeg")]
    assert app.photos.calls == [(RECORD, (RECORD.image,))]


def test_wikipedia_credit_is_kept_in_every_version():
    app = make_app()
    post = FakeMessage(photo=[SimpleNamespace(file_id="existing")])
    post.caption = "🚨 ВАРИАНТ 1\n\nТекст.\n\n⚽️ FUTERA\n📷 Zafer / Wikimedia Commons, CC BY 4.0"
    asyncio.run(_write_post(FakeCallback(), post, NewsAction(action="repost", item="n1"), app))
    assert "Текст 1." in post.caption
    assert post.caption.endswith("📷 Zafer / Wikimedia Commons, CC BY 4.0\n\u2800")


class FakeChannel:
    name = "@futera"

    def __init__(self, error=None):
        self.error = error
        self.copied: list[tuple[int, int]] = []

    async def publish(self, from_chat_id, message_id):
        if self.error:
            raise self.error
        self.copied.append((from_chat_id, message_id))
        return 777

    def link(self, message_id):
        return f"https://t.me/futera/{message_id}"


def test_post_has_the_channel_button_and_publishes_once():
    channel = FakeChannel()
    app = make_app(channel=channel)
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app))
    post = news.replies[1]
    buttons = post.markup.inline_keyboard[0]
    assert [b.text for b in buttons] == ["🔄 Другой вариант", "📢 В канал"]

    async def edit_reply_markup(reply_markup=None):
        post.markup = reply_markup

    post.edit_reply_markup = edit_reply_markup
    callback = FakeCallback()
    asyncio.run(_publish(callback, post, app))
    assert channel.copied == [(1, post.message_id)]
    assert callback.answers == ["Опубликовано в канале ✅"]
    [[done]] = post.markup.inline_keyboard
    assert done.url == "https://t.me/futera/777"  # the buttons now point to the channel post


def test_without_a_channel_there_is_no_button_and_a_hint():
    news = FakeMessage("новость")
    app = make_app()
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"), app))
    assert [b.text for b in news.replies[1].markup.inline_keyboard[0]] == ["🔄 Другой вариант"]
    callback = FakeCallback()
    asyncio.run(_publish(callback, news.replies[1], app))
    assert "CHANNEL_ID" in callback.answers[0]


def test_publishing_error_is_explained():
    from aiogram.exceptions import TelegramForbiddenError

    app = make_app(channel=FakeChannel(TelegramForbiddenError(method=None, message="kicked")))
    callback = FakeCallback()
    asyncio.run(_publish(callback, FakeMessage(), app))
    assert "администратор" in callback.answers[0]


def test_error_message_has_no_channel_button():
    news = FakeMessage("новость")
    asyncio.run(_write_post(FakeCallback(), news, NewsAction(action="post", item="n1"),
                            make_app(fail=True, channel=FakeChannel())))
    assert [b.text for b in news.replies[0].markup.inline_keyboard[0]] == ["🔄 Другой вариант"]


def test_table_button_sends_the_card_with_the_channel_button():
    from bot.cardmaker import TablePost
    from bot.catalog import EPL, UCL, UEL
    from bot.handlers import _send_table
    from bot.net import FetchError

    calls = []

    async def table_post(league, day, *, signature):
        calls.append((league.key, signature))
        if league.key == "uel":
            raise FetchError("HTTP 500")
        photos = (b"top", b"bottom") if league.key == "ucl" else (b"table",)
        return TablePost(league, photos, f"<b>Таблица {league.short}</b>")

    app = SimpleNamespace(cards=SimpleNamespace(table_post=table_post), channel=object(),
                          config=SimpleNamespace(post_signature="FUTERA"))
    chooser = FakeMessage("🏆 Какую таблицу показать?")
    asyncio.run(_send_table(chooser, EPL, app))
    [card] = chooser.replies
    assert card.sent_photo.filename.startswith("futera-table-epl-")
    assert card.caption == "<b>Таблица АПЛ</b>"
    assert NewsAction.unpack(card.markup.inline_keyboard[0][0].callback_data).action == "pub"

    # 36 teams: two pictures as one album, the channel button in a note under it.
    asyncio.run(_send_table(chooser, UCL, app))
    [album] = chooser.albums
    assert [m.caption for m in album] == ["<b>Таблица Лига чемпионов</b>", None]
    note = chooser.replies[-1]
    assert "2 картинки одним альбомом" in note.text
    publish = NewsAction.unpack(note.markup.inline_keyboard[0][0].callback_data)
    assert publish.action == "puba"
    assert publish.item == ".".join(str(m.message_id) for m in album)

    asyncio.run(_send_table(chooser, UEL, app))
    assert chooser.replies[-1].text.startswith("⚠️ ESPN не отдал таблицу")
    assert calls == [("epl", "FUTERA"), ("ucl", "FUTERA"), ("uel", "FUTERA")]


def test_album_is_published_whole():
    from bot.channel import Channel

    class Bot:
        copied = None

        async def copy_messages(self, chat_id, from_chat_id, message_ids):
            Bot.copied = (chat_id, from_chat_id, message_ids)
            return [SimpleNamespace(message_id=70), SimpleNamespace(message_id=71)]

    note = FakeMessage("таблица")
    app = SimpleNamespace(channel=Channel(Bot(), "@futera"))
    asyncio.run(_publish(FakeCallback(), note, app, album=[12, 13]))
    assert Bot.copied == ("@futera", 1, [12, 13])
    assert note.markup.inline_keyboard[0][0].url == "https://t.me/futera/70"
