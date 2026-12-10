"""Application wiring: services, background loops and the polling entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from datetime import date, datetime

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.types import BotCommand, InlineKeyboardMarkup, Message, User

from .access import Access
from .cardmaker import CardMaker
from .channel import Channel
from .photos import PhotoFinder
from .catalog import Category
from .classifier import Classifier
from .config import MOSCOW_TZ, Config
from .espn import EspnClient, Lineup, Match
from .matches import MatchService
from .net import HttpClient
from .news import MAX_DELIVERY_ATTEMPTS, CycleReport, NewsCollector, StoryGroup
from .newscover import NewsCoverMaker
from .notifier import DeliveryError, Notifier
from .render import (
    CAPTION_LIMIT, fit_post, plain_len, render_news, render_post, render_result,
)
from .keyboards import match_keyboard, news_keyboard, post_keyboard, publish_keyboard
from .settings import BotSettings, SettingsStore
from .storage import NewsRecord, NewsStatus, Storage
from .textutil import html_to_text
from .writer import GeminiProvider, GroqProvider, LLMError, PostWriter, Provider

log = logging.getLogger(__name__)

MINUTE_LOOP_SEC = 60
# Exit code when Telegram rejects the token; the systemd unit does not restart on it.
EXIT_BAD_TOKEN = 3
NEWS_RETENTION_DAYS = 14
MATCH_RETENTION_DAYS = 30
# «📰 Последние новости» offers unsent stories no older than this.
LATEST_WINDOW_SEC = 24 * 3600
_PRUNED_KEY = "pruned_on"
# A finished match waits this long for its ready post before the plain result is sent.
RESULT_POST_TIMEOUT_SEC = 75

# Everything else lives on the reply-keyboard menu; /start brings the menu back.
BOT_COMMANDS = (
    BotCommand(command="start", description="Открыть меню"),
)


class App:
    def __init__(self, config: Config, bot: Bot, db: Storage, http: HttpClient) -> None:
        self.config = config
        self.bot = bot
        self.db = db
        self.settings = SettingsStore(db)
        self.access = Access(db, config.admin_ids)
        self.notifier = Notifier(bot, self.access)
        self.collector = NewsCollector(http, db, self.settings, Classifier(),
                                       max_age_hours=config.max_news_age_hours,
                                       interval=config.news_interval)
        self.matches = MatchService(EspnClient(http), db, self.settings, tz=config.tz,
                                    interval=config.matches_interval,
                                    digest_time=config.digest_time)
        self.writer = make_writer(config, http)
        self.photos = PhotoFinder(http, db)
        self.channel = Channel(bot, config.channel_id) if config.channel_id else None
        self.cards = CardMaker(http, db, self.writer, self.photos, brand=config.card_brand)
        self.news_covers = NewsCoverMaker(brand=config.card_brand)
        self.started_at = time.time()
        self.bot_username = ""
        self._news_lock = asyncio.Lock()
        self._results_lock = asyncio.Lock()
        self._wake_news = asyncio.Event()
        self._wake_minute = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._waiting_logged = False

    # -------------------------------------------------------------------- sending

    def _hot(self, group: StoryGroup | None) -> int:
        """How many outlets to show in «🔥 Горячее» (0 — the story is not hot)."""
        outlets = len(group.sources) if group else 1
        threshold = self.config.hot_sources
        return outlets if threshold and outlets >= threshold else 0

    async def _send_record(self, record: NewsRecord) -> bool:
        group = (await self.collector.story_groups()).get(record.id)
        messages = await self.notifier.broadcast_messages(
            render_news(record, self.config.tz, hot=self._hot(group)),
            keyboard=self.news_keyboard(record.id, record.url),
            preview_url=record.url,
        )
        await self._remember(messages, record, group)
        return bool(messages)

    async def _remember(self, messages: list[Message], record: NewsRecord,
                        group: StoryGroup | None) -> None:
        outlets = len(group.sources) if group else 1
        for message in messages:
            await self.db.add_news_message(message.chat.id, message.message_id, record.id,
                                           outlets)

    async def mark_hot_stories(self, records: list[NewsRecord]) -> int:
        """When other outlets repeat a story that was already sent and it becomes hot, its
        message gets «🔥 Горячее» on top (and a fresh count later). Returns edited messages."""
        if not self.config.hot_sources:
            return 0
        repeats = [r.id for r in records if r.status == NewsStatus.DUPLICATE]
        if not repeats:
            return 0
        groups = await self.collector.story_groups()
        hot = {group for news_id in repeats
               if (group := groups.get(news_id)) and self._hot(group)}
        edited = 0
        for group in hot:
            for sent in await self.db.news_messages(group.ids):
                if sent.sources >= len(group.sources):
                    continue
                await self.db.update_news_message(sent.chat_id, sent.message_id,
                                                  sources=len(group.sources))
                record = await self.db.get_news(sent.news_id)
                if record is None:
                    continue
                edited += await self.notifier.edit_text(
                    sent.chat_id, sent.message_id,
                    render_news(record, self.config.tz, hot=self._hot(group)),
                    keyboard=self.news_keyboard(record.id, record.url, taken=sent.taken),
                    preview_url=record.url)
        if edited:
            log.info("Отмечено «🔥 Горячее»: %d", edited)
        return edited

    def news_keyboard(self, item_id: str, url: str, *,
                      taken: bool = False) -> InlineKeyboardMarkup:
        return news_keyboard(item_id, url, taken=taken, post=self.writer is not None)

    async def _send_text(self, text: str) -> bool:
        return await self.notifier.broadcast(text)

    async def _send_result(self, match: Match, league: Category) -> bool:
        """A finished match: the branded card with a ready channel post as its caption
        («🔄 Другой вариант», «📢 В канал» under it). Without a post (no LLM key, the models
        are busy) the card comes with the plain result and «✍️ Сделать пост»."""
        text = render_result(match, league)
        try:
            card = await self.cards.make(match, league)
        except Exception:
            log.exception("Не удалось нарисовать карточку матча %s", match.id)
            card = None
        post = await self._result_post(text)
        if post is not None:
            signature = self.config.post_signature
            keyboard = post_keyboard(match_id=match.id, publish=self.channel is not None)
            if card is not None:
                return await self.notifier.broadcast_photo(card, fit_post(post, signature),
                                                           keyboard=keyboard)
            return await self.notifier.broadcast(render_post(post, signature), keyboard=keyboard)

        keyboard = match_keyboard(match.id) if self.writer is not None else None
        if card is None:
            return await self.notifier.broadcast(text, keyboard=keyboard)
        if plain_len(text) <= CAPTION_LIMIT:
            return await self.notifier.broadcast_photo(card, text, keyboard=keyboard)
        sent = await self.notifier.broadcast_photo(card)
        return await self.notifier.broadcast(text, keyboard=keyboard) or sent

    async def _result_post(self, result_html: str) -> str | None:
        if self.writer is None:
            return None
        try:
            async with asyncio.timeout(RESULT_POST_TIMEOUT_SEC):
                return await self.writer.match_post(html_to_text(result_html))
        except (LLMError, TimeoutError) as exc:
            log.warning("Пост об итоге матча не готов (%s) — присылаю итог без поста",
                        exc or "таймаут")
        except Exception:
            log.exception("Ошибка при написании поста об итоге матча")
        return None

    async def _send_day(self, day: date, groups: list[tuple[Category, list[Match]]]) -> bool:
        """The morning preview: a FUTERA card per competition with «📢 В канал»."""
        posts = await self.cards.day_posts(day, groups, MOSCOW_TZ,
                                           signature=self.config.post_signature)
        keyboard = publish_keyboard() if self.channel is not None else None
        delivered = False
        for post in posts:
            if post.photo is not None:
                sent = await self.notifier.broadcast_photo(post.photo, post.caption,
                                                           keyboard=keyboard)
            else:
                sent = await self.notifier.broadcast(post.caption, keyboard=keyboard)
            delivered |= sent
        return delivered

    async def _send_lineups(self, match: Match, league: Category,
                            lineups: tuple[Lineup, Lineup]) -> bool:
        """Starting elevens of a top match, ready for the channel («📢 В канал»)."""
        try:
            post = await self.cards.lineup_post(match, league, lineups,
                                                signature=self.config.post_signature)
        except Exception:
            log.exception("Не удалось нарисовать составы %s", match.id)
            return False
        keyboard = publish_keyboard() if self.channel is not None else None
        if post.photo is None:
            return False
        return await self.notifier.broadcast_photo(post.photo, post.caption, keyboard=keyboard)

    async def send_latest(self, chat_id: int, count: int) -> int:
        """Send up to ``count`` of the freshest stories that were never sent before.

        Every story shown here is marked as sent, so neither the button nor the regular
        delivery repeats it. Runs under the news lock: the background cycle cannot deliver
        the same queued story at the same moment. Raises ``DeliveryError`` when Telegram is
        unreachable. Returns how many stories were sent.
        """
        async with self._news_lock:
            settings = await self.settings.get()
            records = await self.db.latest_news(
                count, settings.categories, since=int(time.time()) - LATEST_WINDOW_SEC,
                excluded_sources=self.collector.inactive_sources(settings))
            groups = await self.collector.story_groups() if records else {}
            sent = 0
            for record in reversed(records):  # oldest first, so the newest ends up at the bottom
                group = groups.get(record.id)
                delivered = await self.notifier.send(
                    chat_id, render_news(record, self.config.tz, hot=self._hot(group)),
                    keyboard=self.news_keyboard(record.id, record.url), preview_url=record.url)
                if delivered:
                    await self.db.mark_news_sent(record.id, int(time.time()))
                    await self._remember([delivered], record, group)
                    sent += 1
                else:
                    await self.db.register_news_failure(record.id, MAX_DELIVERY_ATTEMPTS)
            return sent

    async def _is_paused(self) -> bool:
        return (await self.settings.get()).paused

    # --------------------------------------------------------------------- cycles

    async def news_cycle(self) -> CycleReport:
        async with self._news_lock:
            report = await self.collector.collect()
            try:
                report.delivered = await self.collector.deliver_pending(
                    self._send_record, is_paused=self._is_paused)
            except DeliveryError as exc:
                log.warning("Telegram недоступен (%s) — доставлю позже", exc)
            try:
                await self.mark_hot_stories(report.records)
            except Exception:
                log.exception("Не удалось отметить горячие новости")
            log.info(
                "Новости: источников %d/%d, новых %d → в очередь %d, дублей %d, "
                "не по теме %d, запомнено %d, отправлено %d (%.1f с)",
                report.sources_ok, report.sources_ok + report.sources_failed, report.new,
                report.queued, report.duplicates, report.filtered, report.seeded,
                report.delivered, report.duration,
            )
            return report

    async def results_cycle(self, *, force: bool = False) -> int:
        async with self._results_lock:
            try:
                sent = await self.matches.poll_results(self._send_result, force=force)
            except DeliveryError as exc:
                log.warning("Telegram недоступен (%s) — результаты отправлю позже", exc)
                return 0
            if sent:
                log.info("Отправлено результатов матчей: %d", sent)
            return sent

    async def lineups_cycle(self) -> int:
        try:
            sent = await self.matches.poll_lineups(self._send_lineups)
        except DeliveryError as exc:
            log.warning("Telegram недоступен (%s) — составы отправлю позже", exc)
            return 0
        if sent:
            log.info("Отправлено составов: %d", sent)
        return sent

    async def daily_cycle(self) -> None:
        try:
            await self.matches.maybe_send_digest(self._send_day, tz=MOSCOW_TZ)
        except DeliveryError as exc:
            log.warning("Telegram недоступен (%s) — анонс отправлю позже", exc)
        today = datetime.now(self.config.tz).date().isoformat()
        if await self.db.get_value(_PRUNED_KEY) != today:
            now = int(time.time())
            news, matches = await self.db.prune(now - NEWS_RETENTION_DAYS * 86400,
                                                now - MATCH_RETENTION_DAYS * 86400)
            await self.db.set_value(_PRUNED_KEY, today)
            if news or matches:
                log.info("Очистка базы: удалено новостей %d, матчей %d", news, matches)

    # ------------------------------------------------------------------- controls

    async def pause(self) -> None:
        await self.settings.update(lambda s: setattr(s, "paused", True))

    async def toggle_featured_news(self) -> BotSettings:
        async with self._news_lock:
            settings = await self.settings.get()
            if not settings.featured_news:
                await self.collector.forget_sources(featured=True)
            settings = await self.settings.update(
                lambda s: setattr(s, "featured_news", not s.featured_news))
        self._wake_news.set()
        return settings

    async def resume(self) -> None:
        # Whatever appeared during the pause is remembered silently instead of flooding.
        await self.collector.reset_seeding()
        await self.matches.reset_seeding()
        await self.settings.update(lambda s: setattr(s, "paused", False))
        self.wake()

    def wake(self) -> None:
        self._wake_news.set()
        self._wake_minute.set()

    # ----------------------------------------------------------- background loops

    async def _ready(self) -> bool:
        if not self.access.recipients:
            if not self._waiting_logged:
                log.info("Жду владельца: откройте https://t.me/%s и нажмите /start",
                         self.bot_username)
                self._waiting_logged = True
            return False
        return not await self._is_paused()

    @staticmethod
    async def _sleep(event: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(event.wait(), timeout=seconds)
        except TimeoutError:
            pass
        event.clear()

    async def _news_loop(self) -> None:
        while True:
            try:
                if await self._ready():
                    await self.news_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка в цикле новостей")
            await self._sleep(self._wake_news, self.config.news_interval)

    async def _minute_loop(self) -> None:
        while True:
            try:
                if await self._ready():
                    await self.results_cycle()
                    await self.lineups_cycle()
                    await self.daily_cycle()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка в цикле матчей")
            await self._sleep(self._wake_minute, MINUTE_LOOP_SEC)

    def start_background(self) -> None:
        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._news_loop(), name="news-loop"),
                asyncio.create_task(self._minute_loop(), name="matches-loop"),
            ]

    async def stop_background(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    # ------------------------------------------------------------- aiogram hooks

    async def on_startup(self, bot: Bot) -> None:
        try:
            await bot.delete_webhook(drop_pending_updates=False)
            await bot.set_my_commands(list(BOT_COMMANDS))
        except TelegramAPIError as exc:
            log.warning("Не удалось обновить меню команд: %s", exc)
        self.start_background()
        if self.access.recipients:
            log.info("Получатели: %s", ", ".join(map(str, self.access.recipients)))
        if self.channel is not None:
            problem = await self.channel.check()
            if problem:
                log.warning("Кнопка «В канал» не будет работать: %s", problem)
            else:
                log.info("Посты публикуются в канал %s", self.channel.name)
        if self.writer is not None:
            log.info("Посты пишет: %s", " → ".join(self.writer.provider_names))
        else:
            log.info("Кнопка «Сделать пост» выключена: в .env нет GEMINI_TOKEN или GROQ_TOKEN")

    async def on_shutdown(self) -> None:
        await self.stop_background()
        log.info("Бот остановлен")


def make_writer(config: Config, http: HttpClient) -> PostWriter | None:
    """The post writer, or None when no LLM key is set in .env (the button is then hidden)."""
    providers: list[Provider] = []
    if config.gemini_token:
        providers += [GeminiProvider(http, config.gemini_token, model)
                      for model in config.gemini_models]
    if config.groq_token:
        providers += [GroqProvider(http, config.groq_token, model) for model in config.groq_models]
    return PostWriter(http, providers) if providers else None


def create_bot(config: Config) -> Bot:
    session_kwargs = {}
    if config.telegram_api_url:
        session_kwargs["api"] = TelegramAPIServer.from_base(config.telegram_api_url)
    session = AiohttpSession(proxy=config.telegram_proxy, **session_kwargs)
    return Bot(config.bot_token, session=session,
               default=DefaultBotProperties(parse_mode=ParseMode.HTML))


async def connect(bot: Bot, config: Config) -> User | None:
    """Check the token. Retries forever on network errors; None if the token is rejected."""
    delay = 10
    while True:
        try:
            return await bot.get_me(request_timeout=30)
        except TelegramUnauthorizedError:
            log.error("Telegram не принял токен. Проверьте BOT_TOKEN (или BOT_API) в .env — "
                      "его выдаёт @BotFather")
            return None
        except Exception as exc:  # network, proxy or TLS problems
            hint = ("Проверьте, что прокси из TELEGRAM_PROXY работает."
                    if config.telegram_proxy else
                    "Если провайдер блокирует Telegram, укажите TELEGRAM_PROXY в .env "
                    "(см. README) или запустите бота на сервере за рубежом.")
            log.error("Нет связи с Telegram (%s: %s). %s Повтор через %d с",
                      type(exc).__name__, exc, hint, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)


def install_stop_handler(dispatcher: Dispatcher) -> None:
    """Graceful Ctrl+C on Windows, where aiogram cannot install its own signal handlers.

    The first Ctrl+C asks polling to stop cleanly, a second one aborts immediately. On
    Linux/macOS aiogram replaces this handler with its own, which behaves the same way.
    """
    loop = asyncio.get_running_loop()
    stopping = False

    async def stop() -> None:
        with contextlib.suppress(RuntimeError):  # polling has not started yet / already stopped
            await dispatcher.stop_polling()

    def handler(signum: int, frame: object) -> None:
        nonlocal stopping
        if stopping:
            raise KeyboardInterrupt
        stopping = True
        log.info("Останавливаюсь… (повторное Ctrl+C — немедленно)")
        loop.call_soon_threadsafe(lambda: loop.create_task(stop()))

    for name in ("SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handler)


async def run(config: Config) -> int:
    from .handlers import build_router  # imported here: handlers depend on App

    db = await Storage.open(config.db_path)
    http = HttpClient(config.request_timeout)
    await http.start()
    bot = create_bot(config)
    try:
        if config.telegram_proxy:
            log.info("Telegram через прокси %s", config.telegram_proxy.split("@")[-1])
        me = await connect(bot, config)
        if me is None:
            return EXIT_BAD_TOKEN

        app = App(config, bot, db, http)
        app.bot_username = me.username or ""
        await app.access.load()

        dispatcher = Dispatcher()
        dispatcher["app"] = app
        dispatcher.include_router(build_router())
        dispatcher.startup.register(app.on_startup)
        dispatcher.shutdown.register(app.on_shutdown)

        log.info("Бот @%s запущен. Часовой пояс: %s. Остановить — Ctrl+C",
                 app.bot_username, config.tz_name)
        install_stop_handler(dispatcher)
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
        return 0
    finally:
        await http.close()
        await db.close()
        await bot.session.close()
