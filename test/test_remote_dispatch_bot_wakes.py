"""A listed Bot's own check-in and worker-report wakes may use every Bot ``crew=`` verb.

Pinned here (wake-turn delta to ``test_remote_dispatch_bots``):

* a ``checkin`` or ``worker_report`` wake passes list, create, send, stop and close;
* any other wake, or a wake ``_no_person_wake`` refuses, may only read (or nothing);
* other text joining the turn (``end_goal_checkin``) ends the wake's reach;
* a ``crew=`` read narrows the wake to list, stop and close (``after_read``);
* the mark rides the turn's own dispatch, lives on the real slot, and is cleared at exit.
"""

from __future__ import annotations

import asyncio

import pytest
from dashboard_approval_helpers import _make_state as _make_turn_state
from dashboard_approval_helpers import _patch_stats, _set_stream
from session_control_helpers import (  # noqa: F401 -- the autouse fixtures register by import
    _busy,
    _enabled_fixture,
    _fresh_create_budget,
    _fresh_stop_windows,
    _key,
)
from test_deny_session_override import _complete_event, _make_slot
from test_remote_dispatch_bots import (  # noqa: F401 -- env is a fixture
    _CREATE_BODY,
    BOT,
    OTHER,
    _authorize,
    _create,
    _dispatched,
    _thread,
    _verb,
    _wake_turn,
    env,
)
from chat_test_helpers import _make_state as _make_mate_state
from test_session_control_crew import _request

from kiro_crew.dashboard import session_control_replay
from kiro_crew.dashboard.handlers import remote_dispatch_routes as crew
from kiro_crew.providers.base import EVENT_TEXT_CHUNK, LLMEvent
from kiro_crew.slack.turn_requester import end_goal_checkin, forget_turn_requester
from kiro_crew.testing.wait import finished

COUNTED = ["checkin", "worker_report"]


def _counted_wake(slot, kind):
    _wake_turn(slot)
    slot._turn_wake_kind = kind


@pytest.mark.parametrize("kind", COUNTED)
def test_a_counted_wake_may_run_every_bot_verb(env, kind):  # noqa: F811
    target = _dispatched(env)
    env.peer.reply("GET", "api/chat/slots/chat-77", 200, {"messages": []})
    _counted_wake(env.caller, kind)
    status, body = _create(env, agent="helper-code")
    assert status == 200, body
    assert _authorize(env, env.caller, "list") == (env.caller.key, "")
    for verb in ("send", "stop", "close"):
        status, body = _verb(env, verb, target)
        assert status == 200, (verb, body)


@pytest.mark.parametrize("kind", ["", "user_action", "app", "notice", crew.AFTER_READ, "bogus"])
def test_any_other_wake_may_not_create_or_send(env, kind):  # noqa: F811
    _counted_wake(env.caller, kind)
    for verb in ("create", "send"):
        body = _CREATE_BODY if verb == "create" else None
        assert _authorize(env, env.caller, verb, body) == ("", crew.OWNER_UNVERIFIABLE), verb
    assert _authorize(env, env.caller, "read") == (env.caller.key, "")


@pytest.mark.parametrize(
    "marks, code",
    [
        ({"_turn_opener_outside": True}, crew.OWNER_UNVERIFIABLE),
        ({"_turn_foreign_steered": True}, crew.OWNER_UNVERIFIABLE),
        ({"_turn_run_from_channel": True}, crew.OWNER_UNVERIFIABLE),
        ({"_turn_user_sent": True}, crew.OWNER_UNVERIFIABLE),
        # A channel mark is refused earlier, at the resolver.
        ({"_turn_channel_origin": True}, "channel_caller"),
        ({"_turn_channel_narrowed": True}, "channel_caller"),
    ],
    ids=[
        "outside_opener",
        "foreign_steer",
        "channel_run",
        "another_person",
        "channel_origin",
        "channel_narrowed",
    ],
)
def test_a_counted_wake_reached_from_outside_refuses_every_verb(env, marks, code):  # noqa: F811
    _counted_wake(env.caller, "checkin")
    for attr, value in marks.items():
        setattr(env.caller, attr, value)
    for verb in ("create", "send", "list", "read"):
        body = _CREATE_BODY if verb == "create" else None
        assert _authorize(env, env.caller, verb, body) == ("", code), verb


def test_a_counted_job_wake_a_card_started_refuses(env):  # noqa: F811
    _counted_wake(env.caller, "checkin")
    env.caller._turn_job_wake = True
    env.caller._wake_card_wrote = True
    env.caller._wake_foreign_wrote = False
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", crew.OWNER_UNVERIFIABLE)


@pytest.mark.parametrize("clear", [end_goal_checkin, forget_turn_requester])
def test_other_text_joining_the_wake_ends_its_reach(env, clear):  # noqa: F811
    _counted_wake(env.caller, "checkin")
    clear(env.caller)
    assert env.caller._turn_wake_kind == ""
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", crew.OWNER_UNVERIFIABLE)
    assert _authorize(env, env.caller, "send") == ("", crew.OWNER_UNVERIFIABLE)
    assert _authorize(env, env.caller, "read") == (env.caller.key, "")


