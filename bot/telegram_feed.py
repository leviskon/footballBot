"""Read public posts from Telegram's HTML channel preview."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser

from .textutil import clean_whitespace

_POST_ID_RE = re.compile(r"([A-Za-z0-9_]+)/([0-9]+)")
_URL_RE = re.compile(r"https?://\S+")
_FOOTER_RE = re.compile(r"^[-—–]\s*Fabrizio Romano\s*\(@FabrizioRomano\)\s*$", re.I)
_PROMO_RE = re.compile(r"\bnew youtube video uploaded\b", re.I)


@dataclass(frozen=True, slots=True)
class ChannelPost:
    post_id: str
    published_at: int
    text: str


class _ChannelPreview(HTMLParser):
    def __init__(self, channel: str) -> None:
        super().__init__(convert_charrefs=True)
        self.channel = channel.casefold()
        self.posts: list[ChannelPost] = []
        self._post_id = ""
        self._depth = 0
        self._text_depth = 0
        self._parts: list[str] = []
        self._date: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "div":
            attributes = dict(attrs)
            classes = (attributes.get("class") or "").split()
            if self._depth:
                self._depth += 1
                if "tgme_widget_message_text" in classes:
                    self._text_depth = self._depth
            elif "tgme_widget_message" in classes:
                match = _POST_ID_RE.fullmatch(attributes.get("data-post") or "")
                if match and match[1].casefold() == self.channel:
                    self._post_id = match[2]
                    self._depth = 1
                    self._parts = []
                    self._date = None
        elif self._text_depth and tag == "br":
            self._parts.append("\n")
        elif self._depth and not self._text_depth and tag == "time" and self._date is None:
            self._date = dict(attrs).get("datetime")

    def handle_data(self, data: str) -> None:
        if self._text_depth:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "div" or not self._depth:
            return
        if self._depth == self._text_depth:
            self._text_depth = 0
        self._depth -= 1
        if self._depth or not self._date:
            return
        try:
            date = datetime.fromisoformat(self._date)
        except ValueError:
            return
        if date.tzinfo is None:
            return
        text = clean_whitespace(_URL_RE.sub("", "".join(self._parts)))
        lines = [line for line in text.splitlines() if not _FOOTER_RE.fullmatch(line)]
        if lines and _PROMO_RE.search(lines[0]):
            lines.clear()
        self.posts.append(ChannelPost(self._post_id, int(date.timestamp()), "\n".join(lines)))


def parse_channel_page(html: str, channel: str) -> list[ChannelPost]:
    parser = _ChannelPreview(channel)
    parser.feed(html)
    parser.close()
    return parser.posts
