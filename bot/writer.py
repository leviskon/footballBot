"""Ready-to-publish channel posts written by a free LLM (Gemini, with Groq as a fallback).

The «✍️ Сделать пост» button under a news item or a match result calls :class:`PostWriter`.
It downloads the article, asks the first available model for a post in the channel's style
and returns plain text. Providers are tried in order: when one is overloaded, out of its free
quota or unreachable, the next one is used.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from html import unescape
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import urljoin

from .net import FetchError, HttpClient
from .render import parse_post
from .sources import SOURCE_BY_KEY, is_telegram_source
from .storage import NewsRecord
from .textutil import clean_whitespace, is_http_url, truncate

log = logging.getLogger(__name__)

# An overloaded model is skipped quickly, so the next one still answers within a minute.
LLM_TIMEOUT_SEC = 25
# A provider silent for this long gets company: the next one is asked in parallel.
HEDGE_SEC = 10
ARTICLE_TIMEOUT_SEC = 15
# A model that failed is skipped for a while, so the next posts do not wait for it again.
COOLDOWN_SEC = 5 * 60
QUOTA_COOLDOWN_SEC = 30 * 60
ARTICLE_LIMIT = 6000
# Less article text than this: the post is written from the headline and teaser only.
THIN_ARTICLE = 300
FIX_ATTEMPTS = 2
MIN_PARAGRAPH = 40

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class LLMError(Exception):
    """The model could not produce a post (quota, overload, network, empty answer…)."""

    def __init__(self, message: str, *, quota: bool = False) -> None:
        super().__init__(message)
        self.quota = quota  # the free daily/minute limit is used up


# --------------------------------------------------------------------------- prompts

STYLE = """Ты — редактор русскоязычного футбольного Telegram-канала. Пишешь короткие, цепкие посты, которые читаются за 10 секунд и хочется дочитать.

Длина зависит от новости — сначала оцени, сколько в ней содержания:
- Короткая новость (один факт, нет прямой речи): заголовок и ОДИН абзац из 2–3 предложений. Весь пост — 150–300 знаков.
- Новость с прямой речью футболиста, тренера, функционера или инсайдера: заголовок, лид в одно предложение и цитата. Отдельный абзац контекста — только если без него цитата непонятна, и не больше одного предложения. Весь пост без учёта цитаты — до 300 знаков.
- Большая новость (трансфер с цифрами, травма со сроками, несколько важных фактов): заголовок, лид и максимум один абзац контекста. Весь пост — до 450 знаков.
Короче — лучше. Никогда не растягивай маленькую новость: не пересказывай одно и то же разными словами и не добавляй абзац ради объёма.

Подача — с лёгкой интригой, но без обмана:
- Заголовок — 2–7 слов ЗАГЛАВНЫМИ БУКВАМИ, в начале одно эмодзи (🚨 — громкое или скандал, ❗️ — инсайд или важное заявление, 💰 — трансфер или деньги, 🤕 — травма, 🔥 — яркое событие, 👀 — слух или интрига, ⚽️ — остальное). Он должен вызывать желание прочитать дальше: выдели самое неожиданное, сыграй на контрасте, недоговорённости или громком слове. Но точно передавай суть: если клуб «не исключает» продажу, не пиши, что он «продаёт». Не копируй в заголовок цитату или исходный заголовок дословно — скажи своими словами, в чём соль. Без точки в конце.
  Сухо: «ШЕСТЬ КЛУБОВ УЖЕ В ПЛЕЙ-ОФФ ЛИГИ ЧЕМПИОНОВ». Цепляет: «👀 В ПЛЕЙ-ОФФ ЛЧ ОСТАЛОСЬ ВСЁ МЕНЬШЕ МЕСТ».
  Сухо: «ЭДЕГОР ВЫСКАЗАЛСЯ ПОСЛЕ МАТЧА». Цепляет: «❗️ ЭДЕГОР НЕ СТАЛ ОПРАВДЫВАТЬ «АРСЕНАЛ»».
