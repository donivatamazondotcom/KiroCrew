"""``work_ledger.remote_dispatch_bots``: a listed Bot's own thread may use ``crew=``.

Drives the real ``/api/session-control/*`` handlers with the harness of
``test_session_control_crew`` and the REAL owner check. Pinned here:

* a listed Bot's DM-bound thread passes on a turn the owner sent;
* it may also ``read`` on a turn no person sent and no outside text opened or reached;
* every other Bot, chat, helper, channel turn and worker is refused as before;
* bound and placed creates, retire and item close stay the conductor's;
* the turn records its opener's verdict and clears it at exit.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from chat_test_helpers import _make_state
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
from test_session_control_crew import (
    _REAL_OWNER_CHECK,
    StubPeer,
    _call,
    _Registry,
    _request,
)

from kiro_crew import members as members_mod
from kiro_crew.config.loader import KiroCrewAgentConfig, KiroCrewConfig
from kiro_crew.config.section_builders import _build_work_ledger_config
from kiro_crew.dashboard import session_control_replay
from kiro_crew.dashboard.deny_override import opener_is_outside
from kiro_crew.dashboard.handlers import remote_dispatch_routes as crew
from kiro_crew.providers.base import EVENT_TEXT_CHUNK, LLMEvent
from kiro_crew.testing.wait import finished

BOT = "cos-bot"
OTHER = "cos-probe"
INSTANCE = "inst-lab"


def _configure(bots):
    cfg = KiroCrewConfig.load()
    cfg.agents = {
        "default": KiroCrewAgentConfig(kiro_agent="default"),
        BOT: KiroCrewAgentConfig(kiro_agent="default"),
        OTHER: KiroCrewAgentConfig(kiro_agent="default"),
    }
    cfg.default_agent = "default"
    cfg.work_ledger.remote_dispatch_bots = bots
    cfg.save()


def _owner_turn(slot):
    slot._turn_user_sent = True
    slot._turn_owner_sent = True
    slot._turn_opener_outside = False


def _wake_turn(slot):
    """A turn no person sent: a ``[Worker report]`` or a check-in."""
    slot._turn_user_sent = False
    slot._turn_owner_sent = False
    slot._turn_opener_outside = False


def _thread(state, member: str, *, bind: bool = True, suffix: str = ""):
    slug = members_mod.member_slug(member)
    key = members_mod.DM_SLOT_KEY_PREFIX + slug + suffix
    if bind:
        members_mod.write_dm_binding(slug, member=member, slot_key=key)
    slot = _busy(state.get_or_create_slot(key, agent=member, mode=members_mod.DM_SLOT_MODE))
    _owner_turn(slot)
    return slot


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A real state, one connected crew, the switch on, ``cos-bot`` listed and on its thread."""
    state = _make_state(tmp_path)
    peer = StubPeer()
    state.instances_manager = peer
    state.instances_registry = _Registry([SimpleNamespace(id=INSTANCE, name="lab")])
    _configure([BOT])
    caller = _thread(state, BOT)
    monkeypatch.setattr(crew, "remote_dispatch_enabled", lambda: True)
    monkeypatch.setattr(crew, "owner_unverifiable_reason", _REAL_OWNER_CHECK)
    peer.reply("POST", "api/chat/slots", 200, {"key": "chat-77", "agent": "helper-code"})
    return SimpleNamespace(state=state, peer=peer, caller=caller)


def _create(env, **fields):
    return _call(env, "create", crew="lab", **fields)


def _dispatched(env) -> str:
    status, body = _create(env)
    assert status == 200, body
    return body["target"]


def _verb(env, verb, target):
    fields = {"crew": "lab", "target": target}
    if verb == "send":
        fields["message"] = "go"
    return _call(env, verb, **fields)


def _authorize(env, slot, verb, body=None):
    request = _request(env.state, _key(slot), body=body or {})
    try:
        return asyncio.run(crew.authorize_remote_dispatch(request, verb, body)), ""
    except crew.CrewCallError as exc:
        return "", exc.code


_CREATE_BODY = {"crew": "lab", "agent": "helper-code"}


def test_a_listed_bots_own_thread_may_create_send_read_stop_close(env):
    target = _dispatched(env)
    env.peer.reply("GET", "api/chat/slots/chat-77", 200, {"messages": []})
    for verb in ("send", "read", "stop", "close"):
        status, body = _verb(env, verb, target)
        assert status == 200, (verb, body)


