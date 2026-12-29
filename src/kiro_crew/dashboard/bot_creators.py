"""Which Bot created which Bot, and what that lets the two do to each other.

A Bot that creates another Bot (``kirocrew agent create`` from its own thread) is
recorded as its creator in ``<crew home>/bot_creators.json``. The record lets the
creator ``send``, ``read``, ``summary``, ``status``, ``close`` and ``stop`` the
child's own thread, and ``pause`` and ``resume`` it (kirodotdev/KiroCrew#62383), and
lets the child ``send`` to its creator. Nothing else.

The gateway is the only writer of a new entry (:func:`make_intent`, then
:func:`record_child`). Each entry carries a MAC under a subkey of the SEL trust
root, so a plain edit of the file is dropped on load. The session-control fence
runs without IO, so it reads a published snapshot (:func:`refresh`).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kiro_crew import members as members_mod
from kiro_crew import platform_compat
from kiro_crew.atomic_write import atomic_write
from kiro_crew.config.loader import KiroCrewConfig, _config_fingerprint
from kiro_crew.config.paths import config_dir
from kiro_crew.config.sections_agent_fields import MEMBER_APPROVAL_MODES
from kiro_crew.platform_lock_compat import file_lock
from kiro_crew.sel import sel
from kiro_crew.session_pid_sig import _load_hmac_key

logger = logging.getLogger(__name__)

RECORD_FILE_NAME = "bot_creators.json"
RECORD_VERSION = 1
_MAC_DOMAIN = b"kirocrew.bot_creators.v1"

#: How long after its intent a create may still be recorded, on the gateway's clock.
INTENT_TTL_SECS = 120.0
#: Bot-to-Bot sends allowed per (sender, target) pair in one window.
SEND_CAP = 20
SEND_CAP_WINDOW_SECS = 3600.0

#: The verbs a creator may run on its child's thread.
CREATOR_VERBS = frozenset({"send", "read", "summary", "status", "close", "stop", "pause", "resume"})
#: The verbs a child may run on its creator's thread.
CHILD_VERBS = frozenset({"send"})
#: Verbs that move a session's manager: refused as ``not_manager`` between a pair.
_MANAGER_VERBS = frozenset({"handoff", "adopt", "release"})

NOT_CREATOR = "not_creator"
CHILD_AGENT_NOT_ALLOWED = "child_agent_not_allowed"
NOT_MANAGER = "not_manager"
#: A Bot's resume of a pause the person (or another Bot) made.
NOT_PAUSER = "not_pauser"

_SIGNED_FIELDS = (
    "creator",
    "creator_member_id",
    "creator_memory_store",
    "member_id",
    "memory_store",
    "created_at",
)


class BotCreatorError(Exception):
    """A refused create, record or reopen: *code* is stable, *status* is the HTTP one."""

    def __init__(self, message: str, *, code: str, status: int = 403) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


@dataclass(frozen=True)
class Entry:
    name: str
    creator: str
    creator_member_id: str
    creator_memory_store: str
    member_id: str
    memory_store: str
    created_at: str


@dataclass(frozen=True)
class BotFacts:
    member_id: str
    memory_store: str
    kiro_agent: str


@dataclass(frozen=True)
class Snapshot:
    """What the synchronous fence reads. Replaced whole, never edited."""

    records: Mapping[str, Entry] = field(default_factory=dict)
    bots: Mapping[str, BotFacts] = field(default_factory=dict)
    threads: Mapping[str, str] = field(default_factory=dict)
    allowlist: frozenset[str] = frozenset()
    child_slugs: tuple[str, ...] = ()


# ── The record file ──────────────────────────────────────────────────────────


def record_path() -> Path:
    return config_dir() / RECORD_FILE_NAME


def _mac(key: bytes, entry: Entry) -> str:
    subkey = hmac.new(key, _MAC_DOMAIN, hashlib.sha256).digest()
    values = asdict(entry)
    # JSON, so a separator inside a value can never move a field boundary.
    message = json.dumps([entry.name, *(values[f] for f in _SIGNED_FIELDS)])
    return hmac.new(subkey, message.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def _read_raw() -> dict[str, Any]:
    """The file's ``bots`` map as written, ``{}`` when absent or unusable."""
    try:
        data = json.loads(record_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("%s is unreadable or not JSON; no creator records", RECORD_FILE_NAME)
        return {}
    bots = data.get("bots") if isinstance(data, dict) else None
    if not isinstance(bots, dict) or data.get("version") != RECORD_VERSION:
        logger.warning("%s has an unknown shape or version; no creator records", RECORD_FILE_NAME)
        return {}
    return bots


def load_records() -> dict[str, Entry]:
    """Every entry that reads, verifies and is neither a self nor a grandchild one."""
    raw = _read_raw()
    if not raw:
        return {}
    key = _load_hmac_key()
    if key is None:
        logger.warning("no trust-root key; creator records cannot be verified")
        return {}
    out: dict[str, Entry] = {}
    for name, value in raw.items():
        if not isinstance(value, dict):
            continue
        fields = [value.get(f) for f in _SIGNED_FIELDS]
        mac = value.get("mac")
        if not all(isinstance(v, str) and v for v in fields) or not isinstance(mac, str):
            logger.warning("creator record for %r is incomplete; dropped", name)
            continue
        entry = Entry(name, *map(str, fields))
        if not hmac.compare_digest(_mac(key, entry).encode(), mac.encode("utf-8", "replace")):
            logger.warning("creator record for %r fails its MAC; dropped", name)
            continue
        if entry.creator == name:
            logger.warning("creator record for %r names itself; dropped", name)
            continue
        out[name] = entry

    def _is_grandchild(entry: Entry) -> bool:
        parent = out.get(entry.creator)
        return parent is not None and (parent.member_id, parent.memory_store) == (
            entry.creator_member_id,
            entry.creator_memory_store,
        )

    return {name: entry for name, entry in out.items() if not _is_grandchild(entry)}


def _rewrite(edit) -> None:
    """Apply *edit* to the file's ``bots`` map under a file lock. Blocking."""
    path = record_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with platform_compat.open_lock_file(Path(f"{path}.lock")) as fd, file_lock(fd, required=True):
        bots = _read_raw()
        if edit(bots):
            document = {"version": RECORD_VERSION, "bots": bots}
            atomic_write(path, json.dumps(document, indent=2) + "\n", fsync=True, mode=0o600)


def write_entry(entry: Entry) -> None:
    """Sign *entry* and store it, replacing any entry under its name. Blocking."""
    key = _load_hmac_key()
    if key is None:
        raise BotCreatorError(
            "no trust-root key to sign the record with", code="record_unsigned", status=503
        )
    value = asdict(entry)
    value.pop("name")
    value["mac"] = _mac(key, entry)

    def _put(bots: dict) -> bool:
        bots[entry.name] = value
        return True

    _rewrite(_put)


def remove_entry(name: str) -> None:
    """Drop the entry of the deleted Bot *name*, if it has one. Blocking."""
    if not record_path().exists():
        return
    _rewrite(lambda bots: bots.pop(name, None) is not None)


# ── The snapshot ─────────────────────────────────────────────────────────────

_snapshot = Snapshot()
_stamp: tuple | None = None
_refresh_lock = threading.Lock()


def _file_stamp(path: Path) -> tuple:
    try:
        st = path.stat()
    except OSError:
        return ()
    return (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)


def _current_stamp(child_slugs: tuple[str, ...]) -> tuple:
    bindings = []
    for slug in child_slugs:
        try:
            bindings.append(_file_stamp(members_mod.dm_binding_path(slug)))
        except (OSError, ValueError):
            bindings.append(())
    return (str(record_path()), _file_stamp(record_path()), _config_fingerprint(), tuple(bindings))


def _bot_facts(record: Any) -> BotFacts:
    return BotFacts(
        str(getattr(record, "member_id", "") or ""),
        str(getattr(record, "memory_store", "") or ""),
        str(getattr(record, "kiro_agent", "") or ""),
    )


def bound_thread_key(cfg: Any, name: str) -> str:
    """The slot key of *name*'s DM-bound thread, ``""`` when it has none. Blocking."""
    try:
        slug = members_mod.member_slug(name, cfg)
    except ValueError:
        return ""
    binding = members_mod.read_dm_binding(slug)
    if binding is None or binding.get("member") != name:
        return ""
    return str(binding.get("slot_key") or "")


def _build() -> Snapshot:
    records = load_records()
    if not records:
        return Snapshot()
    cfg = KiroCrewConfig.load()
    names = set(records) | {entry.creator for entry in records.values()}
    bots = {name: _bot_facts(cfg.agents[name]) for name in names if name in cfg.agents}
    threads = {name: key for name in bots if (key := bound_thread_key(cfg, name))}
    child_slugs = []
    for name in sorted(records):
        if name in cfg.agents:
            try:
                child_slugs.append(members_mod.member_slug(name, cfg))
            except ValueError:
                continue
    return Snapshot(
        records=records,
        bots=bots,
        threads=threads,
        allowlist=frozenset(cfg.agent.child_bot_agents),
        child_slugs=tuple(child_slugs),
    )


def _refresh_sync(force: bool) -> None:
    global _snapshot, _stamp
    with _refresh_lock:
        if not force and _stamp is not None and _current_stamp(_snapshot.child_slugs) == _stamp:
            return
        try:
            # Stamped before the read, so a write that lands during it rebuilds again.
            before = _current_stamp(_snapshot.child_slugs)
            built = _build()
            after = _current_stamp(built.child_slugs)
        except Exception:
            logger.warning("creator-record snapshot failed; no creator reach", exc_info=True)
            _snapshot, _stamp = Snapshot(), None
            return
        _snapshot = built
        _stamp = after if before == after else None


async def refresh(*, force: bool = False) -> None:
    """Rebuild the snapshot off the loop when a file it reads changed, or when *force*."""
    await asyncio.to_thread(_refresh_sync, force)


def snapshot() -> Snapshot:
    return _snapshot


def reset_for_tests() -> None:
    global _snapshot, _stamp
    _snapshot, _stamp = Snapshot(), None
    _intents.clear()
    _sends.clear()


# ── Reach ────────────────────────────────────────────────────────────────────


def is_bot_thread(slot: Any) -> bool:
    """Whether *slot* is in Bot-thread mode, whoever it belongs to."""
    return getattr(slot, "mode", "") == members_mod.DM_SLOT_MODE


def _own_thread_bot(snap: Snapshot, slot: Any) -> str:
    """The Bot whose own DM-bound thread *slot* is, else ``""``."""
    from kiro_crew.dashboard.mate_thread_wakes import is_crewmate_thread

    if not is_crewmate_thread(slot):
        return ""
    return slot.agent if snap.threads.get(slot.agent) == slot.key else ""


def _paired(snap: Snapshot, creator: str, child: str) -> bool:
    """Whether a record whose identities are both live says *creator* made *child*."""
    entry = snap.records.get(child)
    if entry is None or entry.creator != creator:
        return False
    made, maker = snap.bots.get(child), snap.bots.get(creator)
    return (
        made is not None
        and maker is not None
        and (made.member_id, made.memory_store) == (entry.member_id, entry.memory_store)
        and (maker.member_id, maker.memory_store)
        == (entry.creator_member_id, entry.creator_memory_store)
    )


def refusal(caller_slot: Any, target_slot: Any, operation: str) -> str | None:
    """Why *caller_slot* may not run *operation* on the Bot thread *target_slot*, or ``None``."""
    snap = _snapshot
    caller = _own_thread_bot(snap, caller_slot)
    target = _own_thread_bot(snap, target_slot)
    if not caller or not target:
        return NOT_CREATOR
    if _paired(snap, caller, target):
        child, verbs = target, CREATOR_VERBS
    elif _paired(snap, target, caller):
        child, verbs = caller, CHILD_VERBS
    else:
        return NOT_CREATOR
    if snap.bots[child].kiro_agent not in snap.allowlist:
        return CHILD_AGENT_NOT_ALLOWED
    if operation in verbs:
        return None
    return NOT_MANAGER if child == target and operation in _MANAGER_VERBS else NOT_CREATOR


def reaches(caller_slot: Any, target_slot: Any, operation: str) -> bool:
    return refusal(caller_slot, target_slot, operation) is None


def children_of(caller_slot: Any) -> dict[str, tuple[str, bool]]:
    """The Bots *caller_slot* created: thread key to (name, agent still allowed)."""
    snap = _snapshot
    caller = _own_thread_bot(snap, caller_slot)
    if not caller:
        return {}
    return {
        key: (name, snap.bots[name].kiro_agent in snap.allowlist)
        for name in snap.records
        if _paired(snap, caller, name) and (key := snap.threads.get(name))
    }


def is_child_of(sender_slot: Any, target_slot: Any) -> str:
    """The child Bot's name when *sender_slot* is writing to its creator, else ``""``."""
    snap = _snapshot
    sender = _own_thread_bot(snap, sender_slot)
    target = _own_thread_bot(snap, target_slot)
    return sender if sender and target and _paired(snap, target, sender) else ""


# ── The send cap ─────────────────────────────────────────────────────────────

_sends: dict[tuple[str, str], list[float]] = {}


def reserve_send(sender: str, target: str) -> float | None:
    """Take one place in the pair's hourly count, or ``None`` when it is full.

    Synchronous, so the check and the reservation are one step on the event loop.
    """
    now = time.monotonic()
    taken = [t for t in _sends.get((sender, target), ()) if now - t < SEND_CAP_WINDOW_SECS]
    _sends[(sender, target)] = taken
    if len(taken) >= SEND_CAP:
        return None
    taken.append(now)
    return now


def release_send(sender: str, target: str, place: float) -> None:
    """Give back a place whose send never was queued or delivered."""
    try:
        _sends.get((sender, target), []).remove(place)
    except ValueError:
        pass


# ── Create, record, reopen ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Intent:
    creator: str
    caller_key: str
    name: str
    kiro_agent: str
    workspace: str
    approval_mode: str
    made: float


_intents: dict[tuple[str, str], Intent] = {}


def child_approval_mode() -> str:
    """The mode a new child starts in: the owner's default, else ``normal``. MAY BLOCK.

    Never ``""``: an empty member mode opens the thread in Trust.
    """
    from kiro_crew.approval_mode_policy import ensure_resolved, session_mode_permitted
    from kiro_crew.dashboard.chat_default_mode import configured_mode

    try:
        ensure_resolved()
        mode = configured_mode(KiroCrewConfig.load())
        if mode in MEMBER_APPROVAL_MODES and session_mode_permitted(mode):
            return mode
    except Exception:
        logger.warning("could not read the default approval mode; using normal", exc_info=True)
    return "normal"


def is_own_thread(cfg: Any, slot: Any) -> bool:
    """Whether *slot* is the DM-bound thread of the Bot it carries. Blocking."""
    from kiro_crew.dashboard.mate_thread_wakes import is_crewmate_thread

    return (
        is_crewmate_thread(slot)
        and slot.agent in cfg.agents
        and bound_thread_key(cfg, slot.agent) == slot.key
    )


def _is_child(records: Mapping[str, Entry], cfg: Any, name: str) -> bool:
    entry = records.get(name)
    if entry is None:
        return False
    facts = _bot_facts(cfg.agents[name])
    return (facts.member_id, facts.memory_store) == (entry.member_id, entry.memory_store)


def _creator_workspace(cfg: Any, creator: str) -> str:
    # A blank binding resolves to the default workspace; saved blank on a child it
    # would instead provision the child a workspace of its own.
    return cfg.agents[creator].workspace or cfg.default_workspace


def make_intent(cfg: Any, slot: Any, name: str, kiro_agent: str) -> Intent:
    """Hold an intent to create *name* for the Bot whose own thread is *slot*.

    MAY BLOCK (file reads and a policy wait): call it off the event loop.
    """
    creator = slot.agent
    records = load_records()
    if _is_child(records, cfg, creator):
        raise BotCreatorError(
            "a Bot that another Bot created cannot create Bots", code="no_grandchildren"
        )
    if name in cfg.agents:
        raise BotCreatorError(f"agent '{name}' already exists", code="name_exists", status=409)
    if kiro_agent not in cfg.agent.child_bot_agents:
        raise BotCreatorError(
            f"'{kiro_agent}' is not on agent.child_bot_agents, the agents a Bot may "
            "create Bots with",
            code=CHILD_AGENT_NOT_ALLOWED,
        )
    now = time.monotonic()
    for key in [k for k, v in _intents.items() if now - v.made > INTENT_TTL_SECS]:
        _intents.pop(key, None)
    intent = Intent(
        creator=creator,
        caller_key=slot.key,
        name=name,
        kiro_agent=kiro_agent,
        workspace=_creator_workspace(cfg, creator),
        approval_mode=child_approval_mode(),
        made=now,
    )
    _intents[(creator, name)] = intent
    return intent


def record_child(cfg: Any, slot: Any, name: str) -> Entry:
    """Record *name*, just created, as the child of the Bot on *slot*. Blocking."""
    creator = slot.agent
    intent = _intents.get((creator, name))
    if intent is None or intent.caller_key != slot.key:
        raise BotCreatorError(f"no create of '{name}' was announced", code="no_intent")
    if time.monotonic() - intent.made > INTENT_TTL_SECS:
        _intents.pop((creator, name), None)
        raise BotCreatorError(f"the create of '{name}' took too long", code="intent_expired")
    child = cfg.agents.get(name)
    if child is None or (child.workspace, child.kiro_agent, child.approval_mode) != (
        intent.workspace,
        intent.kiro_agent,
        intent.approval_mode,
    ):
        raise BotCreatorError(
            f"'{name}' does not have the workspace, agent and mode the create announced",
            code="row_mismatch",
            status=409,
        )
    made, maker = _bot_facts(child), _bot_facts(cfg.agents[creator])
    entry = Entry(
        name=name,
        creator=creator,
        creator_member_id=maker.member_id,
        creator_memory_store=maker.memory_store,
        member_id=made.member_id,
        memory_store=made.memory_store,
        created_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    if not all(asdict(entry).values()):
        raise BotCreatorError("a Bot has no member id or memory store", code="no_identity")
    write_entry(entry)
    _intents.pop((creator, name), None)
    try:
        sel().log_api_access(
            caller=creator,
            operation="bot_creator_record",
            outcome="allowed",
            source="bot_creators",
            resources=f"bot={name}",
        )
    except Exception:  # pragma: no cover - audit only; reach never reads the SEL
        logger.debug("SEL audit for bot_creator_record failed", exc_info=True)
    return entry


def require_creator(cfg: Any, slot: Any, name: str) -> None:
    """Refuse unless the Bot on *slot* is the recorded, still-live creator of *name*."""
    entry = load_records().get(name)
    creator = slot.agent
    if entry is not None and entry.creator == creator and name in cfg.agents:
        made, maker = _bot_facts(cfg.agents[name]), _bot_facts(cfg.agents[creator])
        if (made.member_id, made.memory_store) == (entry.member_id, entry.memory_store) and (
            maker.member_id,
            maker.memory_store,
        ) == (entry.creator_member_id, entry.creator_memory_store):
            return
    raise BotCreatorError(f"'{name}' is not a Bot this one created", code=NOT_CREATOR)
