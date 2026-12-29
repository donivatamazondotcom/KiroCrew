"""A new conversation on a Bot's pinned thread takes the live memory provider.

The memory choice is frozen per session key (``memory_provider_snapshot``), and a
Bot's pinned thread keeps one key forever, so without a refreeze a Bot never leaves
the provider it first used. ``resolver.refreeze_snapshot`` runs wherever such a
thread starts a new conversation:

- ``_consume_pending_reset``, when a discard lands on a member DM slot (Fresh start,
  a typed ``/clear`` Crew answers itself, ``reset_conversation``, wake resets), at
  once or later through the retry or the end of a turn;
- kiro-cli's native ``/clear`` (``EVENT_CLEAR_STATUS``), which never reaches the
  consumer;
- ``POST /api/chat/slots/{slot}/reset-conversation`` with ``replay: false``.

A discard that is refused or given up, a replaying discard, and any ordinary chat
keep the frozen choice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from chat_runner_coverage_helpers import _slot, _state
from chat_test_helpers import _make_state
from memory_provider_helpers import FIXTURE_ID, fixture_provider, set_provider

from kiro_crew import members
from kiro_crew.dashboard import chat_runner
from kiro_crew.dashboard.chat_turn import session_reset
from kiro_crew.dashboard.chat_utils import effective_session_key
from kiro_crew.dashboard.handlers import members as m
from kiro_crew.eventlog.service import set_service
from kiro_crew.history import ConversationLog
from kiro_crew.members import DM_SLOT_MODE, member_slot_key, write_dm_binding
from kiro_crew.memory_provider import chokepoints, resolver

pytestmark = pytest.mark.xdist_group("memory_provider")

SLUG = "code-reviewer"


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    with fixture_provider(monkeypatch, tmp_path / "provider.json") as served:
        yield served


@pytest.fixture(autouse=True)
def _fresh_eventlog(tmp_path, _floor_monkeypatch):
    _floor_monkeypatch.setattr(members, "data_home", lambda: tmp_path)
    set_service(None)
    yield
    set_service(None)


def _pre_switch(key: str) -> None:
    """A record that froze to builtin before the owner switched to the provider."""
    ConversationLog().update_metadata(key, {"workspace": "default"})
    set_provider("replace", FIXTURE_ID, switched_at=4_000_000_000.0)
    assert resolver.route_for("default", session_key=key).is_builtin


def _frozen_mode(key: str) -> str:
    return ConversationLog().get_metadata(key)[resolver.SNAPSHOT_FIELD]["mode"]


def _members_app(state) -> web.Application:
    @web.middleware
    async def _owner(request: web.Request, handler):
        # The owner's dashboard, as test_member_fresh_start.py's middleware has it.
        request["app"] = ""
        request["user"] = "local-app"
        return await handler(request)

    app = web.Application(middlewares=[_owner])
    app["state"] = state
    app.router.add_post("/api/members/{slug}/fresh-start", m.api_member_fresh_start)
    return app


def _bot_slot(state):
    key = member_slot_key(SLUG)
    write_dm_binding(SLUG, member=SLUG, slot_key=key)
    return state.get_or_create_slot(key, agent=SLUG, mode=DM_SLOT_MODE)


async def _press(state):
    async with TestClient(TestServer(_members_app(state))) as client:
        resp = await client.post(f"/api/members/{SLUG}/fresh-start")
        return resp.status, await resp.json()


# ── Fresh start, end to end through the real resolver ──


class TestFreshStart:
    @pytest.mark.asyncio
    async def test_the_next_conversation_reads_the_provider(self, tmp_path, fixture):
        state = _make_state(tmp_path)
        slot = _bot_slot(state)
        key = effective_session_key(slot)
        _pre_switch(key)
        state.sessions.discard_conversation = AsyncMock(return_value=True)

        status, body = await _press(state)

        assert status == 200 and body["outcome"] == "cleared"
        assert body["memory_refreeze"] == "live"
        assert _frozen_mode(key) == "replace"
        # The session-start build reads its memory through this route.
        assert chokepoints.session_route("default", key).replaces

    @pytest.mark.asyncio
    async def test_a_queued_clear_refreezes_when_the_retry_lands_it(self, tmp_path, fixture):
        state = _make_state(tmp_path)
        slot = _bot_slot(state)
        key = effective_session_key(slot)
        _pre_switch(key)
        state.sessions.discard_conversation = AsyncMock(return_value=False)

        with patch.object(session_reset, "_arm_pending_reset_retry", MagicMock()):
            status, body = await _press(state)

        assert body["outcome"] == "queued" and body["memory_refreeze"] == "armed"
        assert _frozen_mode(key) == "builtin"
        # The discard lands later: the retry and the end of a turn both call the consumer.
        state.sessions.discard_conversation = AsyncMock(return_value=True)
        assert await chat_runner._consume_pending_reset(
            state, slot, allow_discard=True, own_turn=True
        )
        assert _frozen_mode(key) == "replace"
        assert chokepoints.session_route("default", key).replaces

    @pytest.mark.asyncio
    async def test_a_bot_thread_with_no_record_reports_not_live(self, tmp_path, fixture):
        state = _make_state(tmp_path)
        slot = _bot_slot(state)
        key = effective_session_key(slot)
        set_provider("replace", FIXTURE_ID, switched_at=1.0)
        state.sessions.discard_conversation = AsyncMock(return_value=True)

        def _absent(self, k):
            return ({}, True) if k == key else real(self, k)

        real = ConversationLog.get_metadata_status
        with patch.object(ConversationLog, "get_metadata_status", _absent):
            status, body = await _press(state)

        assert status == 200 and body["memory_refreeze"] == "not_live"

    @pytest.mark.asyncio
    async def test_a_default_install_reports_off(self, tmp_path):
        state = _make_state(tmp_path)
        _bot_slot(state)
        state.sessions.discard_conversation = AsyncMock(return_value=True)
        status, body = await _press(state)
        assert status == 200 and body["memory_refreeze"] == "off"


# ── the consumer ──


def _armed(slot, key: str) -> None:
    slot._pending_discard_conversation_key = key


class TestConsumer:
    @pytest.mark.asyncio
    async def test_a_landed_discard_on_a_bot_slot_refreezes_before_the_key_clears(self, tmp_path):
        state, slot = _state(tmp_path), _slot("member-x")
        slot.mode = DM_SLOT_MODE
        key = effective_session_key(slot)
        _armed(slot, key)
        seen: list[tuple[str, object]] = []

        def _refreeze(k):
            # The queue hold the key drives is still up during the hop.
            seen.append((k, slot._pending_discard_conversation_key))
            return True

        with patch.object(resolver, "refreeze_snapshot", _refreeze):
            assert await chat_runner._consume_pending_reset(state, slot, allow_discard=True)
        assert seen == [(key, key)]
        assert slot._pending_discard_conversation_key is None

    @pytest.mark.asyncio
    async def test_an_ordinary_chat_is_not_refrozen(self, tmp_path):
        state, slot = _state(tmp_path), _slot("chat-plain")
        _armed(slot, effective_session_key(slot))
        refreeze = MagicMock(return_value=True)
        with patch.object(resolver, "refreeze_snapshot", refreeze):
            assert await chat_runner._consume_pending_reset(state, slot, allow_discard=True)
        refreeze.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_refused_discard_refreezes_nothing(self, tmp_path):
        state, slot = _state(tmp_path), _slot("member-busy")
        slot.mode = DM_SLOT_MODE
        _armed(slot, effective_session_key(slot))
        state.sessions.discard_conversation = AsyncMock(return_value=False)
        refreeze = MagicMock(return_value=True)
        with (
            patch.object(resolver, "refreeze_snapshot", refreeze),
            patch.object(chat_runner, "_arm_pending_reset_retry", MagicMock()),
        ):
            await chat_runner._consume_pending_reset(state, slot, allow_discard=True)
        refreeze.assert_not_called()
        assert slot._pending_discard_conversation_key

    @pytest.mark.asyncio
    async def test_a_refreeze_fault_never_rearms_a_landed_discard(self, tmp_path, caplog):
        state, slot = _state(tmp_path), _slot("member-fault")
        slot.mode = DM_SLOT_MODE
        _armed(slot, effective_session_key(slot))

        def _boom(_k):
            raise RuntimeError("provider app gone")

        retry = MagicMock()
        with (
            patch.object(resolver, "refreeze_snapshot", _boom),
            patch.object(chat_runner, "_arm_pending_reset_retry", retry),
            patch.object(session_reset, "_arm_pending_reset_retry", retry),
            caplog.at_level(logging.WARNING),
        ):
            assert await chat_runner._consume_pending_reset(state, slot, allow_discard=True)
        retry.assert_not_called()
        assert slot._pending_discard_conversation_key is None
        assert any("refreeze" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_a_given_up_hold_refreezes_nothing(self, tmp_path):
        """The retry's give-up clears the key without landing the discard (it calls no
        consumer); a consume after it has nothing armed, so nothing is refrozen."""
        state, slot = _state(tmp_path), _slot("member-hold")
        slot.mode = DM_SLOT_MODE
        _armed(slot, effective_session_key(slot))
        # What ``_give_up_the_hold`` does to the slot (session_reset.py).
        slot._pending_discard_conversation_key = None
        slot._pending_discard_from_wake = False
        slot._pending_discard_drops_plan = False
        refreeze = MagicMock(return_value=True)
        with patch.object(resolver, "refreeze_snapshot", refreeze):
            await chat_runner._consume_pending_reset(state, slot, allow_discard=True)
        refreeze.assert_not_called()
        state.sessions.discard_conversation.assert_not_awaited()


class TestConsumerCancel:
    @pytest.mark.asyncio
    async def test_a_cancel_in_the_refreeze_hop_leaves_no_discard_armed(self, tmp_path):
        """The discard already landed, so a cancel during the hop must not leave its
        key armed: that would hold the queue and drop a second conversation later."""
        import threading

        state, slot = _state(tmp_path), _slot("member-cancel")
        slot.mode = DM_SLOT_MODE
        _armed(slot, effective_session_key(slot))
        entered, release = threading.Event(), threading.Event()

        def _blocking(_k):
            entered.set()
            release.wait(5)
            return True

        with patch.object(resolver, "refreeze_snapshot", _blocking):
            task = asyncio.ensure_future(
                chat_runner._consume_pending_reset(state, slot, allow_discard=True)
            )
            await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release.set()
        assert slot._pending_discard_conversation_key is None


# ── the typed /clear Crew answers itself ──


class TestLocalClear:
    @pytest.mark.asyncio
    async def test_typed_clear_on_a_local_clear_backend_refreezes_a_bot_thread(self, tmp_path):
        from kiro_crew.dashboard.chat_runner import _answer_slash_without_channel

        state, slot = _state(tmp_path), _slot("member-typed")
        slot.mode = DM_SLOT_MODE
        key = effective_session_key(slot)
        order: list[str] = []
        with (
            patch.object(resolver, "refreeze_snapshot", lambda k: order.append(f"refreeze:{k}")),
            patch(
                "kiro_crew.dashboard.chat_runner.schedule_eager_spawn",
                lambda *_a, **_k: order.append("spawn"),
            ),
        ):
            outcome = await _answer_slash_without_channel(state, slot, key, "/clear")
        assert outcome == "discarded"
        # The new conversation's first prompt build comes after the refreeze.
        assert order == [f"refreeze:{key}", "spawn"]

    @pytest.mark.asyncio
    async def test_typed_clear_in_an_ordinary_chat_keeps_its_choice(self, tmp_path):
        from kiro_crew.dashboard.chat_runner import _answer_slash_without_channel

        state, slot = _state(tmp_path), _slot("chat-typed")
        refreeze = MagicMock()
        with (
            patch.object(resolver, "refreeze_snapshot", refreeze),
            patch(
                "kiro_crew.dashboard.chat_runner.schedule_eager_spawn",
                MagicMock(),
            ),
        ):
            await _answer_slash_without_channel(state, slot, effective_session_key(slot), "/clear")
        refreeze.assert_not_called()


# ── kiro-cli's native /clear ──


class TestNativeClear:
    """The stream loop's clear branch. A member slot needs a dispatchable Bot to run a
    turn at all, so these patch the runner's ``_is_member_dm`` answer; the consumer
    tests above cover the real check."""

    @staticmethod
    async def _run(member: bool, refreeze, *, cancel_keep: bool = False, clear: bool = True):
        from turn_harness import TurnScript, run_turn

        from kiro_crew.acp.types import (
            EVENT_CLEAR_STATUS,
            EVENT_COMPLETE,
            STOP_REASON_END_TURN,
            AcpEvent,
        )

        # The agent cleared on its own (kiro-cli's native /clear): the stream carries
        # the clear event and no local discard runs. Goose empties its conversation
        # inside its prompt handler and sends no such event.
        events = [AcpEvent(kind=EVENT_CLEAR_STATUS)] if clear else []
        events.append(AcpEvent(kind=EVENT_COMPLETE, stop_reason=STOP_REASON_END_TURN))

        async def _cancelled(_turn):
            raise asyncio.CancelledError

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(resolver, "refreeze_snapshot", refreeze))
            stack.enter_context(patch.object(chat_runner, "_is_member_dm", lambda _s: member))
            if cancel_keep:
                stack.enter_context(patch.object(chat_runner, "_keep_cleared_turns", _cancelled))
            try:
                return await run_turn(TurnScript(events=events))
            except asyncio.CancelledError:
                return None

    @pytest.mark.asyncio
    async def test_a_native_clear_on_a_bot_thread_refreezes_it(self):
        calls: list[str] = []
        record = await self._run(True, lambda k: calls.append(k) or True)
        assert calls == ["dashboard:chat-1"]
        assert any("Conversation cleared" in str(r.get("content")) for r in record.window)

    @pytest.mark.asyncio
    async def test_a_stop_during_the_transcript_save_still_refroze(self):
        calls: list[str] = []
        await self._run(True, lambda k: calls.append(k) or True, cancel_keep=True)
        assert calls == ["dashboard:chat-1"]

    @pytest.mark.asyncio
    async def test_a_native_clear_in_an_ordinary_chat_does_not(self):
        refreeze = MagicMock()
        await self._run(False, refreeze)
        refreeze.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_goose_clear_with_no_clear_event_changes_nothing(self):
        refreeze = MagicMock()
        await self._run(True, refreeze, clear=False)
        refreeze.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_fault_in_the_native_hook_lets_the_turn_go_on(self, caplog):
        def _boom(_k):
            raise RuntimeError("disk")

        with caplog.at_level(logging.WARNING):
            record = await self._run(True, _boom)
        assert record is not None and record.stop_reason == "end_turn"
        assert any("refreeze" in r.getMessage() for r in caplog.records)


# ── POST /api/chat/slots/{slot}/reset-conversation ──


class TestResetConversationRoute:
    @staticmethod
    async def _post(slot, replay: bool, to_thread_calls: list):
        from kiro_crew.dashboard.chat_handlers import api_chat_slot_reset_conversation
        from kiro_crew.dashboard.state import DashboardState

        state = MagicMock(spec=DashboardState)
        state._slots = {slot.key: slot}
        state.sessions = MagicMock()
        state.sessions.discard_conversation = AsyncMock(return_value=True)
        state.sessions.get_provider = MagicMock(return_value=None)
        state.subagents = None
        app = web.Application()
        app["state"] = state

        @web.middleware
        async def _no_app(request, handler):
            request["app"] = ""
            return await handler(request)

        app.middlewares.append(_no_app)
        app.router.add_post(
            "/api/chat/slots/{slot}/reset-conversation", api_chat_slot_reset_conversation
        )
        real = asyncio.to_thread

        async def _spy(fn, *args, **kwargs):
            to_thread_calls.append((fn, args))
            return await real(fn, *args, **kwargs)

        with patch.object(asyncio, "to_thread", _spy):
            async with TestClient(TestServer(app)) as client:
                resp = await client.post(
                    f"/api/chat/slots/{slot.key}/reset-conversation", json={"replay": replay}
                )
                return resp.status

    @pytest.mark.asyncio
    async def test_without_replay_a_bot_slot_is_refrozen_off_the_loop(self):
        from kiro_crew.dashboard.state import _ChatSlot

        slot = _ChatSlot("member-api")
        slot.mode = DM_SLOT_MODE
        calls: list = []
        refreeze = MagicMock(return_value=True)
        with patch.object(resolver, "refreeze_snapshot", refreeze):
            assert await self._post(slot, False, calls) == 200
        key = effective_session_key(slot)
        assert (refreeze, (key,)) in calls
        refreeze.assert_called_once_with(key)

    @pytest.mark.asyncio
    async def test_with_replay_nothing_is_refrozen(self):
        from kiro_crew.dashboard.state import _ChatSlot

        slot = _ChatSlot("member-api2")
        slot.mode = DM_SLOT_MODE
        refreeze = MagicMock()
        with patch.object(resolver, "refreeze_snapshot", refreeze):
            assert await self._post(slot, True, []) == 200
        refreeze.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_non_member_slot_is_not_refrozen(self):
        from kiro_crew.dashboard.state import _ChatSlot

        slot = _ChatSlot("chat-api")
        refreeze = MagicMock()
        with patch.object(resolver, "refreeze_snapshot", refreeze):
            assert await self._post(slot, False, []) == 200
        refreeze.assert_not_called()
