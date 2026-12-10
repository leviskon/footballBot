"""Inline keyboards and their callback data."""

from __future__ import annotations

from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from collections.abc import Sequence

from .catalog import CATEGORIES, OTHER, Category
from .settings import BotSettings
from .sources import FEATURED_LABEL, LANGUAGE_CONTROLS


class Btn:
    """Texts of the main menu buttons (the bot reacts to these exact texts)."""

    LATEST = "📰 Последние новости"
    TODAY = "📅 Матчи сегодня"
    TABLES = "🏆 Таблицы"
    CHECK = "🔄 Проверить сейчас"
    STATUS = "📊 Статус"
    SETTINGS = "⚙️ Настройки"
    PAUSE = "⏸ Пауза"
    RESUME = "▶️ Продолжить"
    HELP = "❓ Помощь"


def main_menu(*, paused: bool) -> ReplyKeyboardMarkup:
    """Collapsible keyboard under the input field: it hides after a tap and opens again with
    the keyboard icon in the input field. The pause button reflects the state.

    Only replies that change the menu (/start, help, pause) send it: every message carrying
    a reply keyboard opens it again."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=Btn.LATEST), KeyboardButton(text=Btn.TODAY)],
            [KeyboardButton(text=Btn.TABLES), KeyboardButton(text=Btn.CHECK)],
            [KeyboardButton(text=Btn.STATUS), KeyboardButton(text=Btn.SETTINGS)],
            [KeyboardButton(text=Btn.RESUME if paused else Btn.PAUSE),
             KeyboardButton(text=Btn.HELP)],
        ],
        resize_keyboard=True,
        is_persistent=False,
        one_time_keyboard=True,
        input_field_placeholder="Меню — значок справа в поле ввода",
    )


REMOVE_MENU = ReplyKeyboardRemove()


class NewsAction(CallbackData, prefix="n"):
    # "take" | "del" | "noop" — news buttons;
    # "post" — write a post about news ``item``; "mpost" — about ESPN match ``item`` ("0" in
    # older messages: the result text of this message); "repost" / "rempost" — another
    # version of the post in this message; "cut" / "spice" — the same post shorter /
    # sharper; "pub" — copy this post to the channel; "puba" — copy the album whose message
    # ids are ``item`` («12.13»).
    action: str
    item: str


POST_BUTTON = "✍️ Сделать пост"


class TableAction(CallbackData, prefix="t"):
    league: str  # a competition's key: «epl», «ucl»…


def tables_keyboard(leagues: Sequence[Category]) -> InlineKeyboardMarkup:
    """«🏆 Таблицы»: one button per tracked competition, two per row."""
    builder = InlineKeyboardBuilder()
    for league in leagues:
        builder.button(text=f"{league.emoji} {league.short}",
                       callback_data=TableAction(league=league.key))
    builder.adjust(2)
    return builder.as_markup()


class SettingsAction(CallbackData, prefix="s"):
    kind: str  # "cat" | "lang" | "flag" | "close"
    value: str


def news_keyboard(item_id: str, url: str, *, taken: bool = False,
                  post: bool = False) -> InlineKeyboardMarkup:
    # The source link must stay the very first button (handlers read the URL from it).
    rows = [[InlineKeyboardButton(text="🔗 Открыть источник", url=url)]]
    if post:
        rows.append([InlineKeyboardButton(
            text=POST_BUTTON, callback_data=NewsAction(action="post", item=item_id).pack())])
    if taken:
        rows.append([InlineKeyboardButton(
            text="✅ Взято", callback_data=NewsAction(action="noop", item=item_id).pack())])
    else:
        rows.append([
            InlineKeyboardButton(text="✅ Взял",
                                 callback_data=NewsAction(action="take", item=item_id).pack()),
            InlineKeyboardButton(text="🗑 Удалить",
                                 callback_data=NewsAction(action="del", item=item_id).pack()),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def match_keyboard(match_id: str) -> InlineKeyboardMarkup:
    """Under a match result: write a post (with the result card) about ESPN match ``match_id``."""
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=POST_BUTTON, callback_data=NewsAction(action="mpost", item=match_id).pack())]])


def post_keyboard(*, news_id: str | None = None, match_id: str | None = None,
                  publish: bool = False, cover: bool = False,
                  tweaks: bool = True) -> InlineKeyboardMarkup:
    """Under a written post: another version of it and, when a channel is set up,
    «📢 В канал»; below them «✂️ Короче» and «🔥 Острее» that edit this very post.
    Without ids it is a post about a match from an older message, whose result text the
    post replies to."""
    if news_id:
        action = NewsAction(action="repostcov" if cover else "repost", item=news_id)
    else:
        action = NewsAction(action="rempost", item=match_id or "0")
    row = [InlineKeyboardButton(text="🔄 Другой вариант", callback_data=action.pack())]
    if publish:
        row.append(InlineKeyboardButton(
            text="📢 В канал", callback_data=NewsAction(action="pub", item="-").pack()))
    rows = [row]
    if tweaks:
        rows.append([
            InlineKeyboardButton(text="✂️ Короче",
                                 callback_data=NewsAction(action="cut", item="-").pack()),
            InlineKeyboardButton(text="🔥 Острее",
                                 callback_data=NewsAction(action="spice", item="-").pack()),
        ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def publish_keyboard() -> InlineKeyboardMarkup:
    """Under a ready card (the day's matches): copy it to the channel as it is."""
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="📢 В канал", callback_data=NewsAction(action="pub", item="-").pack())]])


