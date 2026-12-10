"""Telegram handlers: the main menu (reply keyboard), inline buttons and slash commands.

The menu buttons are the main interface. Slash commands stay as hidden aliases
(e.g. ``/latest 10``) but are not shown in Telegram's command menu.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart, Filter, or_f
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardMarkup, InputMediaPhoto, LinkPreviewOptions,
    Message,
    ReplyKeyboardMarkup,
)

from . import texts
from .catalog import ALL_CATEGORY_KEYS, CATEGORY_BY_KEY, Category
from .config import MOSCOW_TZ
from .keyboards import (
    REMOVE_MENU, Btn, NewsAction, album_publish_keyboard, SettingsAction, TableAction, main_menu, post_keyboard,
    publish_keyboard, published_keyboard, settings_keyboard, tables_keyboard,
)
from .matches import tracked_leagues
from .net import FetchError
from .notifier import DeliveryError
from .render import (
    fit_post, league_genitive, parse_post, post_from_html, render_post, render_result,
)
from .sources import LANGUAGE_CONTROLS, LANGUAGE_NAMES
from .storage import NewsRecord
from .textutil import esc, html_to_text
from .writer import LLMError, Post, news_source

if TYPE_CHECKING:
    from .app import App

log = logging.getLogger(__name__)

LATEST_DEFAULT = 5
LATEST_MAX = 20
POST_ACTIONS = frozenset({"post", "mpost", "repost", "repostcov", "rempost"})
# «✂️ Короче» / «🔥 Острее» under a written post: the same post, rewritten.
TWEAKS = {"cut": "✂️ Сокращаю…", "spice": "🔥 Делаю острее…"}
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

# Messages a post is being written for right now (a second tap must not start another one).
_writing: set[tuple[int, int]] = set()
# Posts being copied to the channel right now (a double tap must not publish twice).
_publishing: set[tuple[int, int]] = set()


class AdminFilter(Filter):
    async def __call__(self, event: Message | CallbackQuery, app: App) -> bool:
        user = event.from_user
        return user is not None and app.access.is_admin(user.id)


# ------------------------------------------------------------------- helpers

async def _menu(app: App) -> ReplyKeyboardMarkup:
    return main_menu(paused=(await app.settings.get()).paused)


async def _edit_markup(message: Message, markup: InlineKeyboardMarkup | None) -> None:
    try:
        await message.edit_reply_markup(reply_markup=markup)
    except TelegramBadRequest as exc:
        if "not modified" not in exc.message.lower():
            log.warning("Не удалось обновить кнопки: %s", exc.message)


# -------------------------------------------------------------- menu actions

async def cmd_start(message: Message, app: App) -> None:
    user = message.from_user
    if user is None:
        return
    if app.access.is_admin(user.id):
        await message.answer(texts.welcome(app), reply_markup=await _menu(app))
        return
    if await app.access.claim(user.id):
        log.info("Владелец бота: %s (id %s)", user.full_name, user.id)
        await message.answer(texts.welcome(app, first_time=True), reply_markup=await _menu(app))
        app.wake()
        return
    log.info("Отказано в доступе: %s (id %s)", user.full_name, user.id)
    await message.answer(texts.private_bot(user.id), reply_markup=REMOVE_MENU)


async def show_help(message: Message, app: App) -> None:
    await message.answer(texts.welcome(app), reply_markup=await _menu(app))


async def show_status(message: Message, app: App) -> None:
    await message.answer(await texts.status(app))


async def show_settings(message: Message, app: App) -> None:
    settings = await app.settings.get()
    await message.answer(texts.SETTINGS_INTRO, reply_markup=settings_keyboard(settings))


async def run_check(message: Message, app: App) -> None:
    if (await app.settings.get()).paused:
        await message.answer(texts.paused_notice())
        return
    progress = await message.answer("🔄 Проверяю источники…")
    try:
        report = await app.news_cycle()
        results = await app.results_cycle(force=True)
    except Exception:
        log.exception("Ошибка при ручной проверке")
        await message.answer("⚠️ Проверка прервалась из-за ошибки. Подробности — в logs/bot.log")
        return
    finally:
        try:
            await progress.delete()
        except TelegramBadRequest:
            pass
    await message.answer(texts.check_done(report, results))


async def _send_latest(message: Message, app: App, count: int) -> None:
    try:
        sent = await app.send_latest(message.chat.id, count)
    except DeliveryError as exc:
        log.warning("Не удалось отправить последние новости: %s", exc)
        return
    if not sent:
        await message.answer("Новых новостей нет — всё свежее я уже присылал. "
                             "Следующие придут сами, как только выйдут.")


async def show_latest(message: Message, app: App) -> None:
    await _send_latest(message, app, LATEST_DEFAULT)


async def cmd_latest(message: Message, command: CommandObject, app: App) -> None:
    """``/latest N`` — the same as the button, but with a custom number of news."""
    count = LATEST_DEFAULT
    if command.args:
        arg = command.args.strip()
        if not arg.isdigit() or not 1 <= int(arg) <= LATEST_MAX:
            await message.answer(f"Укажи число от 1 до {LATEST_MAX}, например: /latest 10")
            return
        count = int(arg)
    await _send_latest(message, app, count)


async def show_today(message: Message, app: App) -> None:
    """A FUTERA card per competition with a one-line caption and «📢 В канал»."""
    day, groups, failed = await app.matches.day_overview(tz=MOSCOW_TZ)
    if not groups:
        if failed:
            await message.answer(f"⚠️ ESPN не вернул расписание для этих турниров: "
                                 f"{esc(', '.join(failed))}. Подробности записаны в журнал бота.")
        else:
            await message.answer("📅 Сегодня матчей отслеживаемых турниров нет.")
        return
    keyboard = publish_keyboard() if app.channel is not None else None
    posts = await app.cards.day_posts(day, groups, MOSCOW_TZ,
                                      signature=app.config.post_signature)
    for post in posts:
        try:
            if post.photo is not None:
                await message.answer_photo(
                    BufferedInputFile(post.photo, f"futera-{post.league.key}-{day}.jpg"),
                    caption=post.caption, reply_markup=keyboard)
            else:
                await message.answer(post.caption, reply_markup=keyboard,
                                     link_preview_options=NO_PREVIEW)
        except TelegramAPIError as exc:
            log.warning("Не удалось отправить расписание %s на %s: %s",
                        post.league.name, day, exc)
    if failed:
        await message.answer(f"⚠️ Расписание загружено не полностью: {esc(', '.join(failed))}")


async def show_tables(message: Message, app: App) -> None:
    leagues = tracked_leagues(await app.settings.get())
    if not leagues:
        await message.answer("🏆 Турниры не выбраны: включи их в «⚙️ Настройки».")
        return
    await message.answer("🏆 Какую таблицу показать?", reply_markup=tables_keyboard(leagues))


async def on_table_action(callback: CallbackQuery, callback_data: TableAction, app: App) -> None:
    """A tournament's standings card with «📢 В канал»."""
    message = callback.message
    league = CATEGORY_BY_KEY.get(callback_data.league)
    if not isinstance(message, Message) or league is None or not league.espn_code:
        await callback.answer()
        return
    await callback.answer(f"Рисую таблицу: {league.name}…")
    await _send_table(message, league, app)