- Лид начинается с эмодзи и сразу бьёт главным фактом. Живые глаголы и конкретика вместо канцелярита.
- Можно закончить пост короткой хлёсткой фразой, которая оставляет интригу (например: «Решение — за «Реалом».», «Осталось дождаться подписи.»), если она прямо следует из фактов. Не в каждом посте и без риторических вопросов вроде «Что думаете?».

Цитата — если в тексте есть прямая речь, обязательно оставь самую сильную фразу (1–2 предложения). Цитата всегда на русском: прямую речь на английском, испанском или любом другом языке точно переведи, оригинал в пост не вставляй. Только из текста, не выдумывай, не пересказывай и не меняй смысл. Если опускаешь часть фразы или соединяешь фразы из разных мест, ставь на месте пропуска «…». Формат — две строки:
> «Текст цитаты»
> — Имя Фамилия
Имя автора цитаты — тоже по-русски (не «Michael Laudrup», а «Микаэль Лаудруп»). Нет прямой речи — блока цитаты нет.

Правила:
- Блоки разделяй пустой строкой. Абзацы с контекстом начинаются с тематического эмодзи: 🩺 здоровье, 🤕 травма, 💰 деньги, 📝 контракт, 📊 цифры и статистика, 📅 сроки, 🗣 заявления, 🏆 трофеи, 🔄 трансфер, ⚽️ игра.
- Только на русском, даже если источник на другом языке. Имена игроков и названия клубов — в принятом русском написании, клубы в «ёлочках».
- Без воды: никаких «стоит отметить», «напомним», «отметил, что», общих слов и повторов. Не повторяй в тексте то, что уже сказано в заголовке или цитате.
- Выдели **жирным** 1–2 ключевых факта: сумму, срок, цифру, диагноз, главное слово. Выделяй 1–4 слова, а не целые предложения; в заголовке и цитате жирного нет.
- Если сказано, на кого ссылается новость (инсайдер, другое СМИ, клуб, сам игрок), укажи этот первоисточник: в подписи цитаты, отдельной строкой «🗞 Об этом сообщает …» в конце или началом лида «❗️Имя инсайдера:». Сайт из поля «Источник» в посте не упоминай никогда — ни в тексте, ни строкой «🗞»; если первоисточник — он сам, строки «🗞» нет.
- Только факты из присланного текста. Не добавляй ничего от себя: ни клубов, ни возраста, ни дат, ни подробностей, которых в тексте нет. Интрига — в подаче, а не в выдумке: оценки вроде «критическое положение», «кризис», «сенсация», «катастрофа» — только если так сказано в тексте.
- Перед ответом проверь орфографию.
- Из разметки — только **жирный** и строки цитаты с «>». Без хэштегов, ссылок, списков, подписи канала, __, # и прочего.
- Ответ — только текст поста, без пояснений.

Пример 1 (короткая новость):
👀 «БАРСА» ПОЛОЖИЛА ГЛАЗ НА ЗАМЕНУ ЛЕВАНДОВСКОМУ

🔄 Каталонцы следят за нападающим «Брайтона» Жоао Педро и уже запросили условия трансфера. Англичане хотят не меньше **60 млн €**.

Пример 2 (с цитатой):
🔥 АРТЕТА ВСТУПИЛСЯ ЗА САКУ

🗣 Микель Артета ответил на критику Букайо Саки после поражения от «Ньюкасла».

> «Букайо — один из лучших игроков мира. Один неудачный матч ничего не меняет»
> — Микель Артета

Пример 3 (короткая новость с инсайдером):
❗️ КУНДЕ ВЕРНЁТСЯ БЫСТРЕЕ, ЧЕМ ЖДАЛИ

🩺 Жюль Кунде уже тренируется без боли и в **четверг** присоединится к общей группе. Матч с «Вильярреалом» он может не пропустить.

