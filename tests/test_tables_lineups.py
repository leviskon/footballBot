"""Standings and line-up cards: ESPN parsing, layout rules, rendering and the lineup poll."""

import asyncio
import io
from datetime import date, datetime, timedelta, timezone

from PIL import Image

from bot.catalog import EPL, UNL
from bot.espn import Lineup, Match, Player, Standing, Table, TeamScore, parse_lineups, parse_standings
from bot.lineupcard import Side, formation_lines, render_lineup_card, side_colors
from bot.matches import MatchService
from bot.render import table_labels
from bot.settings import SettingsStore
from bot.daycard import THEMES
from bot.storage import Storage
from bot.tablecard import places, render_table_card, split_tables, zone


def png(color, size=(120, 120)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, "PNG")
    return out.getvalue()


def entry(rank, name, points, note=None, played=14):
    stats = [{"name": "rank", "value": rank}, {"name": "gamesPlayed", "value": played},
             {"name": "wins", "value": 9}, {"name": "ties", "value": 4},
             {"name": "losses", "value": 1}, {"name": "pointDifferential", "value": 10},
             {"name": "points", "value": points}]
    team = {"id": str(rank), "displayName": name,
            "logos": [{"href": f"https://a.espncdn.com/{rank}.png", "rel": ["full", "default"]}]}
    return {"team": team, "stats": stats, **({"note": {"description": note}} if note else {})}


def test_parse_standings_sorts_by_rank_and_keeps_zones():
    data = {"children": [{"name": "2026-27 Premier League", "standings": {"entries": [
        entry(2, "Manchester City", 27), entry(1, "Arsenal", 31, "Champions League"),
        entry(20, "Crystal Palace", 8, "Relegation")]}}]}
    [table] = parse_standings(data)
    assert [r.name for r in table.rows] == ["Arsenal", "Manchester City", "Crystal Palace"]
    arsenal = table.rows[0]
    assert (arsenal.points, arsenal.played, arsenal.goal_diff) == (31, 14, 10)
    assert arsenal.logo == "https://a.espncdn.com/1.png" and arsenal.zone == "Champions League"
    assert parse_standings({"children": [{"standings": {}}]}) == []
    assert zone("Champions League qualifying")[0] == "Квалификация ЛЧ"
    assert zone("Champions League")[0] == "Лига чемпионов"
    assert zone("Relegated")[0] == zone("Relegation")[0] == "Зона вылета"
    assert zone("Knockout phase playoffs - unseeded")[0] == "Плей-офф без посева"
    assert zone("") is None


def test_table_labels():
    rows = tuple(Standing(i, str(i), f"T{i}", None, 14, 1, 1, 1, 0, 3) for i in range(1, 4))
    heading, subtitle = table_labels(EPL, [Table("Premier League", rows)], date(2026, 12, 10))
    assert heading.endswith("<b>Таблица АПЛ после 14-го тура</b>")
    assert subtitle == "ТУРНИРНАЯ ТАБЛИЦА  •  ПОСЛЕ 14-ГО ТУРА"
    uneven = rows[:2] + (Standing(3, "3", "T3", None, 13, 1, 1, 1, 0, 3),)
    heading, subtitle = table_labels(UNL, [Table("Group A1", uneven), Table("Group A2", rows)],
                                     date(2026, 12, 10))
    assert heading.endswith("<b>Таблица Лиги наций на 10 декабря</b>")
    assert subtitle == "ГРУППОВОЙ ЭТАП  •  10 ДЕКАБРЯ"


def test_table_card_renders_leagues_and_groups():
    rows = tuple(Standing(i, str(i), f"Team {i}", f"https://x/{i}.png", 14, 9, 4, 1, 10 - i, 40 - i,
                          "Champions League" if i <= 4 else "Relegation" if i >= 18 else "")
                 for i in range(1, 21))
    crests = {f"https://x/{i}.png": png((20, 20, 60, 255) if i == 10 else (200, 30, 30, 255))
              for i in range(1, 21)}
    league = Image.open(io.BytesIO(render_table_card(
        "АПЛ", "ТУРНИРНАЯ ТАБЛИЦА", [Table("", rows)], crests, brand="FUTERA", brand_logo=None,
        league_logo=png((255, 255, 255, 255)), key="epl")))
    groups = Image.open(io.BytesIO(render_table_card(
        "Лига наций", "ГРУППЫ", [Table(f"Group A{i}", rows[:4]) for i in range(1, 7)], {},
        brand="", brand_logo=None, league_logo=None, key="unl")))
    big = Image.open(io.BytesIO(render_table_card(
        "Лига чемпионов", "ОБЩИЙ ЭТАП", [Table("League Phase", rows + rows[:16])], {},
        brand="", brand_logo=None, league_logo=None, key="ucl")))
    assert league.format == "JPEG" and league.width == 1200
    assert groups.height < league.height + 400  # only the top division: 4 groups of 6
    assert big.height <= 2560  # Telegram keeps the full size of a 36-team table


def player(name, position, place, number="1"):
    return Player(name, number, position, place)


ARSENAL = Lineup("359", "Arsenal", None, "e20520", "4-2-3-1", (
    player("David Raya", "G", 1), player("Piero Hincapié", "LB", 3),
    player("Gabriel Magalhães", "CD-L", 6), player("Ezri Konsa", "CD-R", 5),
    player("Jurriën Timber", "RB", 2), player("Myles Lewis-Skelly", "LM", 4),
    player("Declan Rice", "RM", 8), player("Martin Ødegaard", "AM", 10),
    player("Christos Tzolis", "AM-L", 11), player("Noni Madueke", "AM-R", 7),
    player("Viktor Gyökeres", "F", 9)), alt_color="003399")


