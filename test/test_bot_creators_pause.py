"""A Bot stops, pauses and resumes a Bot it created (kirodotdev/KiroCrew#62383).

Stop is ``session_stop`` on the child's thread, never a hard kill. Pause and resume
are the Bot Profile card's own pause, reached by ``kirocrew agent pause`` and
``resume`` through ``/api/internal/bot-creators``. The pause record says who paused
it (``paused_by``), and a creator resumes only its own pause, as an agent.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import test_crew_pause
from bot_creators_helpers import (  # noqa: F401 -- the autouse fixture registers by import
    CHILD,
    CREATOR,
    _bot_creator_state_fixture,
    bot_thread,
    key_of,
    record,
    write_config,
)
from chat_test_helpers import _make_state
from crew_pause_store import forget_and_reload, isolate_pause_store
from test_bot_creators_create import _event_log  # noqa: F401 -- autouse fixture
from test_bot_creators_create import _Gateway
from test_crew_pause import _fake_slot, _req, _row, _state

from kiro_crew import bot_pause, crew_mode, crew_pause
from kiro_crew.dashboard import bot_creators
from kiro_crew.dashboard import session_control as sc
from kiro_crew.dashboard.slot_queue_repository import RESTORED_QUEUE_KEY

routes = test_crew_pause.routes

BOT = "member-ada"
BY = "cos-bot"


@pytest.fixture(autouse=True)
def _pause_store(tmp_path, _floor_monkeypatch):
    path = isolate_pause_store(_floor_monkeypatch, tmp_path / "work-ledger" / "crew-pause.json")
    _floor_monkeypatch.setattr(crew_mode, "_known_roots", set())
    _floor_monkeypatch.setattr(crew_mode, "_known_mate_roots", set())
    _floor_monkeypatch.setattr(crew_mode, "persisted_parents", lambda: {})
    return path


def _tree() -> list[dict[str, Any]]:
    return [
        _row(BOT, mode="member", agent="ada", running=True),
        _row("w1", created_by=BOT, running=True),
        _row("w2", created_by="w1", running=True),
    ]


def _slots(rows) -> dict[str, Any]:
    slots = {r["key"]: _fake_slot(r["key"]) for r in rows}
    bot = slots[BOT]
    bot.mode, bot.agent, bot.executor, bot._created_by = "member", "ada", "", ""
    return slots


# ── Reach ────────────────────────────────────────────────────────────────────


async def _pair(tmp_path):
    write_config()
    state = _make_state(tmp_path)
    creator, child = bot_thread(state, CREATOR), bot_thread(state, CHILD)
    record(CHILD, CREATOR)
    await bot_creators.refresh(force=True)
    return state, creator, child


@pytest.mark.asyncio
async def test_the_creator_reaches_stop_pause_and_resume_and_the_child_does_not(tmp_path):
    state, creator, child = await _pair(tmp_path)
    for verb in ("stop", "pause", "resume"):
        assert bot_creators.reaches(creator, child, verb)
        assert not bot_creators.reaches(child, creator, verb)
        assert bot_creators.refusal(child, creator, verb) == bot_creators.NOT_CREATOR


@pytest.mark.asyncio
async def test_a_creator_stop_never_escalates_and_the_owner_still_does(tmp_path, monkeypatch):
    from kiro_crew.dashboard import chat_handlers

    state, creator, child = await _pair(tmp_path)
    seen: list[Any] = []

    async def _stop(_state, slot, **kw):
        seen.append((slot.key, kw.get("escalate")))
        return {"ok": True}

    monkeypatch.setattr(chat_handlers, "stop_slot_turn", _stop)
    from kiro_crew.dashboard import stop_retry

    monkeypatch.setattr(stop_retry, "WINDOW_SECS", 0.0)
    await sc.stop_target(state, caller_session_key=key_of(creator), target=child.key)
    await sc.stop_target(state, caller_session_key=key_of(creator), target=child.key)
    assert seen == [(child.key, False), (child.key, False)]
    # The person's own chat still escalates a stop of the same Bot.
    owner = state.get_or_create_slot("chat-owner")
    owner.workspace = "default"
    seen.clear()
    await sc.stop_target(state, caller_session_key=key_of(owner), target=child.key)
    assert seen == [(child.key, True)]
    # The child on its creator, and a Bot with no record, are refused.
    stray = bot_thread(state, "stray-bot")
    for caller, target in ((child, creator), (stray, child)):
        with pytest.raises(sc.SessionControlError) as exc:
            await sc.stop_target(state, caller_session_key=key_of(caller), target=target.key)
        assert exc.value.code == "not_creator"


# ── The pause record says who paused it ──────────────────────────────────────


def test_paused_by_is_kept_by_whoever_paused_first_unless_the_owner_pauses():
    crew_pause.pause(BOT, ["w1"], ["w1"], by=BY)
    assert crew_pause.record(BOT)["paused_by"] == BY
    # The internal re-records of one pause pass no ``by`` and keep it.
    crew_pause.pause(BOT, ["w2"], ["w2"])
    crew_pause.settle_stopped(BOT, ["w1", "w2"], ["w2"])
    assert crew_pause.record(BOT)["paused_by"] == BY
    # The owner's card pause makes it his.
    crew_pause.pause(BOT, [], [], by="")
    assert crew_pause.record(BOT)["paused_by"] == ""
    # A creator's pause over the owner's leaves it his.
    crew_pause.pause(BOT, [], [], by=BY)
    assert crew_pause.record(BOT)["paused_by"] == ""


def test_paused_by_survives_a_restart_and_an_old_file_loads_as_the_owners(_pause_store):
    crew_pause.pause(BOT, [], [BOT], by=BY)
    forget_and_reload()
    assert crew_pause.record(BOT)["paused_by"] == BY
    data = json.loads(_pause_store.read_text())
    data["paused"][BOT].pop("paused_by")
    _pause_store.write_text(json.dumps(data))
    forget_and_reload()
    assert crew_pause.record(BOT)["paused_by"] == ""


def test_release_and_a_rebind_keep_paused_by():
    crew_pause.pause(BOT, ["w1", "w2"], ["w1"], by=BY)
    crew_pause.release("w2")
    assert crew_pause.record(BOT)["paused_by"] == BY
    assert crew_pause.rename_root(BOT, "member-ada-2")
    assert crew_pause.record("member-ada-2")["paused_by"] == BY


def test_a_resume_that_holds_a_turn_again_keeps_paused_by():
    crew_pause.pause(BOT, ["w1"], ["w1"], by=BY)
    rec = crew_pause.resume(BOT)
    crew_pause.forget_resuming(rec["stopped"], root=BOT, pending=["w1"], paused_by=rec["paused_by"])
    assert crew_pause.record(BOT)["paused_by"] == BY


# ── The creator's pause and resume ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_creator_pause_records_its_name_and_posts_a_visible_notice(routes, monkeypatch):
    from kiro_crew.dashboard import state as dash_state
    from kiro_crew.dashboard.handlers import crew_pause as handler

    texts: list[str] = []
    monkeypatch.setattr(
        dash_state,
        "append_and_surface",
        lambda _st, _slot, _role, text, _cls, *, meta: (
            texts.append(text),
            routes.calls["notice"].append(meta),
        ),
    )
    audits: list[str] = []
    monkeypatch.setattr(
        handler, "_audit", lambda root, action, detail, caller="": audits.append(caller)
    )
    rows = _tree()
    resp = await handler.pause_root(_state(rows, _slots(rows)), BOT, by=BY)
    assert resp.status == 200, resp.text
    assert crew_pause.record(BOT)["paused_by"] == BY
    assert routes.calls["notice"] == [
        {"kind": "bot_paused_by_bot_notice", "stopped": 2, "bot": True, "by": BY}
    ]
    assert texts == ["Bot cos-bot paused this bot. 2 workers stopped. Resume from its profile."]
    assert audits == [f"bot:{BY}"]
    assert handler.pause_view(BOT)["paused_by"] == BY


@pytest.mark.asyncio
async def test_the_card_pause_still_posts_its_card(routes):
    rows = _tree()
    resp = await routes.handler.api_crew_pause(_req(_state(rows, _slots(rows)), BOT))
    assert resp.status == 200
    assert routes.calls["notice"] == [{"kind": "crew_paused_notice", "stopped": 2, "bot": True}]
    assert crew_pause.record(BOT)["paused_by"] == ""


@pytest.mark.asyncio
async def test_a_creator_resumes_only_its_own_pause(routes):
    rows = _tree()
    crew_pause.pause(BOT, ["w1"], ["w1"], by="")
    resp = await routes.handler.resume_root(_state(rows, _slots(rows)), BOT, by=BY)
    assert resp.status == 409 and json.loads(resp.text)["code"] == "not_pauser"
    assert crew_pause.record(BOT) is not None
    crew_pause.pause(BOT, [], [], by="")
    crew_pause.resume(BOT)
    crew_pause.pause(BOT, ["w1"], ["w1"], by="research-bot")
    resp = await routes.handler.resume_root(_state(rows, _slots(rows)), BOT, by=BY)
    assert resp.status == 409 and json.loads(resp.text)["code"] == "not_pauser"


@pytest.mark.asyncio
async def test_a_creator_resume_continues_as_an_agent(routes, monkeypatch):
    from kiro_crew.dashboard import chat_handlers

    kws: list[dict] = []

    async def _continue(_state, slot, **kw):
        kws.append({"key": slot.key, **kw})
        return "resumed"

    monkeypatch.setattr(chat_handlers, "continue_slot_turn", _continue)
    rows = _tree()
    crew_pause.pause(BOT, ["w1"], [BOT, "w1"], by=BY)
    check = []
    resp = await routes.handler.resume_root(
        _state(rows, _slots(rows)), BOT, by=BY, before_dispatch=lambda: check.append(1)
    )
    assert resp.status == 200, resp.text
    assert sorted(k["key"] for k in kws) == [BOT, "w1"]
    for kw in kws:
        assert kw["directive_user_origin"] is False
        assert kw["directive_owner_origin"] is False
        assert kw["allow_restored_queue"] is False
        assert kw["via"] == "bot_creator"
        assert kw["before_dispatch"] is not None
    assert crew_pause.record(BOT) is None


@pytest.mark.asyncio
async def test_a_creator_resume_leaves_a_restored_queue_for_the_owner(routes):
    rows = _tree()
    slots = _slots(rows)
    slots["w1"].queue_depth = 1
    slots["w1"]._queue = [{"id": "r1", RESTORED_QUEUE_KEY: True}]
    slots[BOT].queue_depth = 1
    slots[BOT]._queue = [{"id": "r0", RESTORED_QUEUE_KEY: True}]
    crew_pause.pause(BOT, ["w1"], [BOT, "w1"], by=BY)
    resp = await routes.handler.resume_root(_state(rows, slots), BOT, by=BY)
    body = json.loads(resp.text)
    assert body["paused"] is True
    assert sorted(body["held_for_maintainer"]) == [BOT, "w1"]
    assert body["failed"] == []
    assert routes.calls["continue"] == [] and routes.calls["drain"] == []
    rec = crew_pause.record(BOT)
    assert BOT in rec["stopped"] and "w1" in rec["stopped"] and rec["paused_by"] == BY
    # The owner's card Resume sends the restored cards.
    resp = await routes.handler.api_crew_resume(_req(_state(rows, slots), BOT))
    assert resp.status == 200, resp.text
    assert sorted(routes.calls["drain"]) == [BOT, "w1"]


# ── Refusal texts ────────────────────────────────────────────────────────────


def test_the_refusal_texts_name_the_pausing_bot():
    slot = _fake_slot(BOT)
    slot.mode, slot.agent, slot.executor, slot._created_by = "member", "ada", "", ""
    crew_pause.pause(BOT, ["w1"], [], by=BY)
    assert bot_pause.paused_text(slot, "create") == (
        "Bot cos-bot paused this bot; nothing new starts until it or the maintainer resumes it"
    )
    assert bot_pause.paused_text(slot, "send") == (
        "This bot is paused by Bot cos-bot. Resume it from its profile."
    )
    worker = _fake_slot("w1")
    worker.mode, worker.agent, worker.executor, worker._created_by = "", "x", "", BOT
    assert "Bot cos-bot" in bot_pause.paused_text(worker, "turn")
    crew_pause.pause(BOT, [], [], by="")
    assert bot_pause.paused_text(slot, "send") == "This bot is paused. Resume it from its profile."


# ── The routes and the CLI ───────────────────────────────────────────────────


@pytest.fixture
def _stops(monkeypatch):
    from kiro_crew.dashboard import chat_handlers

    async def _stop(_state, _slot, **_kw):
        return {"ok": True}

    monkeypatch.setattr(chat_handlers, "stop_slot_turn", _stop)


async def _gateway_pair(tmp_path):
    write_config()
    state = _make_state(tmp_path)
    creator, child = bot_thread(state, CREATOR), bot_thread(state, CHILD)
    record(CHILD, CREATOR)
    return state, creator, child


@pytest.mark.asyncio
async def test_the_cli_pauses_and_resumes_a_child_after_a_fresh_gateway(
    tmp_path, monkeypatch, capsys, _stops
):
    state, creator, child = await _gateway_pair(tmp_path)
    bot_creators.reset_for_tests()  # a fresh gateway: nothing refreshed the snapshot
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("pause", CHILD) == 0, capsys.readouterr()
        assert crew_pause.record(child.key)["paused_by"] == CREATOR
        out = capsys.readouterr().out
        assert child.key not in out and "Paused" in out
        assert await gateway.cli("resume", CHILD) == 0, capsys.readouterr()
        assert crew_pause.record(child.key) is None


@pytest.mark.asyncio
async def test_the_routes_refuse_everyone_but_the_creator(tmp_path, monkeypatch, capsys, _stops):
    state, creator, child = await _gateway_pair(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(child)
        assert await gateway.cli("pause", CREATOR) == 1
        assert "(not_creator)" in capsys.readouterr().err
        assert crew_pause.record(creator.key) is None
        plain = state.get_or_create_slot("chat-plain")
        gateway.call_as(plain)
        assert await gateway.cli("pause", CHILD) == 1
        assert "(not_creator)" in capsys.readouterr().err
        gateway.call_as(creator)
        assert await gateway.cli("pause", CREATOR) == 1
        assert "(not_creator)" in capsys.readouterr().err
        gateway.attested = False
        assert await gateway.cli("pause", CHILD) == 1
        assert "(caller_unattested)" in capsys.readouterr().err
        gateway.attested = True
        gateway.call_as(None)
        before = list(gateway.calls)
        assert await gateway.cli("pause", CHILD) == 1
        assert gateway.calls == before
        assert crew_pause.record(child.key) is None


@pytest.mark.asyncio
async def test_a_creator_resume_of_the_owners_pause_is_not_pauser(
    tmp_path, monkeypatch, capsys, _stops
):
    state, creator, child = await _gateway_pair(tmp_path)
    crew_pause.pause(child.key, [], [], by="")
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("resume", CHILD) == 1
        assert "maintainer paused" in capsys.readouterr().err
        assert crew_pause.record(child.key) is not None


@pytest.mark.asyncio
async def test_a_child_off_the_allowlist_or_with_no_thread_is_refused(
    tmp_path, monkeypatch, capsys, _stops
):
    state, creator, child = await _gateway_pair(tmp_path)
    write_config(child_agent="other-agent")
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("pause", CHILD) == 1
        assert "child_bot_agents" in capsys.readouterr().err
        write_config()
        del state._slots[child.key]
        assert await gateway.cli("pause", CHILD) == 1
        assert "(target_not_found)" in capsys.readouterr().err


def test_a_timeout_says_the_outcome_is_unknown(monkeypatch, capsys):
    from kiro_crew import cli_agent_bot

    monkeypatch.setattr(cli_agent_bot, "_session_key", lambda: "k")
    seen = {}

    def _call(verb, body, session_key, timeout=30):
        seen["timeout"] = timeout
        return {"error": "timed out", "transport_error": True}

    monkeypatch.setattr(cli_agent_bot, "_call", _call)
    with pytest.raises(SystemExit):
        cli_agent_bot.pause_child(CHILD)
    assert seen["timeout"] == 120
    assert "outcome unknown" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_a_continuation_refused_at_dispatch_is_held_again_and_counted(routes, monkeypatch):
    from kiro_crew.dashboard import chat_handlers

    async def _continue(_state, slot, **kw):
        kw["before_dispatch"]()
        return "resumed"

    def _refuse():
        raise chat_handlers.SlotContinueRefusal("gone", "not_creator", status=403)

    monkeypatch.setattr(chat_handlers, "continue_slot_turn", _continue)
    rows = _tree()
    crew_pause.pause(BOT, ["w1"], ["w1"], by=BY)
    resp = await routes.handler.resume_root(
        _state(rows, _slots(rows)), BOT, by=BY, before_dispatch=_refuse
    )
    body = json.loads(resp.text)
    assert body["failed"] == ["w1"] and body["paused"] is True
    assert crew_pause.record(BOT)["paused_by"] == BY and "w1" in crew_pause.record(BOT)["stopped"]


@pytest.mark.asyncio
async def test_a_creator_remade_during_the_settle_wait_continues_nothing(
    tmp_path, monkeypatch, capsys, _stops
):
    """The creator is re-made while its Resume waits; nothing refreshes the snapshot
    for it, so only the hand-back's own refresh lets the dispatch re-check see it."""
    from dataclasses import replace

    from kiro_crew.dashboard import chat_handlers
    from kiro_crew.dashboard import state as dash_state

    state, creator, child = await _gateway_pair(tmp_path)
    crew_pause.pause(child.key, [], [child.key], by=CREATOR)
    dispatched: list[str] = []

    async def _continue(_state, slot, **kw):
        kw["before_dispatch"]()
        dispatched.append(slot.key)
        return "resumed"

    async def _load_window_then_remake(_slot):
        # No refresh here: the file changes under a snapshot the route already read.
        entry = bot_creators.load_records()[CHILD]
        bot_creators.write_entry(replace(entry, creator_memory_store="s-remade-creator"))

    monkeypatch.setattr(chat_handlers, "continue_slot_turn", _continue)
    monkeypatch.setattr(dash_state, "load_window_off_loop", _load_window_then_remake)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("resume", CHILD) == 0
    assert dispatched == []
    out = capsys.readouterr().out
    assert "Still paused" in out and "held for the maintainer: 0" in out
    rec = crew_pause.record(child.key)
    assert rec["paused_by"] == CREATOR and child.key in rec["stopped"]


@pytest.mark.asyncio
async def test_a_remade_creator_is_not_creator_and_an_unpaused_child_not_paused(
    tmp_path, monkeypatch, capsys, _stops
):
    state, creator, child = await _gateway_pair(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("resume", CHILD) == 1
        assert "(not_paused)" in capsys.readouterr().err
        crew_pause.pause(child.key, [], [], by=CREATOR)
        write_config(creator_store="s-remade")
        assert await gateway.cli("resume", CHILD) == 1
        assert "(not_creator)" in capsys.readouterr().err
        assert crew_pause.record(child.key)["paused_by"] == CREATOR


@pytest.mark.asyncio
async def test_a_creator_pause_over_the_maintainers_says_so_and_posts_no_row(
    tmp_path, monkeypatch, capsys, _stops
):
    from kiro_crew.dashboard import state as dash_state

    rows: list = []
    monkeypatch.setattr(dash_state, "append_and_surface", lambda *a, **kw: rows.append(kw))
    state, creator, child = await _gateway_pair(tmp_path)
    crew_pause.pause(child.key, [], [], by="")
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("pause", CHILD) == 0
    assert "Already paused by the maintainer" in capsys.readouterr().out
    assert rows == []
    assert crew_pause.record(child.key)["paused_by"] == ""
