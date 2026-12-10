"""Use a news article's photo or look for other coverage of the same story."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from calendar import timegm
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import parse_qs, urlencode, urlsplit

import feedparser

from .cards import to_jpeg
from .catalog import ENTITY_BY_NAME
from .net import FetchError, HttpClient
from .sources import is_telegram_source
from .storage import NewsRecord, Storage
from .textutil import (
    fold, html_to_text, is_http_url, same_story, similarity, title_fingerprint, url_key,
)
from .writer import extract_image

log = logging.getLogger(__name__)

TIMEOUT_SEC = 15
RELATED_WINDOW_SEC = 12 * 3600
SEARCH_WINDOW_SEC = 3 * 86400
SEARCH_FEED = "https://www.bing.com/news/search"
MAX_DOWNLOADS = 3
IMAGE_TIMEOUT_SEC = 8
BAD_HOST_SEC = 30 * 60


@dataclass(frozen=True, slots=True)
class Picture:
    data: bytes  # JPEG
    credit: str = ""


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _search_result_url(link: str) -> str | None:
    if not is_http_url(link):
        return None
    parts = urlsplit(link)
    if parts.hostname in {"bing.com", "www.bing.com"}:
        if parts.path != "/news/apiclick.aspx":
            return None
        link = parse_qs(parts.query).get("url", [""])[0]
    return link if is_http_url(link) else None


MAX_SUBJECTS = 2
USED_PHOTO_SEC = 3 * 86400
PORTRAIT_WINDOW_SEC = 30 * 86400  # a photo of a person need not be from this week
_USED_KEY = "used_photos"


def _digest(photo: bytes) -> str:
    return hashlib.sha1(photo).hexdigest()[:16]

# «🚨 José Mourinho on criticism: “…”» — who is speaking.
_SPEAKER_RE = re.compile(
    r"^([A-ZÀ-ÝА-ЯЁ][\w'’.-]+(?:\s+(?:de |da |van |von |di |dos )?[A-ZÀ-ÝА-ЯЁ][\w'’.-]+){0,3})"
    r"(?:\s+(?:on|when|about|after|before|says|reveals|explains|о|об|про)\b[^:“\"«]{0,80})?:")


def quote_speaker(title: str) -> str:
    """The name in front of a quote headline, or empty."""
    match = _SPEAKER_RE.match(re.sub(r"^[^\w“\"«]+", "", title))
    return match.group(1) if match else ""


_LEADING_NAME_RE = re.compile(r"^([A-ZÀ-Ý][\w'’.-]+(?:\s+[A-ZÀ-Ý][\w'’.-]+){1,2})\s+[a-z]")


def subjects(record: NewsRecord) -> list[str]:
    """Who the story is about, most important first: the quoted person, the players,
    coaches and clubs the classifier found, a name the headline starts with."""
    title = re.sub(r"^[^\w“\"«]+", "", record.title)
    speaker = quote_speaker(record.title)
    if speaker:
        # A quote is about its speaker: the clubs and players they talk about would give
        # a picture of somebody else. Their name in Russian helps to find Russian stories.
        return [speaker, *(name for name in record.entities if _same_person(name, speaker))]
    leading = _LEADING_NAME_RE.match(title)
    return list(dict.fromkeys(filter(None, (
        *record.entities, leading.group(1) if leading else ""))))


def _same_person(entity: str, name: str) -> bool:
    """Whether a catalogue entity («Моуринью») is the person ``name`` («José Mourinho»)."""
    words = re.findall(r"\w+", fold(name))
    known = ENTITY_BY_NAME.get(entity)
    if not words or known is None:
        return False
    surname = words[-1]
    return any(surname in fold(alias) for alias in known.aliases)


def subject_terms(subject: str) -> list[str]:
    """Patterns another headline must contain to be about ``subject``: the surname of a
    Latin-script name; every word of a Russian name, by its stem («моурин» also finds
    «Моуринью», «арсен» — «Арсеналом»)."""
    words = [w for w in re.findall(r"\w+", fold(subject)) if len(w) > 2]
    if not words:
        return []
    if re.match(r"[a-z]", words[-1]):
        return [rf"(?<!\w){re.escape(words[-1])}(?!\w)"]
    stems = [w[:-2] if len(w) > 5 else w[:-1] for w in words]
    return [rf"(?<!\w){re.escape(stem)}\w{{0,4}}(?!\w)" for stem in stems]


LEAD_WORDS = 2  # the subject must open another headline («Моуринью: …», «José Mourinho …»)


def mentions(title: str, terms: Sequence[str]) -> bool:
    """Whether a headline is about the subject: it starts with them («Моуринью ответил…»,
    «Benfica's José Mourinho…»). A name further on is a side mention (a match report
    naming everyone), and its photo shows somebody else."""
    words = re.findall(r"[\w'’-]+", fold(title))
    lead = " ".join(words[:LEAD_WORDS])
    return bool(terms) and all(re.search(term, lead) for term in terms)


class PhotoFinder:
    def __init__(self, http: HttpClient, db: Storage) -> None:
        self._http = http
        self._db = db
        self._used: dict[str, float] | None = None  # photo hash → when it went into a post
        # hosts that gave no usable picture (a timeout, a 1×1 pixel, 403…) → skip until
        self._bad_hosts: dict[str, float] = {}
        self._strikes: dict[str, int] = {}  # failures in a row per host

    # ------------------------------------------------------------ downloading

    def _host_ok(self, url: str | None) -> bool:
        return bool(url) and self._bad_hosts.get(_host(url), 0.0) <= time.monotonic()

    def _host_failed(self, url: str) -> None:
        """Two failures in a row put a host aside (one may be a passing network glitch)."""
        host = _host(url)
        self._strikes[host] = self._strikes.get(host, 0) + 1
        if self._strikes[host] >= 2:
            self._bad_hosts[host] = time.monotonic() + BAD_HOST_SEC
            self._strikes[host] = 0
            log.info("Сайт %s не отдаёт фото — пропускаю его %d мин", host, BAD_HOST_SEC // 60)

    async def download(self, url: str | None, *, headers: dict[str, str] | None = None
                       ) -> bytes | None:
        """A picture from the web re-encoded as a JPEG for Telegram (None if unusable).

        A host that gives nothing usable is not asked again for a while."""
        if not url or not self._host_ok(url):
            return None
        try:
            data = await self._http.fetch_bytes(url, timeout=IMAGE_TIMEOUT_SEC, headers=headers)
        except FetchError as exc:
            log.info("Не удалось скачать фото %s: %s", url, exc)
            self._host_failed(url)
            return None
        photo = await asyncio.to_thread(to_jpeg, data)
        if photo is None:
            log.info("Фото %s не подходит (заглушка или слишком маленькое)", url)
            self._host_failed(url)
        else:
            self._strikes.pop(_host(url), None)
        return photo

    async def story_photo(self, story: NewsRecord) -> bytes | None:
        """The picture of a stored story: the one from the feed (a single quick download),
        else the page's own."""
        photo = await self.download(story.image or None)
        if photo or is_telegram_source(story.source) or not self._host_ok(story.url):
            return photo
        try:
            html = await self._http.fetch_text(story.url, timeout=TIMEOUT_SEC)
        except FetchError:
            self._host_failed(story.url)
            return None
        return await self.download(extract_image(html, story.url), headers={"Referer": story.url})

    # ------------------------------------------------------------ used photos

    async def _used_photos(self) -> dict[str, float]:
        if self._used is None:
            stored = await self._db.get_value(_USED_KEY, {})
            self._used = stored if isinstance(stored, dict) else {}
        return self._used

    async def is_used(self, photo: bytes) -> bool:
        """The photo already illustrated another post lately (the same match shot must not
        open three posts in a row)."""
        used = await self._used_photos()
        return used.get(_digest(photo), 0.0) > time.time() - USED_PHOTO_SEC

    async def remember(self, photo: bytes) -> None:
        used = await self._used_photos()
        now = time.time()
        used[_digest(photo)] = now
        for key in [k for k, at in used.items() if at < now - USED_PHOTO_SEC]:
            del used[key]
        await self._db.set_value(_USED_KEY, used)

    async def _first_photo(self, stories: Iterable[NewsRecord]) -> tuple[bytes, NewsRecord] | None:
        tried = 0
        for story in stories:
            if tried == MAX_DOWNLOADS:
                break
            if not self._host_ok(story.image or None) and not self._host_ok(story.url):
                continue  # both the picture and the page are on hosts that fail
            tried += 1
            photo = await self.story_photo(story)
            if photo and not await self.is_used(photo):
                return photo, story
        return None

    # ------------------------------------------------------------------ steps

    async def same_story(self, record: NewsRecord) -> Picture | None:
        """The same story told by another outlet."""
        stories = [
            r for r in await self._db.news_between(record.published_at - RELATED_WINDOW_SEC,
                                                   record.published_at + RELATED_WINDOW_SEC)
            if r.id != record.id and r.source != record.source and r.lang == record.lang
            and (r.dup_of == record.id or record.dup_of == r.id
                 or same_story(record.fingerprint, r.fingerprint))
        ]
        stories.sort(key=lambda r: abs(r.published_at - record.published_at))
        found = await self._first_photo(stories)
        if found:
            log.info("Фото для «%s»: та же новость у %s", record.title, found[1].source)
            return Picture(found[0])
        return None

    async def _search(self, text: str) -> list:
        feed_url = f"{SEARCH_FEED}?{urlencode({'format': 'rss', 'q': text})}"
        try:
            feed = await self._http.fetch_text(feed_url, timeout=6)
        except FetchError as exc:
            log.info("Поиск фото в Bing News недоступен: %s", exc)
            return []
        return feedparser.parse(feed.encode("utf-8")).entries[:20]

    async def _from_article(self, url: str) -> Picture | None:
        """The main picture of a found article, credited to its site."""
        try:
            async with asyncio.timeout(IMAGE_TIMEOUT_SEC):
                html = await self._http.fetch_text(url, timeout=5)
                photo = await self.download(extract_image(html, url), headers={"Referer": url})
        except (FetchError, TimeoutError):
            return None
        if photo:
            return Picture(photo, f"📷 Фото: {urlsplit(url).hostname}")
        return None

    async def _web_story(self, record: NewsRecord) -> Picture | None:
        query = " ".join(record.title.split())[:180]
        if not query:
            return None
        search = self._search

        # Bing can miss recent coverage when queried with a long, verbatim headline.
        names = list(dict.fromkeys(
            word for word in re.findall(r"\b\w+\b", query)
            if len(word) > 1 and word[0].isupper()
        ))[:6]
        keywords = " ".join(names)
        queries = [query]
        if len(names) >= 2 and keywords != query:
            queries.append(keywords)
        results = await asyncio.gather(*(search(text) for text in queries))

        fingerprint = record.fingerprint or title_fingerprint(record.title)
        seen = {url_key(record.url)}
        candidates: list[tuple[float, str]] = []
        for entry in (entry for entries in results for entry in entries):
            url = _search_result_url(entry.get("link") or "")
            if not url:
                continue
            key = url_key(url)
            if key in seen:
                continue
            published = entry.get("published_parsed")
            if published and record.published_at:
                if abs(timegm(published) - record.published_at) > SEARCH_WINDOW_SEC:
                    continue
            title = title_fingerprint(html_to_text(entry.get("title") or ""))
            if same_story(fingerprint, title):
                candidates.append((similarity(fingerprint, title), url))
                seen.add(key)

        candidates.sort(key=lambda candidate: candidate[0], reverse=True)
        pictures = await asyncio.gather(
            *(self._from_article(url) for _, url in candidates[:MAX_DOWNLOADS]))
        for picture in pictures:
            if picture and not await self.is_used(picture.data):
                log.info("Фото из интернет-поиска для «%s»: %s", record.title, picture.credit)
                return picture
        return None

    async def subject_photo(self, record: NewsRecord) -> Picture | None:
        """A recent photo of whoever the story is about (the quoted player or coach, the
        club): for posts without a picture of their own, such as Fabrizio Romano's quotes.
        Stored stories about them come first, then a news search by the name."""
        named = [(subject, terms) for subject in subjects(record)[:MAX_SUBJECTS]
                 if (terms := subject_terms(subject))]
        for subject, terms in named:
            stories = [
                r for r in await self._db.news_between(record.published_at - SEARCH_WINDOW_SEC,
                                                       record.published_at + RELATED_WINDOW_SEC)
                if r.id != record.id and not is_telegram_source(r.source)
                and mentions(r.title, terms)
            ]
            stories.sort(key=lambda r: abs(r.published_at - record.published_at))
            found = await self._first_photo(stories)
            if found:
                log.info("Фото для «%s»: %s в новости %s", record.title, subject, found[1].source)
                return Picture(found[0])

        now = time.time()
        for subject, terms in named:
            urls = []
            for entry in await self._search(subject):
                url = _search_result_url(entry.get("link") or "")
                published = entry.get("published_parsed")
                if not url or (published and now - timegm(published) > PORTRAIT_WINDOW_SEC):
                    continue
                if mentions(html_to_text(entry.get("title") or ""), terms):
                    urls.append(url)
            pictures = await asyncio.gather(*(self._from_article(u) for u in urls[:MAX_DOWNLOADS]))
            for picture in pictures:
                if picture and not await self.is_used(picture.data):
                    log.info("Фото для «%s»: %s из поиска, %s", record.title, subject,
                             picture.credit)
                    return picture
        return None

    async def for_news(self, record: NewsRecord, images: Sequence[str] | None = None
                       ) -> Picture | None:
        """Try the original article, known duplicates, then search the web for the story.

        ``images`` are the article's own pictures; without them the article page is read
        here, so the search can run while the post is being written."""
        if images is None:
            images = [record.image] if record.image else []
            if not is_telegram_source(record.source) and self._host_ok(record.url):
                try:
                    html = await self._http.fetch_text(record.url, timeout=TIMEOUT_SEC)
                    page_image = extract_image(html, record.url)
                    if page_image:
                        images.insert(0, page_image)  # the page's picture is the main one
                except FetchError:
                    pass
        for url in images:
            photo = await self.download(url, headers={"Referer": record.url})
            if photo:
                await self.remember(photo)  # the story's own photo: never a substitute elsewhere
                return Picture(photo)
        try:
            async with asyncio.timeout(IMAGE_TIMEOUT_SEC):
                picture = await self.same_story(record)
        except TimeoutError:
            picture = None
        if picture is None and not quote_speaker(record.title):
            picture = await self._web_story(record)  # a quote is no headline to search for
        if picture is None:
            picture = await self.subject_photo(record)
        if picture is None:
            log.info("Подходящее фото для «%s» не найдено", record.title)
        else:
            await self.remember(picture.data)
        return picture