async def _send_table(message: Message, league: Category, app: App) -> None:
    day = datetime.now(MOSCOW_TZ).date()
    try:
        post = await app.cards.table_post(league, day, signature=app.config.post_signature)
    except FetchError as exc:
        log.warning("Нет таблицы %s: %s", league.name, exc)
        await message.answer(f"⚠️ ESPN не отдал таблицу: {esc(league.name)}. Попробуй позже.")
        return
    except Exception:
        log.exception("Не удалось нарисовать таблицу %s", league.name)
        await message.answer("⚠️ Не получилось нарисовать таблицу. Подробности в logs/bot.log.")
        return
    name = f"futera-table-{league.key}-{day}"
    if len(post.photos) == 1:
        keyboard = publish_keyboard() if app.channel is not None else None
        await message.answer_photo(BufferedInputFile(post.photos[0], f"{name}.jpg"),
                                   caption=post.caption, reply_markup=keyboard)
        return
    album = await message.answer_media_group([
        InputMediaPhoto(media=BufferedInputFile(photo, f"{name}-{index}.jpg"),
                        caption=post.caption if index == 1 else None)
        for index, photo in enumerate(post.photos, 1)])
    if app.channel is not None:  # an album cannot carry buttons: they go in a note under it
        await message.answer(
            f"{league.emoji} Таблица {esc(league_genitive(league))} — "
            f"{len(album)} картинки одним альбомом",
            reply_markup=album_publish_keyboard([m.message_id for m in album]))


