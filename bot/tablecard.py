"""A competition's standings as a FUTERA card, in the same colours as its match-day cards.

Every team is a row: its place in a badge coloured by the zone it is in (Champions League,
relegation…), the crest, the name and the numbers; a legend of the zones closes the card.
A group stage (the Nations League) is drawn as several small tables one under another.

Everything here is synchronous and CPU-bound: call it through ``asyncio.to_thread``.
"""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFilter, ImageStat

from .cards import FUTERA_RED, FUTERA_WHITE, _contain, _fit_label, _open, _paste_center, condensed, score_font
from .daycard import (
    FOOTER, FUTERA_THEME, HEADER, MARGIN, THEMES, WIDTH, Theme, _background, _draw_header, _mix,
    _rounded,
)
from .espn import Standing, Table
from .render import team_name

RGB = tuple[int, int, int]
INK = (14, 16, 24)

BLUE, LIGHT_BLUE = (64, 140, 255), (140, 185, 255)
ORANGE, GREEN = (255, 140, 40), (46, 204, 113)
YELLOW, PALE_YELLOW = (250, 204, 21), (253, 230, 150)
PINK, RED = (244, 114, 182), (239, 68, 68)

# ESPN's zone notes (checked in this order: the first match wins) → label and colour.
_ZONES: tuple[tuple[str, str, RGB], ...] = (
    ("round of 16", "1/8 финала", GREEN),
    ("qualifies for qfs", "1/4 финала", GREEN),
    ("playoffs - seeded", "Плей-офф, посев", YELLOW),
    ("playoffs - unseeded", "Плей-офф без посева", PALE_YELLOW),
    ("champions league qualifying", "Квалификация ЛЧ", LIGHT_BLUE),
    ("champions league", "Лига чемпионов", BLUE),
    ("europa league", "Лига Европы", ORANGE),
    ("conference league", "Квалификация ЛК", GREEN),
    ("relegation playoff", "Стыки за сохранение места", PINK),
    ("relegat", "Зона вылета", RED),
    ("eliminated", "Выбывают", RED),
)
_STATS = ("И", "В", "Н", "П", "РМ", "О")
MAX_GROUPS = 4  # a group stage shows its top division (the Nations League's A1–A4)


def lift_dark(crest: Image.Image) -> Image.Image:
    """A dark crest (Tottenham's navy cockerel) gets a light halo, or it vanishes on the
    dark card."""
    crest = crest.convert("RGBA")
    alpha = crest.getchannel("A")
    if not alpha.getbbox():
        return crest
    luma = ImageStat.Stat(crest.convert("L"), alpha).mean[0]
    if luma >= 70:
        return crest
    pad = 6
    canvas = Image.new("RGBA", (crest.width + 2 * pad, crest.height + 2 * pad))
    halo_alpha = Image.new("L", canvas.size)
    halo_alpha.paste(alpha, (pad, pad))
    halo_alpha = halo_alpha.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(3))
    halo = Image.new("RGBA", canvas.size, (235, 238, 245, 0))
    halo.putalpha(halo_alpha.point(lambda a: int(a * 0.85)))
    canvas.alpha_composite(halo)
    canvas.alpha_composite(crest, (pad, pad))
    return canvas


SPLIT_FROM = 21  # a table this long becomes two pictures: one would be too small to read


def split_tables(tables: Sequence[Table]) -> list[list[Table]]:
    """The tables of each picture: a long league table (36 teams of a European league phase)
    is cut in two halves, places 1–18 and 19–36; groups stay together."""
    tables = list(tables)[:MAX_GROUPS]
    if len(tables) != 1 or len(tables[0].rows) < SPLIT_FROM:
        return [tables]
    table = tables[0]
    half = (len(table.rows) + 1) // 2
    return [[Table(table.name, table.rows[:half])], [Table(table.name, table.rows[half:])]]


def places(tables: Sequence[Table]) -> str:
    """«МЕСТА 1–18» for one part of a split table."""
    ranks = [row.rank for table in tables for row in table.rows if row.rank]
    return f"МЕСТА {min(ranks)}–{max(ranks)}" if ranks else ""


def zone(note: str) -> tuple[str, RGB] | None:
    lowered = note.lower()
    for key, label, color in _ZONES:
        if key in lowered:
            return label, color
    return None


