"""Builds result and daily-fixture cards from ESPN matches."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, tzinfo
from pathlib import Path

from .cards import CardEvent, CardTeam, ResultCard, render_card
from .catalog import Category
from .daycard import render_league_card
from .tablecard import MAX_GROUPS, places, render_table_card, split_tables
from .config import MOSCOW_TZ
from .daycard import FUTERA_THEME, THEMES
from .espn import Lineup, Match, TeamScore, fetch_league_logo, fetch_standings
from .lineupcard import Side, render_lineup_card, side_colors
from .net import FetchError, HttpClient
from .render import (
    format_day, render_league_day, signature_block, stage_label, table_labels, team_name,
)
from .photos import PhotoFinder
from .storage import Storage
from .textutil import esc, fold
from .writer import LLMError, PostWriter

log = logging.getLogger(__name__)

ASSET_TIMEOUT_SEC = 15
DAY_LOGO_TIMEOUT_SEC = 7
DAY_LOGO_CONCURRENCY = 8
LOGO_CACHE_SIZE = 200
HERO_WINDOW_SEC = 12 * 3600  # match reports published up to this long after kickoff
HERO_CANDIDATES = 3
_NAMES_KEY = "ru_surnames"
BRAND_LOGO = Path(__file__).resolve().parent / "assets" / "brand.png"


@dataclass(frozen=True, slots=True)
class TablePost:
    """A competition's standings: one picture, or two for a 36-team table."""

    league: Category
    photos: tuple[bytes, ...]
    caption: str  # HTML, shown under the first picture


@dataclass(frozen=True, slots=True)
class DayPost:
    """One competition's matches of the day, ready to send and to post to the channel."""

    league: Category
    photo: bytes | None  # the FUTERA card; None when it could not be drawn
    caption: str  # HTML: a short photo caption, or the whole schedule when there is no photo


def _stems(name: str) -> list[str]:
    """Word stems of a Russian team name: «Боруссия Дортмунд» → ["борус", "дортм"]."""
    words = [w for w in fold(name).replace("-", " ").split() if len(w) >= 3]
    return [w[:5] if len(w) > 5 else w[:-1] if len(w) > 3 else w for w in words]


def mentions_both(title: str, home: str, away: str) -> bool:
    """Whether a news title is about the match between ``home`` and ``away``."""
    text = fold(title)
    return all(any(stem in text for stem in _stems(team)) for team in (home, away))


def _latin_surname(name: str) -> str:
    parts = name.split()
    return parts[-1] if parts else name