def album_publish_keyboard(message_ids: Sequence[int]) -> InlineKeyboardMarkup:
    """Under the note that follows an album (a split table): copy the whole album."""
    item = ".".join(str(i) for i in message_ids)
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="📢 В канал", callback_data=NewsAction(action="puba", item=item).pack())]])


def published_keyboard(link: str | None) -> InlineKeyboardMarkup:
    """Under a post that is already in the channel."""
    if link:
        button = InlineKeyboardButton(text="✅ Опубликовано — открыть", url=link)
    else:
        button = InlineKeyboardButton(
            text="✅ Опубликовано", callback_data=NewsAction(action="noop", item="-").pack())
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def _mark(enabled: bool) -> str:
    return "✅" if enabled else "▫️"


def _pairs(count: int) -> list[int]:
    """Row sizes that lay ``count`` buttons out two per row."""
    return [2] * (count // 2) + ([1] if count % 2 else [])


def settings_keyboard(settings: BotSettings) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for category in CATEGORIES:
        builder.button(
            text=f"{_mark(category.key in settings.categories)} {category.emoji} {category.short}",
            callback_data=SettingsAction(kind="cat", value=category.key),
        )
    builder.button(
        text=f"{_mark(OTHER.key in settings.categories)} {OTHER.emoji} Прочее (без фильтра)",
        callback_data=SettingsAction(kind="cat", value=OTHER.key),
    )
    for lang, label in LANGUAGE_CONTROLS.items():
        builder.button(text=f"{_mark(lang in settings.langs)} {label}",
                       callback_data=SettingsAction(kind="lang", value=lang))
    builder.button(text=f"{_mark(settings.featured_news)} {FEATURED_LABEL}",
                   callback_data=SettingsAction(kind="flag", value="featured_news"))
    builder.button(text=f"{_mark(settings.results)} 🏁 Итоги матчей",
                   callback_data=SettingsAction(kind="flag", value="results"))
    builder.button(text=f"{_mark(settings.digest)} 📅 Анонс дня",
                   callback_data=SettingsAction(kind="flag", value="digest"))
    builder.button(text=f"{_mark(settings.lineups)} 🧩 Составы",
                   callback_data=SettingsAction(kind="flag", value="lineups"))
    builder.button(text="Готово", callback_data=SettingsAction(kind="close", value="-"))

    builder.adjust(*_pairs(len(CATEGORIES)), 1, *_pairs(len(LANGUAGE_CONTROLS)), 1, 2, 1, 1)
    return builder.as_markup()
