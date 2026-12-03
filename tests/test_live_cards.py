"""The live card: which message each chat keeps current, and the refresh pass
that edits it. The pass is driven with fakes for render and edit - no aiogram,
no Telegram - so what matters is visible: what gets edited, how often a card
is drawn, and what happens when a card has gone.
"""
import asyncio

import pytest

from live_cards import CardGone, FloodWait, LiveCardRefresher, LiveCards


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


async def no_wait(seconds):
    return None


async def no_edit():
    return None


def refresher(cards, tg, themes=None, edit=None, sleep=no_wait):
    themes = themes if themes is not None else {}
    return LiveCardRefresher(
        cards, lambda cid: themes.get(cid, "light"),
        tg.render, edit or tg.edit, pause=0, sleep=sleep,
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

    r = LiveCardRefresher(cards, lambda cid: "light", render_then_tap, tg.edit, pause=0)
    asyncio.run(r.refresh_once())

    assert [c for c, *_ in tg.edits] == [1]


def test_a_theme_tap_during_the_pass_is_drawn_in_the_new_theme(cards):
    """The theme is read at each card, not once at the start of the pass."""
    cards.mark(1, 10)
    cards.mark(2, 20)
    themes = {}
    tg = FakeTelegram()

    async def edit_then_switch(chat_id, *args):
        # The user switches chat 2 to dark while chat 1 is being edited.
        themes[2] = "dark"
        return await tg.edit(chat_id, *args)

    asyncio.run(refresher(cards, tg, themes, edit=edit_then_switch).refresh_once())

    assert {c: theme for c, _, theme, *_ in tg.edits} == {1: "light", 2: "dark"}


# ---------- flood control ----------

def test_flood_control_is_waited_out_once_then_retried(cards):
    cards.mark(1, 10)
    tg = FakeTelegram()
    waits, floods = [], [FloodWait(3)]

    async def flooded_once(*args):
        if floods:
            raise floods.pop()
        return await tg.edit(*args)

    async def sleep(seconds):
        waits.append(seconds)

    r = refresher(cards, tg, edit=flooded_once, sleep=sleep)
    assert asyncio.run(r.refresh_once()) == 1
    assert waits == [3]
    assert cards.all() == {1: 10}


def test_a_second_flood_wait_leaves_the_card_for_the_next_pass(cards):
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram(fail={1: FloodWait(1)})

    assert asyncio.run(refresher(cards, tg).refresh_once()) == 1
    assert cards.all() == {1: 10, 2: 20}


def test_a_card_tapped_off_status_during_the_wait_is_left_alone(cards):
    cards.mark(1, 10)
    tg = FakeTelegram()
    calls = []

    async def flooded(*args):
        calls.append(args)
        raise FloodWait(1)

    async def tap_during_wait(seconds):
        # A real tap takes the lock: it times out if the wait holds it.
        await asyncio.wait_for(cards.show(1, 10, status=False, edit=no_edit), 1)

    r = refresher(cards, tg, edit=flooded, sleep=tap_during_wait)
    assert asyncio.run(r.refresh_once()) == 0
    assert len(calls) == 1


# ---------- a tap and a refresh take turns ----------

def test_a_refresh_waits_for_a_tap_to_record_what_it_showed(cards):
    """The race the lock closes: a refresh that checked the card before a
    window tap must not put Status back over the view afterwards."""
    cards.mark(1, 10)
    tg = FakeTelegram()

    async def scenario():
        tap_editing = asyncio.Event()
        finish_tap = asyncio.Event()

        async def tap_edit():
            tap_editing.set()
            await finish_tap.wait()              # the tap's edit is in flight

        tap = asyncio.create_task(cards.show(1, 10, status=False, edit=tap_edit))
        await tap_editing.wait()
        refresh = asyncio.create_task(refresher(cards, tg).refresh_once())
        await asyncio.sleep(0)
        assert not tg.edits                      # blocked behind the tap
        finish_tap.set()
        await tap
        return await refresh

    assert asyncio.run(scenario()) == 0
    assert tg.edits == []
    assert cards.all() == {}


def test_a_tap_waits_for_a_refresh_edit_in_flight(cards):
    cards.mark(1, 10)
    order = []

    async def scenario():
        editing = asyncio.Event()
        finish_edit = asyncio.Event()

        async def slow_edit(*args):
            editing.set()
            await finish_edit.wait()
            order.append("refresh")
            return "file"

        r = LiveCardRefresher(cards, lambda cid: "light", FakeTelegram().render,
                              slow_edit, pause=0)
        refresh = asyncio.create_task(r.refresh_once())
        await editing.wait()

        async def tap_edit():
            order.append("tap")

        tap = asyncio.create_task(cards.show(1, 10, status=False, edit=tap_edit))
        await asyncio.sleep(0)
        finish_edit.set()
        await asyncio.gather(refresh, tap)

    asyncio.run(scenario())
    assert order == ["refresh", "tap"]           # the window view lands last
    assert cards.all() == {}


def test_a_tap_does_not_wait_for_a_refresh_render(cards):
    """A render queues on the shared pool; only the edit holds the lock."""
    cards.mark(1, 10)
    tg = FakeTelegram()

    async def scenario():
        rendering = asyncio.Event()
        finish_render = asyncio.Event()

        async def slow_render(theme):
            rendering.set()
            await finish_render.wait()
            return f"report:{theme}"

        r = LiveCardRefresher(cards, lambda cid: "light", slow_render, tg.edit, pause=0)
        refresh = asyncio.create_task(r.refresh_once())
        await rendering.wait()
        # The tap goes through while the refresh is still rendering.
        await asyncio.wait_for(cards.show(1, 10, status=False, edit=no_edit), 1)
        finish_render.set()
        return await refresh

    assert asyncio.run(scenario()) == 0
    assert tg.edits == []


def test_a_theme_switched_during_the_render_is_rendered_and_drawn(cards):
    cards.mark(1, 10)
    themes = {1: "light"}
    tg = FakeTelegram()

    async def render_then_switch(theme):
        themes[1] = "dark"                       # tapped while the Pi draws
        return await tg.render(theme)

    r = LiveCardRefresher(cards, lambda cid: themes[cid], render_then_switch,
                          tg.edit, pause=0)
    assert asyncio.run(r.refresh_once()) == 1
    assert tg.renders == ["light", "dark"]
    assert [(c, theme) for c, _, theme, *_ in tg.edits] == [(1, "dark")]


def test_an_edit_that_hangs_is_given_up_and_the_card_kept(cards):
    """A tap waits on the refresh's edit, so the edit cannot take forever."""
    cards.mark(1, 10)
    cards.mark(2, 20)
    tg = FakeTelegram()

    async def hangs_on_chat_1(chat_id, *args):
        if chat_id == 1:
            await asyncio.Event().wait()
        return await tg.edit(chat_id, *args)

    r = LiveCardRefresher(cards, lambda cid: "light", tg.render, hangs_on_chat_1,
                          pause=0, edit_timeout=0.05)
    assert asyncio.run(r.refresh_once()) == 1
    assert cards.all() == {1: 10, 2: 20}


def test_a_tap_records_what_its_edit_put_on_the_card(cards):
    asyncio.run(cards.show(1, 10, status=True, edit=no_edit))
    assert cards.all() == {1: 10}
    asyncio.run(cards.show(1, 10, status=False, edit=no_edit))
    assert cards.all() == {}


async def failed_edit():
    raise TimeoutError("reply lost; the edit may have landed")


def test_a_failed_window_edit_still_freezes_the_card(cards):
    """The edit may have reached Telegram: a refresh must not draw over it."""
    cards.mark(1, 10)
    with pytest.raises(TimeoutError):
        asyncio.run(cards.show(1, 10, status=False, edit=failed_edit))
    assert cards.all() == {}


def test_a_failed_status_edit_does_not_make_the_card_live(cards):
    """The card most likely still shows a window view."""
    cards.mark(1, 20)
    with pytest.raises(TimeoutError):
        asyncio.run(cards.show(1, 10, status=True, edit=failed_edit))
    assert cards.all() == {1: 20}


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
    r = Flaky(cards, lambda cid: "light", tg.render, tg.edit, pause=0)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(r.run(0))
    assert len(passes) == 3