def test_a_refusal_notice_for_the_bound_turn_ends_its_reach(env):  # noqa: F811
    from kiro_crew.slack.turn_requester import bind_turn_slot, end_bound_goal_checkin

    _counted_wake(env.caller, "worker_report")
    bind_turn_slot(env.caller)
    end_bound_goal_checkin()
    assert env.caller._turn_wake_kind == ""


@pytest.mark.parametrize("messages", [[], [{"role": "assistant", "content": "Done: built"}]])
def test_a_crew_read_on_a_counted_wake_narrows_it(env, messages):  # noqa: F811
    target = _dispatched(env)
    env.peer.reply("GET", "api/chat/slots/chat-77", 200, {"messages": messages})
    _counted_wake(env.caller, "checkin")
    env.caller._turn_goal_checkin = True
    status, body = _verb(env, "read", target)
    assert status == 200, body
    assert env.caller._turn_wake_kind == crew.AFTER_READ
    assert env.caller._turn_goal_checkin is True  # self-apply behavior is untouched
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", crew.OWNER_UNVERIFIABLE)
    assert _authorize(env, env.caller, "send") == ("", crew.OWNER_UNVERIFIABLE)
    assert _authorize(env, env.caller, "list") == (env.caller.key, "")
    for verb in ("stop", "close"):
        status, body = _verb(env, verb, target)
        assert status == 200, (verb, body)


def test_a_refused_crew_read_still_narrows_the_wake(env):  # noqa: F811
    target = _dispatched(env)
    env.peer.reply(
        "GET", "api/chat/slots/chat-77", 500, {"error": "peer-authored text", "code": "boom"}
    )
    _counted_wake(env.caller, "checkin")
    status, body = _verb(env, "read", target)
    assert status >= 400, body
    assert env.caller._turn_wake_kind == crew.AFTER_READ
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", crew.OWNER_UNVERIFIABLE)
    assert _authorize(env, env.caller, "send") == ("", crew.OWNER_UNVERIFIABLE)


def test_a_read_on_an_uncounted_wake_leaves_the_mark(env):  # noqa: F811
    target = _dispatched(env)
    env.peer.reply("GET", "api/chat/slots/chat-77", 200, {"messages": []})
    _counted_wake(env.caller, "")
    status, body = _verb(env, "read", target)
    assert status == 200, body
    assert env.caller._turn_wake_kind == ""


def test_a_create_replayed_after_a_read_is_refused(env):  # noqa: F811
    _counted_wake(env.caller, crew.AFTER_READ)
    request = _request(env.state, _key(env.caller), body=_CREATE_BODY)
    refused = asyncio.run(
        session_control_replay._readmit(request, "create", _CREATE_BODY, to_crew=True)
    )
    assert refused is not None and crew.OWNER_UNVERIFIABLE in refused.body.decode()


def test_an_unlisted_bot_or_a_conductor_chat_gains_nothing(env):  # noqa: F811
    other = _thread(env.state, OTHER)
    _counted_wake(other, "checkin")
    assert _authorize(env, other, "create", _CREATE_BODY) == ("", "owner_only")
    chat = _busy(env.state.get_or_create_slot("chat-1"))
    from kiro_crew import crew_mode

    chat.agent = crew_mode.crew_mode_agent()
    chat.agent_kind = "template"
    _counted_wake(chat, "checkin")
    assert _authorize(env, chat, "create", _CREATE_BODY) == ("", crew.OWNER_UNVERIFIABLE)


@pytest.mark.parametrize(
    "verb, body",
    [
        ("create", {"crew": "lab", "work_item": {"id": "a"}}),
        ("create", {"crew": "lab", "requires": {}}),
        ("retire", None),
        ("item_close", None),
    ],
)
def test_a_counted_wake_keeps_out_of_the_conductors_calls(env, verb, body):  # noqa: F811
    _counted_wake(env.caller, "checkin")
    assert _authorize(env, env.caller, verb, body) == ("", crew.CONDUCTOR_MODE_ONLY)


def test_a_real_slot_carries_the_mark(env):  # noqa: F811
    slot = env.state.get_or_create_slot("chat-real")
    assert slot._turn_wake_kind == ""
    slot._turn_wake_kind = "checkin"
    assert slot._turn_wake_kind == "checkin"