@pytest.mark.parametrize("default_mode", ["persistent", "incognito", "temporary"])
def test_a_listed_bots_create_opens_a_temporary_crew_session(env, default_mode):
    # RFC 5.5/5.7: incognito still reads the crew's stored memory; only temporary
    # reads none, so nothing from it reaches the Bot's private thread.
    cfg = KiroCrewConfig.load()
    cfg.dashboard.default_memory_mode = default_mode
    cfg.save()
    status, body = _create(env, title="probe", agent="helper-code")
    assert status == 200, body
    create, rename = env.peer.calls
    assert (create["method"], create["path"]) == ("POST", "api/chat/slots")
    assert create["body"]["memory_mode"] == "temporary"
    assert body["memory_mode"] == "temporary"
    # The rename is the session's first line, which keeps the mode across a crew restart.
    assert (rename["method"], rename["path"]) == ("PATCH", "api/chat/slots/chat-77/title")


def test_a_listed_bots_send_carries_temporary_so_a_restarted_crew_keeps_it(env):
    # No title, so no rename: a crew that restarts drops the temporary slot, and the
    # send that recreates it must name the mode (``chat_send`` honours it).
    status, body = _create(env, agent="helper-code")
    assert status == 200, body
    assert [c["method"] for c in env.peer.calls] == ["POST"]
    env.peer.calls.clear()
    env.peer.reply("POST", "api/chat", 200, {})
    status, sent = _verb(env, "send", body["target"])
    assert status == 200, sent
    (send,) = env.peer.calls
    assert send["path"] == "api/chat" and send["body"]["memory_mode"] == "temporary"


def test_a_create_whose_caller_slot_is_gone_fails_closed_to_temporary(env, monkeypatch):
    # Admitted, then the caller's slot closes before ``_create`` reads it again.
    real_authorize = crew.authorize_remote_dispatch

    async def _then_gone(request, verb, body=None):
        caller = await real_authorize(request, verb, body)
        monkeypatch.setattr(env.state, "get_slot", lambda key: None)
        return caller

    monkeypatch.setattr(crew, "authorize_remote_dispatch", _then_gone)
    status, body = _create(env, agent="helper-code")
    assert status == 200, body
    assert env.peer.calls[0]["body"]["memory_mode"] == "temporary"


def test_a_conductor_chats_create_keeps_the_default_memory_mode(env, monkeypatch):
    from kiro_crew import crew_mode

    cfg = KiroCrewConfig.load()
    cfg.dashboard.default_memory_mode = "persistent"
    cfg.save()
    conductor = _busy(env.state.get_or_create_slot("chat-conductor", agent="default"))
    _owner_turn(conductor)
    monkeypatch.setattr(crew_mode, "slot_is_crew_mode_root", lambda slot: slot is conductor)
    status, body = _call(env, "create", key=_key(conductor), crew="lab")
    assert status == 200, body
    (create,) = env.peer.calls
    assert create["body"]["memory_mode"] == "persistent"
    assert body["memory_mode"] == "persistent"
    env.peer.calls.clear()
    env.peer.reply("POST", "api/chat", 200, {})
    status, sent = _call(env, "send", key=_key(conductor), crew="lab", target=body["target"], message="go")
    assert status == 200, sent
    (send,) = env.peer.calls
    assert "memory_mode" not in send["body"]


def test_a_wake_turn_may_read_and_nothing_else(env):
    target = _dispatched(env)
    env.peer.reply("GET", "api/chat/slots/chat-77", 200, {"messages": []})
    _wake_turn(env.caller)
    calls = len(env.peer.calls)
    for verb in ("send", "stop", "close"):
        status, body = _verb(env, verb, target)
        assert (status, body["code"]) == (403, crew.OWNER_UNVERIFIABLE), verb
    status, body = _create(env)
    assert (status, body["code"]) == (403, crew.OWNER_UNVERIFIABLE)
    assert len(env.peer.calls) == calls
    status, body = _verb(env, "read", target)
    assert status == 200, body


def test_an_unlisted_bot_thread_is_owner_only(env):
    other = _thread(env.state, OTHER)
    assert _authorize(env, other, "create", _CREATE_BODY) == ("", "owner_only")


def test_a_chat_carrying_the_bots_name_without_its_binding_is_owner_only(env):
    stray = _thread(env.state, BOT, bind=False, suffix=".memory-other")
    assert _authorize(env, stray, "create", _CREATE_BODY) == ("", "owner_only")


@pytest.mark.parametrize("attr, value", [("_created_by", "dashboard:x"), ("_lineage_minted", True)])
def test_a_listed_bot_thread_opened_for_someone_else_is_owner_only(env, attr, value):
    setattr(env.caller, attr, value)
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", "owner_only")


