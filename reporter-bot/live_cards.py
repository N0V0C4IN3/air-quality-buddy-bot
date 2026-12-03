# live_cards.py
"""The live card: each chat's latest status card, kept current in place.

Editing a message sends no notification, so refreshing the card the user
already has is the quiet way to show the latest air. Which message is live is
recorded in `chats.live_card_message_id`; this module owns that record and the
refresh pass. Like `keyboard_layout` it imports no aiogram - the bot hands in
`render` and `edit`, and card_edits translates Telegram's errors into
`CardGone` and `FloodWait`.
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
# A refresh edits while holding the chat's lock, so a tap on that card waits
# for it; a slow Telegram must not stretch that wait without end. A timed-out
# card is tried again next pass.
EDIT_TIMEOUT_SECONDS = 15


class CardGone(Exception):
    """The card can no longer be edited: the user deleted it, blocked the bot,
    or the bot left the chat. Telegram does not report a deletion, so this is
    the only way the bot finds out."""


class FloodWait(Exception):
    """Telegram's flood control: wait `seconds` before editing again."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"flood control, retry in {seconds}s")
        self.seconds = seconds


class LiveCards:
    """Which message in each chat is the live card, and the per-chat lock
    that makes an edit and the record of what it shows one step.

    A tap edits a card and records whether it now shows Status; a refresh
    checks the record and then edits. Without the lock the two interleave -
    a refresh that checked before a window tap could land its Status edit
    after it, leaving Status on a card no longer refreshed.
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._locks: dict[int, asyncio.Lock] = {}

    def lock(self, chat_id: int) -> asyncio.Lock:
        """Held around an edit of a chat's card and the record of its view."""
        return self._locks.setdefault(chat_id, asyncio.Lock())

    async def show(self, chat_id: int, message_id: int, *, status: bool,
                   edit: Callable[[], Awaitable[object]]) -> None:
        """Run a tap's `edit` of this card and record what it shows, as one
        step against the refresher.

        Each record errs towards leaving the user's view alone when the edit
        fails: a window view is released *before* its edit, because an edit
        that lands but whose reply is lost raises all the same and must not
        leave the card live to be drawn over; Status is marked only *after*
        its edit, so a failed one does not make a window view live.
        """
        async with self.lock(chat_id):
            if not status:
                self.release(chat_id, message_id)
            await edit()
            if status:
                self.mark(chat_id, message_id)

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
# edit raises CardGone for a card that is gone and FloodWait for a 429.
Render = Callable[[str], Awaitable[Report]]
Edit = Callable[[int, int, str, Report, Optional[str]], Awaitable[Optional[str]]]
# chat id -> its theme (Subscriptions.theme)
Theme = Callable[[int], str]
Sleep = Callable[[float], Awaitable[None]]


class LiveCardRefresher:
    def __init__(self, cards: LiveCards, theme: Theme,
                 render: Render, edit: Edit, *,
                 pause: float = EDIT_PAUSE_SECONDS,
                 edit_timeout: float = EDIT_TIMEOUT_SECONDS,
                 sleep: Sleep = asyncio.sleep) -> None:
        self._cards = cards
        self._theme = theme
        self._render = render
        self._edit = edit
        self._pause = pause
        self._edit_timeout = edit_timeout
        self._sleep = sleep

    async def refresh_once(self) -> int:
        """Bring every live card up to date. Returns how many were brought up
        to date, which includes a card that already was.

        One render per theme and one upload per theme: the first edit uploads
        the PNG and every other card of that theme reuses the returned file_id.
        """
        reports: dict[str, Report] = {}
        uploaded: dict[str, str] = {}
        edited = 0
        for chat_id, message_id in self._cards.all().items():
            if await self._refresh(chat_id, message_id, reports, uploaded):
                edited += 1
                if self._pause:
                    await self._sleep(self._pause)
        return edited

    async def _refresh(self, chat_id: int, message_id: int,
                       reports: dict[str, Report], uploaded: dict[str, str]) -> bool:
        """Refresh one card, waiting out flood control once. A second 429
        leaves the card for the next pass."""
        for attempt in (1, 2):
            try:
                return await self._edit_if_live(chat_id, message_id, reports, uploaded)
            except FloodWait as e:
                if attempt == 2:
                    log.warning("Flood control twice on chat %s; refreshed next pass", chat_id)
                    return False
                # Not under the lock: a tap meanwhile edits at once, and the
                # retry checks the record again.
                await self._sleep(e.seconds)
            except CardGone as e:
                log.info("Live card %s in chat %s is gone (%s); no longer refreshed",
                         message_id, chat_id, e)
                self._cards.release(chat_id, message_id)
                return False
            except Exception:
                # One chat failing must not stop the rest; it is retried next pass.
                log.exception("Could not refresh the live card in chat %s", chat_id)
                return False
        return False

    async def _edit_if_live(self, chat_id: int, message_id: int,
                            reports: dict[str, Report], uploaded: dict[str, str]) -> bool:
        # Read per card, not once per pass: a theme tap during the pass must
        # not be drawn over in the old theme.
        theme = self._theme(chat_id)
        while True:
            if theme not in reports:
                # Outside the lock: a render waits on the shared pool, and a
                # tap on this card must not wait behind it.
                reports[theme] = await self._render(theme)
            async with self._cards.lock(chat_id):
                # Read under the lock, so a tap's edit and its record are
                # either both before this or both after it.
                if not self._cards.is_live(chat_id, message_id):
                    return False
                current = self._theme(chat_id)
                if current == theme:
                    file_id = await asyncio.wait_for(
                        self._edit(chat_id, message_id, theme,
                                   reports[theme], uploaded.get(theme)),
                        self._edit_timeout,
                    )
                    break
            # The theme was switched while rendering: draw the new one.
            theme = current
        if file_id:
            uploaded.setdefault(theme, file_id)
        return True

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
