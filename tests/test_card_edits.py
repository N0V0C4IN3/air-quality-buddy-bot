"""Editing a live card through aiogram, against a fake bot.

Skips without aiogram, like test_markup: CI's aiogram job runs it for real.
What it holds: an edit never sends, a card that is gone raises CardGone, flood
control is waited out once on a fresh copy of the upload, and an error that
is the bot's own (a bad token) is not mistaken for a deleted card.
"""
import asyncio
from io import BytesIO

import pytest

pytest.importorskip("aiogram", reason="aiogram is a reporter-bot dependency, not a test one")

from aiogram import types  # noqa: E402
from aiogram.utils.exceptions import (  # noqa: E402
    BotBlocked, MessageNotModified, MessageToEditNotFound, RetryAfter, Unauthorized,
)

import card_edits  # noqa: E402
from card_edits import edit_live_card, is_gone, photo  # noqa: E402
from live_cards import CardGone  # noqa: E402
from reports import Report  # noqa: E402


def chart_report():
    chart = BytesIO(b"\x89PNG fake")
    chart.name = "status.png"
    return Report(text="", chart=chart)


class FakeBot:
    """Raises the queued errors in order, then succeeds. Records every call."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = []

    async def edit_message_media(self, **kw):
        self.calls.append(("media", kw))
        # Read the upload, then close it as aiogram's InputFile does once
        # freed: a stream shared between uploads fails on the next one.
        upload = kw["media"].file          # the InputFile behind "attach://..."
        if upload is not None:
            upload.file.read()
            upload.file.close()
        if self.errors:
            raise self.errors.pop(0)
        return types.Message(**{"message_id": kw["message_id"], "date": 0,
                                "chat": {"id": kw["chat_id"], "type": "private"},
                                "photo": [{"file_id": "small", "file_unique_id": "s",
                                           "width": 1, "height": 1},
                                          {"file_id": "big", "file_unique_id": "b",
                                           "width": 2, "height": 2}]})

    async def edit_message_caption(self, **kw):
        self.calls.append(("caption", kw))
        if self.errors:
            raise self.errors.pop(0)
        return True

    def __getattr__(self, name):
        if name.startswith("send_"):
            raise AssertionError(f"a live card refresh must never call {name}")
        raise AttributeError(name)


def edit(bot, report=None, file_id=None, still_live=lambda: True):
    return asyncio.run(edit_live_card(bot, 1, 10, report or chart_report(), None,
                                      file_id, still_live=still_live))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    async def instant(_):
        return None
    monkeypatch.setattr(card_edits.asyncio, "sleep", instant)


def test_an_upload_returns_the_largest_photo_file_id():
    bot = FakeBot()
    assert edit(bot) == "big"
    assert [kind for kind, _ in bot.calls] == ["media"]


def test_a_known_file_id_is_reused_instead_of_uploading():
    bot = FakeBot()
    edit(bot, file_id="cached")
    assert bot.calls[0][1]["media"].media == "cached"


def test_not_modified_is_not_an_error():
    assert edit(FakeBot(MessageNotModified("message is not modified"))) is None


@pytest.mark.parametrize("error", [
    MessageToEditNotFound("message to edit not found"),
    BotBlocked("bot was blocked by the user"),
    Unauthorized("Forbidden: bot is not a member of the supergroup chat"),
])
def test_a_card_that_is_gone_raises_card_gone(error):
    with pytest.raises(CardGone):
        edit(FakeBot(error))


def test_a_bad_token_is_not_a_deleted_card():
    """A 401 is the whole bot's problem; forgetting every card would hide it."""
    assert not is_gone(Unauthorized("Unauthorized"))
    with pytest.raises(Unauthorized):
        edit(FakeBot(Unauthorized("Unauthorized")))


def test_flood_control_is_waited_out_once_on_a_fresh_upload():
    """aiogram closes the stream an upload wraps; the retry must not reuse it."""
    report = chart_report()
    bot = FakeBot(RetryAfter(1))
    assert edit(bot, report) == "big"
    assert len(bot.calls) == 2
    assert not report.chart.closed   # still there for the next chat of this theme


def test_a_second_429_is_raised_for_the_next_pass():
    with pytest.raises(RetryAfter):
        edit(FakeBot(RetryAfter(1), RetryAfter(1)))


def test_a_card_tapped_off_status_during_the_wait_is_left_alone():
    bot = FakeBot(RetryAfter(1))
    assert edit(bot, still_live=lambda: False) is None
    assert len(bot.calls) == 1


def test_a_quiet_sensor_goes_in_the_caption():
    bot = FakeBot()
    stale = Report.empty("<b>Sensor quiet</b>")
    assert edit(bot, stale) is None
    assert bot.calls == [("caption", {"chat_id": 1, "message_id": 10,
                                      "caption": "<b>Sensor quiet</b>",
                                      "reply_markup": None})]


def test_each_upload_reads_its_own_copy_of_the_chart():
    report = chart_report()
    first, second = photo(report), photo(report)
    first.file.close()
    assert second.file.read() == b"\x89PNG fake"
    assert report.chart.getvalue() == b"\x89PNG fake"
