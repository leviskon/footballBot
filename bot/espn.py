"""Client for ESPN's public soccer scoreboard (no API key needed)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from .net import FetchError, HttpClient

log = logging.getLogger(__name__)

SCOREBOARD_URL = "https://site.web.api.espn.com/apis/site/v2/sports/soccer/{code}/scoreboard"
SCOREBOARD_FALLBACK_URL = "https://site.api.espn.com/apis/site/v2/sports/soccer/{code}/scoreboard"
SCOREBOARD_HOSTS = (SCOREBOARD_URL, SCOREBOARD_FALLBACK_URL)
SCOREBOARD_TIMEOUT_SEC = 6
SCOREBOARD_CONCURRENCY = 9
NOT_PLAYED = frozenset({
    "STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED", "STATUS_ABANDONED",
    "STATUS_SUSPENDED", "STATUS_DELAYED", "STATUS_FORFEIT",
})


@dataclass(frozen=True, slots=True)
class TeamScore:
    id: str
    name: str
    score: int | None
    shootout: int | None
    winner: bool
    logo: str | None = None
    color: str | None = None  # hex without «#», e.g. "d02a3e"
    alt_color: str | None = None


@dataclass(frozen=True, slots=True)
class Goal:
    minute: str
    player: str
    team_id: str
    penalty: bool
    own_goal: bool


@dataclass(frozen=True, slots=True)
class Card:
    minute: str
    player: str
    team_id: str


@dataclass(frozen=True, slots=True)
class Match:
    id: str
    league_code: str
    kickoff: datetime
    state: str  # "pre" | "in" | "post"
    status_name: str
    completed: bool
    clock: str
    home: TeamScore
    away: TeamScore
    goals: tuple[Goal, ...] = ()
    red_cards: tuple[Card, ...] = ()
    venue: str | None = None
    note: str | None = None
    league_logo: str | None = None  # a variant for dark backgrounds when ESPN has one
    stage: str | None = None  # ESPN season slug: «league-phase», «round-of-16»…

    @property
    def is_final(self) -> bool:
        return self.completed and self.state == "post" and self.status_name not in NOT_PLAYED

    @property
    def is_live(self) -> bool:
        return self.state == "in"

    @property
    def is_cancelled(self) -> bool:
        return self.status_name in NOT_PLAYED

    @property
    def after_extra_time(self) -> bool:
        return self.status_name == "STATUS_FINAL_AET"

    @property
    def on_penalties(self) -> bool:
        return self.status_name == "STATUS_FINAL_PEN" or (
            self.home.shootout is not None and self.away.shootout is not None
        )

    def team(self, team_id: str) -> TeamScore | None:
        if team_id == self.home.id:
            return self.home
        if team_id == self.away.id:
            return self.away
        return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _team(raw: dict[str, Any]) -> TeamScore:
    team = raw.get("team") or {}
    return TeamScore(
        id=str(team.get("id") or raw.get("id") or ""),
        name=str(team.get("displayName") or team.get("shortDisplayName") or team.get("name") or "?"),
        score=_to_int(raw.get("score")),
        shootout=_to_int(raw.get("shootoutScore")),
        winner=bool(raw.get("winner")),
        logo=_https(team.get("logo")),
        color=_hex(team.get("color")),
        alt_color=_hex(team.get("alternateColor")),
    )


def _hex(value: Any) -> str | None:
    text = str(value or "").strip().lstrip("#")
    return text.lower() if len(text) == 6 and all(c in "0123456789abcdefABCDEF" for c in text) \
        else None


def _https(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if text.startswith(("https://", "http://")) else None


def _league_logo(data: dict[str, Any]) -> str | None:
    leagues = data.get("leagues")
    if not isinstance(leagues, list) or not leagues or not isinstance(leagues[0], dict):
        return None
    logos = [l for l in leagues[0].get("logos") or [] if isinstance(l, dict) and l.get("href")]
    dark = [l for l in logos if "dark" in (l.get("rel") or [])]
    return _https((dark or logos or [{}])[0].get("href"))


def _player(detail: dict[str, Any]) -> str:
    athletes = detail.get("athletesInvolved") or []
    if athletes and isinstance(athletes[0], dict):
        return str(athletes[0].get("displayName") or athletes[0].get("shortName") or "—")
    return "—"


def _parse_event(event: dict[str, Any], code: str, league_logo: str | None = None) -> Match:
    competition = event["competitions"][0]
    status = event.get("status") or competition.get("status") or {}
    status_type = status.get("type") or {}
    competitors = competition["competitors"]
    home_raw = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
    away_raw = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])

    goals: list[Goal] = []
    reds: list[Card] = []
    for detail in competition.get("details") or []:
        if not isinstance(detail, dict) or detail.get("shootout"):
            continue
        minute = str((detail.get("clock") or {}).get("displayValue") or "").strip()
        team_id = str((detail.get("team") or {}).get("id") or "")
        if detail.get("scoringPlay"):
            goals.append(Goal(minute, _player(detail), team_id,
                              bool(detail.get("penaltyKick")), bool(detail.get("ownGoal"))))
        elif detail.get("redCard"):
            reds.append(Card(minute, _player(detail), team_id))

    note = None
    for item in competition.get("notes") or []:
        text = str((item or {}).get("headline") or (item or {}).get("text") or "").strip()
        if text and "penalt" not in text.lower():
            note = text
            break

    kickoff = datetime.fromisoformat(str(event["date"]).replace("Z", "+00:00"))
    if kickoff.tzinfo is None:
        kickoff = kickoff.replace(tzinfo=timezone.utc)

    return Match(
        id=str(event["id"]),
        league_code=code,
        kickoff=kickoff,
        state=str(status_type.get("state") or "pre"),
        status_name=str(status_type.get("name") or ""),
        completed=bool(status_type.get("completed")),
        clock=str(status.get("displayClock") or ""),
        home=_team(home_raw),
        away=_team(away_raw),
        goals=tuple(goals),
        red_cards=tuple(reds),
        venue=((competition.get("venue") or {}).get("fullName") or None),
        note=note,
        league_logo=league_logo,
        stage=str((event.get("season") or {}).get("slug") or "") or None,
    )


def parse_scoreboard(data: Any, code: str) -> list[Match]:
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return []
    league_logo = _league_logo(data)
    matches = []
    for event in events:
        try:
            matches.append(_parse_event(event, code, league_logo))
        except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
            log.debug("Пропущен некорректный матч в %s: %r", code, exc)
    return matches


class EspnClient:
    def __init__(self, http: HttpClient) -> None:
        self._http = http
        self._scoreboard_requests = asyncio.Semaphore(SCOREBOARD_CONCURRENCY)

    async def scoreboard(self, code: str, day: date) -> list[Match]:
        params = {"dates": day.strftime("%Y%m%d")}
        errors = []
        async with self._scoreboard_requests:
            for endpoint in SCOREBOARD_HOSTS:
                host = endpoint.split("/", 3)[2]
                try:
                    async with asyncio.timeout(SCOREBOARD_TIMEOUT_SEC):
                        data = await self._http.fetch_json(endpoint.format(code=code), params=params)
                    events = data.get("events") if isinstance(data, dict) else None
                    if not isinstance(events, list):
                        raise FetchError("в ответе нет списка матчей")
                    matches = parse_scoreboard(data, code)
                    if events and not matches:
                        raise FetchError("не удалось разобрать матчи из ответа")
                except TimeoutError:
                    errors.append(f"{host}: таймаут")
                except FetchError as exc:
                    errors.append(f"{host}: {exc}")
                else:
                    if errors:
                        log.info("Расписание %s на %s получено через %s (%s)",
                                 code, day, host, errors[0])
                    return matches
        raise FetchError(", ".join(errors))

    async def lineups(self, code: str, event_id: str) -> tuple[Lineup, Lineup] | None:
        """Both starting elevens of a match, or None until they are announced."""
        return await fetch_lineups(self._http, code, event_id)

    async def matches_on(self, code: str, days: Iterable[date]) -> list[Match]:
        """Matches of a competition on several days, deduplicated and sorted by kickoff.

        Raises ``FetchError`` only if every request failed.
        """
        days = list(days)
        results = await asyncio.gather(*(self.scoreboard(code, d) for d in days),
                                       return_exceptions=True)
        by_id: dict[str, Match] = {}
        errors = []
        for result in results:
            if isinstance(result, FetchError):
                errors.append(result)
                continue
            if isinstance(result, BaseException):
                raise result
            for match in result:
                by_id[match.id] = match
        if errors and len(errors) == len(days):
            raise errors[0]
        return sorted(by_id.values(), key=lambda m: (m.kickoff, m.id))


# ---------------------------------------------------------------------- standings

STANDINGS_HOSTS = (
    "https://site.api.espn.com/apis/v2/sports/soccer/{code}/standings",
    "https://site.web.api.espn.com/apis/v2/sports/soccer/{code}/standings",
)
SUMMARY_HOSTS = (
    "https://site.api.espn.com/apis/site/v2/sports/soccer/{code}/summary",
    "https://site.web.api.espn.com/apis/site/v2/sports/soccer/{code}/summary",
)
LEAGUE_TIMEOUT_SEC = 12


@dataclass(frozen=True, slots=True)
class Standing:
    rank: int
    team_id: str
    name: str
    logo: str | None
    played: int
    wins: int
    draws: int
    losses: int
    goal_diff: int
    points: int
    zone: str = ""  # ESPN's note: «Champions League», «Relegation»…


@dataclass(frozen=True, slots=True)
class Table:
    name: str  # «Group A1» for a group, the competition's phase otherwise
    rows: tuple[Standing, ...]


def _stat(stats: dict[str, Any], name: str) -> int:
    try:
        return int(float(stats.get(name, 0) or 0))
    except (TypeError, ValueError):
        return 0


def _team_logo(team: dict[str, Any]) -> str | None:
    logos = [l for l in team.get("logos") or [] if isinstance(l, dict) and l.get("href")]
    default = [l for l in logos if "default" in (l.get("rel") or [])]
    if logos:
        return _https((default or logos)[0]["href"])
    return _https(team.get("logo")) if isinstance(team.get("logo"), str) else None


def parse_standings(data: Any) -> list[Table]:
    """The competition's tables: one for a league, several for a group stage."""
    children = data.get("children") if isinstance(data, dict) else None
    tables: list[Table] = []
    for child in children if isinstance(children, list) else []:
        try:
            entries = child["standings"]["entries"]
            rows = []
            for entry in entries:
                team = entry["team"]
                stats = {s.get("name"): s.get("value") for s in entry.get("stats") or []
                         if isinstance(s, dict)}
                note = entry.get("note") if isinstance(entry.get("note"), dict) else {}
                rows.append(Standing(
                    rank=_stat(stats, "rank"), team_id=str(team.get("id", "")),
                    name=str(team.get("displayName") or team.get("name") or "—"),
                    logo=_team_logo(team), played=_stat(stats, "gamesPlayed"),
                    wins=_stat(stats, "wins"), draws=_stat(stats, "ties"),
                    losses=_stat(stats, "losses"), goal_diff=_stat(stats, "pointDifferential"),
                    points=_stat(stats, "points"), zone=str(note.get("description") or ""),
                ))
        except (KeyError, TypeError, AttributeError) as exc:
            log.debug("Пропущена некорректная таблица: %r", exc)
            continue
        if rows:
            ordered = sorted(rows, key=lambda r: (r.rank or 999, -r.points))
            tables.append(Table(str(child.get("name") or ""), tuple(ordered)))
    return tables


