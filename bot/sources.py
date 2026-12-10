"""News sources. To add a feed, append a ``Source`` — it is picked up on the next start.

``category`` pins every item of a single-league feed to that league; general feeds are
classified by keywords. Russian sources and the selected international feeds are on by default.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class Source:
    key: str
    name: str
    url: str
    lang: str
    category: str | None = None
    enabled: bool = True
    skip_urls: str | None = None  # regex: items whose link matches it are not news (topic pages)
    include_urls: str | None = None
    required_tag: str | None = None
    featured: bool = False
    format: Literal["rss", "telegram", "espn", "news_sitemap"] = "rss"
    seed_version: int = 1
    insider: bool = False  # a transfer insider: deal news is marked «🚨 Срочно»

    @property
    def telegram(self) -> bool:
        return self.format == "telegram"

    @property
    def seed_key(self) -> str:
        return self.key if self.seed_version == 1 else f"{self.key}:v{self.seed_version}"


SOURCES: tuple[Source, ...] = (
    # Russian-language outlets
    Source("championat", "Чемпионат", "https://www.championat.com/rss/news/football/", "ru"),
    Source("soccerru", "Soccer.ru", "https://www.soccer.ru/rss.xml", "ru"),
    Source("rambler", "Рамблер Спорт", "https://sport.rambler.ru/rss/football/", "ru"),
    # English-language outlets
    Source("bbc", "BBC Sport", "https://feeds.bbci.co.uk/sport/football/rss.xml", "en", featured=True),
    Source("guardian", "The Guardian", "https://www.theguardian.com/football/rss", "en"),
    Source("skysports", "Sky Sports", "https://www.skysports.com/rss/11095", "en",
           featured=True, seed_version=2),
    Source("ornstein", "Дэвид Орнштейн", "https://www.nytimes.com/athletic/rss/author/david-ornstein/",
           "en", featured=True, insider=True),
    Source("romano", "Фабрицио Романо", "https://t.me/s/FabrizioRomanoTG", "en",
           featured=True, format="telegram", insider=True),
    Source("athletic", "The Athletic", "https://www.nytimes.com/athletic/rss/football/", "en",
           featured=True),
    Source("espn_news", "ESPN FC", "https://site.web.api.espn.com/apis/site/v2/sports/soccer/eng.1/news",
           "en", featured=True, format="espn", category="epl"),
    Source("goal", "GOAL", "https://www.goal.com/en/sitemap/google-news.xml", "en", featured=True,
           format="news_sitemap", include_urls=r"/en/(?:news|lists)/"),
    Source("dailymail", "Daily Mail", "https://www.dailymail.co.uk/sport/football/index.rss", "en",
           featured=True),
    Source("sportbible", "SPORTbible", "https://www.sportbible.com/football.rss", "en",
           featured=True),
    Source("brfootball", "B/R Football", "https://feeds.bleacherreport.com/articles", "en",
           featured=True, required_tag="World Football"),
    Source("cbssports", "CBS Sports", "https://www.cbssports.com/rss/headlines/soccer/", "en"),
    Source("transfermarkt", "Transfermarkt", "https://www.transfermarkt.com/rss/news", "en",
           featured=True),
    Source("footballitalia", "Football Italia", "https://football-italia.net/feed/", "en",
           category="seriea"),
    Source("footballespana", "Football España", "https://www.football-espana.net/feed", "en",
           category="laliga"),
    Source("gffn", "Get French Football News", "https://www.getfootballnewsfrance.com/feed/", "en",
           category="ligue1"),
    Source("bulinews", "Bulinews", "https://bulinews.com/rss.xml", "en", category="bundesliga"),
    # Spanish-language outlets
    Source("marca", "Marca", "https://www.marca.com/rss/googlenews/futbol.xml", "es", featured=True),
    Source("as", "AS", "https://feeds.as.com/mrss-s/pages/as/site/as.com/section/futbol/portada/",
           "es", featured=True),
    Source("mundodeportivo", "Mundo Deportivo", "https://www.mundodeportivo.com/rss/futbol", "es",
           featured=True),
    Source("sportes", "Sport", "https://www.sport.es/es/rss/last-news/news.xml", "es", featured=True,
           skip_urls=r"/(?:baloncesto|motor|tenis|ciclismo|polideportivo)/"),
    # Keep disabled source keys so storage can filter previously collected news.
    Source("matchtv", "Матч ТВ", "https://matchtv.ru/news/rss/football", "ru", enabled=False),
    Source("sportsru", "Sports.ru", "https://www.sports.ru/rss/rubric.xml?s=208", "ru",
           enabled=False),
    Source("sportexpress", "Спорт-Экспресс",
           "https://www.sport-express.ru/services/materials/news/football/se/", "ru", enabled=False),
    Source("gazzetta", "La Gazzetta dello Sport",
           "https://www.gazzetta.it/dynamic-feed/rss/section/Calcio.xml", "it",
           enabled=False, featured=True),
    Source("corrieredellosport", "Corriere dello Sport",
           "https://www.corrieredellosport.it/rss/calcio", "it", enabled=False, featured=True),
    Source("tuttosport", "Tuttosport", "https://www.tuttosport.com/rss/calcio", "it",
           enabled=False, featured=True),
    Source("skysportit", "Sky Sport Italia", "https://sport.sky.it/rss/sport_calcio.xml", "it",
           enabled=False),
    Source("dimarzio", "Джанлука Ди Марцио", "https://www.gianlucadimarzio.com/rss", "it",
           enabled=False, featured=True, insider=True),
    Source("pedulla", "Альфредо Педулла", "https://www.alfredopedulla.com/feed/", "it",
           enabled=False, insider=True),
    Source("kicker", "Kicker", "https://newsfeed.kicker.de/news/fussball", "de",
           enabled=False, featured=True),
    Source("bild", "Bild", "https://www.bild.de/feed/bundesliga.xml", "de",
           enabled=False, featured=True),
    Source("sport1", "SPORT1", "https://www.sport1.de/sitemap/news/current", "de",
           enabled=False, featured=True, format="news_sitemap", include_urls=r"/news/fussball/"),
    Source("lequipe", "L'Équipe", "https://dwh.lequipe.fr/api/edito/rss?path=/Football/", "fr",
           enabled=False, featured=True),
    Source("footmercato", "Foot Mercato", "https://www.footmercato.net/flux-rss", "fr",
           enabled=False),
    Source("rmcsport", "RMC Sport", "https://rmcsport.bfmtv.com/rss/football/", "fr",
           enabled=False, skip_urls=r"_DN-\d+\.html"),
    Source("abola", "A Bola", "https://www.abola.pt/rss-articles.xml", "pt",
           enabled=False, featured=True, include_urls=r"/noticias/"),
    Source("record", "Record", "https://www.record.pt/rss/", "pt",
           enabled=False, featured=True, include_urls=r"/futebol/"),
)

SOURCE_BY_KEY: dict[str, Source] = {s.key: s for s in SOURCES}
FEATURED_LABEL = "Международная подборка"
LANGUAGES: dict[str, str] = {
    "ru": "🇷🇺 Русские источники",
    "en": "🇬🇧 Другие англоязычные источники",
    "es": "🇪🇸 Испанские источники",
}
LANGUAGE_CONTROLS = {code: label for code, label in LANGUAGES.items()
                     if any(s.lang == code and s.enabled and not s.featured for s in SOURCES)}
LANGUAGE_NAMES: dict[str, str] = {
    "ru": "русские", "en": "другие англоязычные", "es": "испанские",
}

if len(SOURCE_BY_KEY) != len(SOURCES):  # pragma: no cover - guards against copy-paste errors
    raise RuntimeError("duplicate source keys in SOURCES")


def is_telegram_source(key: str) -> bool:
    source = SOURCE_BY_KEY.get(key)
    return source is not None and source.telegram