async def do_pause(message: Message, app: App) -> None:
    if (await app.settings.get()).paused:
        await message.answer("⏸ Бот уже на паузе.", reply_markup=main_menu(paused=True))
        return
    await app.pause()
    await message.answer("⏸ Пауза. Новости и итоги матчей не собираются.\n"
                         "Продолжить — кнопка «▶️ Продолжить».",
                         reply_markup=main_menu(paused=True))


async def do_resume(message: Message, app: App) -> None:
    if not (await app.settings.get()).paused:
        await message.answer("▶️ Бот и так работает.", reply_markup=main_menu(paused=False))
        return
    await app.resume()
    await message.answer("▶️ Продолжаю. Всё, что вышло во время паузы, пропущу — "
                         "дальше только свежие новости.", reply_markup=main_menu(paused=False))


async def unknown_message(message: Message, app: App) -> None:
    origin = message.forward_origin
    if origin is not None and getattr(origin, "type", None) == "channel":
        # a post forwarded from a channel: tell its id, needed for CHANNEL_ID
        chat = origin.chat
        value = f"@{chat.username}" if chat.username else str(chat.id)
        await message.answer(
            f"📢 Канал «{esc(chat.title or '')}»\nID: <code>{chat.id}</code>\n\n"
            f"Чтобы бот публиковал в него посты, добавь в .env строку:\n"
            f"<code>CHANNEL_ID={esc(value)}</code>")
        return
    await message.answer("Меню открывается значком рядом с полем ввода 👇",
                         reply_markup=await _menu(app))


# ----------------------------------------------------------- inline buttons

async def on_news_action(callback: CallbackQuery, callback_data: NewsAction, app: App) -> None:
    message = callback.message
    if not isinstance(message, Message):
        await callback.answer("Сообщение слишком старое", show_alert=True)
        return
    if callback_data.action == "take":
        record = await app.db.get_news(callback_data.item)
        url = record.url if record else _first_url(message)
        await _edit_markup(message, app.news_keyboard(callback_data.item, url, taken=True)
                           if url else None)
        await app.db.update_news_message(message.chat.id, message.message_id, taken=True)
        await callback.answer("Отмечено ✅")
    elif callback_data.action == "del":
        await app.db.forget_news_message(message.chat.id, message.message_id)
        try:
            await message.delete()
            await callback.answer("Удалено")
        except TelegramBadRequest:
            await _edit_markup(message, None)
            await callback.answer("Telegram не даёт боту удалять сообщения старше 48 часов. "
                                  "Кнопки убрал — удали вручную.", show_alert=True)
    elif callback_data.action in POST_ACTIONS:
        await _write_post(callback, message, callback_data, app)
    elif callback_data.action in TWEAKS:
        await _tweak_post(callback, message, callback_data.action, app)
    elif callback_data.action == "pub":
        await _publish(callback, message, app)
    elif callback_data.action == "puba":
        ids = [int(i) for i in callback_data.item.split(".") if i.isdigit()]
        await _publish(callback, message, app, album=ids)
    else:
        await callback.answer()


