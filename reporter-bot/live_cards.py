# live_cards.py
"""The live card: each chat's latest status card, kept current in place.

Editing a message sends no notification, so refreshing the card the user
already has is the quiet way to show the latest air. Which message is live is
recorded in `chats.live_card_message_id`; this module owns that record and the
refresh pass. Like `keyboard_layout` it imports no aiogram - the bot hands in
`render` and `edit`, and card_edits translates Telegram's errors into `CardGone`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Optional

from common.db import ChatRepository, Database

from reports import Report

log = logging.getLogger("reporter_bot.live_cards")

# Telegram allows about 30 messages a second across the bot; a pause between
# edits keeps a refresh pass well under that however many chats are live.
EDIT_PAUSE_SECONDS = 0.05


class CardGone(Exception):
    """The card can no longer be edited: the user deleted it, blocked the bot,
    or the bot left the chat. Telegram does not report a deletion, so this is
    the only way the bot finds out."""


class LiveCards:
    """Which message in each chat is the live card."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def mark(self, chat_id: int, message_id: int) -> None:
        """Make this message the chat's live card, replacing any earlier one."""
        with self._db.session() as s:
            ChatRepository(s).set_live_card(chat_id, message_id)

    def release(self, chat_id: int, message_id: int) -> None:
        """This message is no longer live. A no-op if another card already is."""
        with self._db.session() as s:
            ChatRepository(s).release_live_card(chat_id, message_id)

    def is_live(self, chat_id: int, message_id: int) -> bool:
        with self._db.session() as s:
            return ChatRepository(s).get_live_card(chat_id) == message_id

    def all(self) -> dict[int, int]:
        """chat id -> live card message id, for every chat that has one."""
        with self._db.session() as s:
            return {int(cid): mid for cid, mid in ChatRepository(s).get_live_cards().items()}


# render(theme) -> Report; edit(chat_id, message_id, theme, report, file_id)
# -> the file_id of the photo now on the card, or None when no photo was sent.
Render = Callable[[str], Awaitable[Report]]
Edit = Callable[[int, int, str, Report, Optional[str]], Awaitable[Optional[str]]]
# chat ids -> theme for every one of them (Subscriptions.themes)
Themes = Callable[[list[int]], dict[int, str]]


class LiveCardRefresher:
    def __init__(self, cards: LiveCards, themes: Themes,
                 render: Render, edit: Edit, *,
                 pause: float = EDIT_PAUSE_SECONDS) -> None:
        self._cards = cards
        self._themes = themes
        self._render = render
        self._edit = edit
        self._pause = pause

    async def refresh_once(self) -> int:
        """Bring every live card up to date. Returns how many were brought up
        to date, which includes a card that already was.

        One render per theme and one upload per theme: the first edit uploads
        the PNG and every other card of that theme reuses the returned file_id.
        """
        live = self._cards.all()
        if not live:
            return 0
        theme_by_chat = self._themes(list(live))
        reports: dict[str, Report] = {}
        uploaded: dict[str, str] = {}
        edited = 0

        for chat_id, message_id in live.items():
            theme = theme_by_chat[chat_id]
            if theme not in reports:
                reports[theme] = await self._render(theme)
            # Checked after the render, which waits on the render pool behind
            # any tap: a tap that moved the card off Status meanwhile wins.
            if not self._cards.is_live(chat_id, message_id):
                continue
            try:
                file_id = await self._edit(chat_id, message_id, theme,
                                           reports[theme], uploaded.get(theme))
            except CardGone as e:
                log.info("Live card %s in chat %s is gone (%s); no longer refreshed",
                         message_id, chat_id, e)
                self._cards.release(chat_id, message_id)
                continue
            except Exception:
                # One chat failing must not stop the rest; it is retried next pass.
                log.exception("Could not refresh the live card in chat %s", chat_id)
                continue
            if file_id:
                uploaded.setdefault(theme, file_id)
            edited += 1
            if self._pause:
                await asyncio.sleep(self._pause)
        return edited

    async def run(self, every_seconds: float) -> None:
        """Refresh on a fixed cadence until cancelled. A failed pass is logged
        and the next one runs on schedule."""
        while True:
            started = time.monotonic()
            try:
                edited = await self.refresh_once()
                if edited:
                    log.info("%d live card(s) up to date", edited)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Live card refresh pass failed")
            await asyncio.sleep(max(0.0, every_seconds - (time.monotonic() - started)))
