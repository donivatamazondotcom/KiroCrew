"""``/api/file-search?extra_roots=1``: the @ picker's ``files.picker_extra_roots`` folders.

The extra folders add hits from their ready name indexes only, never from a walk,
and each problem with one (stalled, missing, sensitive, overlapping, over the entry
cap) drops it from that search without slowing or failing the project's own rows.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from dashboard_owner_helpers import as_owner

from kiro_crew.config.sections_files import FilesConfig
from kiro_crew.dashboard import picker_extra_roots as per
from kiro_crew.dashboard.file_index import FileIndex
from kiro_crew.dashboard.handlers import api_file_search


@pytest.fixture(autouse=True)
def _fresh_module_state():
    per._INFLIGHT.clear()
    per._OVER_CAP.clear()
    per._WARNED.clear()
    yield
    per._INFLIGHT.clear()
    per._OVER_CAP.clear()
    per._WARNED.clear()


@pytest.fixture()
def mock_sel():
    with patch("kiro_crew.dashboard.handlers.sel") as m:
        m.return_value = MagicMock()
        yield m.return_value


async def _built(root) -> FileIndex:
    idx = FileIndex(os.path.realpath(str(root)))
    await idx.build()
    return idx


def _app(project_idx=None, extra=None) -> web.Application:
    """*project_idx*: the project's index (``None`` walks). *extra*: root -> index."""
    extra = extra or {}
    app = web.Application()
    app.router.add_get("/api/file-search", api_file_search)
    state = MagicMock()
    state.file_indexes.ensure = AsyncMock(return_value=project_idx)

    async def _ensure_canonical(root):
        return extra.get(root)

    state.file_indexes.ensure_canonical = AsyncMock(side_effect=_ensure_canonical)
    state.owner_id = ""
    app["state"] = state
    return as_owner(app)


def _config(mapping):
    """Patch the config read to *mapping* (raw, as in config.json)."""
    cfg = MagicMock()
    cfg.files = FilesConfig.from_raw({"picker_extra_roots": mapping})
    return patch.object(per, "_configured", lambda: (per.derive_extra_roots(cfg), ("sig",)))


async def _search(app, q, project, flag=True):
    params = {"q": q, "project": str(project)}
    if flag:
        params["extra_roots"] = "1"
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/api/file-search", params=params)
        return resp.status, await resp.json()


def _tree(tmp_path):
    project = tmp_path / "proj"
    vault = tmp_path / "vault"
    project.mkdir()
    vault.mkdir()
    (project / "readme.md").write_text("x")
    (vault / "kiro crew trial setup.md").write_text("y")
    return project, vault


