import asyncio
from dataclasses import replace
from datetime import timezone

import pytest

from bot.keyboards import NewsAction, match_keyboard, news_keyboard, post_keyboard
from bot.net import FetchError
from bot.render import CAPTION_LIMIT, fit_post, plain_len, render_post
from bot.storage import NewsRecord, NewsStatus
from bot.writer import (
    LLMError, PostWriter, clean_post, extract_article, extract_image, news_prompt, parse_json_object,
)

RECORD = NewsRecord(
    id="abc123", source="sportsru", lang="ru", url="https://www.sports.ru/news/1",
    title="«Реал» продлил контракт с Вальверде", summary="До 2031 года.",
    published_at=0, fetched_at=0, status=NewsStatus.SENT,
)


class FakeHttp:
    def __init__(self, html: str = "", broken: bool = False) -> None:
        self.html, self.broken = html, broken

    async def fetch_text(self, url, *, timeout=None):
        if self.broken:
            raise FetchError("HTTP 403")
        return self.html


class FakeProvider:
    def __init__(self, name, answer=None, error=None):
        self.name, self.answer, self.error = name, answer, error
        self.prompts: list[str] = []

    async def generate(self, system, prompt):
        self.prompts.append(prompt)
        if self.error:
            raise LLMError(self.error)
        return self.answer


def test_extract_article_prefers_article_paragraphs():
    html = """<html><body><nav><p>Главная · Новости · Матчи · Трансферы · Видео</p></nav>
    <p>Подпишитесь на рассылку, чтобы первыми узнавать все новости футбола!</p>
    <article><h1>Заголовок</h1>
    <p>«Реал» и Федерико Вальверде договорились о новом контракте до 2031 года.</p>
    <p>Коротко.</p>
    <p>Отступные составят миллиард евро, зарплата уругвайца вырастет до уровня лидеров.</p>
    <script>var x = "<p>не текст статьи, а код скрипта на странице</p>";</script>
    </article><footer><p>© Все права защищены. Перепечатка запрещена без разрешения.</p></footer>
    </body></html>"""
    assert extract_article(html) == (
        "«Реал» и Федерико Вальверде договорились о новом контракте до 2031 года.\n"
        "Отступные составят миллиард евро, зарплата уругвайца вырастет до уровня лидеров."
    )


def test_clean_post_strips_markdown_and_hashtags():
    raw = "```\n**🚨 ВАЛЬВЕРДЕ ОСТАЁТСЯ**\n\n\n\nТекст *поста*.\n\n#Реал #Вальверде\n```"
    assert clean_post(raw) == "🚨 ВАЛЬВЕРДЕ ОСТАЁТСЯ\n\nТекст поста."


def test_render_post_bold_headline_and_signature():
    text = render_post("🚨 «РЕАЛ» & ВАЛЬВЕРДЕ\n\nТекст <поста>.", "⚽️ FUTERA | Футбол")
    assert text == ("<b>🚨 «РЕАЛ» &amp; ВАЛЬВЕРДЕ</b>\n\nТекст &lt;поста&gt;."
                    "\n\n⚽️ FUTERA | Футбол\n\u2800")
    assert render_post("ЗАГОЛОВОК") == "<b>ЗАГОЛОВОК</b>"


def test_signature_with_hidden_link():
    signature = "[FUTERA](https://t.me/futeraball)"
    text = render_post("🚨 ЗАГОЛОВОК\n\nТекст.", signature)
    assert text.endswith('\n\n<a href="https://t.me/futeraball">FUTERA</a>\n\u2800')
    assert render_post("ЗАГОЛОВОК", "<b> & [ФУТЕРА](https://t.me/x?a=1&b=2)") == (
        '<b>ЗАГОЛОВОК</b>\n\n&lt;b&gt; &amp; '
        '<a href="https://t.me/x?a=1&amp;b=2">ФУТЕРА</a>\n\u2800')
    # the caption limit counts the visible word, not the hidden URL
    body = "Слово " * 160
    fitted = fit_post(f"ЗАГОЛОВОК\n\n{body.strip()}.", signature)
    assert plain_len(fitted) <= CAPTION_LIMIT and fitted.endswith(">FUTERA</a>\n\u2800")