# ------------------------------------------------------------------------ lineups

@dataclass(frozen=True, slots=True)
class Player:
    name: str
    number: str
    position: str  # ESPN's abbreviation: «G», «CD-L», «AM-R», «F»…
    place: int  # formation place (1 — goalkeeper); 0 for substitutes


@dataclass(frozen=True, slots=True)
class Lineup:
    team_id: str
    name: str
    logo: str | None
    color: str | None
    formation: str  # «4-2-3-1»; empty when ESPN does not say
    starters: tuple[Player, ...]
    subs: tuple[Player, ...] = ()
    alt_color: str | None = None


def parse_lineups(data: Any) -> tuple[Lineup, Lineup] | None:
    """Home and away starting elevens, once both are announced (11 starters each)."""
    rosters = data.get("rosters") if isinstance(data, dict) else None
    if not isinstance(rosters, list) or len(rosters) < 2:
        return None
    lineups: dict[str, Lineup] = {}
    for roster in rosters:
        try:
            team = roster["team"]
            starters, subs = [], []
            for item in roster.get("roster") or []:
                athlete = item.get("athlete") or {}
                player = Player(
                    name=str(athlete.get("displayName") or athlete.get("shortName") or "—"),
                    number=str(item.get("jersey") or ""),
                    position=str((item.get("position") or {}).get("abbreviation") or ""),
                    place=int(item.get("formationPlace") or 0),
                )
                (starters if item.get("starter") else subs).append(player)
            lineup = Lineup(str(team.get("id", "")), str(team.get("displayName") or "—"),
                            _team_logo(team), team.get("color"),
                            str(roster.get("formation") or ""), tuple(starters), tuple(subs),
                            team.get("alternateColor"))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            log.debug("Пропущен некорректный состав: %r", exc)
            return None
        lineups[str(roster.get("homeAway") or len(lineups))] = lineup
    home, away = lineups.get("home"), lineups.get("away")
    if home is None or away is None or len(home.starters) != 11 or len(away.starters) != 11:
        return None
    return home, away