@pytest.mark.asyncio
async def test_extra_root_hit_is_returned_and_root_stays_the_project(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    vidx = await _built(vault)
    with _config({str(project): [str(vault)]}):
        status, data = await _search(
            _app(await _built(project), {vidx.root: vidx}), "crew trial", project
        )
    assert status == 200
    assert data["root"] == os.path.realpath(str(project))
    assert [r["path"] for r in data["results"]] == [
        os.path.join(vidx.root, "kiro crew trial setup.md")
    ]


@pytest.mark.asyncio
async def test_no_flag_answers_as_today(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    vidx = await _built(vault)
    app = _app(await _built(project), {vidx.root: vidx})
    with _config({str(project): [str(vault)]}):
        _, data = await _search(app, "crew trial", project, flag=False)
    assert data["results"] == []
    app["state"].file_indexes.ensure_canonical.assert_not_called()


@pytest.mark.asyncio
async def test_unconfigured_project_never_probes_an_extra_root(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    with _config({str(other): [str(vault)]}), patch.object(per, "_resolve", AsyncMock()) as resolve:
        _, data = await _search(_app(await _built(project)), "readme", project)
    resolve.assert_not_called()
    assert [r["name"] for r in data["results"]] == ["readme.md"]


@pytest.mark.asyncio
@pytest.mark.parametrize("which", ["missing", "same", "inside", "around", "sensitive"])
async def test_bad_extra_root_is_dropped_and_project_rows_stay(tmp_path, mock_sel, which):
    project, vault = _tree(tmp_path)
    (project / "sub").mkdir()
    root = {
        "missing": str(tmp_path / "nope"),
        "same": str(project),
        "inside": str(project / "sub"),
        "around": str(tmp_path),
        "sensitive": str(vault),
    }[which]
    from kiro_crew import security

    real_sensitive = security.is_sensitive_path
    vault_real = os.path.realpath(str(vault))

    def _sensitive(path, *a, **k):
        if which == "sensitive" and os.path.realpath(path) == vault_real:
            return True
        return real_sensitive(path, *a, **k)

    sensitive = patch("kiro_crew.security.is_sensitive_path", _sensitive)
    app = _app(await _built(project))
    with _config({str(project): [root]}), sensitive:
        status, data = await _search(app, "readme", project)
    assert status == 200
    assert [r["name"] for r in data["results"]] == ["readme.md"]
    app["state"].file_indexes.ensure_canonical.assert_not_called()
    assert any(entry == root for entry, _ in per._WARNED)
    mock_sel.log_api_access.assert_called_once()
    assert mock_sel.log_api_access.call_args.kwargs["outcome"] == "allowed"


@pytest.mark.asyncio
async def test_folder_symlink_inside_extra_root_is_not_descended(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "linked note.md").write_text("z")
    os.symlink(outside, vault / "link")
    vidx = await _built(vault)
    with _config({str(project): [str(vault)]}):
        _, data = await _search(
            _app(await _built(project), {vidx.root: vidx}), "linked note", project
        )
    assert all("linked note" not in r["name"] for r in data["results"])


@pytest.mark.asyncio
async def test_merge_ranks_across_roots_and_holds_the_cap(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    for n in range(20):
        (project / f"notes_aside_{n}.txt").write_text("p")
    (vault / "notes.md").write_text("v")
    vidx = await _built(vault)
    with _config({str(project): [str(vault)]}):
        _, data = await _search(_app(await _built(project), {vidx.root: vidx}), "notes", project)
    assert len(data["results"]) == 15
    assert data["results"][0]["path"] == os.path.join(vidx.root, "notes.md")


@pytest.mark.asyncio
async def test_extra_root_reaches_the_walk_path_past_the_collect_budget(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    for n in range(200):
        (project / f"ab_{n}.txt").write_text("p")
    (vault / "ab.md").write_text("v")
    vidx = await _built(vault)
    # Project index cold: the walk serves the project.
    with _config({str(project): [str(vault)]}):
        _, data = await _search(_app(None, {vidx.root: vidx}), "ab", project)
    assert os.path.join(vidx.root, "ab.md") in [r["path"] for r in data["results"]]


@pytest.mark.asyncio
async def test_unready_extra_index_keeps_the_project_indexed(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    pidx = await _built(project)
    calls = []
    real_search = FileIndex.search

    def _spy(self, *a, **k):
        calls.append(self.root)
        return real_search(self, *a, **k)

    with _config({str(project): [str(vault)]}), patch.object(FileIndex, "search", _spy):
        _, data = await _search(_app(pidx, {}), "readme", project)
    assert calls == [pidx.root]
    assert [r["name"] for r in data["results"]] == ["readme.md"]
    assert "indexed=true" in mock_sel.log_api_access.call_args.kwargs["resources"]


@pytest.mark.asyncio
async def test_stalled_extra_root_is_bounded_and_single_flight(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    release = threading.Event()
    calls = []

    def _blocking(root, token):
        # As _resolve_extra_root, with the filesystem call stalled after the start.
        with per._LOCK:
            if token.abandoned:
                return None
            token.started = True
        calls.append(root)
        try:
            release.wait(5)
            return os.path.realpath(root), True, False
        finally:
            with per._LOCK:
                if per._INFLIGHT.get(root) is token:
                    del per._INFLIGHT[root]

    app = _app(await _built(project))
    try:
        with (
            _config({str(project): [str(vault)]}),
            patch.object(per, "_resolve_extra_root", _blocking),
        ):
            for _ in range(3):
                started = time.monotonic()
                status, data = await _search(app, "readme", project)
                assert status == 200
                assert [r["name"] for r in data["results"]] == ["readme.md"]
                assert time.monotonic() - started < 2.0
            assert len(calls) == 1  # the 2nd and 3rd searches skipped the busy root
            assert str(vault) in per._INFLIGHT
            release.set()
            for _ in range(50):
                if str(vault) not in per._INFLIGHT:
                    break
                await asyncio.sleep(0.02)
            assert str(vault) not in per._INFLIGHT
    finally:
        release.set()


@pytest.mark.asyncio
async def test_busy_probe_releases_the_root(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    from kiro_crew.dashboard.handlers.files import _PathProbeBusy

    async def _busy(*a, **k):
        raise _PathProbeBusy()

    with patch.object(
        per, "_configured", lambda: ({os.path.realpath(str(project)): (str(vault),)}, ("s",))
    ):
        got = await per.extra_indexes(MagicMock(), os.path.realpath(str(project)), "", _busy)
    assert got == ([], 1)
    assert per._INFLIGHT == {}


@pytest.mark.asyncio
async def test_queued_probe_cancelled_by_the_bound_releases_the_root(tmp_path):
    never = asyncio.Event()

    async def _queued(*a, **k):  # a call no worker ever claims
        await never.wait()

    with patch.object(per, "RESOLVE_BOUND_SECS", 0.05):
        assert await per._resolve(str(tmp_path), _queued) is None
    assert per._INFLIGHT == {}
    # The next search probes it again.
    with patch.object(per, "RESOLVE_BOUND_SECS", 0.05):
        assert await per._resolve(str(tmp_path), _queued) is None


@pytest.mark.asyncio
async def test_handler_cancelled_while_queued_releases_the_root(tmp_path):
    never = asyncio.Event()

    async def _queued(*a, **k):
        await never.wait()

    task = asyncio.ensure_future(per._resolve(str(tmp_path), _queued))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert per._INFLIGHT == {}


def test_abandoned_token_never_probes_and_a_stale_finally_keeps_the_newer_token(tmp_path):
    token = per._Token()
    token.abandoned = True
    with patch("os.path.realpath", side_effect=AssertionError("probed")):
        assert per._resolve_extra_root(str(tmp_path), token) is None
    old, new = per._Token(), per._Token()
    per._INFLIGHT[str(tmp_path)] = new
    assert per._resolve_extra_root(str(tmp_path), old) is not None
    assert per._INFLIGHT[str(tmp_path)] is new


@pytest.mark.asyncio
async def test_over_cap_extra_root_adds_nothing_and_is_not_ensured_again(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    vidx = await _built(vault)
    app = _app(await _built(project), {vidx.root: vidx})
    with _config({str(project): [str(vault)]}), patch.object(per, "EXTRA_ROOT_MAX_ENTRIES", 0):
        _, first = await _search(app, "crew trial", project)
        _, second = await _search(app, "crew trial", project)
    assert first["results"] == second["results"] == []
    assert app["state"].file_indexes.ensure_canonical.await_count == 1


def test_config_keeps_well_typed_entries_as_written():
    raw = {
        "~/proj": ["~/vault", "/b", "/c", "rel"],
        "/x": "not a list",
        "/y": ["/ok", 3],
    }
    built = FilesConfig.from_raw({"picker_extra_roots": raw})
    assert built.picker_extra_roots == {"~/proj": ["~/vault", "/b", "/c", "rel"]}
    cfg = MagicMock()
    cfg.files = built
    derived = per.derive_extra_roots(cfg)
    home = os.path.expanduser("~")
    assert derived == {os.path.join(home, "proj"): (os.path.join(home, "vault"), "/b")}


def test_config_default_is_empty():
    assert FilesConfig().picker_extra_roots == {}
    assert FilesConfig.from_raw({}).picker_extra_roots == {}


@pytest.mark.asyncio
async def test_config_is_read_off_the_event_loop(tmp_path, mock_sel):
    project, _ = _tree(tmp_path)
    loop_thread = threading.get_ident()
    seen = []

    def _configured():
        seen.append(threading.get_ident())
        return {}, ("s",)

    with patch.object(per, "_configured", _configured):
        await _search(_app(await _built(project)), "readme", project)
    assert seen and seen[0] != loop_thread


@pytest.mark.asyncio
async def test_another_projects_key_is_never_probed(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    hung = str(tmp_path / "hung-disk" / "repo")
    vidx = await _built(vault)
    resolved = []
    real_resolve = per._resolve

    async def _spy(root, run_probe):
        resolved.append(root)
        return await real_resolve(root, run_probe)

    with (
        _config({hung: [str(tmp_path / "x")], str(project): [str(vault)]}),
        patch.object(per, "_resolve", _spy),
    ):
        _, data = await _search(
            _app(await _built(project), {vidx.root: vidx}), "crew trial", project
        )
    assert resolved == [os.path.normpath(str(vault))]
    assert data["results"]


@pytest.mark.asyncio
async def test_walk_only_extra_index_is_skipped_until_the_config_changes(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    vidx = await _built(vault)
    vidx._walk_only = True
    app = _app(await _built(project), {vidx.root: vidx})
    with _config({str(project): [str(vault)]}):
        _, first = await _search(app, "crew trial", project)
        _, second = await _search(app, "crew trial", project)
    assert first["results"] == second["results"] == []
    assert app["state"].file_indexes.ensure_canonical.await_count == 1
    cfg = MagicMock()
    cfg.files = FilesConfig.from_raw({"picker_extra_roots": {str(project): [str(vault)]}})
    vidx._walk_only = False
    with patch.object(per, "_configured", lambda: (per.derive_extra_roots(cfg), ("sig2",))):
        _, third = await _search(app, "crew trial", project)
    assert third["results"]


@pytest.mark.asyncio
async def test_extra_roots_offer_files_only(tmp_path, mock_sel):
    project, vault = _tree(tmp_path)
    (vault / "crew trial folder").mkdir()
    vidx = await _built(vault)
    with _config({str(project): [str(vault)]}):
        _, data = await _search(
            _app(await _built(project), {vidx.root: vidx}), "crew trial", project
        )
    assert {r["kind"] for r in data["results"]} == {"file"}


@pytest.mark.asyncio
async def test_two_stalled_extra_roots_cost_one_bound(tmp_path, mock_sel):
    project, _ = _tree(tmp_path)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    never = asyncio.Event()

    async def _queued(*args, **kwargs):
        await never.wait()

    with patch.object(
        per, "_configured", lambda: ({os.path.realpath(str(project)): (str(a), str(b))}, ("s",))
    ):
        started = time.monotonic()
        got = await per.extra_indexes(MagicMock(), os.path.realpath(str(project)), "", _queued)
        elapsed = time.monotonic() - started
    assert got == ([], 2)
    assert elapsed < 0.45
    assert per._INFLIGHT == {}


def test_config_serializes_as_written_for_save():
    raw = {"~/proj": ["~/vault", "/b", "/c", "rel"]}
    built = FilesConfig.from_raw({"picker_extra_roots": raw})
    from dataclasses import asdict

    assert asdict(built)["picker_extra_roots"] == raw


@pytest.mark.asyncio
async def test_evicted_walk_only_extra_root_is_skipped_not_re_ensured(tmp_path):
    from kiro_crew.dashboard.file_index import FileIndexRegistry

    project, vault = _tree(tmp_path)
    real_vault = os.path.realpath(str(vault))
    registry = FileIndexRegistry()
    registry._walk_only_roots[real_vault] = None  # walk-only verdict outlived eviction
    calls = []
    real_ensure = FileIndexRegistry.ensure_canonical

    async def _spy(self, root):
        calls.append(root)
        return await real_ensure(self, root)

    async def _probe(fn, *args, **kwargs):
        return fn(*args)

    project_real = os.path.realpath(str(project))
    with (
        patch.object(per, "_configured", lambda: ({project_real: (str(vault),)}, ("s",))),
        patch.object(FileIndexRegistry, "ensure_canonical", _spy),
    ):
        for _ in range(3):
            assert await per.extra_indexes(registry, project_real, "", _probe) == ([], 1)
    assert calls == [real_vault]
    assert any("could not be built" in reason for _, reason in per._WARNED)


@pytest.mark.asyncio
async def test_extra_root_whose_first_build_failed_is_skipped_not_re_ensured(tmp_path):
    from kiro_crew.dashboard.file_index import FileIndex, FileIndexRegistry

    project, vault = _tree(tmp_path)
    real_vault = os.path.realpath(str(vault))
    registry = FileIndexRegistry()
    calls = []
    real_ensure = FileIndexRegistry.ensure_canonical

    async def _spy(self, root):
        calls.append(root)
        return await real_ensure(self, root)

    async def _fail(self):
        raise TimeoutError("slow mount")

    async def _probe(fn, *args, **kwargs):
        return fn(*args)

    project_real = os.path.realpath(str(project))
    with (
        patch.object(per, "_configured", lambda: ({project_real: (str(vault),)}, ("s",))),
        patch.object(FileIndexRegistry, "ensure_canonical", _spy),
        patch.object(FileIndex, "_rebuild", _fail),
    ):
        for _ in range(4):
            assert await per.extra_indexes(registry, project_real, "", _probe) == ([], 1)
            await asyncio.sleep(0)  # let the background build fail
    assert calls == [real_vault, real_vault]
    assert any("could not be built" in reason for _, reason in per._WARNED)