class CardMaker:
    def __init__(self, http: HttpClient, db: Storage, writer: PostWriter | None,
                 photos: PhotoFinder, *, brand: str = "") -> None:
        self._http = http
        self._photos = photos
        self._db = db
        self._writer = writer
        self._brand = brand
        self._brand_logo = BRAND_LOGO.read_bytes() if BRAND_LOGO.is_file() else None
        self._assets: OrderedDict[str, bytes | None] = OrderedDict()
        self._day_logo_slots = asyncio.Semaphore(DAY_LOGO_CONCURRENCY)
        self._names: dict[str, str] | None = None

    # ---------------------------------------------------------------- assets

    async def _asset(self, url: str | None) -> bytes | None:
        if not url:
            return None
        if url in self._assets:
            self._assets.move_to_end(url)
            return self._assets[url]
        try:
            data: bytes | None = await self._http.fetch_bytes(url, timeout=ASSET_TIMEOUT_SEC)
        except FetchError as exc:
            log.info("Не удалось скачать %s: %s", url, exc)
            return None  # not cached: maybe it loads next time
        self._assets[url] = data
        if len(self._assets) > LOGO_CACHE_SIZE:
            self._assets.popitem(last=False)
        return data

    async def _hero(self, match: Match, home: str, away: str) -> bytes | None:
        """The photo of the freshest news story about this match, if the bot has one."""
        start = int(match.kickoff.timestamp())
        stories = [r for r in await self._db.news_between(start, start + HERO_WINDOW_SEC)
                   if mentions_both(r.title, home, away)]
        for story in stories[:HERO_CANDIDATES]:
            photo = await self._photos.story_photo(story)
            if photo:
                log.info("Фото для карточки %s — %s: %s", home, away, story.title)
                return photo
        return None

    # ----------------------------------------------------------------- names

    async def _surnames(self, names: list[str]) -> dict[str, str]:
        if self._names is None:
            stored = await self._db.get_value(_NAMES_KEY, {})
            self._names = stored if isinstance(stored, dict) else {}
        missing = [n for n in dict.fromkeys(names) if n and n not in self._names]
        if missing and self._writer is not None:
            try:
                found = await self._writer.russian_surnames(missing)
            except LLMError as exc:
                log.warning("Не удалось перевести фамилии: %s", exc)
                found = {}
            if found:
                self._names.update(found)
                await self._db.set_value(_NAMES_KEY, self._names)
        return {n: self._names.get(n) or _latin_surname(n) for n in names}

    # ------------------------------------------------------------------ card

    @staticmethod
    def _note(match: Match) -> str:
        if match.on_penalties and match.home.shootout is not None \
                and match.away.shootout is not None:
            return f"пен. {match.home.shootout}:{match.away.shootout}"
        if match.after_extra_time:
            return "после доп. времени"
        return ""

    async def events(self, match: Match) -> tuple[list[CardEvent], list[CardEvent]]:
        """Goals and red cards of each side in time order, with Russian surnames.

        ESPN credits an own goal to the team that benefits from it."""
        players = [g.player for g in match.goals] + [c.player for c in match.red_cards]
        surnames = await self._surnames(players)
        sides: dict[str, list[tuple[float, CardEvent]]] = {match.home.id: [], match.away.id: []}
        for goal in match.goals:
            if goal.team_id in sides:
                kind = "og" if goal.own_goal else "pen" if goal.penalty else "goal"
                sides[goal.team_id].append(
                    (_minute_key(goal.minute), CardEvent(goal.minute, surnames[goal.player], kind)))
        for card in match.red_cards:
            if card.team_id in sides:
                sides[card.team_id].append(
                    (_minute_key(card.minute), CardEvent(card.minute, surnames[card.player], "red")))

        def ordered(team_id: str) -> list[CardEvent]:
            return [e for _, e in sorted(sides[team_id], key=lambda item: item[0])]

        return ordered(match.home.id), ordered(match.away.id)

    async def make(self, match: Match, league: Category, *, hero: bool = True) -> bytes:
        """Render the result card of a finished match (JPEG bytes)."""
        home_name, away_name = team_name(match.home.name), team_name(match.away.name)
        home_logo, away_logo, league_logo, hero_photo, (home_events, away_events) = \
            await asyncio.gather(
                self._asset(match.home.logo), self._asset(match.away.logo),
                self._asset(match.league_logo),
                self._hero(match, home_name, away_name) if hero else _none(),
                self.events(match),
            )

        def card_team(team: TeamScore, name: str, logo: bytes | None) -> CardTeam:
            return CardTeam(name, logo, team.color, team.alt_color)

        card = ResultCard(
            home=card_team(match.home, home_name, home_logo),
            away=card_team(match.away, away_name, away_logo),
            home_score=match.home.score, away_score=match.away.score,
            home_events=home_events, away_events=away_events,
            league_logo=league_logo, hero=hero_photo, note=self._note(match),
            brand=self._brand, brand_logo=self._brand_logo,
        )
        return await asyncio.to_thread(render_card, card)

    async def _logos(self, urls: Iterable[str], what: str) -> dict[str, bytes | None]:
        """Crests and logos for a card, loaded in parallel; whatever is late is left out."""
        logos: dict[str, bytes | None] = {}

        async def load_logo(url: str) -> None:
            async with self._day_logo_slots:
                logos[url] = await self._asset(url)

        try:
            async with asyncio.timeout(DAY_LOGO_TIMEOUT_SEC):
                await asyncio.gather(*(load_logo(url) for url in dict.fromkeys(urls)))
        except TimeoutError:
            log.info("Часть эмблем для %s не успела загрузиться", what)
        return logos

    async def table_post(self, league: Category, day: date, *, signature: str = "") -> TablePost:
        """The competition's standings as FUTERA cards (a long table is split in two).
        Raises ``FetchError`` when ESPN has no table for it."""
        code = league.espn_code or ""
        tables, league_logo = await asyncio.gather(fetch_standings(self._http, code),
                                                   fetch_league_logo(self._http, code))
        tables = tables[:MAX_GROUPS]
        urls = [row.logo for table in tables for row in table.rows if row.logo]
        logos = await self._logos([*urls, *([league_logo] if league_logo else [])],
                                  f"таблицы {league.name}")
        heading, subtitle = table_labels(league, tables, day)
        parts = split_tables(tables)
        photos = []
        for part in parts:
            label = "  •  ".join(filter(None, (subtitle, places(part) if len(parts) > 1 else "")))
            photos.append(await asyncio.to_thread(
                render_table_card, league.name, label, part, logos, brand=self._brand,
                brand_logo=self._brand_logo, league_logo=logos.get(league_logo or ""),
                key=league.key))
        return TablePost(league, tuple(photos), heading + signature_block(signature))

    async def lineup_post(self, match: Match, league: Category,
                          lineups: tuple[Lineup, Lineup], *, signature: str = "") -> DayPost:
        """Both starting elevens as a FUTERA card with a one-line caption."""
        home, away = lineups
        names = [p.name for lineup in lineups for p in lineup.starters]
        surnames, logos = await asyncio.gather(
            self._surnames(names),
            self._logos([url for url in (home.logo, away.logo, match.league_logo) if url],
                        f"составов {match.id}"))
        home_name, away_name = team_name(home.name), team_name(away.name)
        home_color, away_color = side_colors(home, away, THEMES.get(league.key, FUTERA_THEME))
        kickoff = match.kickoff.astimezone(MOSCOW_TZ)
        stage = stage_label([match])
        subtitle = "  •  ".join(filter(None, (
            league.name.upper(), stage.upper() if stage else "",
            format_day(kickoff.date()).upper(), "ВРЕМЯ МСК")))
        photo = await asyncio.to_thread(
            render_lineup_card, "Составы", subtitle,
            Side(home, home_name, home_color, surnames), Side(away, away_name, away_color, surnames),
            logos, kickoff=kickoff.strftime("%H:%M"), brand=self._brand,
            brand_logo=self._brand_logo, league_logo=logos.get(match.league_logo or ""),
            key=league.key)
        caption = (f"{league.emoji} <b>Составы: {esc(home_name)} — {esc(away_name)}</b>"
                   + signature_block(signature))
        return DayPost(league, photo, caption)

    async def day_posts(self, day: date, groups: Sequence[tuple[Category, Sequence[Match]]],
                        tz: tzinfo, *, signature: str = "") -> list[DayPost]:
        """A card and a caption for every competition of the day, in the given order."""
        urls = [url for _, fixtures in groups for match in fixtures
                for url in (match.home.logo, match.away.logo, match.league_logo) if url]
        logos = await self._logos(urls, f"расписания на {day}")

        posts = []
        tail = signature_block(signature)
        for league, fixtures in groups:
            league_logo = next((m.league_logo for m in fixtures if m.league_logo), None)
            try:
                photo: bytes | None = await asyncio.to_thread(
                    render_league_card, day, league.name, fixtures, tz, logos,
                    brand=self._brand, brand_logo=self._brand_logo,
                    league_logo=logos.get(league_logo or ""), key=league.key)
            except Exception:
                log.exception("Не удалось нарисовать расписание %s на %s", league.name, day)
                photo = None
            heading, lines = render_league_day(day, league, fixtures, tz)
            if photo is not None:  # the matches are on the card: just say what it is
                posts.append(DayPost(league, photo, heading + tail))
            else:
                posts.append(DayPost(league, None, f"{heading}\n\n{lines}{tail}"))
        return posts


async def _none() -> None:
    return None


def _minute_key(minute: str) -> float:
    """Sort key for «45'+2'», «90'», «12'»."""
    digits = [int(part) for part in "".join(c if c.isdigit() else " " for c in minute).split()]
    if not digits:
        return 999.0
    return digits[0] + (digits[1] / 100 if len(digits) > 1 else 0)
