"""``/api/internal/bot-creators``: a Bot's create of another Bot, seen by the gateway.

``intent`` before the create, ``record`` after it, ``open`` to reopen a recorded
child's thread. Internal-secret callers only, and a Bot's own thread must attest
its session key. The rules live in :mod:`kiro_crew.dashboard.bot_creators`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from aiohttp import web

from kiro_crew import members as members_mod
from kiro_crew.config.loader import KiroCrewConfig
from kiro_crew.dashboard import bot_creators
from kiro_crew.dashboard.session_control_parts.caller_access import caller_slot_key
from kiro_crew.dashboard.state import request_slot_origin
from kiro_crew.member_memory_auth import session_key_is_attested
from kiro_crew.validation import MAX_SHORT_STRING

logger = logging.getLogger(__name__)


@dataclass
class _Call:
    state: Any
    cfg: Any
    slot: Any
    body: dict
    name: str
    own_thread: bool
    attested: bool


def _refuse(message: str, code: str, status: int = 403) -> web.Response:
    return web.json_response({"error": message, "code": code}, status=status)


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value or len(value) > MAX_SHORT_STRING:
        raise bot_creators.BotCreatorError(f"{key} is required", code="invalid_body", status=400)
    return value


async def _read(request: web.Request) -> _Call:
    if request.get("internal_auth") is not True:
        raise bot_creators.BotCreatorError(
            "only the Kiro Crew CLI may call this", code="internal_auth_required"
        )
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        raise bot_creators.BotCreatorError(
            "body must be a JSON object", code="invalid_body", status=400
        )
    name = _text(body, "name")
    state = request.app["state"]
    key = request.headers.get("X-Session-Key", "")
    slot = state.get_slot(caller_slot_key(state, key))
    cfg = await asyncio.to_thread(KiroCrewConfig.load)
    own = slot is not None and await asyncio.to_thread(bot_creators.is_own_thread, cfg, slot)
    attested = bool(key) and await asyncio.to_thread(session_key_is_attested, request, key)
    return _Call(state, cfg, slot, body, name, own, attested)


def _require_bot_thread(call: _Call) -> None:
    if not call.own_thread:
        raise bot_creators.BotCreatorError(
            "only a Bot's own thread may do this", code=bot_creators.NOT_CREATOR
        )
    if not call.attested:
        raise bot_creators.BotCreatorError(
            "the caller's session key is not attested", code="caller_unattested"
        )


async def _open_thread(request: web.Request, call: _Call) -> tuple[str | None, str]:
    """``(thread key, "")``, or ``(None, why)`` when the child's thread did not open."""
    from kiro_crew.dashboard.handlers.members import open_member_thread

    try:
        cfg = await asyncio.to_thread(KiroCrewConfig.load)
        slug = members_mod.member_slug(call.name, cfg)
        answer = await open_member_thread(
            call.state,
            slug,
            caller="bot_creators",
            origin=request_slot_origin(request.get("app", "")),
        )
        opened = json.loads(answer.text or "{}")
    except Exception as exc:
        logger.warning("bot_creators: could not open the thread of %r", call.name, exc_info=True)
        return None, type(exc).__name__
    finally:
        # After the open, so the snapshot holds the thread's binding.
        await bot_creators.refresh(force=True)
    if answer.status != 200:
        return None, str(opened.get("code") or opened.get("error") or answer.status)
    if opened.get("member") != call.name:
        return None, "member_pin_mismatch"
    return str(opened["slot_key"]), ""


async def api_bot_creators_intent(request: web.Request) -> web.Response:
    """Before a create: may this caller create it, and with what workspace and mode."""
    try:
        call = await _read(request)
        kiro_agent = _text(call.body, "kiro_agent")
        if not call.own_thread:
            # A key that names no Bot's thread grants nothing, attested or not.
            return web.json_response({"bot_caller": False})
        _require_bot_thread(call)
        intent = await asyncio.to_thread(
            bot_creators.make_intent, call.cfg, call.slot, call.name, kiro_agent
        )
    except bot_creators.BotCreatorError as exc:
        return _refuse(exc.message, exc.code, exc.status)
    return web.json_response(
        {
            "bot_caller": True,
            "workspace": intent.workspace,
            "approval_mode": intent.approval_mode,
        }
    )


async def api_bot_creators_record(request: web.Request) -> web.Response:
    """After a create: record the caller as the creator and open the child's thread."""
    try:
        call = await _read(request)
        _require_bot_thread(call)
        await asyncio.to_thread(bot_creators.record_child, call.cfg, call.slot, call.name)
    except bot_creators.BotCreatorError as exc:
        return _refuse(exc.message, exc.code, exc.status)
    thread, reason = await _open_thread(request, call)
    return web.json_response({"ok": True, "thread": thread, "reason": reason})


async def api_bot_creators_open(request: web.Request) -> web.Response:
    """Reopen the thread of a child the caller's Bot created."""
    try:
        call = await _read(request)
        _require_bot_thread(call)
        await asyncio.to_thread(bot_creators.require_creator, call.cfg, call.slot, call.name)
    except bot_creators.BotCreatorError as exc:
        return _refuse(exc.message, exc.code, exc.status)
    thread, reason = await _open_thread(request, call)
    if thread is None:
        return _refuse(f"the thread did not open: {reason}", "thread_not_opened", 409)
    return web.json_response({"ok": True, "thread": thread})