@pytest.mark.parametrize("attr", ["_turn_channel_origin", "_turn_channel_narrowed"])
def test_a_channel_turn_is_refused_at_arm_two(env, attr):
    setattr(env.caller, attr, True)
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", "channel_caller")


def test_a_listed_bot_that_is_a_bound_worker_is_refused(env, monkeypatch):
    monkeypatch.setattr(crew, "caller_is_bound_worker", lambda key: True)
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", crew.CALLER_IS_WORKER)


def test_a_private_memory_store_does_not_refuse_a_listed_bot(env, monkeypatch):
    monkeypatch.setattr(
        "kiro_crew.member_memory_auth.private_memory_store_for_session", lambda key: "store"
    )
    slot, code = _authorize(env, env.caller, "create", _CREATE_BODY)
    assert (slot, code) == (env.caller.key, "")


def test_an_incognito_listed_bot_thread_is_refused(env):
    env.caller.memory_mode = "incognito"
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", "ephemeral_caller")


def test_an_empty_list_keeps_todays_refusal(env):
    _configure([])
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", "owner_only")


def test_the_switch_off_refuses_before_the_list_is_read(env, monkeypatch):
    monkeypatch.setattr(crew, "remote_dispatch_enabled", lambda: False)
    monkeypatch.setattr(crew, "listed_bot_caller", lambda slot: pytest.fail("list was read"))
    status, body = _create(env)
    assert (status, body["code"]) == (403, "remote_dispatch_disabled")


@pytest.mark.parametrize(
    "raw, names",
    [
        (None, []),
        ("cos-bot", []),
        ({"cos-bot": True}, []),
        (True, []),
        (["cos-bot", 3, "", None], ["cos-bot"]),
    ],
)
def test_a_malformed_list_reads_as_empty(raw, names):
    data = {} if raw is None else {"remote_dispatch_bots": raw}
    assert _build_work_ledger_config(data).remote_dispatch_bots == names


def _another_persons_turn(slot):
    slot._turn_user_sent = True
    slot._turn_owner_sent = False
    slot._turn_opener_outside = True


@pytest.mark.parametrize(
    "turn",
    [
        {"_card_origin": True},
        {"_outside_text": True},
        {"_crew_log_actor": "app"},
    ],
    ids=["card", "outside_text", "app"],
)
def test_outside_text_may_not_read(env, turn):
    _wake_turn(env.caller)
    env.caller._turn_opener_outside = opener_is_outside(SimpleNamespace(**turn))
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)


def test_another_persons_turn_may_not_read_even_after_a_peer_steer(env):
    _another_persons_turn(env.caller)
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)
    # A peer's later steer clears the user-sent mark; the opener verdict still refuses.
    env.caller._turn_user_sent = False
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)


@pytest.mark.parametrize("attr", ["_turn_foreign_steered", "_turn_run_from_channel"])
def test_a_wake_reached_from_outside_may_not_read(env, attr):
    _wake_turn(env.caller)
    setattr(env.caller, attr, True)
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)


def test_an_owner_home_channel_turn_may_create(env):
    # bot_messaging's owner post: user and owner origin, no channel origin.
    turn = SimpleNamespace(_directive_user_origin=True, _directive_owner_origin=True)
    _owner_turn(env.caller)
    env.caller._turn_opener_outside = opener_is_outside(turn)
    assert env.caller._turn_opener_outside is False
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == (env.caller.key, "")


def test_an_outside_text_peer_turn_may_neither_create_nor_read(env):
    _wake_turn(env.caller)
    env.caller._turn_opener_outside = opener_is_outside(SimpleNamespace(_outside_text=True))
    assert _authorize(env, env.caller, "create", _CREATE_BODY) == ("", crew.OWNER_UNVERIFIABLE)
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)


def test_a_non_listed_conductor_chat_is_not_given_the_read_rule(env):
    chat = _busy(env.state.get_or_create_slot("chat-1"))
    from kiro_crew import crew_mode

    chat.agent = crew_mode.crew_mode_agent()
    chat.agent_kind = "template"
    _wake_turn(chat)
    assert _authorize(env, chat, "read") == ("", crew.OWNER_UNVERIFIABLE)


def test_a_listed_bot_passes_list_on_an_owner_turn(env):
    assert _authorize(env, env.caller, "list") == (env.caller.key, "")


