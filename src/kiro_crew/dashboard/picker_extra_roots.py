"""Extra folders the composer's ``@`` picker searches beside a chat's project.

``files.picker_extra_roots`` (``config/sections_files.py``) maps a project folder to
up to two other folders, for example a notes vault the agent reads but that cannot
be the project itself. ``GET /api/file-search?extra_roots=1`` (the ``@`` picker
only) adds hits from those folders' name indexes to the project's own hits. Nothing
in an extra folder is read: its index holds names, sizes and dates.

An extra folder costs the project's search as little as it can, and never breaks it:

* The map is read through :func:`kiro_crew.config.load_memo.memoized`, off the loop.
* A project's entry is matched by spelling only, so no other project's key is ever
  touched on the disk.
* Each extra folder is resolved by its own probe, bounded at
  :data:`RESOLVE_BOUND_SECS`. The probe is untracked (``stall_path=""``), so a
  stalled extra folder never counts toward the wedge guard of the project's mount;
  instead :data:`_INFLIGHT` lets at most one probe per folder run at a time, so a
  dead mount holds at most one probe worker per configured folder.
* Extra folders are served from a ready index only, never walked, and offer files
  only. A folder whose index is still building adds nothing to that search; one that
  is truncated, walk-only or over :data:`EXTRA_ROOT_MAX_ENTRIES` is warned once and
  not re-ensured until the config changes.

See ``docs/system-specs/modules/file-search.md`` ("Extra roots").
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from kiro_crew.config.loader_config import KiroCrewConfig
    from kiro_crew.dashboard.file_index import FileIndex, FileIndexRegistry

logger = logging.getLogger(__name__)

#: The most extra folders one project's entry may name; the rest are ignored.
MAX_EXTRA_ROOTS_PER_PROJECT = 2
#: An extra folder whose index holds more entries adds nothing: each keystroke scans
#: every entry of every extra index (about 2.8 us each) while holding the GIL.
EXTRA_ROOT_MAX_ENTRIES = 20_000
#: How long one search waits for an extra folder to resolve before going on without it.
RESOLVE_BOUND_SECS = 0.25
#: Bound on the remembered over-cap folders and warnings, so a long-lived gateway
#: does not keep one entry per config edit forever.
_MAX_REMEMBERED = 256

_LOCK = threading.Lock()
_WARNED: set[tuple[str, str]] = set()
_OVER_CAP: set[tuple[str, tuple]] = set()


class _Token:
    """One submitted resolve of one extra folder; both flags change under ``_LOCK``."""

    __slots__ = ("started", "abandoned")

    def __init__(self) -> None:
        self.started = False
        self.abandoned = False


#: Folder -> the token of the resolve now submitted for it.
_INFLIGHT: dict[str, _Token] = {}


def _warn_once(entry: str, reason: str) -> None:
    """Log one WARNING per (folder, reason) per process."""
    with _LOCK:
        if (entry, reason) in _WARNED:
            return
        if len(_WARNED) >= _MAX_REMEMBERED:
            _WARNED.clear()
        _WARNED.add((entry, reason))
    logger.warning("files.picker_extra_roots: %s ignored: %s", entry, reason)


def _norm(path: str) -> str:
    """``~`` expanded and normalized; reads ``HOME``, which is fixed for the process."""
    return os.path.normpath(os.path.expanduser(path))


def derive_extra_roots(cfg: "KiroCrewConfig") -> dict[str, tuple[str, ...]]:
    """The configured map, interpreted: normalized project -> normalized extra folders.

    Pure apart from ``~`` expansion. Drops a relative key or folder and every folder
    past :data:`MAX_EXTRA_ROOTS_PER_PROJECT`, each with one warning.
    """
    out: dict[str, tuple[str, ...]] = {}
    for key, values in cfg.files.picker_extra_roots.items():
        project = _norm(key)
        if not os.path.isabs(project):
            _warn_once(key, "the project folder is not an absolute path")
            continue
        kept: list[str] = list(out.get(project, ()))
        for value in values:
            folder = _norm(value)
            if not os.path.isabs(folder):
                _warn_once(value, "not an absolute path")
            elif len(kept) >= MAX_EXTRA_ROOTS_PER_PROJECT:
                _warn_once(value, f"more than {MAX_EXTRA_ROOTS_PER_PROJECT} extra folders")
            elif folder not in kept:
                kept.append(folder)
        if kept:
            out[project] = tuple(kept)
    return out


def _configured() -> tuple[dict[str, tuple[str, ...]], tuple]:
    """The interpreted map and the config signature it was read under. Blocking."""
    from kiro_crew.config import load_memo
    from kiro_crew.config.loader_config import KiroCrewConfig

    mapping = load_memo.memoized(
        "files.picker_extra_roots", KiroCrewConfig.load, derive_extra_roots
    )
    return mapping, load_memo.config_signature()


def match_project(
    mapping: dict[str, tuple[str, ...]], raw_project: str, resolved_project: str
) -> tuple[str, ...]:
    """The extra folders of the entry whose key spells the project, or ``()``."""
    for candidate in (resolved_project, _norm(raw_project) if raw_project else ""):
        if candidate and candidate in mapping:
            return mapping[candidate]
    return ()


def _resolve_extra_root(root: str, token: _Token) -> tuple[str, bool, bool] | None:
    """Worker side of one resolve: ``(realpath, is_dir, is_sensitive)``, or ``None``
    when the handler abandoned the call before it started. The lock is never held
    across a filesystem call."""
    with _LOCK:
        if token.abandoned:
            return None
        token.started = True
    try:
        from kiro_crew.security import is_sensitive_path

        real = os.path.realpath(root)
        is_dir = os.path.isdir(real)
        return real, is_dir, is_dir and is_sensitive_path(real)
    finally:
        with _LOCK:
            if _INFLIGHT.get(root) is token:
                del _INFLIGHT[root]


async def _resolve(root: str, run_probe: Callable) -> tuple[str, bool, bool] | None:
    """Resolve one extra folder within :data:`RESOLVE_BOUND_SECS`, or give up on it.

    Skips *root* without taking a worker while an earlier resolve of it still runs.
    On any exit without a result the token is abandoned, and *root* is released
    here when no worker started it (a refused or reclaimed queued call never runs,
    so its ``finally`` never will).
    """
    token = _Token()
    with _LOCK:
        if root in _INFLIGHT:
            return None
        _INFLIGHT[root] = token
    try:
        return await asyncio.wait_for(
            run_probe(_resolve_extra_root, root, token, stall_path=""), RESOLVE_BOUND_SECS
        )
    except BaseException as exc:
        with _LOCK:
            token.abandoned = True
            if not token.started and _INFLIGHT.get(root) is token:
                del _INFLIGHT[root]
        if not isinstance(exc, Exception):
            raise
        logger.debug("files.picker_extra_roots: %s skipped for this search: %r", root, exc)
        return None


def _within(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


async def extra_indexes(
    registry: "FileIndexRegistry", project: str, raw_project: str, run_probe: Callable
) -> tuple[list["FileIndex"], int]:
    """The ready indexes of *project*'s extra folders, and how many are configured.

    *project* is the resolved project folder, *raw_project* the ``?project=`` value as
    sent, *run_probe* the file API's ``_run_path_probe``. Never raises for an extra
    folder: each problem drops that folder from this search only.
    """
    try:
        mapping, signature = await asyncio.to_thread(_configured)
    except Exception as exc:  # noqa: BLE001 - a config read must not fail the search
        logger.debug("files.picker_extra_roots: config not read: %r", exc)
        return [], 0
    folders = match_project(mapping, raw_project, project)
    indexes: list[FileIndex] = []
    seen: set[str] = set()
    # Resolved together, so two stalled folders cost one bound, not two.
    resolutions = await asyncio.gather(*(_resolve(folder, run_probe) for folder in folders))
    for folder, resolved in zip(folders, resolutions):
        if resolved is None:
            continue
        real, is_dir, sensitive = resolved
        if not is_dir:
            _warn_once(folder, "not a folder")
            continue
        if sensitive:
            _warn_once(folder, "a sensitive folder")
            continue
        if _within(real, project) or _within(project, real):
            _warn_once(folder, "the same as, inside, or around the project folder")
            continue
        if real in seen:
            continue
        seen.add(real)
        with _LOCK:
            if (real, signature) in _OVER_CAP:
                continue
        idx = await registry.ensure_canonical(real)
        if idx is None and not registry.is_walk_only(real):
            continue  # first build still running
        if idx is None or not idx.usable or idx.entry_count > EXTRA_ROOT_MAX_ENTRIES:
            # Truncated, walk-only or over the cap: none of these serves rows, so
            # stop re-ensuring it (which would keep it most-recent in the shared
            # index cache) until the config changes.
            with _LOCK:
                if len(_OVER_CAP) >= _MAX_REMEMBERED:
                    _OVER_CAP.clear()
                _OVER_CAP.add((real, signature))
            too_big = idx is not None and (
                idx.entry_count > EXTRA_ROOT_MAX_ENTRIES
                or (idx.truncated and not registry.is_walk_only(real))
            )
            _warn_once(
                folder,
                (
                    f"more than {EXTRA_ROOT_MAX_ENTRIES} entries"
                    if too_big
                    else "its index could not be built (slow or failing folder)"
                ),
            )
            continue
        indexes.append(idx)
    return indexes, len(folders)


def search_extra(
    indexes: list["FileIndex"], query: str, scorer: Callable, max_results: int, kinds: str
) -> list[dict]:
    """Every extra index's file hits for *query*, each with its ``_score``. Blocking.

    Files only: a picked folder becomes a folder reference resolved against the
    project, which an outside folder is not.
    """
    hits: list[dict] = []
    if kinds == "dirs":
        return hits
    for idx in indexes:
        hits.extend(idx.search(query, scorer, max_results, "files"))
    return hits