@pytest.mark.parametrize(
    "kwargs, seen_kind",
    [
        ({"_wake_kind": "checkin"}, "checkin"),
        ({"_wake_kind": "worker_report"}, "worker_report"),
        ({"_wake_kind": "after_read"}, ""),
        ({"_wake_kind": "user_action"}, ""),
        ({}, ""),
    ],
    ids=["checkin", "worker_report", "after_read", "user_action", "none"],
)
@pytest.mark.asyncio
async def test_a_turn_records_its_wake_kind_and_clears_it(tmp_path, kwargs, seen_kind):
    from kiro_crew.dashboard.chat import _run_chat

    state, client = _make_turn_state(tmp_path)
    slot = _make_slot()
    _set_stream(client, [LLMEvent(kind=EVENT_TEXT_CHUNK, text="Done."), _complete_event()])
    seen: list[tuple[str, bool]] = []
    stream = client.stream.side_effect

    def _record(*args, **kw):
        seen.append((slot._turn_wake_kind, slot._turn_opener_outside))
        return stream(*args, **kw)

    client.stream.side_effect = _record
    with _patch_stats():
        await finished(
            _run_chat(state, slot, "[Heartbeat]", _directive_self_wake=True, **kwargs),
            "the chat turn completing",
        )
    assert seen == [(seen_kind, False)]
    assert slot._turn_wake_kind == ""


@pytest.mark.parametrize(
    "goal_checkin, wake_kind, expected",
    [(True, "", "checkin"), (False, "worker_report", "worker_report"), (False, "", "")],
)
def test_dispatch_hidden_turn_names_the_wake_kind(goal_checkin, wake_kind, expected):
    from kiro_crew.dashboard import mate_welcome

    assert mate_welcome.hidden_wake_kind(goal_checkin, wake_kind) == expected


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"goal_checkin": True}, "checkin"),
        ({"wake_kind": "worker_report"}, "worker_report"),
        ({}, ""),
    ],
    ids=["checkin", "worker_report", "none"],
)
@pytest.mark.asyncio
async def test_dispatch_hidden_turn_hands_run_chat_the_wake_kind(tmp_path, kwargs, expected):
    from unittest.mock import patch

    from test_mate_welcome import MATE_SLUG, _bind_thread

    from kiro_crew.dashboard import mate_welcome
    from kiro_crew.agent_files import ASSISTANT_MEMBER_NAME

    state = _make_mate_state(tmp_path)
    slot = _bind_thread(state, MATE_SLUG, ASSISTANT_MEMBER_NAME)
    seen: list[str] = []

    async def fake_run_chat(_state, _slot, _message, **kw):
        seen.append(kw["_wake_kind"])

    with patch("kiro_crew.dashboard.chat._run_chat", fake_run_chat):
        assert mate_welcome.dispatch_hidden_turn(
            state, slot, "[Heartbeat]", human_seen=False, **kwargs
        )
        await slot.task
    assert seen == [expected]


@pytest.mark.asyncio
async def test_a_real_check_in_turn_may_create_and_a_steer_ends_it(tmp_path):
    """Test 8 at the real boundary: the turn's own marks at the model call."""
    from kiro_crew.dashboard.chat import _run_chat

    state, client = _make_turn_state(tmp_path)
    slot = _make_slot()
    _set_stream(client, [LLMEvent(kind=EVENT_TEXT_CHUNK, text="Done."), _complete_event()])
    seen: list[bool] = []
    stream = client.stream.side_effect

    def _record(*args, **kw):
        listed = crew._no_person_wake(slot)
        seen.append(listed and crew._listed_bot_wake_may("create", slot))
        end_goal_checkin(slot)  # a steer joins the running turn
        seen.append(crew._listed_bot_wake_may("create", slot))
        return stream(*args, **kw)

    client.stream.side_effect = _record
    with _patch_stats():
        await finished(
            _run_chat(
                state,
                slot,
                "[Heartbeat]",
                _synthetic_payload=True,
                _text_injected=True,
                _turn_actor="gateway",
                _goal_checkin=True,
                _wake_kind="checkin",
            ),
            "the chat turn completing",
        )
    assert seen == [True, False]
    # The steer already cleared it; the exit clear is pinned by
    # test_a_turn_records_its_wake_kind_and_clears_it.
    assert slot._turn_wake_kind == ""


@pytest.mark.asyncio
async def test_an_app_wake_given_a_kind_by_mistake_still_may_not_create(tmp_path):
    """Test 10: an app's hidden turn is outside text whatever kind it carries."""
    from kiro_crew.dashboard.chat import _run_chat

    state, client = _make_turn_state(tmp_path)
    slot = _make_slot()
    _set_stream(client, [LLMEvent(kind=EVENT_TEXT_CHUNK, text="Done."), _complete_event()])
    seen: list[bool] = []
    stream = client.stream.side_effect

    def _record(*args, **kw):
        seen.append(crew._listed_bot_wake_may("create", slot))
        return stream(*args, **kw)

    client.stream.side_effect = _record
    with _patch_stats():
        await finished(
            _run_chat(
                state,
                slot,
                "app wake",
                _synthetic_payload=True,
                _text_injected=True,
                _turn_actor="app",
                _wake_kind="checkin",
            ),
            "the chat turn completing",
        )
    assert seen == [False]