def test_render_post_bold_and_quote():
    text = render_post("🚨 ЗАГОЛОВОК\n\n💰 Сумма — **100 млн €**.\n\n> «Цитата»\n> — Автор", "FUTERA")
    assert text == ("<b>🚨 ЗАГОЛОВОК</b>\n\n💰 Сумма — <b>100 млн €</b>.\n\n"
                    "<blockquote>«Цитата»\n— Автор</blockquote>\n\nFUTERA\n\u2800")


def test_clean_post_keeps_short_bold_and_quote_lines():
    raw = ("**🚨 ЗАГОЛОВОК**\n\n💰 Сумма — ** 100 млн € **, *курсив*.\n\n"
           "**" + "Целое предложение жирным, которое выделять не надо совсем никак. " + "**\n\n"
           "> «Цитата»\n> — Автор")
    assert clean_post(raw) == ("🚨 ЗАГОЛОВОК\n\n💰 Сумма — **100 млн €**, курсив.\n\n"
                               "Целое предложение жирным, которое выделять не надо совсем никак.\n\n"
                               "> «Цитата»\n> — Автор")


def test_falls_back_to_the_next_provider():
    busy = FakeProvider("Gemini", error="HTTP 503 overloaded")
    groq = FakeProvider("Groq", answer="❗️ ПОСТ\n\nТекст.")
    writer = PostWriter(FakeHttp("<article><p>" + "Текст статьи. " * 10 + "</p></article>"),
                        [busy, groq])
    assert asyncio.run(writer.news_post(RECORD)).text == "❗️ ПОСТ\n\nТекст."
    assert busy.prompts and groq.prompts
    assert "Текст статьи." in groq.prompts[0] and "Sports.ru" in groq.prompts[0]


def test_all_providers_failing_raises():
    writer = PostWriter(FakeHttp(broken=True),
                        [FakeProvider("A", error="HTTP 429"), FakeProvider("B", answer="  ")])
    with pytest.raises(LLMError, match="A: HTTP 429; B: пустой ответ"):
        asyncio.run(writer.news_post(RECORD))


def test_article_download_failure_uses_the_summary():
    provider = FakeProvider("A", answer="ПОСТ")
    asyncio.run(PostWriter(FakeHttp(broken=True), [provider]).news_post(RECORD))
    assert provider.prompts == [news_prompt(RECORD, "", thin=True)]
    assert "До 2031 года." in provider.prompts[0]
    assert "скачать не удалось" in provider.prompts[0]


def test_untranslated_quote_and_source_site_are_fixed():
    from bot.writer import post_problems

    spanish = ("😳 ЛАУДРУП СОМНЕВАЕТСЯ В КРИСТЕНСЕНЕ\n\n🗣 Микаэль Лаудруп высказался о травмах.\n\n"
               "> «Lo triste es que sabes lo que te puede aportar cuando está en condiciones»\n"
               "> — Michael Laudrup\n\n🗞 Об этом сообщает Sport со ссылкой на Viaplay.")
    problems = post_problems(spanish, "Sport")
    assert len(problems) == 3
    assert problems[0].startswith("цитата не на русском")
    assert "Michael Laudrup" in problems[1] and "«Sport»" in problems[2]

    fixed = ("😳 ЛАУДРУП СОМНЕВАЕТСЯ В КРИСТЕНСЕНЕ\n\n🗣 Микаэль Лаудруп высказался о травмах.\n\n"
             "> «Грустно, что ты знаешь, что он может дать, когда здоров»\n> — Микаэль Лаудруп"
             "\n\n🗞 Об этом сообщает Viaplay.")
    assert post_problems(fixed, "Sport") == []
    assert post_problems("ЗАГОЛОВОК\n\nИгрок перешёл в «Реал Мадрид» из Manchester City.", "AS") == []

    first = FakeProvider("A", answer=spanish)
    writer = PostWriter(FakeHttp(html=""), [first])
    answers = iter([spanish, fixed])

    async def generate(system, prompt):
        first.prompts.append(prompt)
        return next(answers)

    first.generate = generate
    record = replace(RECORD, source="sportes")
    post = asyncio.run(writer.news_post(record))
    assert post.text == fixed and post.problems == ()
    assert "Исправь" not in first.prompts[0] and "цитата не на русском" in first.prompts[1]


