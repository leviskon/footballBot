"""Draw a day's fixtures and scores in the FUTERA news-cover style."""

from __future__ import annotations

import io
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, tzinfo

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from .cards import (
    FUTERA_INK, FUTERA_RED, FUTERA_WHITE, _contain, _fit_label, _open, _paste_center,
    _vertical_fade, brand_font, condensed, score_font,
)
from .config import MOSCOW_TZ
from .espn import Match
from .render import _score, format_day, team_name, unplayed_label

WIDTH = 1200
MARGIN = 52
HEADER = 250
ROW_HEIGHT = 82
ROW_GAP = 9
PAGE_SIZE = 12
FOOTER = 69
PANEL_WIDTH = 450
PANEL = (17, 24, 38)
PANEL_LINE = (39, 50, 68)
MUTED = (166, 182, 204)


def _timezone_label(day: date, tz: tzinfo) -> str:
    if tz == MOSCOW_TZ:
        return "ВРЕМЯ МСК"
    start = datetime.combine(day, time.min, tzinfo=tz).strftime("%z")
    end = datetime.combine(day, time.max, tzinfo=tz).strftime("%z")
    if start != end:
        return str(tz)
    return f"UTC{start[:3]}:{start[3:5]}" if start and start != "+0000" else "UTC"


def _match_badge(match: Match, tz: tzinfo) -> tuple[str, str]:
    if match.is_cancelled:
        return unplayed_label(match).upper(), ""
    if match.is_final:
        score = f"{_score(match.home)}:{_score(match.away)}"
        if match.on_penalties and match.home.shootout is not None and match.away.shootout is not None:
            return score, f"ПЕН. {match.home.shootout}:{match.away.shootout}"
        return score, "ДОП. ВРЕМЯ" if match.after_extra_time else "ФИНАЛ"
    if match.is_live:
        clock = "ПЕРЕРЫВ" if match.status_name == "STATUS_HALFTIME" else match.clock or "ИДЁТ"
        return f"{_score(match.home)}:{_score(match.away)}", clock
    if match.state == "post":
        return "ЖДЁМ ИТОГ", ""
    return match.kickoff.astimezone(tz).strftime("%H:%M"), ""


def _header_art() -> Image.Image:
    art = Image.new("RGBA", (WIDTH, HEADER), FUTERA_INK + (255,))
    glow = Image.new("RGBA", art.size)
    ImageDraw.Draw(glow).ellipse((520, -195, 1450, 215), fill=(157, 13, 47, 134))
    art.alpha_composite(glow.filter(ImageFilter.GaussianBlur(84)))

    pitch = Image.new("RGBA", (452, 274))
    draw = ImageDraw.Draw(pitch)
    marking = (239, 166, 181, 41)
    draw.rectangle((6, 6, 445, 267), outline=marking, width=3)
    draw.line((226, 6, 226, 267), fill=marking, width=3)
    draw.ellipse((179, 90, 273, 184), outline=marking, width=3)
    for left, right in ((6, 79), (372, 445)):
        draw.rectangle((left, 64, right, 209), outline=marking, width=3)
    art.alpha_composite(pitch.rotate(22, Image.Resampling.BICUBIC, expand=True), (697, -136))

    slashes = Image.new("RGBA", art.size)
    draw = ImageDraw.Draw(slashes)
    draw.polygon([(1095, 0), (1145, 0), (986, HEADER), (936, HEADER)],
                 fill=(204, 19, 57, 57))
    draw.polygon([(1159, 0), (1171, 0), (1012, HEADER), (1000, HEADER)],
                 fill=(239, 41, 76, 77))
    art.alpha_composite(slashes)
    art.alpha_composite(_vertical_fade(art.size, 162, HEADER - 1, FUTERA_INK))
    return art


def _team_panel() -> Image.Image:
    """A cut-corner panel that can be mirrored for the away team."""
    size = (PANEL_WIDTH, ROW_HEIGHT)
    points = [(0, 0), (PANEL_WIDTH - 23, 0), (PANEL_WIDTH - 1, 22),
              (PANEL_WIDTH - 1, ROW_HEIGHT - 1), (22, ROW_HEIGHT - 1), (0, ROW_HEIGHT - 23)]
    mask = Image.new("L", size)
    ImageDraw.Draw(mask).polygon(points, fill=255)
    panel = Image.new("RGBA", size, PANEL + (0,))
    panel.putalpha(mask)
    light = _vertical_fade(size, 0, ROW_HEIGHT, (32, 44, 63), reverse=True, max_alpha=145)
    light.putalpha(ImageChops.multiply(light.getchannel("A"), mask))
    panel.alpha_composite(light)
    ImageDraw.Draw(panel).line(points[:3], fill=PANEL_LINE, width=2)
    return panel


