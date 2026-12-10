"""Starting line-ups as a FUTERA card: both elevens on one pitch, placed by their formation.

The home team is in the upper half (its goalkeeper at the top), the away team in the lower
half; each player is a disc in the team's colour with the shirt number and the surname under
it. The header is the same as on the match-day cards, in the competition's colours.

Everything here is synchronous and CPU-bound: call it through ``asyncio.to_thread``.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from PIL import Image, ImageDraw, ImageFilter

from .cards import (
    FUTERA_RED, FUTERA_WHITE, _contain, _fit_label, _open, _paste_center, _rgb, condensed,
    score_font,
)
from .daycard import (
    FOOTER, FUTERA_THEME, HEADER, MARGIN, THEMES, WIDTH, Theme, _background, _draw_header, _mix,
    _rounded,
)
from .espn import Lineup, Player
from .tablecard import lift_dark

RGB = tuple[int, int, int]
WHITE: RGB = (255, 255, 255)
INK: RGB = (12, 14, 22)

TEAMS_ROW = 110  # the bar with both teams under the header
PITCH_TOP = HEADER + TEAMS_ROW + 18
PITCH_HEIGHT = 1320
DISC = 62

# How far up the pitch a position plays (0 — goalkeeper, 5 — centre-forward).
_DEPTH = (
    (r"^G", 0.0), (r"^(CD|CB|SW|D)\b|^(CD|CB)-", 1.0), (r"^[LR]B$", 1.0),
    (r"^[LR]?WB$", 1.5), (r"^DM|^CDM", 2.0), (r"^(CM|M)\b|^CM-|^[LR]M$", 3.0),
    (r"^AM|^CAM", 4.0), (r"^[LR]W$", 4.5), (r"^(F|CF|ST|S)\b|^CF-", 5.0),
)


def depth(position: str) -> float:
    for pattern, value in _DEPTH:
        if re.search(pattern, position):
            return value
    return 3.0


def lateral(position: str) -> int:
    """Left (negative) to right (positive) as the team attacks."""
    if position.endswith("-L"):
        return -1
    if position.endswith("-R"):
        return 1
    if re.match(r"^L(B|WB|M|W)$", position):
        return -2
    if re.match(r"^R(B|WB|M|W)$", position):
        return 2
    return 0


def formation_lines(lineup: Lineup) -> list[list[Player]]:
    """The eleven split into lines from the goalkeeper forward, each from left to right."""
    players = list(lineup.starters)
    keeper = next((p for p in players if p.position.startswith("G") or p.place == 1),
                  players[0])
    outfield = [p for p in players if p is not keeper]
    sizes = [int(n) for n in re.findall(r"\d+", lineup.formation)]
    if sum(sizes) != len(outfield) or not sizes:
        sizes = _guess_sizes(outfield)
    ordered = sorted(outfield, key=lambda p: (depth(p.position), p.place))
    lines: list[list[Player]] = [[keeper]]
    start = 0
    for size in sizes:
        line = ordered[start:start + size]
        start += size
        lines.append(sorted(line, key=lambda p: (lateral(p.position), p.place)))
    return lines


def _guess_sizes(outfield: Sequence[Player]) -> list[int]:
    """Line sizes from the positions when ESPN gives no usable formation."""
    counts: dict[float, int] = {}
    for player in outfield:
        key = min(depth(player.position), 5.0)
        key = 1.0 if key <= 1.5 else 3.0 if key <= 3.0 else 5.0
        counts[key] = counts.get(key, 0) + 1
    return [counts[k] for k in sorted(counts)]


@dataclass(frozen=True, slots=True)
class Side:
    lineup: Lineup
    name: str  # the team's name in Russian
    color: RGB
    surnames: Mapping[str, str]


def _team_color(hex_color: str | None, fallback: RGB) -> RGB:
    color = _rgb(hex_color, fallback)
    if sum(color) < 150:  # navy or black shirts: lighter, or the discs vanish on the pitch
        color = _mix(color, WHITE, 0.45)
    return color


def _distance(a: RGB, b: RGB) -> float:
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def side_colors(home: Lineup, away: Lineup, theme: Theme) -> tuple[RGB, RGB]:
    """Disc colours: the teams' own, the away side switching to its second colour (or white)
    when both would look alike."""
    home_color = _team_color(home.color, theme.accent)
    away_color = _team_color(away.color, WHITE)
    if _distance(home_color, away_color) < 110:
        away_color = _team_color(away.alt_color, WHITE)
        if _distance(home_color, away_color) < 110:
            away_color = WHITE if _distance(home_color, WHITE) >= 110 else INK
    return home_color, away_color


def _ink(color: RGB) -> RGB:
    luma = 0.299 * color[0] + 0.587 * color[1] + 0.114 * color[2]
    return INK if luma > 150 else WHITE


def _pitch(theme: Theme, size: tuple[int, int]) -> Image.Image:
    width, height = size
    grass = _mix(theme.base, (20, 90, 55), 0.35)
    field = _rounded(size, 26, grass, _mix(grass, WHITE, 0.25), width=3, opacity=0.92)
    stripes = Image.new("RGBA", size)
    draw = ImageDraw.Draw(stripes)
    band = height // 12
    for index in range(0, 12, 2):
        draw.rectangle((0, index * band, width, (index + 1) * band), fill=WHITE + (10,))
    stripes.putalpha(Image.composite(stripes.getchannel("A"), Image.new("L", size),
                                     field.getchannel("A")))
    field.alpha_composite(stripes)

    lines = Image.new("RGBA", size)
    draw = ImageDraw.Draw(lines)
    mark = WHITE + (70,)
    pad = 24
    draw.rectangle((pad, pad, width - pad, height - pad), outline=mark, width=3)
    middle = height // 2
    draw.line((pad, middle, width - pad, middle), fill=mark, width=3)
    draw.ellipse((width // 2 - 110, middle - 110, width // 2 + 110, middle + 110), outline=mark,
                 width=3)
    draw.ellipse((width // 2 - 6, middle - 6, width // 2 + 6, middle + 6), fill=mark)
    box_w, box_h, small_w, small_h = 520, 190, 240, 70
    for top in (True, False):
        edge = pad if top else height - pad
        sign = 1 if top else -1
        draw.rectangle(_box(width, edge, box_w, box_h * sign), outline=mark, width=3)
        draw.rectangle(_box(width, edge, small_w, small_h * sign), outline=mark, width=3)
    field.alpha_composite(lines)
    return field


def _box(width: int, edge: int, box_width: int, depth_px: int) -> tuple[int, int, int, int]:
    left = (width - box_width) // 2
    y1, y2 = sorted((edge, edge + depth_px))
    return left, y1, left + box_width, y2


def _disc(color: RGB, keeper: bool) -> Image.Image:
    size = DISC * 3
    big = Image.new("RGBA", (size + 60, size + 60))
    draw = ImageDraw.Draw(big)
    draw.ellipse((30, 42, 30 + size, 42 + size), fill=(0, 0, 0, 120))  # shadow
    big = big.filter(ImageFilter.GaussianBlur(9))
    draw = ImageDraw.Draw(big)
    fill = _mix(color, WHITE, 0.15) if keeper else color
    draw.ellipse((30, 30, 30 + size, 30 + size), fill=fill + (255,),
                 outline=WHITE + (235,), width=9)
    return big.resize(((size + 60) // 3, (size + 60) // 3), Image.Resampling.LANCZOS)


def _draw_side(canvas: Image.Image, side: Side, area: tuple[int, int, int, int], *,
               top: bool) -> None:
    """One team's half: the goalkeeper at the outer goal, the forwards near the halfway line."""
    left, upper, right, lower = area
    lines = formation_lines(side.lineup)
    draw = ImageDraw.Draw(canvas)
    count = len(lines)
    discs = {False: _disc(side.color, False), True: _disc(side.color, True)}
    ink = _ink(side.color)
    for index, line in enumerate(lines):
        share = 0.06 if index == 0 else 0.27 + 0.6 * (index - 1) / max(1, count - 2)
        y = upper + int((lower - upper) * share) if top else lower - int((lower - upper) * share)
        players = list(reversed(line)) if top else line  # facing down, its left is our right
        slot = (right - left) / len(players)
        for position, player in enumerate(players):
            x = int(left + slot * (position + 0.5))
            disc = discs[index == 0]
            _paste_center(canvas, disc, (x, y))
            number = player.number or "–"
            draw.text((x, y - 1), number, font=score_font(28 if len(number) < 3 else 22),
                      fill=ink, anchor="mm")
            name = side.surnames.get(player.name) or player.name.split()[-1]
            font = _fit_label(name, _name_font, 27, int(min(slot, 230)) - 12)
            _shadowed(canvas, (x, y + DISC // 2 + 22), name, font)


def _shadowed(canvas: Image.Image, xy: tuple[int, int], text: str, font) -> None:
    layer = Image.new("RGBA", canvas.size)
    ImageDraw.Draw(layer).text((xy[0], xy[1] + 2), text, font=font, fill=(0, 0, 0, 200),
                               anchor="mm")
    canvas.alpha_composite(layer.filter(ImageFilter.GaussianBlur(3)))
    ImageDraw.Draw(canvas).text(xy, text, font=font, fill=FUTERA_WHITE, anchor="mm")


def _name_font(size: int):
    return condensed(size, 700)


def _draw_teams(canvas: Image.Image, theme: Theme, home: Side, away: Side,
                crests: Mapping[str, Image.Image], center_label: str) -> None:
    """The bar under the header: both teams with their crests and formations."""
    draw = ImageDraw.Draw(canvas)
    top = HEADER - 6
    height = TEAMS_ROW - 12
    middle = top + height // 2
    half = (WIDTH - 2 * MARGIN - 200) // 2
    panel = _rounded((half, height), 16, theme.panel, theme.line, top=theme.panel_top,
                     opacity=0.92)
    center = _rounded((184, height), 16, theme.score, _mix(theme.score, WHITE, 0.45),
                      top=_mix(theme.score, WHITE, 0.25))
    canvas.alpha_composite(panel, (MARGIN, top))
    canvas.alpha_composite(panel, (WIDTH - MARGIN - half, top))
    canvas.alpha_composite(center, ((WIDTH - 184) // 2, top))
    draw.text((WIDTH // 2, middle), center_label,
              font=_fit_label(center_label, score_font, 44, 160), fill=FUTERA_WHITE, anchor="mm")

    for side, is_home in ((home, True), (away, False)):
        crest = crests.get(side.lineup.logo or "")
        panel_left = MARGIN if is_home else WIDTH - MARGIN - half
        crest_x = panel_left + 52 if is_home else panel_left + half - 52
        if crest is not None:
            _paste_center(canvas, crest, (crest_x, middle))
        text_room = half - 130
        name = side.name.upper()
        font = _fit_label(name, _name_font, 36, text_room)
        formation = side.lineup.formation
        anchor_x = panel_left + 100 if is_home else panel_left + half - 100
        anchor = "lm" if is_home else "rm"
        draw.text((anchor_x, middle - (13 if formation else 0)), name, font=font,
                  fill=FUTERA_WHITE, anchor=anchor)
        if formation:
            draw.text((anchor_x, middle + 22), formation, font=condensed(24, 650),
                      fill=side.color, anchor=anchor)


def render_lineup_card(title: str, subtitle: str, home: Side, away: Side,
                       crest_bytes: Mapping[str, bytes | None], *, kickoff: str, brand: str,
                       brand_logo: bytes | None, league_logo: bytes | None,
                       key: str = "") -> bytes:
    """Both starting elevens as a JPEG. ``key`` («ucl», «epl»…) picks the colours."""
    theme = THEMES.get(key, FUTERA_THEME)
    crests = {url: lift_dark(_contain(image, (64, 64)))
              for url, data in crest_bytes.items() if (image := _open(data)) is not None}
    logo = _open(brand_logo)
    if logo is not None:
        logo = _contain(logo, (240, 50))
    league_full = _open(league_logo)
    league = _contain(league_full, (88, 88)) if league_full is not None else None

    height = PITCH_TOP + PITCH_HEIGHT + FOOTER
    canvas = _background(height, theme, key, league_full)
    _draw_header(canvas, theme, (brand.strip() or "FUTERA").upper(), logo, title.upper(), league,
                 subtitle, "")
    _draw_teams(canvas, theme, home, away, crests, kickoff)

    pitch_size = (WIDTH - 2 * MARGIN, PITCH_HEIGHT)
    canvas.alpha_composite(_pitch(theme, pitch_size), (MARGIN, PITCH_TOP))
    inner = 130  # space around the halfway line between the two front lines
    middle = PITCH_TOP + PITCH_HEIGHT // 2
    _draw_side(canvas, home, (MARGIN + 20, PITCH_TOP + 40, WIDTH - MARGIN - 20, middle - inner // 2),
               top=True)
    _draw_side(canvas, away, (MARGIN + 20, middle + inner // 2, WIDTH - MARGIN - 20,
                              PITCH_TOP + PITCH_HEIGHT - 95), top=False)

    draw = ImageDraw.Draw(canvas)
    line = height - FOOTER + 26
    draw.text((MARGIN, line + 20), "ДАННЫЕ ESPN", font=condensed(21, 600), fill=theme.muted,
              anchor="lm")
    draw.rectangle((0, height - 7, WIDTH, height), fill=FUTERA_RED)
    result = io.BytesIO()
    canvas.convert("RGB").save(result, "JPEG", quality=92, optimize=True)
    return result.getvalue()