def test_problems_that_stay_are_reported():
    from bot.writer import FIX_ATTEMPTS

    bad = "ЗАГОЛОВОК\n\n> «It is a very sad situation for everyone»\n> — Пеп Гвардиола"
    provider = FakeProvider("A", answer=bad)
    post = asyncio.run(PostWriter(FakeHttp(html=""), [provider]).news_post(RECORD))
    assert len(provider.prompts) == 1 + FIX_ATTEMPTS
    assert post.problems and post.problems[0].startswith("цитата не на русском")


def test_romano_post_uses_the_collected_text_without_fetching_telegram_again():
    class NoDownloadHttp(FakeHttp):
        async def fetch_text(self, url, *, timeout=None):
            pytest.fail(f"Unexpected download: {url}")

    record = replace(RECORD, source="romano", lang="en", url="https://t.me/FabrizioRomanoTG/21",
                     title="Real Madrid confirm the deal", summary="Real Madrid confirm the deal. Terms are set.")
    provider = FakeProvider("A", answer="РЕАЛ ПОДТВЕРДИЛ СДЕЛКУ")
    post = asyncio.run(PostWriter(NoDownloadHttp(), [provider]).news_post(record))
    assert post.text == "РЕАЛ ПОДТВЕРДИЛ СДЕЛКУ"
    assert "Фабрицио Романо" in provider.prompts[0]
    assert f"Текст публикации: {record.summary}" in provider.prompts[0]


def test_post_buttons():
    with_post = news_keyboard("abc123", "https://x.example", post=True).inline_keyboard
    assert with_post[0][0].url == "https://x.example"  # the source link stays first
    assert NewsAction.unpack(with_post[1][0].callback_data) == NewsAction(action="post",
                                                                           item="abc123")
    assert len(news_keyboard("abc123", "https://x.example").inline_keyboard) == 2
    assert NewsAction.unpack(match_keyboard("401861194").inline_keyboard[0][0].callback_data) == \
        NewsAction(action="mpost", item="401861194")

    def unpack(markup):
        return NewsAction.unpack(markup.inline_keyboard[0][0].callback_data)

    assert unpack(post_keyboard(news_id="abc123")) == NewsAction(action="repost", item="abc123")
    assert unpack(post_keyboard(match_id="401")) == NewsAction(action="rempost", item="401")
    assert unpack(post_keyboard()) == NewsAction(action="rempost", item="0")


def test_failed_provider_rests_and_goes_last():
    busy = FakeProvider("Busy", error="HTTP 503")
    ok = FakeProvider("Ok", answer="ПОСТ")
    writer = PostWriter(FakeHttp(), [busy, ok])
    asyncio.run(writer.news_post(RECORD))
    asyncio.run(writer.news_post(RECORD))
    assert len(busy.prompts) == 1 and len(ok.prompts) == 2  # the second post did not wait


def test_news_post_carries_the_article_photo():
    html = ('<html><head><meta content="/img/valverde.jpg" property="og:image">'
            '</head><body><p>' + "Текст статьи. " * 10 + "</p></body></html>")
    post = asyncio.run(PostWriter(FakeHttp(html), [FakeProvider("A", answer="ПОСТ")])
                       .news_post(RECORD))
    assert post.images == ("https://www.sports.ru/img/valverde.jpg",)


def test_extract_image_priorities():
    html = """<meta name="twitter:image" content="https://cdn.example/tw.jpg">
              <meta property='og:image' content='https://cdn.example/og.jpg?w=1200&amp;h=630'>"""
    assert extract_image(html, "https://site.example/a") == "https://cdn.example/og.jpg?w=1200&h=630"
    assert extract_image("<p>нет картинки</p>", "https://site.example/a") is None