async def _write_post(callback: CallbackQuery, message: Message, data: NewsAction,
                      app: App) -> None:
    """«✍️ Сделать пост» / «🔄 Другой вариант»: a ready channel post with a picture.

    News posts get a branded cover, match posts the branded result card. The first tap
    answers the source message with a placeholder that is replaced by the post; «another
    version» rewrites the text of the post in place and keeps its picture.
    """
    writer = app.writer
    if writer is None:
        await callback.answer("Нейросеть не подключена: добавь GEMINI_TOKEN или GROQ_TOKEN "
                              "в .env и перезапусти бота.", show_alert=True)
        return
    key = (message.chat.id, message.message_id)
    if key in _writing:
        await callback.answer("Уже пишу, подожди немного ✍️")
        return

    action, item = data.action, data.item
    regenerate = action in ("repost", "repostcov", "rempost")
    news_id = match_id = None
    match_info = None
    record: NewsRecord | None = None
    if action in ("post", "repost", "repostcov"):
        news_id = item
        record = await app.db.get_news(item)
        if record is None:
            await callback.answer("Эта новость уже удалена из базы (старше 14 дней).",
                                  show_alert=True)
            return

        async def write() -> Post:
            return await writer.news_post(record)
    elif item != "0":
        match_id = item
        await callback.answer("✍️ Пишу пост…")
        match_info = await app.matches.find_match(item)
        if match_info is None:
            await message.answer("⚠️ Не нашёл этот матч у ESPN — попробуй позже.")
            return
        result_text = html_to_text(render_result(*match_info))

        async def write() -> Post:
            return Post(await writer.match_post(result_text))
    else:  # a result message from an older version of the bot: only its text is known
        source = message if action == "mpost" else message.reply_to_message
        result_text = (source.text or source.caption or "") if source else ""
        if not result_text:
            await callback.answer("Не нашёл сообщение с итогом матча.", show_alert=True)
            return

        async def write() -> Post:
            return Post(await writer.match_post(result_text))

    cover = record is not None and (not regenerate or action == "repostcov")
    keyboard = post_keyboard(news_id=news_id, match_id=match_id, cover=cover,
                             publish=app.channel is not None)
    retry = post_keyboard(news_id=news_id, match_id=match_id, cover=cover, tweaks=False)
    # A second callback can arrive while the first handler is reading the news from SQLite.
    if key in _writing:
        await callback.answer("Уже пишу, подожди немного ✍️")
        return
    _writing.add(key)
    try:
        if match_id is None:
            await callback.answer("✍️ Пишу пост…")
        caption = message.caption or ""
        kept_credit = _photo_credit(caption) if regenerate else ""
        kept_headline = html_to_text(caption.partition("\n")[0]) if cover and message.photo else ""
        if regenerate:
            target = message
        else:
            target = await message.reply("✍️ Готовлю пост…")

        async def write_error(text: str) -> None:
            if regenerate and message.photo:
                await target.reply(text)
            else:
                await _set_text(target, text, retry)

        try:
            post = await write()
        except LLMError as exc:
            log.warning("Не удалось написать пост: %s", exc)
            await write_error("⚠️ Не получилось написать пост. Нейросети сейчас перегружены "
                              "или закончился лимит. Попробуй через пару минут.")
            return
        except Exception:
            log.exception("Ошибка при написании поста")
            await write_error("⚠️ Не получилось написать пост. Подробности в logs/bot.log.")
            return

        signature = app.config.post_signature
        if regenerate and (not cover or target.photo):
            text = post.text
            if kept_headline:
                _, separator, body = text.partition("\n")
                text = kept_headline + separator + body
            if target.photo:
                text = fit_post(text, _with_credit(signature, kept_credit))
            else:
                text = render_post(text, signature)
            await _set_text(target, text, keyboard)
            await _warn(target, post, first=False)
            return

        photo = None
        try:
            if cover and record is not None:
                await _set_text(target, "📷 Ищу фото по новости…")
                headline, _ = parse_post(post.text)
                picture = await app.photos.for_news(record, post.images)
                if picture is not None:
                    data = await app.news_covers.make(record, headline, picture.data)
                    if data:
                        photo = BufferedInputFile(data, "futera-cover.jpg")
                        signature = _with_credit(signature, picture.credit)
            elif match_info is not None:
                photo = BufferedInputFile(await app.cards.make(*match_info), "result.jpg")
            elif message.photo:
                photo = message.photo[-1].file_id  # an older result message with a picture
        except Exception:
            log.exception("Не удалось подготовить обложку")
        if photo is not None:
            try:
                sent = await message.reply_photo(
                    photo, caption=fit_post(post.text, signature),
                    reply_markup=keyboard)
            except TelegramBadRequest as exc:
                log.warning("Не удалось отправить пост с фото: %s", exc.message)
            else:
                with contextlib.suppress(TelegramBadRequest):
                    await target.delete()
                await _warn(sent, post, first=True)
                return
        await _set_text(target, render_post(post.text, signature), keyboard)
        await _warn(target, post, first=True)
    finally:
        _writing.discard(key)


THIN_WARNING = ("⚠️ Статья не скачалась: пост написан только по заголовку и анонсу. "
                "Проверь факты перед публикацией.")


async def _warn(post_message: Message, post: Post, *, first: bool) -> None:
    """A note under a post that needs a look before publishing (never part of the post)."""
    notes = [THIN_WARNING] if post.thin and first else []
    if post.problems:
        notes.append("⚠️ Нейросеть не смогла исправить: " + "; ".join(post.problems)
                     + ". Поправь вручную или нажми «🔄 Другой вариант».")
    if notes:
        with contextlib.suppress(TelegramAPIError):
            await post_message.reply(esc("\n\n".join(notes)))