🗞 Об этом сообщают Хави Мигель и Нил Сола."""

MATCH_TASK = """Сделай пост об итоге матча.
Заголовок — ЗАГЛАВНЫМИ БУКВАМИ со счётом. В начале эмодзи: для сборных — флаг страны-победителя (при ничьей — флаг хозяев), для клубов — флаг страны клуба-победителя или эмодзи турнира (🏆 Лига чемпионов, 🟠 Лига Европы, 🟢 Лига конференций). Например:
🇩🇪 ГЕРМАНИЯ РАЗГРОМИЛА НИДЕРЛАНДЫ — 5:0! 🔥
Глагол подбери по счёту и ходу игры (обыграла, разгромила, вырвала победу, сыграли вничью…).
Дальше ОДИН абзац из 2–3 предложений с эмодзи: самое яркое в матче (камбэк, победный гол на последних минутах, удаление, дубль) и чем результат важен, если это понятно из данных. **Жирным** — 1–2 ключевых момента. Цитат нет: в данных их нет. Полный список голов с минутами не перечисляй — он есть на карточке матча. Весь пост — 150–300 знаков. Ничего не выдумывай."""

TWEAK_RULES = """Факты — только из поста и исходных данных под ним (если они есть): не добавляй ни счёта, ни результатов, ни сроков, ни последствий, ни выводов о турнире, которых там нет, даже если кажется, что знаешь их. Сохрани формат: первая строка — заголовок, блоки через пустую строку, цитата строками с «>», строка «🗞», если она есть, остаётся."""

SHORTER_TASK = """Сократи этот пост: вычеркни лишнее, а не пересказывай заново. Убери повторы, второстепенные подробности, абзацы контекста и концовку; длинную цитату сократи, поставив «…» на месте пропуска, но слова в ней не меняй. Заголовок можно оставить как есть или укоротить. Весь пост — не длиннее {limit} знаков."""

SHARPER_TASK = """Перепиши этот пост острее и интригующее. Разница должна быть видна сразу, но пост — не длиннее {limit} знаков.
- Новый заголовок, не похожий на старый: сыграй на контрасте, недоговорённости или самом неожиданном факте из поста. Сухо: «ЭДЕГОР ВЫСКАЗАЛСЯ О ПОРАЖЕНИИ». Остро: «❗️ ЭДЕГОР НЕ СТАЛ ИСКАТЬ ОПРАВДАНИЙ».
- Лид — сразу с самого яркого, живыми глаголами, без канцелярита.
- Можно закончить короткой хлёсткой фразой, если она добавляет смысл и прямо следует из фактов поста (например: «Осталось дождаться подписи.»). Пустые фразы вроде «Статистика говорит сама за себя» и вопросы к читателю не пиши; нечего сказать — не заканчивай ничем.
- Заголовок понятен без пояснений: без вычурных метафор и игры слов, которые надо разгадывать. Не преувеличивай: «кровавый», «жестокий», «провал», «сенсация», «кризис» — только если так сказано в посте или исходных данных.
- Факты, цифры, имена, первоисточник и цитату не меняй."""

THIN_NOTE = """Внимание: текст статьи скачать не удалось, у тебя только заголовок и анонс. Пиши строго по ним:
- только факты, прямо названные в заголовке и анонсе. Ничего не достраивай и не уточняй: ни номера тура, ни стадии турнира («заключительный», «решающий»), ни счёта, ни дат, ни последствий, ни контекста, который кажется общеизвестным;
- если фактов мало, пост короткий: заголовок и 1–2 предложения. Это нормально;
- цитата — только если прямая речь есть в заголовке или анонсе."""

FIX_TASK = """В этом посте есть ошибки, исправь их:
{problems}
Остальное оставь как есть: те же факты, тот же формат (первая строка — заголовок, блоки через пустую строку, цитата строками с «>»). Ответ — только исправленный пост."""

NAMES_SYSTEM = """Ты переводишь имена футболистов на русский язык так, как их пишут русские спортивные СМИ (Sports.ru, «Чемпионат», «Спорт-Экспресс»)."""

NAMES_TASK = """Для каждого имени из списка дай фамилию по-русски в принятом написании, без имени: «Florian Wirtz» → «Вирц», «Virgil van Dijk» → «ван Дейк», «Vinícius Júnior» → «Винисиус», «Rodri» → «Родри».
Верни только JSON-объект: ключ — имя ровно как в списке, значение — фамилия по-русски.

