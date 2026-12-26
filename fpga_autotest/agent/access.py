"""Project-scoped server identity and least-privilege execution tickets."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4


class Denied(PermissionError):
    pass


ENTRY = {
    "chat": {"read", "run"},
    "manual": {"read", "run", "hardware", "manage", "kb.write", "common.write", "patch", "repair"},
    "cli": {"read", "run", "hardware"},
    "repair": {"read", "repair"},
}


@dataclass(frozen=True, slots=True)
class Access:
    actor: str
    project: str
    source: str
    actions: frozenset[str]
    task: str
    environment: str = "sim"

    def require(self, action, code="ACCESS_DENIED"):
        if action not in self.actions or action not in ENTRY.get(self.source, ()):
            raise Denied(code)

    def narrow(self, source, *, task=None, environment=None):
        if source != self.source and not (self.source == "manual" and source in ("chat", "repair")):
            raise Denied("SOURCE_DENIED")
        return replace(self, source=source, task=task or self.task,
                       environment=environment or self.environment,
                       actions=self.actions.intersection(ENTRY[source]))

    def metadata(self):
        return dict(actor=self.actor, project=self.project, source=self.source, task=self.task,
                    environment=self.environment, actions=sorted(self.actions))


def authenticate(project, header):
    """Basic for same-origin browser/SSE, Bearer for CLI. Never use a tab id."""
    path = os.getenv("EASYTESTING_ACCESS_FILE")
    task = uuid4().hex
    if not path:
        if header:
            raise Denied("AUTH_UNCONFIGURED")
        return Access("anonymous", project, "manual", frozenset({"read"}), task)
    scheme, _, token = (header or "").partition(" ")
    user = None
    try:
        if scheme.lower() == "basic":
            user, token = base64.b64decode(token, validate=True).decode().split(":", 1)
        elif scheme.lower() != "bearer":
            raise Denied("AUTH_REQUIRED")
        if not 32 <= len(token) <= 256:
            raise Denied("AUTH_REQUIRED")
        digest = hashlib.sha256(token.encode()).hexdigest()
        for entry in json.loads(Path(path).read_text(encoding="utf8")):
            if not hmac.compare_digest(entry["sha256"], digest):
                continue
            name = entry["user"]
            if not re.fullmatch(r"[\w.-]{1,64}", name) or user not in (None, name):
                break
            grants = entry["projects"].get(project, [])
            if not isinstance(grants, list) or "read" not in grants:
                raise Denied("ACCESS_DENIED")
            return Access(name, project, "manual", frozenset(grants) & ENTRY["manual"], task)
    except Denied:
        raise
    except (OSError, TypeError, AttributeError, KeyError, ValueError, binascii.Error):
        pass
    raise Denied("AUTH_REQUIRED")