async def _tweak_post(callback: CallbackQuery, message: Message, action: str,
                      app: App) -> None:
    """«✂️ Короче» / «🔥 Острее»: the model edits the post in this message (not a new one
    from the source). A headline drawn on the cover stays as it is."""
    writer = app.writer
    if writer is None:
        await callback.answer("Нейросеть не подключена: добавь GEMINI_TOKEN или GROQ_TOKEN "
                              "в .env и перезапусти бота.", show_alert=True)
        return
    key = (message.chat.id, message.message_id)
    if key in _writing:
        await callback.answer("Уже пишу, подожди немного ✍️")
        return
    signature = app.config.post_signature
    post, credit = post_from_html(message.html_text, signature)
    if not post:
        await callback.answer("Не нашёл текст поста.", show_alert=True)
        return
    _writing.add(key)
    try:
        await callback.answer(TWEAKS[action])
        try:
            source, record = await _post_source(message.reply_markup, app)
            text = await writer.tweak_post(post, shorter=action == "cut", source=source,
                                           record=record)
        except LLMError as exc:
            log.warning("Не удалось переписать пост: %s", exc)
            await message.answer(
                "⚠️ Нейросети сейчас перегружены или закончился лимит. Попробуй через пару минут.")
            return
        except Exception:
            log.exception("Ошибка при переписывании поста")
            await message.answer("⚠️ Не получилось переписать пост. Подробности в logs/bot.log.")
            return
        if message.photo and _has_cover(message.reply_markup):
            _, separator, body = text.partition("\n")
            text = post.partition("\n")[0] + separator + body
        if message.photo:
            html_text = fit_post(text, _with_credit(signature, credit))
        else:
            html_text = render_post(text, signature)
        await _set_text(message, html_text, message.reply_markup)
    finally:
        _writing.discard(key)


async def _post_source(markup: InlineKeyboardMarkup | None,
                       app: App) -> tuple[str, NewsRecord | None]:
    """What the post in a message was written from (the news or the match result), found
    by the «🔄 Другой вариант» button; empty when unknown."""
    for row in markup.inline_keyboard if markup else ():
        for button in row:
            try:
                data = NewsAction.unpack(button.callback_data or "")
            except (TypeError, ValueError):
                continue
            if data.action in ("repost", "repostcov"):
                record = await app.db.get_news(data.item)
                return (news_source(record), record) if record else ("", None)
            if data.action == "rempost" and data.item != "0":
                try:
                    found = await app.matches.find_match(data.item)
                except Exception:
                    log.exception("Не удалось загрузить матч %s", data.item)
                    return "", None
                return (html_to_text(render_result(*found)) if found else ""), None
    return "", None


def _has_cover(markup: InlineKeyboardMarkup | None) -> bool:
    """The post's picture is a news cover with the headline drawn on it."""
    return markup is not None and any(
        ":repostcov:" in (button.callback_data or "")
        for row in markup.inline_keyboard for button in row)


async def _publish(callback: CallbackQuery, message: Message, app: App, *,
                   album: list[int] | None = None) -> None:
    """«📢 В канал»: copy the written post (photo and caption, no buttons) to the channel;
    for ``album`` — those messages, as one album, instead of this one."""
    channel = app.channel
    if channel is None:
        await callback.answer("Канал не подключён: добавь CHANNEL_ID в .env и перезапусти бота.",
                              show_alert=True)
        return
    key = (message.chat.id, message.message_id)
    if key in _publishing:
        await callback.answer("Уже публикую…")
        return
    _publishing.add(key)
    try:
        try:
            channel_message = await channel.publish(message.chat.id, album or message.message_id)
        except TelegramForbiddenError:
            await callback.answer("Бот не может писать в канал: проверь, что он администратор "
                                  "с правом «Публикация сообщений».", show_alert=True)
            return
        except TelegramAPIError as exc:
            log.warning("Не удалось опубликовать в канал %s: %s", channel.name, exc)
            hint = (" Проверь CHANNEL_ID в .env." if "chat not found" in str(exc).lower()
                    else "")
            await callback.answer(f"Telegram не дал опубликовать: {exc}.{hint}"[:190],
                                  show_alert=True)
            return
        link = channel.link(channel_message)
        log.info("Пост опубликован в канале %s: %s", channel.name, link or channel_message)
        await _edit_markup(message, published_keyboard(link))
        await callback.answer("Опубликовано в канале ✅")
    finally:
        _publishing.discard(key)


