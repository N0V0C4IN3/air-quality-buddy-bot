# card_edits.py
"""Putting a rendered `Report` on Telegram, in aiogram's terms.

The upload, the in-place photo edit and the live card's error handling live
here rather than in bot.py, so they can be tested with a fake bot (the tests
skip without aiogram, as markup's do). Decisions about *which* card to edit
stay in live_cards.py.
"""
from __future__ import annotations

import asyncio
from io import BytesIO
from typing import Callable, Optional

from aiogram import types
from aiogram.utils.exceptions import (
    BotBlocked, BotKicked, CantInitiateConversation, ChatNotFound,
    MessageCantBeEdited, MessageIdInvalid, MessageNotModified, MessageToEditNotFound,
    MigrateToChat, RetryAfter, TelegramAPIError, Unauthorized, UserDeactivated,
)

from live_cards import CardGone
from reports import Report

# Every way Telegram says a card can never be edited again. The bot is not
# told when a user deletes a message, so a failed edit is how it finds out.
CARD_GONE = (
    MessageToEditNotFound, MessageCantBeEdited, MessageIdInvalid, ChatNotFound,
    BotBlocked, BotKicked, UserDeactivated, CantInitiateConversation, MigrateToChat,
)


def photo(report: Report) -> types.InputFile:
    """The chart as an upload, on its own copy of the bytes.

    aiogram closes the stream an InputFile wraps once the InputFile is freed,
    and one report is shared by every chat of its theme - so uploading the
    report's own BytesIO left the next upload (a retry, the next chat after a
    failure) reading a closed file.
    """
    return types.InputFile(BytesIO(report.chart.getvalue()), filename=report.chart.name)


async def edit_photo(bot, chat_id: int, message_id: int, report: Report, buttons,
                     file_id: Optional[str] = None) -> types.Message:
    """Swap the photo on a card for `report`, by upload or by a known file_id."""
    return await bot.edit_message_media(
        chat_id=chat_id, message_id=message_id,
        media=types.InputMediaPhoto(file_id or photo(report),
                                    caption=report.text or None, parse_mode="HTML"),
        reply_markup=buttons,
    )


def is_gone(e: TelegramAPIError) -> bool:
    if isinstance(e, CARD_GONE):
        return True
    # A 403 aiogram has no class for ("Forbidden: bot is not a member of the
    # supergroup chat") arrives as a bare Unauthorized. A 401 says
    # "Unauthorized": that is the bot's token, not this card.
    return isinstance(e, Unauthorized) and "forbidden" in str(e).lower()


async def edit_live_card(bot, chat_id: int, message_id: int, report: Report, buttons,
                         file_id: Optional[str], *,
                         still_live: Callable[[], bool]) -> Optional[str]:
    """Edit one live card into `report`, silently: an edit never notifies.

    Returns the file_id of the photo now on the card, for the next card of the
    same theme to reuse, or None when no photo was sent. Flood control is
    waited out once, and the card is checked again afterwards: a tap during
    the wait may have moved it off Status. A card that can never be edited
    again raises `CardGone`.
    """
    for attempt in (1, 2):
        try:
            if report.is_empty:
                # A photo cannot be edited into the text card, so a quiet
                # sensor is reported in the caption under the last chart.
                await bot.edit_message_caption(
                    chat_id=chat_id, message_id=message_id,
                    caption=report.text, reply_markup=buttons,
                )
                return None
            edited = await edit_photo(bot, chat_id, message_id, report, buttons, file_id)
            return edited.photo[-1].file_id
        except MessageNotModified:
            return None
        except RetryAfter as e:
            if attempt == 2:
                raise
            await asyncio.sleep(e.timeout)
            if not still_live():
                return None
        except TelegramAPIError as e:
            if is_gone(e):
                raise CardGone(str(e)) from e
            raise
