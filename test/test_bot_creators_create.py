"""A Bot creating a Bot, end to end: the CLI, the three routes, the thread and the record.

The CLI runs in a worker thread against the real routes on a test server, so the
config, the memory store, the migration ledger and the DM binding are the real ones.
"""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from bot_creators_helpers import (  # noqa: F401 -- the autouse fixture registers by import
    CHILD,
    CREATOR,
    PRESET,
    _bot_creator_state_fixture,
    bot_thread,
    key_of,
    write_config,
)
from chat_test_helpers import _make_state
from session_control_helpers import _busy

from kiro_crew import cli_agent_bot
from kiro_crew import mate_config_migration as migration
from kiro_crew import members
from kiro_crew.cli import main
from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard import bot_creators
from kiro_crew.dashboard import session_control as sc
from kiro_crew.dashboard.handlers import bot_creators_routes as routes


@pytest.fixture(autouse=True)
def _event_log(tmp_path, _floor_monkeypatch):
    from kiro_crew.eventlog.service import set_service

    _floor_monkeypatch.setattr(members, "data_home", lambda: tmp_path)
    set_service(None)
    yield
    set_service(None)


class _Gateway:
    """The routes on a test server, and the CLI wired to call them as *caller*."""

    def __init__(self, state, monkeypatch) -> None:
        self.state = state
        self.monkeypatch = monkeypatch
        self.attested = True
        self.calls: list[str] = []
        self.drop: set[str] = set()

    async def __aenter__(self):
        @web.middleware
        async def _auth(request, handler):
            request["internal_auth"] = True
            request["peer_verified"] = self.attested
            request["app"] = ""
            return await handler(request)

        app = web.Application(middlewares=[_auth])
        app["state"] = self.state
        for verb in ("intent", "record", "open", "pause", "resume"):
            app.router.add_post(
                f"/api/internal/bot-creators/{verb}",
                getattr(routes, f"api_bot_creators_{verb}"),
            )
        self.server = TestServer(app)
        await self.server.start_server()
        base = str(self.server.make_url("")).rstrip("/")

        def _call(verb, body, session_key, timeout=30):
            self.calls.append(verb)
            if verb in self.drop:
                return {"error": "connection refused", "refused": True}
            req = urllib.request.Request(
                f"{base}/api/internal/bot-creators/{verb}",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "X-Session-Key": session_key},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as exc:
                return json.loads(exc.read())

        self.monkeypatch.setattr(cli_agent_bot, "_call", _call)
        self.call_as(None)
        return self

    async def __aexit__(self, *exc) -> None:
        await self.server.close()

    def call_as(self, slot) -> None:
        key = key_of(slot) if slot is not None else ""
        self.monkeypatch.setattr(cli_agent_bot, "_session_key", lambda: key)

    async def cli(self, *argv: str) -> int:
        self.monkeypatch.setattr("sys.argv", ["kirocrew", "agent", *argv])

        def _run() -> int:
            try:
                main()
            except SystemExit as exc:
                return int(exc.code or 0)
            return 0

        return await asyncio.to_thread(_run)


def _default_mode(mode: str) -> None:
    from kiro_crew.config.paths import config_dir

    path = config_dir() / "config.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("dashboard", {})["default_approval_mode"] = mode
    path.write_text(json.dumps(data), encoding="utf-8")


def _agents() -> dict:
    return KiroCrewConfig.load().agents


def _setup(tmp_path, **config):
    write_config(without=(CHILD,), **config)
    state = _make_state(tmp_path)
    return state, bot_thread(state, CREATOR)


def _child_thread(state):
    [slot] = [s for s in state._slots.values() if s.agent == CHILD]
    return slot


CREATE = ("create", "--name", CHILD, "--kiro-agent", PRESET)


