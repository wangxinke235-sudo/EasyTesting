"""A deterministic, source-backed firmware image for the offline simulator."""
import hashlib
import io
import runpy
import sys
import zipfile
from pathlib import Path

from ..framework.case import TestCase
from .server import FirmwareSim


class FirmwareCase(TestCase):
    """Declarative verifier input. Only the note is mutable during experiments."""
    note = ""

    async def run(self):
        raise RuntimeError("请在 Web 中单选该模拟器用例并采集隔离基线")


def build_image(files):
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode="w") as archive:
        for name, data in sorted(files.items()):
            archive.writestr(zipfile.ZipInfo(name), data)
    return output.getvalue()


def observe(root, filename):
    """The manager, outside this process, determines the verdict."""
    source = root / "case" / filename
    module = runpy.run_path(str(source))
    cls = next(c for c in module.values()
               if isinstance(c, type) and c is not FirmwareCase and issubclass(c, FirmwareCase))
    files = {p.name: p.read_bytes() for p in (root / "firmware").glob("*.py")}
    image = build_image(files)
    digest = hashlib.sha256(image).hexdigest()
    build = Path("/tmp/image.zip")
    build.write_bytes(image)
    sim = FirmwareSim()
    if sim.handle(f"simctl load image.zip {len(image)} {digest}") != ["OK"]:
        raise RuntimeError("load")
    if digest not in sim.handle("simctl info")[0]:
        raise RuntimeError("readback")
    sys.path.insert(0, str(build))
    with zipfile.ZipFile(build) as archive:
        code = compile(archive.read(cls.firmware), "image.zip/" + cls.firmware, "exec")
    namespace = {"__name__": "sim_firmware"}
    exec(code, namespace)
    value = namespace["evaluate"](cls.value, sim)
    return dict(actual=value, image=digest, file=source.relative_to(root).as_posix(),
                case_sha256=hashlib.sha256(source.read_bytes()).hexdigest(), module=cls.firmware,
                note=cls.note)
