"""Config, threads and records for the Bot-creator tests."""

from __future__ import annotations

import json

import pytest

from kiro_crew import members
from kiro_crew.config.paths import config_dir
from kiro_crew.dashboard import bot_creators
from kiro_crew.dashboard.chat_utils import slot_history_key

CREATOR = "cos-bot"
CHILD = "tcom-bot"
OTHER = "research-bot"
PRESET = "child-preset"

_STORES = {CREATOR: "s-cos", CHILD: "s-tcom", OTHER: "s-research"}


@pytest.fixture(name="_bot_creator_state", autouse=True)
def _bot_creator_state_fixture(_floor_monkeypatch):
    """A fixed signing key and an empty snapshot, intents and send counts."""
    _floor_monkeypatch.setattr(bot_creators, "_load_hmac_key", lambda: b"k" * 32)
    bot_creators.reset_for_tests()
    yield
    bot_creators.reset_for_tests()


def write_config(
    *, child_agent: str = PRESET, allowlist=None, creator_store: str = "", without=()
) -> None:
    stores = dict(_STORES)
    if creator_store:
        stores[CREATOR] = creator_store

    def _row(name: str, agent: str) -> dict:
        return {
            "member_id": name,
            "memory_store": stores[name],
            "kiro_agent": agent,
            "workspace": "default",
        }

    data = {
        "agent": {"child_bot_agents": [PRESET] if allowlist is None else allowlist},
        "agents": {
            "default": {"kiro_agent": "kirocrew", "workspace": "default"},
            CREATOR: _row(CREATOR, "auto-sa"),
            CHILD: _row(CHILD, child_agent),
            OTHER: _row(OTHER, PRESET),
        },
        "default_agent": "default",
        "workspaces": {"default": {"dir": "workspace"}},
        "memory_stores": {"default": {}, **{s: {} for s in stores.values()}},
    }
    for name in without:
        data["memory_stores"].pop(data["agents"].pop(name)["memory_store"])
    (config_dir() / "config.json").write_text(json.dumps(data), encoding="utf-8")


def bot_thread(state, name: str):
    """*name*'s own thread: the slot its DM binding names."""
    key = members.member_slot_key(name)
    members.write_dm_binding(name, member=name, slot_key=key)
    slot = state.get_or_create_slot(key, agent=name, mode=members.DM_SLOT_MODE)
    slot.workspace = "default"
    return slot


def key_of(slot) -> str:
    return slot_history_key(slot)


def record(child: str, creator: str, **overrides: str) -> None:
    values = {
        "name": child,
        "creator": creator,
        "creator_member_id": creator,
        "creator_memory_store": _STORES[creator],
        "member_id": child,
        "memory_store": _STORES[child],
        "created_at": "2026-12-28T09:00:00Z",
    }
    values.update(overrides)
    bot_creators.write_entry(bot_creators.Entry(**values))
