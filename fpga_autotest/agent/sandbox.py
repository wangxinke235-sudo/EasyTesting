"""Linux sandbox for simulator processes. Refuse unsupported hosts."""
from __future__ import annotations

import ctypes
import errno
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
from pathlib import Path

from .access import Denied

# Default EPERM. No socket/connect, networking via io_uring, ptrace, mount,
# clone, new namespaces, kernel keyrings or access to external processes.
_ALLOWED = """
access arch_prctl brk chdir clock_getres clock_gettime clock_nanosleep close
dup dup2 dup3 epoll_create1 epoll_ctl epoll_wait epoll_pwait execve exit exit_group
faccessat faccessat2 fcntl fstat fstatfs fsync ftruncate futex getcwd getdents64
getegid geteuid getgid getpid getppid getrandom getrlimit gettid gettimeofday
getuid ioctl lseek madvise mkdir mkdirat mmap mprotect mremap munmap nanosleep
newfstatat openat poll ppoll pread64 prlimit64 pselect6 read readlink readlinkat
readv rename renameat renameat2 restart_syscall rmdir rseq rt_sigaction rt_sigprocmask
rt_sigreturn sched_getaffinity sched_yield select set_robust_list set_tid_address
sigaltstack socketpair statfs statx sysinfo times umask uname unlink unlinkat
write writev
""".split()


def _filter(fd):
    lib = ctypes.CDLL("libseccomp.so.2")
    lib.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(lib.seccomp_init(0x50000 | errno.EPERM))
    if not ctx:
        raise Denied("ISOLATION_UNAVAILABLE")
    try:
        for name in _ALLOWED:
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number >= 0 and lib.seccomp_rule_add(ctx, 0x7fff0000, number, 0):
                raise Denied("ISOLATION_UNAVAILABLE")
        if lib.seccomp_export_bpf(ctx, fd):
            raise Denied("ISOLATION_UNAVAILABLE")
        os.lseek(fd, 0, 0)
    finally:
        lib.seccomp_release(ctx)


def _command(fd, source):
    tool = shutil.which("bwrap")
    exe = Path(sys.executable).resolve()
    if (not tool or sys.platform != "linux" or os.geteuid() == 0
            or not exe.is_relative_to("/usr/bin")):
        raise Denied("ISOLATION_UNAVAILABLE")
    # The outer VM may forbid creation of a loopback device. We grant no
    # socket syscall, pass no sockets, and use the simulator directly.
    cmd = [tool, "--unshare-all", "--share-net", "--die-with-parent", "--new-session", "--as-pid-1",
           "--cap-drop", "ALL", "--clearenv", "--seccomp", str(fd),
           "--ro-bind", str(exe), str(exe), "--ro-bind", "/usr/lib", "/usr/lib",
           "--symlink", "usr/lib", "/lib", "--ro-bind-try", "/usr/lib64", "/usr/lib64",
           "--symlink", "usr/lib64", "/lib64", "--size", "33554432", "--tmpfs", "/tmp",
           "--chdir", "/tmp", "--setenv", "HOME", "/tmp", "--setenv", "TMPDIR", "/tmp"]
    root = Path(__file__).resolve().parents[1]
    for sub in ("__init__.py", "framework", "cases", "sim", "agent/worker.py"):
        cmd += ["--ro-bind", str(root / sub), "/app/fpga_autotest/" + sub]
    deps = Path(sysconfig.get_path("purelib"))
    for name in ("telnetlib3", "asyncssh", "yaml", "requests", "charset_normalizer",
                 "cryptography", "cffi", "idna", "certifi", "urllib3", "typing_extensions.py",
                 "wcwidth", "_cffi_backend*.so"):
        for path in deps.glob(name):
            cmd += ["--ro-bind", str(path), "/deps/" + path.name]
    if source:
        cmd += ["--ro-bind", str(source.resolve()), "/input"]
    return cmd + ["--remount-ro", "/", "--", str(exe), "-ISB", "/app/fpga_autotest/agent/worker.py"]


def execute(source, request, *, cancel=None, timeout=30):
    """A private, bounded result file prevents uncontrolled stdout in the parent."""
    if cancel and cancel():
        raise Denied("CANCELLED")
    try:
        with tempfile.TemporaryFile() as rules, tempfile.TemporaryFile() as result:
            _filter(rules.fileno())
            cmd = _command(rules.fileno(), source)
            with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=result, stderr=subprocess.DEVNULL,
                                  env={}, pass_fds=(rules.fileno(),), start_new_session=True) as proc:
                deadline = time.monotonic() + timeout
                payload = json.dumps(request).encode()
                try:
                    while True:
                        if cancel and cancel():
                            raise Denied("CANCELLED")
                        if time.monotonic() >= deadline:
                            raise Denied("TIMEOUT")
                        try:
                            proc.communicate(payload, timeout=0.05)
                            break
                        except subprocess.TimeoutExpired:
                            payload = None
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait()
                result.seek(0)
                raw = result.read(1048577)
                if proc.returncode or len(raw) > 1048576:
                    raise Denied("ISOLATION_UNAVAILABLE" if not source else "WORKER_FAILED")
                data = json.loads(raw)
                if not isinstance(data, dict) or data.get("error_code"):
                    raise Denied("WORKER_FAILED")
                return data
    except Denied:
        raise
    except (OSError, AttributeError, ValueError, subprocess.SubprocessError):
        raise Denied("ISOLATION_UNAVAILABLE") from None


def available():
    if execute(None, {"mode": "check"}, timeout=6) != {"isolated": True}:
        raise Denied("ISOLATION_UNAVAILABLE")


def chat_case(cls, access, retries, cancel):
    from ..framework.case import CaseResult
    import inspect
    if not access or access.source != "chat" or access.environment != "sim":
        raise Denied("RUN_DENIED")
    access.require("run")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = getattr(cls, "source_file", None)
        if source:
            if source.resolve() != source.absolute() or source.is_symlink() or not source.is_file():
                raise Denied("INVALID_SOURCE")
            for path in source.parent.glob("*.py"):
                if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                    raise Denied("INVALID_SOURCE")
                (root / path.name).write_bytes(path.read_bytes())
            filename = source.name
        else:
            # Explicit embedded registries supply classes rather than a project.
            filename = "embedded.py"
            (root / filename).write_text(
                "from fpga_autotest.cases.base import ShellCase, TestCase\n" + inspect.getsource(cls))
        data = execute(root, dict(mode="chat", access=access.metadata(), name=cls.name,
                                  file=filename, retries=max(0, min(int(retries), 5))), cancel=cancel)
        result = CaseResult(**data)
        if result.name != cls.name or result.status not in ("passed", "failed", "timeout", "error"):
            raise Denied("WORKER_FAILED")
        return result
