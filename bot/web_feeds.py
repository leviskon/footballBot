"""Normalize football news from public publisher JSON and news sitemaps."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from xml.etree import ElementTree


@dataclass(frozen=True, slots=True)
class FeedArticle:
    url: str
    title: str
    published_at: int
    summary: str = ""
    image: str = ""
    tags: tuple[str, ...] = ()


def _published_at(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return int(date.timestamp()) if date.tzinfo is not None else None


def news_sitemap(body: bytes) -> list[FeedArticle]:
    namespaces = {
        "s": "http://www.sitemaps.org/schemas/sitemap/0.9",
        "n": "http://www.google.com/schemas/sitemap-news/0.9",
        "i": "http://www.google.com/schemas/sitemap-image/1.1",
    }
    root = ElementTree.fromstring(body)
    if root.tag != f"{{{namespaces['s']}}}urlset":
        raise ValueError("ожидалась новостная карта сайта")
    articles = []
    for entry in root.findall("s:url", namespaces):
        published_at = _published_at(entry.findtext("n:news/n:publication_date", namespaces=namespaces))
        if published_at is None:
            continue
        keywords = entry.findtext("n:news/n:keywords", "", namespaces)
        articles.append(FeedArticle(
            url=entry.findtext("s:loc", "", namespaces),
            title=entry.findtext("n:news/n:title", "", namespaces),
            published_at=published_at,
            image=entry.findtext("i:image/i:loc", "", namespaces),
            tags=tuple(keyword.strip() for keyword in keywords.split(",") if keyword.strip())[:12],
        ))
    return articles


def espn_news(body: bytes) -> list[FeedArticle]:
    data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("articles"), list):
        raise ValueError("ожидался список новостей ESPN")
    articles = []
    for entry in data["articles"]:
        if not isinstance(entry, dict) or entry.get("type") not in ("Story", "HeadlineNews"):
            continue
        published_at = _published_at(entry.get("published"))
        links = entry.get("links")
        web = links.get("web") if isinstance(links, dict) else None
        title = entry.get("headline")
        url = web.get("href") if isinstance(web, dict) else None
        if published_at is None or not isinstance(url, str) or not isinstance(title, str):
            continue
        images = entry.get("images")
        image = ""
        if isinstance(images, list):
            image = next((photo["url"] for photo in images
                          if isinstance(photo, dict) and isinstance(photo.get("url"), str)), "")
        summary = entry.get("description")
        articles.append(FeedArticle(url, title, published_at,
                                    summary if isinstance(summary, str) else "", image))
    return articles