async def _fetch_first(http: HttpClient, hosts: tuple[str, ...], code: str,
                       params: dict[str, str] | None = None) -> Any:
    errors = []
    for endpoint in hosts:
        try:
            async with asyncio.timeout(LEAGUE_TIMEOUT_SEC):
                return await http.fetch_json(endpoint.format(code=code), params=params)
        except TimeoutError:
            errors.append(f"{endpoint.split('/', 3)[2]}: таймаут")
        except FetchError as exc:
            errors.append(f"{endpoint.split('/', 3)[2]}: {exc}")
    raise FetchError(", ".join(errors))


async def fetch_standings(http: HttpClient, code: str) -> list[Table]:
    tables = parse_standings(await _fetch_first(http, STANDINGS_HOSTS, code))
    if not tables:
        raise FetchError("в ответе нет таблицы")
    return tables


async def fetch_league_logo(http: HttpClient, code: str) -> str | None:
    """The competition's logo (from its scoreboard, which always names the league)."""
    try:
        return _league_logo(await _fetch_first(http, SCOREBOARD_HOSTS, code))
    except FetchError:
        return None


async def fetch_lineups(http: HttpClient, code: str, event_id: str) -> tuple[Lineup, Lineup] | None:
    return parse_lineups(await _fetch_first(http, SUMMARY_HOSTS, code, {"event": event_id}))