def test_fit_post_respects_the_caption_limit():
    short = "🚨 ЗАГОЛОВОК\n\nПервый абзац.\n\nВторой абзац."
    assert fit_post(short, "⚽️ FUTERA") == render_post(short, "⚽️ FUTERA")

    long = "🚨 ЗАГОЛОВОК\n\n" + "\n\n".join(["Предложение номер один. " * 12] * 4)
    fitted = fit_post(long, "⚽️ FUTERA | Больше, чем просто футбол.")
    assert plain_len(fitted) <= CAPTION_LIMIT
    assert fitted.startswith("<b>🚨 ЗАГОЛОВОК</b>") and fitted.endswith("просто футбол.\n\u2800")

    one_huge_paragraph = "ЗАГОЛОВОК\n" + "Очень длинное предложение без конца " * 60
    assert plain_len(fit_post(one_huge_paragraph, "подпись")) <= CAPTION_LIMIT


def test_parse_json_object_from_a_fenced_answer():
    assert parse_json_object('```json\n{"Florian Wirtz": "Вирц"}\n```') == {"Florian Wirtz": "Вирц"}
    with pytest.raises(LLMError):
        parse_json_object("Не знаю")


def test_feed_picture_is_the_fallback():
    record = replace(RECORD, image="https://img.example/feed.jpg")
    post = asyncio.run(PostWriter(FakeHttp(broken=True), [FakeProvider("A", answer="ПОСТ")])
                       .news_post(record))
    assert post.images == ("https://img.example/feed.jpg",)


class SlowProvider(FakeProvider):
    def __init__(self, name, answer, delay):
        super().__init__(name, answer=answer)
        self.delay = delay
        self.cancelled = False

    async def generate(self, system, prompt):
        self.prompts.append(prompt)
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return self.answer


def test_slow_provider_gets_company(monkeypatch):
    import time

    import bot.writer

    monkeypatch.setattr(bot.writer, "HEDGE_SEC", 0.1)
    slow = SlowProvider("Slow", "МЕДЛЕННЫЙ ПОСТ", delay=2)
    quick = SlowProvider("Quick", "БЫСТРЫЙ ПОСТ", delay=0.05)
    writer = PostWriter(FakeHttp(), [slow, quick])

    async def scenario():
        started = time.monotonic()
        post = await writer.news_post(RECORD)
        return post, time.monotonic() - started

    post, took = asyncio.run(scenario())
    assert post.text == "БЫСТРЫЙ ПОСТ" and took < 1
    assert slow.cancelled  # the loser of the race is not left running


def test_quick_answer_asks_nobody_else(monkeypatch):
    import bot.writer

    monkeypatch.setattr(bot.writer, "HEDGE_SEC", 0.5)
    first = SlowProvider("First", "ПОСТ", delay=0.01)
    second = SlowProvider("Second", "ДРУГОЙ", delay=0.01)
    assert asyncio.run(PostWriter(FakeHttp(), [first, second]).news_post(RECORD)).text == "ПОСТ"
    assert second.prompts == []


def test_render_post_quotes_bold_and_escaping():
    post = ("🚨 **МУСИАЛУ** МОГУТ ПРОДАТЬ\n\n"
            "💰 «Бавария» допускает продажу **Мусиалы** & <не только>.\n\n"
            "> «Это нельзя исключать. **Мы** подозреваем…»\n"
            "> — Карл-Хайнц Румменигге, Sky Sports\n"
            "🩺 Диагноз — **абсансы**.\n"
            "Строка с непарной ** звёздочкой.\n\n"
            "«Старая цитата» — Моуринью\n\n"
            "> «" + "Очень длинная цитата. " * 15 + "»")
    assert render_post(post) == (
        "<b>🚨 МУСИАЛУ МОГУТ ПРОДАТЬ</b>\n\n"
        "💰 «Бавария» допускает продажу <b>Мусиалы</b> &amp; &lt;не только&gt;.\n\n"
        "<blockquote>«Это нельзя исключать. Мы подозреваем…»\n"
        "— Карл-Хайнц Румменигге, Sky Sports</blockquote>\n\n"
        "🩺 Диагноз — <b>абсансы</b>.\nСтрока с непарной  звёздочкой.\n\n"
        "<blockquote>«Старая цитата»\n— Моуринью</blockquote>\n\n"
        "<blockquote expandable>«" + ("Очень длинная цитата. " * 15).strip() + "»</blockquote>")


