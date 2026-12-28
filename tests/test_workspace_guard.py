"""Stage B: run-scoped workspace snapshots, restore, patch capture, VCS guard."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from swarmtest.agent.runner import AgentRunner  # noqa: E402
from swarmtest.agent.store import AgentStore  # noqa: E402
from swarmtest.framework.config import PlatformConfig  # noqa: E402
from swarmtest.framework.case import TestCase  # noqa: E402
from swarmtest.framework.workspace_guard import (  # noqa: E402
    WorkspaceGuard, acquire_guard_lock,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True)
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "guard-test")
    _git(repo, "config", "user.email", "guard-test@example.com")


def test_copy_guard_captures_restores_and_attributes_changes(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "cases").mkdir(parents=True)
    (proj / "knowledge").mkdir()
    case_file = proj / "cases" / "a.py"
    case_file.write_text("print('baseline')\n", encoding="utf-8")
    kb_file = proj / "knowledge" / "project.yaml"
    kb_file.write_text("name: demo\n", encoding="utf-8")
    del_file = proj / "cases" / "del.py"
    del_file.write_text("delete me\n", encoding="utf-8")
    meta_file = proj / "case_meta.yaml"
    meta_file.write_text("cases: {}\n", encoding="utf-8")
    # Python bytecode caches must be ignored (case imports create them).
    (proj / "cases" / "__pycache__").mkdir()
    (proj / "cases" / "__pycache__" / "old.pyc").write_bytes(b"old")

    spec = {
        "kind": "workspace",
        "root": proj,
        "mode": "copy",
        "prefixes": ["cases", "knowledge", "case_meta.yaml"],
        "excluded_prefixes": [],
    }
    guard = WorkspaceGuard([spec], tmp_path / "run1" / "snapshot")
    guard.begin()

    case_file.write_text("print('modified')\n", encoding="utf-8")
    kb_file.write_text("name: hacked\n", encoding="utf-8")
    del_file.unlink()
    meta_file.unlink()
    new_file = proj / "cases" / "new_case.py"
    new_file.write_text("created\n", encoding="utf-8")
    (proj / "cases" / "__pycache__" / "fresh.pyc").write_bytes(b"fresh")
    guard.checkpoint("CASE_A")
    res = guard.finalize()

    assert res.restored and not res.errors and not res.vcs_violations
    assert res.restored_files == 5
    assert case_file.read_text(encoding="utf-8") == "print('baseline')\n"
    assert kb_file.read_text(encoding="utf-8") == "name: demo\n"
    assert del_file.read_text(encoding="utf-8") == "delete me\n"
    assert meta_file.read_text(encoding="utf-8") == "cases: {}\n"
    assert not new_file.exists()
    # excluded caches are left untouched and never enter the patch
    assert (proj / "cases" / "__pycache__" / "old.pyc").exists()
    assert (proj / "cases" / "__pycache__" / "fresh.pyc").exists()

    assert len(res.patches) == 1
    patch = res.patches[0]
    assert patch.patch_id.startswith("patch_")
    assert patch.case_name == "CASE_A"
    assert patch.kind == "workspace"
    assert patch.restored is True
    paths = {(f["path"], f["action"]) for f in patch.files}
    assert ("cases/a.py", "modified") in paths
    assert ("knowledge/project.yaml", "modified") in paths
    assert ("cases/del.py", "deleted") in paths
    assert ("case_meta.yaml", "deleted") in paths
    assert ("cases/new_case.py", "added") in paths
    assert "print('modified')" in patch.diff and "print('baseline')" in patch.diff
    assert "__pycache__" not in patch.diff


def test_git_guard_restores_firmware_and_preserves_preexisting_dirty(tmp_path: Path) -> None:
    repo = tmp_path / "fw"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    clean = repo / "src" / "main.c"
    clean.write_text("int main(){return 0;}\n", encoding="utf-8")
    dirty = repo / "src" / "config.c"
    dirty.write_text("orig dirty\n", encoding="utf-8")
    (repo / "README.md").write_text("readme\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")

    # Pre-existing local edits/untracked files before the run starts.
    dirty.write_text("pre-existing dirty\n", encoding="utf-8")
    (repo / "src" / "untracked.c").write_text("pre-existing untracked\n", encoding="utf-8")
    base_head = _git(repo, "rev-parse", "HEAD")
    base_index = _git(repo, "ls-files", "-s")

    spec = {
        "kind": "firmware",
        "root": repo,
        "mode": "git",
        "prefixes": ["."],
        "excluded_prefixes": ["build", "out", "artifacts"],
    }
    guard = WorkspaceGuard([spec], tmp_path / "r1" / "snapshot")
    guard.begin()

    clean.write_text("hacked\n", encoding="utf-8")
    (repo / "README.md").unlink()
    new_file = repo / "src" / "new.c"
    new_file.write_text("new\n", encoding="utf-8")
    dirty.write_text("changed again\n", encoding="utf-8")
    (repo / "src" / "untracked.c").write_text("changed untracked\n", encoding="utf-8")
    (repo / "build").mkdir()
    (repo / "build" / "out.o").write_bytes(b"obj")
    guard.checkpoint("FW_CASE")
    res = guard.finalize()

    assert res.restored and not res.errors and not res.vcs_violations
    assert clean.read_text(encoding="utf-8") == "int main(){return 0;}\n"
    assert (repo / "README.md").read_text(encoding="utf-8") == "readme\n"
    assert not new_file.exists()
    assert dirty.read_text(encoding="utf-8") == "pre-existing dirty\n"
    assert (repo / "src" / "untracked.c").read_text(encoding="utf-8") == "pre-existing untracked\n"
    assert (repo / "build" / "out.o").exists()
    assert _git(repo, "rev-parse", "HEAD") == base_head
    assert _git(repo, "ls-files", "-s") == base_index

    assert len(res.patches) == 1
    patch = res.patches[0]
    assert patch.case_name == "FW_CASE"
    assert patch.kind == "firmware"
    assert patch.restored is True
    paths = {(f["path"], f["action"]) for f in patch.files}
    assert ("src/main.c", "modified") in paths
    assert ("README.md", "deleted") in paths
    assert ("src/new.c", "added") in paths
    assert ("src/config.c", "modified") in paths
    assert ("src/untracked.c", "modified") in paths
    assert "build/out.o" not in patch.diff


def test_git_guard_detects_commit_as_vcs_violation_without_resetting(tmp_path: Path) -> None:
    repo = tmp_path / "fw"
    _init_git_repo(repo)
    (repo / "src").mkdir()
    main = repo / "src" / "main.c"
    main.write_text("v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    spec = {
        "kind": "firmware",
        "root": repo,
        "mode": "git",
        "prefixes": ["."],
        "excluded_prefixes": ["build", "out"],
    }
    guard = WorkspaceGuard([spec], tmp_path / "r1" / "snapshot")
    guard.begin()
    main.write_text("v2\n", encoding="utf-8")
    _git(repo, "add", "src/main.c")
    _git(repo, "commit", "-q", "-m", "agent auto commit")
    committed_head = _git(repo, "rev-parse", "HEAD")
    res = guard.finalize()

    assert not res.restored
    assert len(res.vcs_violations) == 1
    violation = res.vcs_violations[0]
    assert violation["head_before"] != violation["head_after"]
    assert violation["head_after"] == committed_head
    assert res.patches == []
    # Never auto-reset a commit.
    assert _git(repo, "rev-parse", "HEAD") == committed_head
    assert main.read_text(encoding="utf-8") == "v2\n"


def test_stale_snapshot_is_recovered_on_next_guard_begin(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "cases").mkdir(parents=True)
    case_file = proj / "cases" / "a.py"
    case_file.write_text("baseline\n", encoding="utf-8")
    spec = {
        "kind": "workspace",
        "root": proj,
        "mode": "copy",
        "prefixes": ["cases"],
        "excluded_prefixes": [],
    }
    base = tmp_path / "runs"
    guard1 = WorkspaceGuard([spec], base / "run1" / "snapshot")
    guard1.begin()
    case_file.write_text("changed by crashed run\n", encoding="utf-8")
    # Simulate a crash: no finalize().

    guard2 = WorkspaceGuard([spec], base / "run2" / "snapshot")
    guard2.begin()
    assert case_file.read_text(encoding="utf-8") == "baseline\n"
    assert guard2.stale_recoveries and guard2.stale_recoveries[0]["ok"] is True
    state = json.loads((base / "run1" / "snapshot" / "state.json").read_text(encoding="utf-8"))
    assert state["state"] == "recovered_stale"
    res2 = guard2.finalize()
    assert res2.restored


def test_guard_lock_serializes_same_roots() -> None:
    key = f"test-lock-{uuid.uuid4().hex}"
    first = acquire_guard_lock(key)
    acquired: list[bool] = []

    def second() -> None:
        lock = acquire_guard_lock(key)
        try:
            acquired.append(True)
        finally:
            lock.release()

    thread = threading.Thread(target=second, daemon=True)
    thread.start()
    time.sleep(0.1)
    assert acquired == []
    first.release()
    thread.join(timeout=2)
    assert acquired == [True]


@pytest.mark.asyncio
async def test_agent_runner_restores_workspace_and_emits_patch_events(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_root = tmp_path / "workspace"
    proj = ws_root / "projects" / "demo"
    (proj / "cases").mkdir(parents=True)
    (proj / "knowledge").mkdir(parents=True)
    (proj / "knowledge" / "project.yaml").write_text("name: demo\n", encoding="utf-8")
    (ws_root / "project.yaml").write_text("active: demo\n", encoding="utf-8")
    case_path = proj / "cases" / "mutate.py"
    case_path.write_text("VALUE = 'baseline'\n", encoding="utf-8")
    monkeypatch.setenv("SWARMTEST_WORKSPACE", str(ws_root))

    class MutatingCase(TestCase):
        name = "MUTATE_CASE"
        title = "mutating"
        tags = ()
        timeout = 5

        async def run(self) -> None:
            case_path.write_text("VALUE = 'during-run'\n", encoding="utf-8")
            (proj / "knowledge" / "project.yaml").write_text("name: hacked\n", encoding="utf-8")
            self.ctx.checks.record("ok", True)

    cfg = PlatformConfig(dut_id="GUARD-TEST", sim={"autostart": False})
    cfg.run_policy["auto_diagnose"] = False
    store = AgentStore(tmp_path / "agent.db")
    runner = AgentRunner(
        cfg, store=store, run_id="run_guard_test",
        run_root=tmp_path / "runs" / "run_guard_test", project="demo",
    )
    try:
        result = await runner.run([MutatingCase])
        events = store.get_events("run_guard_test")
    finally:
        store.close()

    assert result["verdict"] == "pass"
    assert case_path.read_text(encoding="utf-8") == "VALUE = 'baseline'\n"
    assert (proj / "knowledge" / "project.yaml").read_text(encoding="utf-8") == "name: demo\n"
    assert len(result["patches"]) == 1
    patch = result["patches"][0]
    assert patch["case_name"] == "MUTATE_CASE"
    assert patch["restored"] is True
    assert "VALUE = 'during-run'" in patch["diff"]
    assert any(f["path"] == "cases/mutate.py" and f["action"] == "modified"
               for f in patch["files"])
    kinds = [e["kind"] for e in events]
    assert "guard_snapshot" in kinds
    assert "patch_captured" in kinds
    assert "restore_done" in kinds
    assert kinds.index("patch_captured") < kinds.index("restore_done") < kinds.index("run_finish")


@pytest.mark.asyncio
async def test_agent_runner_restores_workspace_when_run_raises(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws_root = tmp_path / "workspace"
    proj = ws_root / "projects" / "demo"
    (proj / "cases").mkdir(parents=True)
    (ws_root / "project.yaml").write_text("active: demo\n", encoding="utf-8")
    case_path = proj / "cases" / "a.py"
    case_path.write_text("baseline\n", encoding="utf-8")
    monkeypatch.setenv("SWARMTEST_WORKSPACE", str(ws_root))

    class DummyCase(TestCase):
        name = "DUMMY"
        timeout = 5

        async def run(self) -> None:
            pass

    cfg = PlatformConfig(dut_id="GUARD-TEST", sim={"autostart": False})
    store = AgentStore(tmp_path / "agent.db")
    runner = AgentRunner(
        cfg, store=store, run_id="run_guard_error",
        run_root=tmp_path / "runs" / "run_guard_error", project="demo",
    )

    async def boom(cls, seq):
        case_path.write_text("changed before crash\n", encoding="utf-8")
        raise RuntimeError("boom")

    runner._run_one = boom  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="boom"):
            await runner.run([DummyCase])
        events = store.get_events("run_guard_error")
    finally:
        store.close()
    assert case_path.read_text(encoding="utf-8") == "baseline\n"
    assert runner.patches and runner.patches[0]["restored"] is True
    kinds = [e["kind"] for e in events]
    assert "patch_captured" in kinds and "restore_done" in kinds