def _draw_match(canvas: Image.Image, draw: ImageDraw.ImageDraw, match: Match, y: int,
                logos: Mapping[str, Image.Image], tz: tzinfo,
                panels: tuple[Image.Image, Image.Image]) -> None:
    middle = y + ROW_HEIGHT // 2
    canvas.alpha_composite(panels[0], (MARGIN, y))
    canvas.alpha_composite(panels[1], (WIDTH - MARGIN - PANEL_WIDTH, y))
    for team, anchor, name_x, logo_x in (
        (match.home, "rm", 411, 457), (match.away, "lm", 789, 743),
    ):
        name = team_name(team.name).upper()
        draw.text((name_x, middle), name, fill=FUTERA_WHITE, anchor=anchor,
                  font=_fit_label(name, _team_font, 42, 340))
        if team.logo and (logo := logos.get(team.logo)) is not None:
            _paste_center(canvas, logo, (logo_x, middle))

    live = match.is_live and not match.is_cancelled
    box = (514, y, 686, y + ROW_HEIGHT - 1)
    accent = (255, 116, 142)
    if match.is_final:
        draw.rectangle(box, fill=FUTERA_RED)
        draw.line((514, y, 686, y), fill=accent, width=2)
        draw.line((514, y + ROW_HEIGHT - 1, 686, y + ROW_HEIGHT - 1),
                  fill=(154, 8, 37), width=2)
    else:
        draw.rectangle(box, fill=(43, 20, 34) if live else PANEL,
                       outline=(170, 35, 66) if live else PANEL_LINE, width=2)
    label, note = _match_badge(match, tz)
    draw.text((WIDTH // 2, middle - 11 if note else middle), label,
              font=_fit_label(label, score_font, 43, 147), fill=FUTERA_WHITE, anchor="mm")
    if note:
        small = _fit_label(note, _team_font, 19, 128)
        ink = accent if live else FUTERA_WHITE
        center = WIDTH // 2
        if live:
            dot = center - int(small.getlength(note)) // 2 - 4
            draw.ellipse((dot - 4, middle + 18, dot + 3, middle + 25), fill=ink)
            center += 6
        draw.text((center, middle + 22), note, font=small, fill=ink, anchor="mm")


def _team_font(size: int):
    return condensed(size, 650)


def _draw_header(canvas: Image.Image, draw: ImageDraw.ImageDraw, brand: str,
                 logo: Image.Image | None, title: str, date_label: str, zone_label: str) -> None:
    draw.polygon([(MARGIN, 63), (MARGIN + 15, 36), (MARGIN + 24, 36), (MARGIN + 9, 63)],
                 fill=FUTERA_RED)
    if logo is None:
        draw.text((MARGIN + 35, 51), brand, fill=FUTERA_WHITE, anchor="lm",
                  font=_fit_label(brand, brand_font, 43, 460))
    else:
        canvas.alpha_composite(logo, (MARGIN + 35, 51 - logo.height // 2))
    draw.text((MARGIN - 2, 153), title, font=_fit_label(title, brand_font, 87, 817),
              fill=FUTERA_WHITE, anchor="lm")

    right = WIDTH - MARGIN
    draw.polygon([(right - 241, 110), (right, 110), (right, 200),
                  (right - 257, 200), (right - 257, 126)],
                 fill=(29, 19, 33), outline=(123, 46, 67), width=2)
    draw.text((right - 18, 142), date_label, font=_fit_label(date_label, score_font, 28, 212),
              fill=FUTERA_WHITE, anchor="rm")
    draw.text((right - 18, 175), zone_label, font=_fit_label(zone_label, _team_font, 22, 212),
              fill=MUTED, anchor="rm")
    draw.line((MARGIN, 224, right, 224), fill=PANEL_LINE, width=2)
    draw.line((MARGIN, 224, MARGIN + 147, 224), fill=FUTERA_RED, width=4)


def render_day_cards(day: date, matches: Sequence[Match], tz: tzinfo,
                     logo_bytes: Mapping[str, bytes | None], *,
                     brand: str, brand_logo: bytes | None) -> list[bytes]:
    """Render paginated JPEGs, keeping kickoff order across all competitions."""
    ordered = sorted(matches, key=lambda match: match.kickoff)
    logos = {url: _contain(logo, (58, 58)) for url, data in logo_bytes.items()
             if (logo := _open(data)) is not None}
    logo = _open(brand_logo)
    if logo is not None:
        logo = _contain(logo, (265, 54))
    brand = (brand.strip() or "FUTERA").upper()
    title = "ИТОГИ ДНЯ" if all(match.is_final for match in matches) else "МАТЧИ СЕГОДНЯ"
    date_label = format_day(day).upper()
    zone_label = _timezone_label(day, tz)
    header = _header_art()
    home_panel = _team_panel()
    panels = (home_panel, ImageOps.mirror(home_panel))
    pages = (len(ordered) + PAGE_SIZE - 1) // PAGE_SIZE
    pictures = []
    for page, start in enumerate(range(0, len(ordered), PAGE_SIZE), 1):
        rows = ordered[start:start + PAGE_SIZE]
        last_row = HEADER + len(rows) * (ROW_HEIGHT + ROW_GAP) - ROW_GAP
        height = last_row + FOOTER
        canvas = Image.new("RGBA", (WIDTH, height), FUTERA_INK + (255,))
        canvas.alpha_composite(header)
        draw = ImageDraw.Draw(canvas)
        _draw_header(canvas, draw, brand, logo, title, date_label, zone_label)

        for index, match in enumerate(rows):
            _draw_match(canvas, draw, match, HEADER + index * (ROW_HEIGHT + ROW_GAP), logos, tz,
                        panels)

        draw.line((MARGIN, last_row + 17, WIDTH - MARGIN, last_row + 17), fill=PANEL_LINE, width=2)
        draw.text((MARGIN, last_row + 40), "ДАННЫЕ ESPN", font=condensed(21, 600),
                  fill=MUTED, anchor="lm")
        if pages > 1:
            draw.text((WIDTH - MARGIN, last_row + 40), f"{page} / {pages}", font=condensed(21, 600),
                      fill=MUTED, anchor="rm")
        draw.rectangle((0, height - 6, WIDTH, height), fill=FUTERA_RED)
        result = io.BytesIO()
        canvas.convert("RGB").save(result, "JPEG", quality=92, optimize=True)
        pictures.append(result.getvalue())
    return pictures