def test_quote_credit_without_mark_and_inner_quotes():
    assert render_post("ЗАГОЛОВОК\n\n> «Реал» сильнее, чем «Барселона»\n— Анчелотти") == (
        "<b>ЗАГОЛОВОК</b>\n\n<blockquote>«„Реал“ сильнее, чем „Барселона“»\n— Анчелотти"
        "</blockquote>")


def test_post_from_html_restores_the_writer_format():
    from bot.render import post_from_html

    post = ("🔥 АРТЕТА ВСТУПИЛСЯ ЗА САКУ\n\n🗣 Тренер ответил на критику после **0:2**.\n\n"
            "> «Букайо — один из лучших. Это ничего не меняет»\n> — Микель Артета")
    signature = "[FUTERA](https://t.me/futeraball)"
    sent = fit_post(post, signature + "\n📷 Фото: Getty")
    assert post_from_html(sent, signature) == (post, "📷 Фото: Getty")
    assert post_from_html(render_post(post), "") == (post, "")
    assert post_from_html(render_post("ЗАГОЛОВОК\n\nТекст & <код>", signature), signature) == (
        "ЗАГОЛОВОК\n\nТекст & <код>", "")


def test_tweak_asks_for_the_same_post_edited():
    provider = FakeProvider("A", answer="✂️ КОРОЧЕ\n\nСуть.")
    writer = PostWriter(FakeHttp(), [provider])
    assert asyncio.run(writer.tweak_post("ЗАГОЛОВОК\n\nТекст.", shorter=True)) == "✂️ КОРОЧЕ\n\nСуть."
    assert "Сократи" in provider.prompts[0] and provider.prompts[0].endswith("ЗАГОЛОВОК\n\nТекст.")
    asyncio.run(writer.tweak_post("ЗАГОЛОВОК\n\nТекст.", shorter=False))
    assert "острее" in provider.prompts[1]


def test_post_keyboard_has_tweaks_unless_it_is_a_retry():
    rows = post_keyboard(news_id="n1", publish=True).inline_keyboard
    assert [b.text for b in rows[1]] == ["✂️ Короче", "🔥 Острее"]
    assert len(post_keyboard(news_id="n1", tweaks=False).inline_keyboard) == 1


def test_hot_line_plural():
    from datetime import timezone

    from bot.render import hot_line, render_news

    assert hot_line(3).endswith("пишут 3 источника")
    assert hot_line(5).endswith("пишут 5 источников")
    assert hot_line(21).endswith("пишут 21 источник")
    assert render_news(RECORD, timezone.utc, hot=4).startswith("🔥 <b>Горячее</b> · пишут 4")
    assert "Горячее" not in render_news(RECORD, timezone.utc)


def test_insider_deal_news_is_urgent():
    from bot.render import render_news, urgent_line

    romano = replace(RECORD, source="romano", title="🚨 Here we go! Rodrygo to Arsenal, done.")
    assert urgent_line(romano) == "🚨 <b>Срочно</b> · инсайд: Фабрицио Романо · Here we go!"
    assert render_news(romano, timezone.utc).startswith("🚨 <b>Срочно</b>")
    ornstein = replace(RECORD, source="ornstein",
                       title="Declan Rice agrees new five-year Arsenal contract")
    assert urgent_line(ornstein) == "🚨 <b>Срочно</b> · инсайд: Дэвид Орнштейн"
    soon = replace(RECORD, source="romano", title="Here we go soon for Rodrygo")
    quote = replace(RECORD, source="romano", title="🚨 Mikel Arteta: “Many goals are unusual”")
    signing = replace(RECORD, source="romano",
                      title="🔴😁 Tchouaméni: “Signing for Liverpool? It was a LONG time ago”")
    assert urgent_line(soon) == urgent_line(quote) == urgent_line(signing) == ""
    assert urgent_line(replace(RECORD, title="Here we go! Official")) == ""  # not an insider