@pytest.mark.parametrize(
    "verb, body",
    [
        ("retire", None),
        ("item_close", None),
        ("create", None),
        ("create", {"work_item": {"id": "a"}}),
        ("create", {"crew": "lab", "work_item": {"id": "a"}}),
        ("create", {"crew": "lab", "requires": {"tags": []}}),
    ],
    ids=["retire", "item_close", "no_body", "placement", "bound", "requires"],
)
def test_a_listed_bot_keeps_out_of_the_conductors_calls(env, verb, body):
    assert _authorize(env, env.caller, verb, body) == ("", crew.CONDUCTOR_MODE_ONLY)


@pytest.mark.parametrize(
    "fields",
    [
        {"work_item": {"id": "a"}},
        {"crew": "lab", "work_item": {"id": "a"}},
        {"crew": "lab", "requires": {}},
    ],
    ids=["placement", "bound", "requires"],
)
def test_the_route_refuses_a_listed_bots_bound_or_placed_create(env, fields):
    status, body = _call(env, "create", **fields)
    assert (status, body["code"]) == (403, crew.CONDUCTOR_MODE_ONLY)
    assert env.peer.calls == []


@pytest.mark.parametrize(
    "body, code",
    [(_CREATE_BODY, ""), ({"crew": "lab", "requires": {}}, crew.CONDUCTOR_MODE_ONLY)],
    ids=["plain", "requires"],
)
def test_the_replay_recheck_passes_the_body(env, body, code):
    request = _request(env.state, _key(env.caller), body=body)
    refused = asyncio.run(session_control_replay._readmit(request, "create", body, to_crew=True))
    if not code:
        assert refused is None
    else:
        assert code in refused.body.decode()


def test_an_owner_mark_cleared_mid_turn_refuses_the_next_send(env):
    target = _dispatched(env)
    env.caller._turn_owner_sent = False
    env.caller._turn_user_sent = False
    status, body = _verb(env, "send", target)
    assert (status, body["code"]) == (403, crew.OWNER_UNVERIFIABLE)


@pytest.mark.parametrize(
    "kwargs, outside",
    [
        ({"_directive_user_origin": True, "_directive_owner_origin": True}, False),
        ({"_directive_self_wake": True}, False),
        ({"_outside_text": True}, True),
        ({"_directive_user_origin": True}, True),
        ({"_turn_actor": "resource"}, True),
    ],
    ids=["owner", "wake", "outside_text", "another_person", "mcp_event"],
)
@pytest.mark.asyncio
async def test_a_turn_records_its_openers_verdict_and_clears_it(
    tmp_path, monkeypatch, kwargs, outside
):
    from kiro_crew.dashboard.chat import _run_chat

    state, client = _make_turn_state(tmp_path)
    slot = _make_slot()
    _set_stream(client, [LLMEvent(kind=EVENT_TEXT_CHUNK, text="Done."), _complete_event()])
    seen: list[bool] = []
    stream = client.stream.side_effect

    # The verdict as the model is called, after the opener is judged. No runner
    # name is rebound: ``turn_entry`` imports its helpers, so a patch of the
    # runner would not reach them (test_chat_runner_composition_contract).
    def _record(*args, **kw):
        seen.append(slot._turn_opener_outside)
        return stream(*args, **kw)

    client.stream.side_effect = _record
    with _patch_stats():
        await finished(_run_chat(state, slot, "hello", **kwargs), "the chat turn completing")
    assert seen == [outside]
    assert slot._turn_opener_outside is True


def test_a_slot_between_turns_may_not_read(env):
    # What a turn that ends during authorization leaves: every mark back at its reset.
    fresh = env.state.get_or_create_slot("chat-fresh")
    assert fresh._turn_opener_outside is True
    env.caller._turn_user_sent = False
    env.caller._turn_owner_sent = False
    env.caller._turn_opener_outside = fresh._turn_opener_outside
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)


@pytest.mark.parametrize("attr", ["_turn_channel_origin", "_turn_channel_narrowed"])
def test_a_channel_mark_set_after_arm_two_refuses_the_read(env, monkeypatch, attr):
    _wake_turn(env.caller)

    def _steered_while_reading(key):
        setattr(env.caller, attr, True)
        return False

    monkeypatch.setattr(crew, "caller_is_bound_worker", _steered_while_reading)
    assert _authorize(env, env.caller, "read") == ("", crew.OWNER_UNVERIFIABLE)


@pytest.mark.parametrize("card_started, code", [(True, crew.OWNER_UNVERIFIABLE), (False, "")])
def test_a_jobs_wake_a_card_turn_started_may_not_read(env, card_started, code):
    _wake_turn(env.caller)
    env.caller._turn_job_wake = True
    env.caller._wake_card_wrote = card_started
    env.caller._wake_foreign_wrote = False
    assert _authorize(env, env.caller, "read")[1] == code