# ── A Bot's create ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_records_opens_and_the_first_send_lands(tmp_path, monkeypatch, capsys):
    state, creator = _setup(tmp_path)
    _default_mode("trust_reads")
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE) == 0
    out = capsys.readouterr().out
    child = _agents()[CHILD]
    assert (child.kiro_agent, child.workspace, child.approval_mode) == (
        PRESET,
        "default",
        "trust_reads",
    )
    entry = bot_creators.load_records()[CHILD]
    assert (entry.creator, entry.member_id) == (CREATOR, child.member_id)
    thread = _child_thread(state)
    assert f"Thread: {thread.key}" in out
    # The thread opened after the mode was saved, so it seeded from it.
    assert thread._trust_reads and not thread._trust
    # The startup crewmate migration leaves it on its agent.
    assert CHILD not in migration._candidates(KiroCrewConfig.load())

    _busy(thread)
    reply = await sc.send_to_target(
        state, caller_session_key=key_of(creator), target=thread.key, message="reply PONG"
    )
    assert reply["ok"] and not reply["started"]
    [queued] = thread._queue
    assert "reply PONG" in queued["content"]
    assert '"outsideText": true' in json.dumps(queued, default=str)


@pytest.mark.asyncio
async def test_a_free_form_name_is_recorded_under_its_key(tmp_path, monkeypatch):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli("create", "--name", "Tcom Watch", "--kiro-agent", PRESET) == 0
    [name] = bot_creators.load_records()
    assert name in _agents() and name != "Tcom Watch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra, config",
    [(("--workspace", "elsewhere"), {}), ((), {"allowlist": []})],
    ids=["another-workspace", "agent-not-allowed"],
)
async def test_a_refused_bot_create_makes_nothing(tmp_path, monkeypatch, extra, config):
    state, creator = _setup(tmp_path, **config)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE, *extra) == 1
    assert CHILD not in _agents() and bot_creators.load_records() == {}


@pytest.mark.asyncio
async def test_a_child_cannot_create_even_after_its_creator_was_made_again(tmp_path, monkeypatch):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE) == 0
        entry = bot_creators.load_records()[CHILD]
        from dataclasses import replace

        bot_creators.write_entry(replace(entry, creator_memory_store="s-earlier"))
        gateway.call_as(_child_thread(state))
        assert await gateway.cli("create", "--name", "grandchild", "--kiro-agent", PRESET) == 1
    assert "grandchild" not in _agents()


@pytest.mark.asyncio
async def test_an_unattested_bot_thread_creates_nothing(tmp_path, monkeypatch, capsys):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        gateway.attested = False
        assert await gateway.cli(*CREATE) == 1
    assert "not attested" in capsys.readouterr().err
    assert CHILD not in _agents()


@pytest.mark.asyncio
async def test_an_unreachable_gateway_writes_nothing(tmp_path, monkeypatch, capsys):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        gateway.drop.add("intent")
        assert await gateway.cli(*CREATE) == 1
    assert "gateway unreachable; nothing created" in capsys.readouterr().err
    assert CHILD not in _agents()


# ── Everyone else creates as before ──────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("attested", [True, False])
async def test_a_plain_chat_creates_as_stock_with_no_record(tmp_path, monkeypatch, attested):
    state, _creator = _setup(tmp_path)
    plain = state.get_or_create_slot("chat-plain")
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(plain)
        gateway.attested = attested
        assert await gateway.cli("create", "--name", CHILD) == 0
        assert gateway.calls == ["intent"]
    assert _agents()[CHILD].approval_mode == ""
    assert bot_creators.load_records() == {}


@pytest.mark.asyncio
async def test_a_stock_create_still_refuses_another_template(tmp_path, monkeypatch, capsys):
    state, _creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        assert await gateway.cli(*CREATE) == 1
        assert gateway.calls == []
    assert CHILD not in _agents()


@pytest.mark.asyncio
@pytest.mark.parametrize("from_chat", [False, True])
async def test_require_bot_caller_creates_nothing_elsewhere(tmp_path, monkeypatch, from_chat):
    state, _creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(state.get_or_create_slot("chat-plain") if from_chat else None)
        assert await gateway.cli("create", "--name", CHILD, "--require-bot-caller") == 1
    assert CHILD not in _agents()


# ── Failures after the create ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["record", "ledger"])
async def test_an_unrecorded_child_is_deleted(tmp_path, monkeypatch, failing):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        if failing == "record":
            gateway.drop.add("record")
        else:

            def _no_ledger(*args, **kwargs):
                raise OSError("read-only ledger")

            monkeypatch.setattr(migration, "_record_migrated", _no_ledger)
        assert await gateway.cli(*CREATE) == 1
    assert CHILD not in _agents()
    assert bot_creators.load_records() == {}