def _photo_credit(caption: str) -> str:
    return next((line for line in caption.splitlines() if line.startswith("📷")), "")


def _with_credit(signature: str, credit: str) -> str:
    return "\n".join(part for part in (signature.strip(), credit) if part)


async def _set_text(message: Message, text: str,
                    markup: InlineKeyboardMarkup | None = None) -> None:
    """Replace the text of a message, or its caption when it is a photo."""
    try:
        if message.photo:
            await message.edit_caption(caption=text, reply_markup=markup)
        else:
            await message.edit_text(text, reply_markup=markup, link_preview_options=NO_PREVIEW)
    except TelegramBadRequest as exc:
        if "not modified" not in exc.message.lower():
            log.warning("Не удалось обновить сообщение: %s", exc.message)


def _first_url(message: Message) -> str | None:
    markup = message.reply_markup
    if markup and markup.inline_keyboard and markup.inline_keyboard[0]:
        return markup.inline_keyboard[0][0].url
    return None


_FLAGS = {"results": "Итоги матчей", "digest": "Анонс дня", "lineups": "Составы"}


async def on_settings_action(callback: CallbackQuery, callback_data: SettingsAction,
                             app: App) -> None:
    message = callback.message
    kind, value = callback_data.kind, callback_data.value
    if kind == "close":
        if isinstance(message, Message):
            await _edit_markup(message, None)
        await callback.answer("Сохранено")
        return

    if kind == "cat" and value in ALL_CATEGORY_KEYS:
        settings = await app.settings.update(
            lambda s: s.categories.symmetric_difference_update({value}))
        enabled = value in settings.categories
        if enabled:
            await app.matches.forget_league(value)
        label = CATEGORY_BY_KEY[value].name
    elif kind == "lang" and value in LANGUAGE_CONTROLS:
        settings = await app.settings.update(lambda s: s.langs.symmetric_difference_update({value}))
        enabled = value in settings.langs
        if enabled:
            await app.collector.forget_sources(lang=value)
        label = f"{LANGUAGE_NAMES[value].capitalize()} источники"
    elif kind == "flag" and value in _FLAGS:
        settings = await app.settings.update(lambda s: setattr(s, value, not getattr(s, value)))
        enabled = getattr(settings, value)
        label = _FLAGS[value]
    elif kind == "flag" and value == "featured_news":
        await callback.answer()
        settings = await app.toggle_featured_news()
        if isinstance(message, Message):
            await _edit_markup(message, settings_keyboard(settings))
        return
    else:
        await callback.answer()
        return

    if isinstance(message, Message):
        await _edit_markup(message, settings_keyboard(settings))
    await callback.answer(f"{label}: {'включено' if enabled else 'выключено'}")


# -------------------------------------------------------------------- router

def build_router() -> Router:
    router = Router(name="public")
    router.message.register(cmd_start, CommandStart())

    admin = Router(name="admin")
    admin.message.filter(AdminFilter())
    admin.callback_query.filter(AdminFilter())

    # (handler, menu button, hidden slash-command alias)
    menu = (
        (show_today, Btn.TODAY, "today"),
        (show_tables, Btn.TABLES, "tables"),
        (run_check, Btn.CHECK, "check"),
        (show_status, Btn.STATUS, "status"),
        (show_settings, Btn.SETTINGS, "settings"),
        (do_pause, Btn.PAUSE, "pause"),
        (do_resume, Btn.RESUME, "resume"),
        (show_help, Btn.HELP, "help"),
    )
    admin.message.register(show_latest, F.text == Btn.LATEST)
    admin.message.register(cmd_latest, Command("latest"))
    for handler, button, command in menu:
        admin.message.register(handler, or_f(F.text == button, Command(command)))
    admin.message.register(unknown_message, F.text)

    admin.callback_query.register(on_news_action, NewsAction.filter())
    admin.callback_query.register(on_settings_action, SettingsAction.filter())
    admin.callback_query.register(on_table_action, TableAction.filter())

    router.include_router(admin)
    return router
