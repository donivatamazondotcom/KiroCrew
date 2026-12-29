"""``kirocrew agent create``, ``open-thread``, ``pause`` and ``resume`` run from a Bot's own thread.

Outside a Crew session, or from a session that is not a Bot's own thread, a create
is the stock create. From a Bot's thread the gateway decides the workspace and the
approval mode, and records that Bot as the creator
(:mod:`kiro_crew.dashboard.bot_creators`).
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

from kiro_crew.terminal_safe import safe_terminal_line

_ROUTE = "/api/internal/bot-creators"


@dataclass(frozen=True)
class BotCreate:
    """What the gateway's intent answered for a Bot caller."""

    workspace: str
    approval_mode: str


def _session_key() -> str:
    from kiro_crew.mcp_core_parts.identity import _resolve_session_key

    return _resolve_session_key()


def _call(verb: str, body: dict, session_key: str, timeout: int = 30) -> dict:
    from kiro_crew.mcp_core_parts.gateway import _post

    return _post(f"{_ROUTE}/{verb}", body, session_key=session_key, timeout=timeout)


#: Resume can wait on memory and on each stopped turn's teardown; pause on every stop.
_PAUSE_TIMEOUT_SECS = 120


def _unreachable(answer: dict) -> bool:
    return bool(answer.get("refused") or answer.get("transport_error"))


def _fail(message: str) -> None:
    print(f"Error: {safe_terminal_line(message)}", file=sys.stderr)
    sys.exit(1)


def ask_intent(name: str, kiro_agent: str, *, required: bool) -> BotCreate | None:
    """The gateway's terms for a Bot caller's create, or ``None`` for a stock create.

    Exits, having written nothing, when the gateway cannot be asked or refuses, or
    when *required* and the caller is not a Bot's own thread.
    """
    key = _session_key()
    answer: dict = {}
    if key:
        answer = _call("intent", {"name": name, "kiro_agent": kiro_agent}, key)
        if answer.get("error"):
            if _unreachable(answer):
                _fail(f"gateway unreachable; nothing created ({answer['error']})")
            _fail(f"{answer['error']}; nothing created")
    if not answer.get("bot_caller"):
        if required:
            _fail("--require-bot-caller: this is not a Bot's own chat; nothing created")
        return None
    return BotCreate(str(answer["workspace"]), str(answer["approval_mode"]))


def _abandon(name: str, mode: str, why: str) -> None:
    """Delete the Bot a failed record left behind, and exit 1."""
    from kiro_crew.cli_commands_agent import _handle_agent
    from kiro_crew.config.loader import KiroCrewConfig

    print(
        f"Error: '{name}' was created but not recorded: {safe_terminal_line(why)}",
        file=sys.stderr,
    )
    try:
        _handle_agent(argparse.Namespace(agent_action="delete", name=name))
    except SystemExit:
        pass
    except Exception as exc:  # noqa: BLE001 - said below; the exit is 1 either way
        print(f"Error: could not delete it: {safe_terminal_line(str(exc))}", file=sys.stderr)
    if name in KiroCrewConfig.load().agents:
        print(
            f"Bot {name} exists with mode {mode} and no creator record; delete it on the "
            "Bots page; if its thread is open, it keeps running until the Bots page delete "
            "or the next gateway restart",
            file=sys.stderr,
        )
    sys.exit(1)


def finish_create(name: str, kiro_agent: str, bot: BotCreate) -> None:
    """Keep the child on *kiro_agent*, record its creator and print its thread."""
    from kiro_crew.mate_config_migration import _record_migrated

    try:
        # A moved crewmate is one the startup migration leaves on its agent.
        _record_migrated(
            name, "", moved=True, reason=f"bot_creators: bound to {kiro_agent} at create"
        )
        answer = _call("record", {"name": name}, _session_key())
    except Exception as exc:  # noqa: BLE001 - an unrecorded child is removed
        _abandon(name, bot.approval_mode, str(exc) or type(exc).__name__)
        return
    if answer.get("error") or not answer.get("ok"):
        _abandon(name, bot.approval_mode, str(answer.get("error") or "unreadable answer"))
        return
    print(f"Approval mode: {bot.approval_mode}")
    if answer.get("thread"):
        print(f"Thread: {answer['thread']}")
        return
    print(f"The thread did not open: {safe_terminal_line(str(answer.get('reason') or ''))}")
    print(f"Run: kirocrew agent open-thread {name}")


def _pause_call(verb: str, name: str) -> dict:
    key = _session_key()
    if not key:
        _fail(f"{verb} runs only from the creator Bot's own chat")
    answer = _call(verb, {"name": name}, key, timeout=_PAUSE_TIMEOUT_SECS)
    if answer.get("transport_error"):
        # The gateway may have done it: the route runs on after the client gives up.
        _fail(f"outcome unknown; check session_status {name}")
    if answer.get("error"):
        code = answer.get("code")
        _fail(f"{answer['error']}" + (f" ({code})" if code else ""))
    return answer


def pause_child(name: str) -> None:
    """``kirocrew agent pause NAME``: pause a Bot this Bot created (its Profile card's Pause)."""
    answer = _pause_call("pause", name)
    if answer.get("paused_by") == "":
        print(f"Already paused by the maintainer: {name}. Only he can resume it.")
        return
    print(f"Paused: {name} (workers stopped: {answer.get('stopped', 0)})")


def resume_child(name: str) -> None:
    """``kirocrew agent resume NAME``: resume a pause this Bot made."""
    answer = _pause_call("resume", name)
    if answer.get("paused"):
        held = answer.get("held_for_maintainer", 0)
        print(
            f"Still paused: {name}. Something of the maintainer's waits there "
            f"(held for the maintainer: {held}); tell him to press Resume on its profile."
        )
        return
    print(f"Resumed: {name}")


def open_thread(name: str) -> None:
    """``kirocrew agent open-thread NAME``: reopen a recorded child's thread."""
    key = _session_key()
    if not key:
        _fail("open-thread runs only from the creator Bot's own chat")
    answer = _call("open", {"name": name}, key)
    if answer.get("error") or not answer.get("thread"):
        _fail(str(answer.get("error") or "unreadable answer"))
    print(f"Thread: {answer['thread']}")
