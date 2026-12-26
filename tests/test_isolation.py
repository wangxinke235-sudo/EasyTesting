import os
import subprocess
import threading
from pathlib import Path

import pytest

from fpga_autotest.agent import sandbox
from fpga_autotest.agent.access import Access, Denied
from fpga_autotest.agent.baseline import MutationGateway, capture, inputs, manifest, snapshot
from fpga_autotest.agent.recovery import Job, recover
from fpga_autotest.agent.store import AgentStore


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("case", "firmware"):
        (tmp_path / name).mkdir()
    (tmp_path / "case/test.py").write_text("""from fpga_autotest.sim.candidate import FirmwareCase
class Example(FirmwareCase):
    name = "TEST"
    value = 3
    expected = 4
    firmware = "logic.py"
""")
    (tmp_path / "firmware/logic.py").write_text("def evaluate(x, sim):\n    return x - 1")
    (tmp_path / "firmware/old.py").write_text("# old")
    return {k: tmp_path / k for k in ("case", "firmware")}


GRANTS = {"case": ["test.py"], "firmware": ["logic.py", "old.py", "more.py"]}
TICKET = Access("operator", "local", "repair", frozenset({"read", "repair"}), "test")


def freeze(tmp_path, lab):
    info = capture(tmp_path / "base", lab, GRANTS, "test.py", "local", "run")
    return info, tmp_path / "base" / info["id"] / "source"


def change(name, old, content, target="firmware", action="modify"):
    return dict(target=target, path=name, action=action, old=old, content=content)


def test_T06_git(lab, tmp_path):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path)
    git("init", "-q")
    (tmp_path / ".gitignore").write_text("case/\n")
    git("add", "firmware/logic.py")
    (lab["firmware"] / "logic.py").write_text("# unstaged")
    before = [git("ls-files", "-s"), git("symbolic-ref", "HEAD"), git("for-each-ref")]
    info, src = freeze(tmp_path, lab)
    assert snapshot(src) == inputs(lab, GRANTS)
    assert info["git"]["untracked"] == ["old.py"]
    assert info["git"]["staged"] != info["git"]["unstaged"]
    assert before == [git("ls-files", "-s"), git("symbolic-ref", "HEAD"), git("for-each-ref")]
    assert git("check-ignore", "case/test.py") and not (src / ".git").exists()


def test_T07_invalid_proposals(lab, tmp_path):
    info, src = freeze(tmp_path, lab)
    gateway = MutationGateway(TICKET, info, src)
    first = change("more.py", None, "# added", action="add")
    for path in ("/tmp/x", "../x", "config.py", "test.py", "logic.py", ".git/x", "a/b"):
        with pytest.raises(Denied):
            gateway.propose([first, change(path, "bad", "bad")], tmp_path / "out")
        assert not (tmp_path / "out").exists()
    for link in ("symlink", "hardlink", "fifo"):
        extra = src / "firmware/more.py"
        if link == "symlink":
            extra.symlink_to(lab["firmware"] / "old.py")
        elif link == "hardlink":
            extra.hardlink_to(lab["firmware"] / "old.py")
        else:
            os.mkfifo(extra)
        with pytest.raises(Denied):
            gateway.propose([first], tmp_path / "out")
        extra.unlink()
    assert (lab["firmware"] / "old.py").read_bytes() == b"# old"


def run_case(path, text, **opts):
    (path / "runner.py").write_text("""
from fpga_autotest.framework.case import TestCase
class Demo(TestCase):
    name = "CASE"
    async def run(self):
""" + "\n".join("        " + line for line in text.splitlines()))
    return sandbox.execute(path, {"mode": "chat", "file": "runner.py", "name": "CASE",
                           "retries": 0, "access": dict(source="chat", environment="sim", task="test", project="local",
                                                       actions=["read", "run"])}, **opts)


def test_T08_os_isolation(tmp_path, monkeypatch):
    sandbox.available()
    monkeypatch.setenv("EASYTESTING_SECRET", "private")
    src = tmp_path / "src"
    src.mkdir()
    bad = [tmp_path / x for x in ("control.db", ".git", "knowledge", "repo")]
    for f in bad:
        f.write_text("protected")
    result = run_case(src, f"""
import os, socket
from pathlib import Path
assert 'EASYTESTING_SECRET' not in os.environ
for x in {list(map(str,bad))!r}:
    assert not os.path.exists(x)
for x in {list(map(str,bad))!r} + ['/input/runner.py','/app/fpga_autotest/framework/case.py']:
    try: Path(x).write_text('bad')
    except OSError: pass
    else: raise AssertionError(x)
for op in [socket.socket, os.fork]:
    try: op()
    except PermissionError: pass
    else: raise AssertionError('unexpected capability')
Path('/tmp/private').write_text('ok')
""")
    assert result["status"] == "passed", result
    assert all(f.read_text() == "protected" for f in bad)
    monkeypatch.setattr(sandbox.shutil, "which", lambda x: None)
    with pytest.raises(Denied, match="ISOLATION_UNAVAILABLE"):
        sandbox.available()


