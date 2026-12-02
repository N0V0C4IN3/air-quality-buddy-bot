"""The live card: which message each chat keeps current, and the refresh pass
that edits it. The pass is driven with fakes for render and edit - no aiogram,
no Telegram - so what matters is visible: what gets edited, how often a card
is drawn, and what happens when a card has gone.
"""
import asyncio

import pytest

from live_cards import CardGone, LiveCardRefresher, LiveCards


@pytest.fixture
def cards(db):
    return LiveCards(db)


# ---------- the record ----------

def test_a_chat_has_no_live_card_until_one_is_marked(cards):
    assert cards.all() == {}
    assert cards.is_live(42, 1) is False


def test_marking_a_card_makes_it_live(cards):
    cards.mark(42, 100)
    assert cards.all() == {42: 100}
    assert cards.is_live(42, 100)


def test_a_newer_card_replaces_the_old_one(cards):
    cards.mark(42, 100)
    cards.mark(42, 200)
    assert cards.all() == {42: 200}
    assert not cards.is_live(42, 100)


def test_release_clears_the_live_card(cards):
    cards.mark(42, 100)
    cards.release(42, 100)
    assert cards.all() == {}


def test_releasing_an_older_card_keeps_the_newer_one(cards):
    """A window tap on an old card must not stop the current one updating."""
    cards.mark(42, 100)
    cards.mark(42, 200)
    cards.release(42, 100)
    assert cards.all() == {42: 200}


def test_marking_keeps_the_chat_subscription_and_theme(db, cards):
    from subscriber_cache import InMemorySubscriberCache
    from subscriptions import Subscriptions

    subs = Subscriptions(db, InMemorySubscriberCache())
    subs.subscribe(42)
    subs.set_theme(42, "dark")
    cards.mark(42, 100)

    assert subs.theme(42) == "dark"
    assert Subscriptions(db, InMemorySubscriberCache()).preload() == 1


def test_marking_a_new_chat_does_not_subscribe_it(db, cards):
    from common.db import ChatRepository

    cards.mark(7, 100)
    with db.session() as s:
        assert ChatRepository(s).get_subscribed_ids() == []


# ---------- the refresh pass ----------

class FakeTelegram:
    """Records every render and edit; hands back a file_id per upload."""

    def __init__(self, fail=None):
        self.renders = []
        self.edits = []
        self.fail = fail or {}

    async def render(self, theme):
        self.renders.append(theme)
        return f"report:{theme}"

    async def edit(self, chat_id, message_id, theme, report, file_id):
        if chat_id in self.fail:
            raise self.fail[chat_id]
        self.edits.append((chat_id, message_id, theme, report, file_id))
        return file_id or f"file:{theme}"


def refresher(cards, tg, themes=None):
    themes = themes or {}
    return LiveCardRefresher(
        cards, lambda ids: {cid: themes.get(cid, "light") for cid in ids},
        tg.render, tg.edit, pause=0,
    )


def test_a_pass_edits_every_live_card(cards):
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram()

    assert asyncio.run(refresher(cards, tg).refresh_once()) == 2
    assert sorted((c, m) for c, m, *_ in tg.edits) == [(1, 10), (2, 20)]


def test_no_live_cards_means_no_render(cards):
    tg = FakeTelegram()
    assert asyncio.run(refresher(cards, tg).refresh_once()) == 0
    assert tg.renders == []


def test_one_render_and_one_upload_per_theme(cards):
    """However many chats are live, the Pi draws each theme once and Telegram
    receives each PNG once: later cards reuse the uploaded file_id."""
    for chat_id in range(1, 7):
        cards.mark(chat_id, chat_id * 10)
    themes = {1: "dark", 2: "dark", 3: "dark"}
    tg = FakeTelegram()

    asyncio.run(refresher(cards, tg, themes).refresh_once())

    assert sorted(tg.renders) == ["dark", "light"]
    uploads = [e for e in tg.edits if e[4] is None]
    assert sorted(e[2] for e in uploads) == ["dark", "light"]
    reused = [e for e in tg.edits if e[4] is not None]
    assert all(e[4] == f"file:{e[2]}" for e in reused)
    assert len(reused) == 4


def test_each_card_gets_its_own_theme(cards):
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram()

    asyncio.run(refresher(cards, tg, {2: "dark"}).refresh_once())

    by_chat = {c: report for c, _, _, report, _ in tg.edits}
    assert by_chat == {1: "report:light", 2: "report:dark"}


def test_a_card_that_is_gone_stops_being_refreshed(cards):
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram(fail={1: CardGone("message to edit not found")})

    assert asyncio.run(refresher(cards, tg).refresh_once()) == 1
    assert cards.all() == {2: 20}


def test_any_other_failure_keeps_the_card_and_the_pass_going(cards):
    """A timeout is not a deleted message: try again next pass."""
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram(fail={1: RuntimeError("network down")})

    assert asyncio.run(refresher(cards, tg).refresh_once()) == 1
    assert cards.all() == {1: 10, 2: 20}


def test_a_card_moved_off_status_mid_pass_is_left_alone(cards):
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram()

    async def render_then_tap(theme):
        # The user taps a window view on chat 2's card while chat 1 renders.
        cards.release(2, 20)
        return await FakeTelegram.render(tg, theme)

    r = LiveCardRefresher(cards, lambda ids: {i: "light" for i in ids},
                          render_then_tap, tg.edit, pause=0)
    asyncio.run(r.refresh_once())

    assert [c for c, *_ in tg.edits] == [1]


def test_run_keeps_going_after_a_failed_pass(cards):
    passes = []

    class Flaky(LiveCardRefresher):
        async def refresh_once(self):
            passes.append(1)
            if len(passes) == 1:
                raise RuntimeError("database away")
            if len(passes) == 3:
                raise asyncio.CancelledError
            return 0

    tg = FakeTelegram()
    r = Flaky(cards, lambda ids: {}, tg.render, tg.edit, pause=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(r.run(0))
    assert len(passes) == 3