@dataclass(frozen=True, slots=True)
class Geometry:
    row: int
    gap: int
    name: int  # team name font size
    numbers: int

    @property
    def step(self) -> int:
        return self.row + self.gap


ROOMY = Geometry(row=60, gap=8, name=32, numbers=30)
COMPACT = Geometry(row=46, gap=6, name=27, numbers=25)  # 36 teams of a European league phase
GROUP_TITLE = 64
COLUMN_TITLES = 44


def _columns() -> list[tuple[str, int, int]]:
    """``(title, center x, width)`` of the numbers, from «И» to the points."""
    right = WIDTH - MARGIN - 10
    widths = {"РМ": 84, "О": 86}
    result: list[tuple[str, int, int]] = []
    for title in reversed(_STATS):
        width = widths.get(title, 62)
        result.append((title, right - width // 2, width))
        right -= width + (14 if title == "О" else 0)
    return list(reversed(result))


def _numbers(row: Standing) -> list[str]:
    diff = f"+{row.goal_diff}" if row.goal_diff > 0 else str(row.goal_diff)
    return [str(row.played), str(row.wins), str(row.draws), str(row.losses), diff,
            str(row.points)]


def _group_name(name: str) -> str:
    return name.upper().replace("GROUP", "ГРУППА").strip()


def _legend(tables: Sequence[Table]) -> list[tuple[str, RGB]]:
    seen: dict[str, RGB] = {}
    for table in tables:
        for row in table.rows:
            found = zone(row.zone)
            if found and found[0] not in seen:
                seen[found[0]] = found[1]
    return list(seen.items())


def _legend_rows(items: Sequence[tuple[str, RGB]], font) -> list[list[tuple[str, RGB]]]:
    rows: list[list[tuple[str, RGB]]] = [[]]
    width = 0
    for label, color in items:
        item = 34 + int(font.getlength(label)) + 36
        if rows[-1] and width + item > WIDTH - 2 * MARGIN:
            rows.append([])
            width = 0
        rows[-1].append((label, color))
        width += item
    return [row for row in rows if row]


def render_table_card(title: str, subtitle: str, tables: Sequence[Table],
                      crest_bytes: Mapping[str, bytes | None], *, brand: str,
                      brand_logo: bytes | None, league_logo: bytes | None,
                      key: str = "") -> bytes:
    """The standings as a JPEG. ``key`` («epl», «ucl»…) picks the competition's colours."""
    theme = THEMES.get(key, FUTERA_THEME)
    tables = list(tables)[:MAX_GROUPS]
    grouped = len(tables) > 1
    count = sum(len(t.rows) for t in tables)
    geometry = COMPACT if count > 24 else ROOMY
    crest_size = geometry.row - 14
    crests = {url: lift_dark(_contain(image, (crest_size, crest_size)))
              for url, data in crest_bytes.items() if (image := _open(data)) is not None}
    logo = _open(brand_logo)
    if logo is not None:
        logo = _contain(logo, (240, 50))
    league_full = _open(league_logo)
    league = _contain(league_full, (88, 88)) if league_full is not None else None

    legend_font = condensed(24, 650)
    legend = _legend_rows(_legend(tables), legend_font)
    body = COLUMN_TITLES + sum(
        (GROUP_TITLE if grouped else 0) + len(t.rows) * geometry.step for t in tables)
    legend_height = 24 + len(legend) * 44 if legend else 0
    height = HEADER + body + legend_height + FOOTER
    canvas = _background(height, theme, key, league_full)
    _draw_header(canvas, theme, (brand.strip() or "FUTERA").upper(), logo, title.upper(), league,
                 subtitle, "")

    draw = ImageDraw.Draw(canvas)
    columns = _columns()
    y = HEADER
    title_font = condensed(22, 650)
    for name, center, _ in columns:
        draw.text((center, y + COLUMN_TITLES // 2 - 6), name, font=title_font,
                  fill=theme.muted, anchor="mm")
    draw.text((MARGIN + 150, y + COLUMN_TITLES // 2 - 6), "КОМАНДА", font=title_font,
              fill=theme.muted, anchor="lm")
    y += COLUMN_TITLES

    parts = _row_parts(geometry, theme)
    for table in tables:
        if grouped:
            draw.text((MARGIN, y + GROUP_TITLE // 2), _group_name(table.name),
                      font=score_font(30), fill=theme.accent, anchor="lm")
            y += GROUP_TITLE
        for index, row in enumerate(table.rows):
            _draw_row(canvas, row, y, geometry, theme, parts, crests, columns,
                      shade=index % 2 == 1)
            y += geometry.step

    if legend:
        y += 24
        for line in legend:
            x = MARGIN
            for label, color in line:
                draw.rounded_rectangle((x, y + 8, x + 22, y + 30), 6, fill=color)
                draw.text((x + 34, y + 19), label, font=legend_font, fill=FUTERA_WHITE,
                          anchor="lm")
                x += 34 + int(legend_font.getlength(label)) + 36
            y += 44

    line = height - FOOTER + 20
    draw.line((MARGIN, line, WIDTH - MARGIN, line), fill=theme.line, width=2)
    draw.text((MARGIN, line + 30), "ДАННЫЕ ESPN", font=condensed(21, 600), fill=theme.muted,
              anchor="lm")
    draw.rectangle((0, height - 7, WIDTH, height), fill=FUTERA_RED)
    result = io.BytesIO()
    canvas.convert("RGB").save(result, "JPEG", quality=92, optimize=True)
    return result.getvalue()


def _row_parts(geometry: Geometry, theme: Theme) -> dict[str, Image.Image]:
    width = WIDTH - 2 * MARGIN
    badge = geometry.row - 16
    return {
        "row": _rounded((width, geometry.row), 12, theme.panel, theme.line, top=theme.panel_top,
                        opacity=0.9),
        "shade": _rounded((width, geometry.row), 12, _mix(theme.panel, theme.base, 0.35),
                          theme.line, opacity=0.86),
        "badge": _rounded((badge, badge), 9, theme.tile, theme.tile_line),
        "points": _rounded((86, geometry.row - 12), 10, _mix(theme.score, theme.base, 0.35),
                           _mix(theme.score, WHITE_RGB, 0.25)),
    }


WHITE_RGB: RGB = (255, 255, 255)


def _draw_row(canvas: Image.Image, row: Standing, top: int, geometry: Geometry, theme: Theme,
              parts: Mapping[str, Image.Image], crests: Mapping[str, Image.Image],
              columns: Sequence[tuple[str, int, int]], *, shade: bool) -> None:
    draw = ImageDraw.Draw(canvas)
    middle = top + geometry.row // 2
    canvas.alpha_composite(parts["shade" if shade else "row"], (MARGIN, top))

    found = zone(row.zone)
    badge = geometry.row - 16
    left = MARGIN + 16
    if found is not None:
        draw.rounded_rectangle((left, middle - badge // 2, left + badge, middle + badge // 2), 9,
                               fill=found[1])
        ink: RGB = INK
    else:
        canvas.alpha_composite(parts["badge"], (left, middle - badge // 2))
        ink = FUTERA_WHITE
    draw.text((left + badge // 2, middle), str(row.rank or "–"),
              font=score_font(geometry.numbers - 4), fill=ink, anchor="mm")

    crest = crests.get(row.logo or "")
    if crest is not None:
        _paste_center(canvas, crest, (MARGIN + 110, middle))

    name_left = MARGIN + 150
    room = columns[0][1] - columns[0][2] // 2 - 16 - name_left
    name = team_name(row.name)
    draw.text((name_left, middle), name, font=_fit_label(name, _name_font, geometry.name, room),
              fill=FUTERA_WHITE, anchor="lm")

    for (title, center, _), value in zip(columns, _numbers(row), strict=True):
        if title == "О":
            box = parts["points"]
            canvas.alpha_composite(box, (center - box.width // 2, middle - box.height // 2))
            draw.text((center, middle), value, font=score_font(geometry.numbers + 2),
                      fill=FUTERA_WHITE, anchor="mm")
        else:
            color = FUTERA_WHITE if title in ("И", "РМ") else _mix(FUTERA_WHITE, theme.muted, 0.5)
            draw.text((center, middle), value, font=condensed(geometry.numbers, 600),
                      fill=color, anchor="mm")


def _name_font(size: int):
    return condensed(size, 700)