@pytest.mark.asyncio
async def test_a_child_that_cannot_be_deleted_is_named(tmp_path, monkeypatch, capsys):
    from kiro_crew.cron_service import store_location

    state, creator = _setup(tmp_path)
    _default_mode("normal")
    monkeypatch.setattr(store_location, "sandbox_store_refusal", lambda *a: "Error: sandboxed")
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        gateway.drop.add("record")
        assert await gateway.cli(*CREATE) == 1
    assert (
        f"Bot {CHILD} exists with mode normal and no creator record; delete it on the Bots page"
        in capsys.readouterr().err
    )


@pytest.mark.asyncio
async def test_a_killed_create_leaves_the_mode_and_agent_set(tmp_path, monkeypatch):
    state, creator = _setup(tmp_path)
    _default_mode("trust_reads")

    def _killed(*args, **kwargs):
        raise KeyboardInterrupt

    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        monkeypatch.setattr(cli_agent_bot, "finish_create", _killed)
        with pytest.raises(KeyboardInterrupt):
            await gateway.cli(*CREATE)
    child = _agents()[CHILD]
    assert (child.kiro_agent, child.approval_mode) == (PRESET, "trust_reads")


@pytest.mark.asyncio
async def test_a_thread_that_does_not_open_keeps_the_recorded_bot(tmp_path, monkeypatch, capsys):
    from kiro_crew.dashboard.handlers import members as members_handlers

    state, creator = _setup(tmp_path)

    async def _refuses(*args, **kwargs):
        return web.json_response({"code": "member_binding_missing"}, status=409)

    monkeypatch.setattr(members_handlers, "open_member_thread", _refuses)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE) == 0
    out = capsys.readouterr().out
    assert "member_binding_missing" in out
    assert f"kirocrew agent open-thread {CHILD}" in out
    assert CHILD in _agents() and CHILD in bot_creators.load_records()


# ── Record refusals ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_record_needs_a_fresh_matching_intent(tmp_path, monkeypatch):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)

        async def _post(verb, **body):
            answer = await asyncio.to_thread(
                cli_agent_bot._call, verb, {"name": CHILD, **body}, key_of(creator)
            )
            return answer.get("code")

        assert await _post("record") == "no_intent"
        assert await _post("intent", kiro_agent=PRESET) is None
        assert await _post("record") == "row_mismatch"
        intent = bot_creators._intents[(CREATOR, CHILD)]
        from dataclasses import replace

        bot_creators._intents[(CREATOR, CHILD)] = replace(intent, made=intent.made - 121)
        assert await _post("record") == "intent_expired"
        gateway.attested = False
        assert await _post("record") == "caller_unattested"
        gateway.attested = True
        # A Bot that already exists cannot be announced, so cannot be claimed.
        assert await _post("intent", kiro_agent=PRESET) is None
        write_config()
        assert await _post("intent", kiro_agent=PRESET) == "name_exists"


# ── The mode ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "stored, expected",
    [
        ("normal", "normal"),
        ("trust_reads", "trust_reads"),
        ("trust", "trust"),
        ("approve_for_me", "normal"),
        ("", "normal"),
        ("nonsense", "normal"),
    ],
)
def test_the_child_mode_follows_the_default(stored, expected):
    write_config()
    _default_mode(stored)
    assert bot_creators.child_approval_mode() == expected


def test_a_denied_or_unreadable_default_is_normal(monkeypatch):
    from kiro_crew import approval_mode_policy

    write_config()
    _default_mode("trust")
    monkeypatch.setattr(approval_mode_policy, "session_mode_permitted", lambda mode: False)
    assert bot_creators.child_approval_mode() == "normal"

    def _broken():
        raise OSError("no policy")

    monkeypatch.setattr(approval_mode_policy, "ensure_resolved", _broken)
    assert bot_creators.child_approval_mode() == "normal"