Список:
"""


def news_prompt(record: NewsRecord, article: str, *, thin: bool = False) -> str:
    source = SOURCE_BY_KEY.get(record.source)
    parts = [
        "Сделай пост по этой новости.",
        *([THIN_NOTE] if thin else []),
        f"Источник: {source.name if source else record.source}",
        f"Заголовок: {record.title}",
    ]
    if record.summary:
        label = "Текст публикации" if source and source.telegram else "Анонс"
        parts.append(f"{label}: {record.summary}")
    if article:
        parts.append(f"Текст статьи:\n{article}")
    return "\n\n".join(parts)


def match_prompt(result_text: str) -> str:
    return f"{MATCH_TASK}\n\nДанные матча:\n{result_text}"


def fix_prompt(post: str, problems: Sequence[str], source: str = "") -> str:
    prompt = FIX_TASK.format(problems="\n".join(f"- {p}" for p in problems))
    prompt += f"\n\nПост:\n{post}"
    if source:
        prompt += f"\n\nИсходные данные:\n{source}"
    return prompt


_CYRILLIC_RE = re.compile(r"[а-яё]", re.IGNORECASE)
_LATIN_RE = re.compile(r"[a-zà-ÿ]", re.IGNORECASE)
_REPORTS_RE = r"(?:сообща\w*|пиш\w*|данным|информации|переда\w*|ссылкой на)"


def is_foreign(text: str, *, minimum: int = 12) -> bool:
    """Mostly Latin letters: a sentence or a name left untranslated."""
    latin = len(_LATIN_RE.findall(text))
    return latin >= minimum and latin > len(_CYRILLIC_RE.findall(text))


def post_problems(post: str, source_name: str = "") -> list[str]:
    """What the model got wrong despite the rules (checked in code, then fixed by the model):
    a quote or a paragraph not in Russian, the source site named as the source."""
    headline, blocks = parse_post(post)
    problems: list[str] = []
    if is_foreign(headline):
        problems.append("заголовок не на русском — переведи его")
    for block in blocks:
        if block.quote:
            if is_foreign(block.text):
                problems.append(f"цитата не на русском: «{truncate(block.text, 80)}» — "
                                "точно переведи её на русский, оригинал не оставляй")
            if is_foreign(block.credit, minimum=5):
                problems.append(f"автор цитаты «{block.credit}» написан латиницей — "
                                "напиши имя по-русски")
        elif is_foreign(block.text):
            problems.append(f"абзац не на русском: «{truncate(block.text, 80)}» — переведи его")
    if source_name:
        name = re.escape(source_name)
        mention = re.compile(rf"^🗞.*(?<!\w){name}(?!\w)|{_REPORTS_RE}\s+(?:\w+\s+)?«?{name}(?!\w)",
                             re.MULTILINE)
        if mention.search(post):
            problems.append(f"упомянут сайт «{source_name}», откуда взята новость, — убери его. "
                            "Если он ссылается на первоисточник (другое СМИ, инсайдера, клуб), "
                            "оставь только первоисточник")
    return problems


def tweak_prompt(post: str, *, shorter: bool, source: str = "") -> str:
    """A shorter post has a hard length target (models otherwise just reword it); a sharper
    one may not grow. ``source`` — what the post was written from, to check facts against."""
    size = len(post.replace("**", ""))
    task = (SHORTER_TASK.format(limit=max(100, size * 2 // 3)) if shorter
            else SHARPER_TASK.format(limit=size + 30))
    prompt = f"{task}\n\n{TWEAK_RULES}\n\nПост:\n{post}"
    if source:
        prompt += f"\n\nИсходные данные (только для проверки фактов):\n{source}"
    return prompt


def news_source(record: NewsRecord) -> str:
    """What a news post was written from, in short (for :func:`tweak_prompt`)."""
    parts = [f"Заголовок: {record.title}"]
    if record.summary:
        parts.append(f"Анонс: {truncate(record.summary, 1500)}")
    return "\n".join(parts)


# ------------------------------------------------------------------ article text

class _ArticleParser(HTMLParser):
    """Collects paragraph texts, skipping navigation, footers, scripts and the like."""

    _SKIP = frozenset({"script", "style", "noscript", "nav", "footer", "header", "aside",
                       "form", "figure", "figcaption", "button", "svg", "iframe"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.paragraphs: list[str] = []
        self.in_article = 0
        self.article_paragraphs: list[str] = []
        self._skip = 0
        self._current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "article":
            self.in_article += 1
        elif tag == "p" and not self._skip:
            self._flush()
            self._current = []
        elif tag == "br" and self._current is not None:
            self._current.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "article":
            self._flush()
            self.in_article = max(0, self.in_article - 1)
        elif tag == "p":
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._current is not None and not self._skip:
            self._current.append(data)

    def _flush(self) -> None:
        if self._current is None:
            return
        text = clean_whitespace(" ".join("".join(self._current).split()))
        self._current = None
        if len(text) >= MIN_PARAGRAPH:
            self.paragraphs.append(text)
            if self.in_article:
                self.article_paragraphs.append(text)

    def close(self) -> None:
        super().close()
        self._flush()


_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_IMAGE_KEYS = ("og:image:secure_url", "og:image", "og:image:url", "twitter:image",
               "twitter:image:src")


def extract_image(html: str, base_url: str) -> str | None:
    """The main picture of a page (Open Graph / Twitter card), as an absolute URL."""
    found: dict[str, str] = {}
    for tag in _META_RE.findall(html[:300_000]):
        attrs = {m.group(1).lower(): m.group(2) if m.group(2) is not None else m.group(3)
                 for m in _ATTR_RE.finditer(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in _IMAGE_KEYS and attrs.get("content") and key not in found:
            found[key] = unescape(attrs["content"].strip())
    for key in _IMAGE_KEYS:
        if key in found:
            url = urljoin(base_url, found[key])
            if is_http_url(url):
                return url
    return None


def extract_article(html: str, limit: int = ARTICLE_LIMIT) -> str:
    """Main text of a news page: its paragraphs, preferably those inside <article>."""
    parser = _ArticleParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # pragma: no cover - HTMLParser is lenient; a broken page is not fatal
        return ""
    paragraphs = parser.article_paragraphs or parser.paragraphs
    text = "\n".join(dict.fromkeys(paragraphs))  # some pages repeat the lead paragraph
    return truncate(text, limit) if text else ""


# --------------------------------------------------------------------- providers

class Provider(Protocol):
    name: str

    async def generate(self, system: str, prompt: str) -> str: ...


def _error_message(data: Any) -> str:
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[:200]
        if isinstance(error, str):
            return error[:200]
    return ""


@dataclass(slots=True)
class GeminiProvider:
    http: HttpClient
    token: str
    model: str

    @property
    def name(self) -> str:
        return f"Gemini ({self.model})"

    async def generate(self, system: str, prompt: str) -> str:
        status, data = await self.http.post_json(
            GEMINI_URL.format(model=self.model),
            {
                "system_instruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.7},
            },
            headers={"x-goog-api-key": self.token},
            timeout=LLM_TIMEOUT_SEC,
        )
        if status != 200:
            raise LLMError(f"HTTP {status} {_error_message(data)}".strip(), quota=status == 429)
        try:
            candidate = data["candidates"][0]
            parts = candidate.get("content", {}).get("parts") or []
        except (KeyError, IndexError, TypeError, AttributeError):
            raise LLMError("пустой ответ") from None
        text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
        if not text.strip():
            raise LLMError(f"пустой ответ ({candidate.get('finishReason', '?')})")
        return text


@dataclass(slots=True)
class GroqProvider:
    http: HttpClient
    token: str
    model: str

    @property
    def name(self) -> str:
        return f"Groq ({self.model})"

    async def generate(self, system: str, prompt: str) -> str:
        status, data = await self.http.post_json(
            GROQ_URL,
            {
                "model": self.model,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": prompt}],
                "temperature": 0.7,
            },
            headers={"Authorization": f"Bearer {self.token}"},
            timeout=LLM_TIMEOUT_SEC,
        )
        if status != 200:
            raise LLMError(f"HTTP {status} {_error_message(data)}".strip(), quota=status == 429)
        try:
            text = data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise LLMError("пустой ответ") from None
        if not text.strip():
            raise LLMError("пустой ответ")
        return text


# ------------------------------------------------------------------------ writer

_BOLD_RE = re.compile(r"\*\*[ \t]*([^*\n]+?)[ \t]*\*\*")
_MARKDOWN_RE = re.compile(r"__|(?<!\w)\*(?=\S)|(?<=\S)\*(?!\w)|^#+\s*", re.MULTILINE)
_HASHTAG_LINE_RE = re.compile(r"^\s*(#\w+\s*)+$", re.MULTILINE)
_BOLD_MAX = 60  # a longer «bold fact» is a whole sentence: shown as plain text


def _keep_bold(match: re.Match[str]) -> str:
    text = match.group(1)
    return f"\x00{text}\x01" if len(text) <= _BOLD_MAX else text


def clean_post(text: str) -> str:
    """Strip stray markdown, hashtag lines and wrapping the model sometimes adds. Short
    ``**bold**`` spans and ``>`` quote lines are kept (see :func:`bot.render.parse_post`);
    the headline loses its bold, it is a heading anyway."""
    text = text.strip().strip("`").strip()
    text = _HASHTAG_LINE_RE.sub("", text)
    text = _BOLD_RE.sub(_keep_bold, text)
    text = _MARKDOWN_RE.sub("", text)
    lines = [line.rstrip() for line in text.replace("\r", "").split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    headline, newline, body = text.partition("\n")
    headline = headline.replace("\x00", "").replace("\x01", "")
    return (headline + newline + body).replace("\x00", "**").replace("\x01", "**")


@dataclass(frozen=True, slots=True)
class Post:
    text: str
    images: tuple[str, ...] = ()  # pictures to try, best first (the article's, the feed's)
    thin: bool = False  # written from the headline and the teaser only (no article text)
    problems: tuple[str, ...] = ()  # what is still wrong after the fixes (see post_problems)


def parse_json_object(text: str) -> dict[str, Any]:
    """The first JSON object in a model answer (models like to wrap it in ```json fences)."""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("в ответе нет JSON")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        raise LLMError("ответ не является JSON") from None
    if not isinstance(data, dict):
        raise LLMError("ответ не является JSON-объектом")
    return data


class PostWriter:
    def __init__(self, http: HttpClient, providers: Sequence[Provider]) -> None:
        if not providers:
            raise ValueError("no LLM providers configured")
        self._http = http
        self._providers = tuple(providers)
        self._resting: dict[str, float] = {}  # provider name → skip it until this time

    @property
    def provider_names(self) -> list[str]:
        return [p.name for p in self._providers]

    async def _article(self, url: str) -> tuple[str, str | None]:
        """The article's text and main picture (empty when the page cannot be loaded)."""
        try:
            html = await self._http.fetch_text(url, timeout=ARTICLE_TIMEOUT_SEC)
        except FetchError as exc:
            log.info("Не удалось скачать статью %s: %s — пишу по анонсу", url, exc)
            return "", None
        return extract_article(html), extract_image(html, url)

    def _order(self) -> list[Provider]:
        """Providers to try: resting ones go last (they are still better than nothing)."""
        now = time.monotonic()
        ready = [p for p in self._providers if self._resting.get(p.name, 0.0) <= now]
        return ready + [p for p in self._providers if p not in ready]

    async def _generate(self, prompt: str, system: str = STYLE, *, raw: bool = False) -> str:
        """Ask the providers in order and return the first usable answer.

        A provider that fails hands over to the next one at once. One that is merely slow
        (free models often are at busy hours) gets ``HEDGE_SEC``; then the next provider is
        asked in parallel and whichever answers first wins, the rest are cancelled.
        """
        order = self._order()
        errors: list[str] = []
        running: dict[asyncio.Task[str], Provider] = {}
        asked = 0

        def ask_next() -> None:
            nonlocal asked
            provider = order[asked]
            asked += 1
            running[asyncio.create_task(provider.generate(system, prompt))] = provider

        ask_next()
        try:
            while running:
                more = asked < len(order)
                done, _ = await asyncio.wait(running, timeout=HEDGE_SEC if more else None,
                                             return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    log.info("%s отвечает медленно — спрашиваю ещё и %s",
                             ", ".join(p.name for p in running.values()), order[asked].name)
                    ask_next()
                    continue
                for task in done:
                    provider = running.pop(task)
                    try:
                        answer = task.result()
                        post = answer.strip() if raw else clean_post(answer)
                    except (LLMError, FetchError) as exc:
                        log.warning("%s не написал пост: %s", provider.name, exc)
                        errors.append(f"{provider.name}: {exc}")
                        quota = isinstance(exc, LLMError) and exc.quota
                        self._resting[provider.name] = time.monotonic() + (
                            QUOTA_COOLDOWN_SEC if quota else COOLDOWN_SEC)
                        continue
                    if post:
                        self._resting.pop(provider.name, None)
                        return post
                    errors.append(f"{provider.name}: пустой ответ")
                if not running and asked < len(order):
                    ask_next()
        finally:
            for task in running:  # slower providers that lost the race
                task.cancel()
        raise LLMError("; ".join(errors))

    async def news_post(self, record: NewsRecord) -> Post:
        if is_telegram_source(record.source):
            article, image, thin = "", None, False  # the summary is the whole post
        else:
            article, image = await self._article(record.url)
            thin = len(article) < THIN_ARTICLE
            if thin:
                log.info("Статья %s не скачалась — пишу строго по заголовку и анонсу", record.url)
        images = tuple(dict.fromkeys(url for url in (image, record.image) if url))
        text = await self._generate(news_prompt(record, article, thin=thin))
        text, problems = await self._checked(text, record)
        return Post(text, images, thin=thin, problems=tuple(problems))

    async def _checked(self, text: str, record: NewsRecord | None) -> tuple[str, list[str]]:
        """Fix what the model broke despite the rules (see :func:`post_problems`). Returns
        the post and the problems that remain."""
        source = SOURCE_BY_KEY.get(record.source) if record else None
        name = source.name if source and not source.telegram else ""
        context = news_source(record) if record else ""
        problems = post_problems(text, name)
        for _ in range(FIX_ATTEMPTS):
            if not problems:
                break
            log.info("Исправляю пост: %s", "; ".join(problems))
            try:
                fixed = await self._generate(fix_prompt(text, problems, context))
            except LLMError as exc:
                log.warning("Не удалось исправить пост: %s", exc)
                break
            text, problems = fixed, post_problems(fixed, name)
        return text, problems

    async def match_post(self, result_text: str) -> str:
        return await self._generate(match_prompt(result_text))

    async def tweak_post(self, post: str, *, shorter: bool, source: str = "",
                         record: NewsRecord | None = None) -> str:
        """The same post, shorter («✂️ Короче») or with a sharper pitch («🔥 Острее»)."""
        text = await self._generate(tweak_prompt(post, shorter=shorter, source=source))
        text, _ = await self._checked(text, record)
        return text

    async def russian_surnames(self, names: Sequence[str]) -> dict[str, str]:
        """Russian surnames for player names as ESPN writes them (only the ones the model
        returned; the caller falls back to the original for the rest)."""
        names = [n for n in dict.fromkeys(names) if n]
        if not names:
            return {}
        answer = await self._generate(NAMES_TASK + "\n".join(names), NAMES_SYSTEM, raw=True)
        data = parse_json_object(answer)
        return {name: str(data[name]).strip() for name in names
                if isinstance(data.get(name), str) and data[name].strip()}
