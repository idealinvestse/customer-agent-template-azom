"""Operator-owned names for additional local Git repositories.

Only configured aliases cross the CLI or dashboard. Job records contain pinned
commits and fingerprints, never machine paths. No discovery outside this list.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from ecom_ops.security import collect_env_secret_values

from .state import MissionError

_INVALID = "Kontrollera valda Git-arkiv och datorns lokala inställningar."
_ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,30}")
_RESERVED = re.compile(
    r"azom|(?:con|nul|prn|aux|com[0-9]|lpt[0-9])|(?:auth|secret|token|key|sk|xai|bearer|password|credential)s?(?:[-_].*)?"
)
MAX_EXTRA = 3


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _configured():
    raw = os.environ.get("AZOM_AGENT_REPOSITORIES", "")
    if not raw or len(raw) > 8192:
        return {}
    try:
        table = json.loads(raw, object_pairs_hook=_unique)
        if not isinstance(table, dict) or not 1 <= len(table) <= 16:
            return {}
        private = collect_env_secret_values()
        paths = {}
        for name, value in table.items():
            if (
                not _ALIAS.fullmatch(name)
                or _RESERVED.fullmatch(name)
                or any(v in name for v in private)
                or not isinstance(value, str)
                or not 1 <= len(value) <= 1024
                or not value.isprintable()
                or value.startswith(("//", "\\\\"))
                or "://" in value
            ):
                return {}
            path = Path(value)
            if (
                not path.is_absolute()
                or ".." in path.parts
                or path.parent == path
                or any(p.is_relative_to(path) or path.is_relative_to(p) for p in paths.values())
                or ".git" in {p.lower() for p in path.parts}
            ):
                return {}
            paths[name] = path
        return paths
    except (TypeError, ValueError, RecursionError):
        return {}


def aliases():
    return sorted(_configured())


def validate(selection):
    if selection is None:
        return []
    if (
        not isinstance(selection, list)
        or not 1 <= len(selection) <= MAX_EXTRA
        or any(not isinstance(item, str) or item not in aliases() for item in selection)
        or len(set(selection)) != len(selection)
    ):
        raise MissionError(_INVALID)
    return sorted(selection)


def _fingerprint(path):
    return hashlib.sha256(os.fsencode(str(path))).hexdigest()


def sources(selection, *, expected=None):
    config = _configured()
    result = {}
    for name in validate(selection):
        source = config.get(name)
        if source is None or (
            expected is not None and _fingerprint(source) != expected[name].get("source")
        ):
            raise MissionError(_INVALID)
        result[name] = source
    return result


def matches(record):
    pins = record.get("repositories")
    if pins is None:
        return True
    try:
        sources(list(pins), expected=pins)
        return True
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def pin(path, commit):
    return dict(source=_fingerprint(path), commit=commit)


@dataclass(frozen=True)
class Roots:
    """A virtual checkout. File operations stay within one selected root per path."""

    paths: dict[str, Path]

    def split(self, relative):
        name, _, tail = relative.partition("/")
        if name not in self.paths or not tail:
            raise MissionError("Ange Git-arkivets namn först i varje sökväg.")
        return self.paths[name], tail
