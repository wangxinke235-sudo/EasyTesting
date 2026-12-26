"""Descriptor-relative edits. No link following or in-place overwrites."""
import os
import secrets
from contextlib import contextmanager
from pathlib import Path

from ..agent.access import Denied


@contextmanager
def parent_directory(root, path, create):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    if create:
        root.mkdir(exist_ok=True, parents=True)
    fd = os.open(root, flags)
    try:
        for part in path.parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def edit(service, access, action, rel, scope=None, data=None):
    common = scope == "common"
    result = "KB_WRITE_DENIED"
    try:
        if (not access or access.source != "manual" or access.project != service.project
                or scope not in (None, "common", "project")):
            raise Denied(result)
        access.require("common.write" if common else "kb.write", result)
        result = "INVALID_PATH"
        root = service.knowledge_root(scope).absolute()
        path = Path(rel)
        if (not path.parts or path.is_absolute() or "\\" in rel or "\0" in rel
                or any(p.startswith(".") for p in path.parts) or root.resolve() != root):
            raise ValueError(result)
        other = service.knowledge_root("project" if common else "common").resolve()
        if root.is_relative_to(other) or other.is_relative_to(root):
            raise Denied("KB_ROOT_CONFLICT")
        with parent_directory(root, path, action in ("save", "upload", "mkdir")) as fd:
            if action == "mkdir":
                try:
                    os.mkdir(path.name, dir_fd=fd)
                except FileExistsError:
                    os.close(os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd))
            elif action == "rmdir":
                os.rmdir(path.name, dir_fd=fd)
            elif action == "delete":
                os.unlink(path.name, dir_fd=fd)
            elif action in ("save", "upload"):
                tmp = ".kb-" + secrets.token_hex(16)
                f = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
                try:
                    with os.fdopen(f, "wb") as stream:
                        stream.write(data)
                    os.replace(tmp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
                finally:
                    try:
                        os.unlink(tmp, dir_fd=fd)
                    except FileNotFoundError:
                        pass
            else:
                raise ValueError("invalid operation")
        result = "ok"
        return True if action in ("delete", "rmdir") else root / path
    except FileNotFoundError:
        if action in ("delete", "rmdir"):
            return False
        raise ValueError("INVALID_PATH") from None
    except Denied:
        raise
    except OSError:
        raise ValueError("目录非空或路径不可用") from None
    finally:
        service.store.audit(access, ("common." if common else "project.") + action, result)