# ── Reopen and delete ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_open_thread_reopens_for_the_creator_only(tmp_path, monkeypatch, capsys):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE) == 0
        thread = _child_thread(state)
        key = thread.key
        del state._slots[key]
        capsys.readouterr()
        assert await gateway.cli("open-thread", CHILD) == 0
        assert f"Thread: {key}" in capsys.readouterr().out
        assert key in state._slots

        # The creator was made again under its name: nothing opens.
        del state._slots[key]
        entry = bot_creators.load_records()[CHILD]
        from dataclasses import replace

        bot_creators.write_entry(replace(entry, creator_memory_store="s-earlier"))
        assert await gateway.cli("open-thread", CHILD) == 1
        assert key not in state._slots


@pytest.mark.asyncio
async def test_delete_drops_the_record_and_a_new_create_is_recorded(tmp_path, monkeypatch):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE) == 0
        first = bot_creators.load_records()[CHILD]
        del state._slots[_child_thread(state).key]
        assert await gateway.cli("delete", CHILD) == 0
        assert bot_creators.load_records() == {}
        assert await gateway.cli(*CREATE) == 0
    second = bot_creators.load_records()[CHILD]
    assert second.memory_store != first.memory_store


# ── Fresh start ──────────────────────────────────────────────────────────────


async def _fresh_start(state, name: str):
    from aiohttp.test_utils import TestClient

    from kiro_crew.dashboard.handlers import members as handlers

    @web.middleware
    async def _auth(request, handler):
        request["app"] = ""
        request["user"] = "local-app"
        return await handler(request)

    app = web.Application(middlewares=[_auth])
    app["state"] = state
    app.router.add_post("/api/members/{slug}/fresh-start", handlers.api_member_fresh_start)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(f"/api/members/{name}/fresh-start")
        return resp.status, await resp.json()


@pytest.mark.asyncio
async def test_a_queued_bot_message_holds_fresh_start(tmp_path):
    from bot_creators_helpers import OTHER, record

    write_config()
    state = _make_state(tmp_path)
    creator, child = bot_thread(state, CREATOR), bot_thread(state, OTHER)
    record(OTHER, CREATOR)
    await bot_creators.refresh(force=True)
    _busy(child)
    await sc.send_to_target(
        state, caller_session_key=key_of(creator), target=child.key, message="next task"
    )
    child.task = None
    status, body = await _fresh_start(state, OTHER)
    assert (status, body["code"]) == (409, "slot_queue_pending")


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [CREATOR, "research-bot"], ids=["creator", "child"])
async def test_fresh_start_keeps_reach_and_pending_wakes(tmp_path, restarted):
    from bot_creators_helpers import OTHER, record

    from kiro_crew.dashboard import mate_thread_wakes

    write_config()
    state = _make_state(tmp_path)
    creator, child = bot_thread(state, CREATOR), bot_thread(state, OTHER)
    record(OTHER, CREATOR)
    await bot_creators.refresh(force=True)
    mate_thread_wakes._pending(state)[creator.key] = {"worker-1": {"reply": "done"}}
    status, body = await _fresh_start(state, restarted)
    assert status == 200, body
    await bot_creators.refresh()
    assert bot_creators.reaches(creator, child, "read")
    assert bot_creators.reaches(child, creator, "send")
    assert creator.key in mate_thread_wakes._pending(state)


@pytest.mark.asyncio
async def test_a_bot_create_refuses_a_backend(tmp_path, monkeypatch):
    state, creator = _setup(tmp_path)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE, "--backend", "claude") == 1
    assert CHILD not in _agents()


@pytest.mark.asyncio
async def test_the_cli_takes_the_gateways_mode_without_judging_it(tmp_path, monkeypatch):
    from kiro_crew import approval_mode_policy

    state, creator = _setup(tmp_path)
    monkeypatch.setattr(bot_creators, "child_approval_mode", lambda: "trust")
    monkeypatch.setattr(approval_mode_policy, "session_mode_permitted", lambda mode: False)
    async with _Gateway(state, monkeypatch) as gateway:
        gateway.call_as(creator)
        assert await gateway.cli(*CREATE) == 0
    assert _agents()[CHILD].approval_mode == "trust"