def test_formation_lines_follow_the_formation_from_left_to_right():
    lines = formation_lines(ARSENAL)
    assert [[p.name.split()[-1] for p in line] for line in lines] == [
        ["Raya"], ["Hincapié", "Magalhães", "Konsa", "Timber"], ["Lewis-Skelly", "Rice"],
        ["Tzolis", "Ødegaard", "Madueke"], ["Gyökeres"]]
    unknown = Lineup("1", "X", None, None, "", ARSENAL.starters)
    assert [len(line) for line in formation_lines(unknown)] == [1, 4, 2, 4]


def test_side_colors_keep_the_teams_apart():
    red_too = Lineup("2", "Liverpool", None, "c8102e", "", ARSENAL.starters, alt_color="ffffff")
    home, away = side_colors(ARSENAL, red_too, THEMES["epl"])
    assert home == (226, 5, 32) and away == (255, 255, 255)


def test_parse_lineups_needs_both_elevens():
    def roster(side, starters):
        return {"homeAway": side, "formation": "4-3-3",
                "team": {"id": side, "displayName": side.title(), "color": "ffffff"},
                "roster": [{"starter": i < starters, "jersey": str(i + 1),
                            "athlete": {"displayName": f"Player {i}"},
                            "position": {"abbreviation": "G" if i == 0 else "CD"},
                            "formationPlace": i + 1 if i < starters else 0}
                           for i in range(starters + 5)]}

    home, away = parse_lineups({"rosters": [roster("home", 11), roster("away", 11)]})
    assert home.name == "Home" and len(home.starters) == 11 and len(away.subs) == 5
    assert parse_lineups({"rosters": [roster("home", 11), roster("away", 0)]}) is None
    assert parse_lineups({}) is None


def test_lineup_card_renders():
    data = render_lineup_card(
        "Составы", "ЛИГА ЧЕМПИОНОВ", Side(ARSENAL, "Арсенал", (226, 5, 32), {"David Raya": "Райя"}),
        Side(ARSENAL, "Арсенал", (255, 255, 255), {}), {}, kickoff="23:00", brand="FUTERA",
        brand_logo=None, league_logo=None, key="ucl")
    image = Image.open(io.BytesIO(data))
    assert image.format == "JPEG" and image.width == 1200


def lineup_match(match_id, home, minutes):
    return Match(match_id, "eng.1", datetime.now(timezone.utc) + timedelta(minutes=minutes),
                 "pre", "STATUS_SCHEDULED", False, "", TeamScore("1", home, None, None, False),
                 TeamScore("2", "Brentford", None, None, False))


def test_lineups_of_top_matches_are_sent_once_when_announced(tmp_path):
    class Espn:
        def __init__(self):
            self.matches = [lineup_match("top", "Arsenal", 50), lineup_match("small", "Fulham", 50),
                            lineup_match("later", "Chelsea", 180)]
            self.announced: set[str] = set()
            self.asked: list[str] = []

        async def scoreboard(self, code, day):
            return self.matches if code == "eng.1" else []

        async def lineups(self, code, event_id):
            self.asked.append(event_id)
            return (ARSENAL, ARSENAL) if event_id in self.announced else None

    async def scenario():
        db = await Storage.open(tmp_path / "lineups.sqlite3")
        try:
            settings = SettingsStore(db)
            await settings.update(lambda s: s.categories.intersection_update({"epl"}))
            espn = Espn()
            service = MatchService(espn, db, settings, tz=timezone.utc, interval=60,
                                   digest_time=datetime.now(timezone.utc).time())
            sent = []

            async def send(match, league, lineups):
                sent.append((match.id, league.key))
                return True

            assert await service.poll_lineups(send) == 0  # not announced yet
            assert espn.asked == ["top"]  # neither a small match nor one three hours away
            assert await service.poll_lineups(send) == 0  # the next look is in 3 minutes
            espn.announced.add("top")
            assert await service.poll_lineups(send, force=True) == 1
            assert await service.poll_lineups(send, force=True) == 0
            assert sent == [("top", "epl")]

            await settings.update(lambda s: setattr(s, "lineups", False))
            espn.matches.append(lineup_match("off", "Liverpool", 40))
            espn.announced.add("off")
            assert await service.poll_lineups(send, force=True) == 0
        finally:
            await db.close()

    asyncio.run(scenario())


def test_long_tables_are_split_in_two_pictures():
    rows = tuple(Standing(i, str(i), f"T{i}", None, 6, 1, 1, 1, 0, 3) for i in range(1, 37))
    top, bottom = split_tables([Table("League Phase", rows)])
    assert [len(t.rows) for t in top + bottom] == [18, 18]
    assert places(top) == "МЕСТА 1–18" and places(bottom) == "МЕСТА 19–36"
    assert split_tables([Table("", rows[:20])]) == [[Table("", rows[:20])]]
    groups = [Table(f"Group A{i}", rows[:4]) for i in range(1, 7)]
    assert split_tables(groups) == [groups[:4]]  # groups: one picture, the top division
    half = Image.open(io.BytesIO(render_table_card(
        "Лига чемпионов", "ОБЩИЙ ЭТАП  •  МЕСТА 1–18", top, {}, brand="", brand_logo=None,
        league_logo=None, key="ucl")))
    assert half.height < 1800  # roomy rows again, readable on a phone