@pytest.mark.parametrize("mode", ["finish", "compile", "timeout", "cancel", "exception"])
def test_T09_exits(lab, tmp_path, mode):
    store = AgentStore(tmp_path / "db")
    job = Job(store, "run", "sim")
    job.begin()
    src = job.path / "src"
    src.mkdir()
    try:
        if mode in ("timeout", "cancel"):
            cancel = threading.Event()
            if mode == "cancel":
                threading.Timer(0.25, cancel.set).start()
            with pytest.raises(Denied, match="TIMEOUT" if mode == "timeout" else "CANCELLED"):
                run_case(src, "while True: pass", cancel=cancel.is_set, timeout=1)
        elif mode == "compile":
            with pytest.raises(Denied, match="WORKER_FAILED"):
                run_case(src, "*bad")
        else:
            r = run_case(src, "pass" if mode == "finish" else "raise RuntimeError()")
            assert r["status"] == ("passed" if mode == "finish" else "error")
    finally:
        job.finish()
    assert not job.path.exists() and job.resources["process"] == "verified"
    second = Job(store, "after", "sim")
    second.begin()
    second.finish()
    store.close()


@pytest.mark.parametrize("phase", ["running", "archiving", "cleaning"])
def test_T10_recovery(lab, tmp_path, phase):
    store = AgentStore(tmp_path / "db")
    job = Job(store, "run", "sim")
    job.begin()
    job.record(phase)
    recover(store)
    assert job.path.exists()
    job.close()
    calls = []
    for _ in range(2):
        recover(store, lambda task: calls.append(task.run) or True)
    assert not job.path.exists() and len(calls) == int(phase == "archiving")
    store.close()


def test_T11_lock_and_external_edit(lab, tmp_path):
    one = AgentStore(tmp_path / "one/db")
    two = AgentStore(tmp_path / "two/db")
    job = Job(one, "a", "shared")
    job.begin()
    info, src = freeze(tmp_path, lab)
    (lab["case"] / "test.py").write_text("# new")
    assert manifest(inputs(lab, GRANTS)) != info["files"]
    with pytest.raises(Denied, match="RESOURCE_BUSY"):
        Job(two, "b", "shared").begin()
    job.finish(healthy=False)
    with pytest.raises(Denied, match="RESOURCE_BUSY"):
        Job(two, "c", "shared").begin()
    assert (lab["case"] / "test.py").read_text() == "# new"
    one.close()
    two.close()


def test_T06_existing_git_history(lab, tmp_path):
    repo = Path(__file__).resolve().parents[1]
    if not (repo / ".git").exists():
        pytest.skip("needs existing Git checkout")
    fw = lab["firmware"]
    subprocess.run(["git", "clone", "-q", "--no-local", "--depth", "1", "--no-checkout",
                    str(repo), str(tmp_path / "clone")], check=True)
    # Only fixture paths are modified. No commit, reset, checkout or push.
    import shutil
    shutil.move(str(tmp_path / "clone/.git"), str(fw / ".git"))

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=fw).strip()
    git("add", "logic.py")
    (fw / "logic.py").write_text("# not staged")
    before = [git("rev-parse", "HEAD"), git("for-each-ref"), git("ls-files", "-s"), git("diff", "--", "logic.py")]
    info, source = freeze(tmp_path, lab)
    assert info["git"]["head"] == before[0].decode()
    assert info["git"]["untracked"] == ["old.py"]
    assert (source / "firmware/logic.py").read_text() == "# not staged"
    assert before == [git("rev-parse", "HEAD"), git("for-each-ref"), git("ls-files", "-s"),
                      git("diff", "--", "logic.py")]


def test_T10_live_owner_kept(lab, tmp_path):
    store = AgentStore(tmp_path / "db")
    store.claim("running")
    store.create_run("running")
    observer = AgentStore(store.database)
    assert observer.mark_interrupted_runs() == 0
    assert observer.get_run("running")["status"] == "running"
    store.finish_run("running", "completed", "pass", "")
    observer.close()
    store.close()


def test_T11_two_processes(lab, tmp_path):
    import sys
    store = AgentStore(tmp_path / "one/db")
    job = Job(store, "running", "shared-instance")
    job.begin()
    command = """
import sys
from pathlib import Path
from fpga_autotest.agent.access import Denied
from fpga_autotest.agent.store import AgentStore
from fpga_autotest.agent.recovery import Job
job = Job(AgentStore(Path(sys.argv[1])), "other", "shared-instance")
try:
    job.begin()
except Denied as exc:
    assert str(exc) == "RESOURCE_BUSY"
else:
    raise AssertionError("unexpected acquisition")
"""
    try:
        subprocess.run([sys.executable, "-c", command, str(tmp_path / "two/db")], check=True, timeout=10)
    finally:
        job.finish()
        store.close()
