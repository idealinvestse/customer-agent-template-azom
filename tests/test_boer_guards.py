"""BH-01: Boer-hardening guard tests with a ratchet.

AST scan of ``skills/`` and ``infrastructure/`` Python files for four rules:

* ``net_timeout``  - network/subprocess calls without ``timeout=``
* ``except_swallow`` - ``except Exception`` whose body is only pass/continue
* ``wall_clock``   - bare ``datetime.now(`` / ``time.time()`` in
  wp_ops|seo|shop_intel|research (rule c: reported, ratcheted only; BH-14
  empties it)
* ``state_write``  - ``.write_text(`` / ``open(..., "w"|"a"|"x")`` (heuristic)

Existing violations are frozen per ``rule::file`` in ``boer_allowlist.json``
(counts). The ratchet fails only on growth or on a violation in a file not
in the allowlist. Entries that no longer exist are tolerated; counts may
only go down. Regenerate (only to *lower* numbers):
``python tests/test_boer_guards.py``.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST_PATH = Path(__file__).with_name("boer_allowlist.json")
SCAN_DIRS = ("skills", "infrastructure")
CLOCK_PACKAGES = ("wp_ops", "seo", "shop_intel", "research")

REQUESTS_METHODS = {"get", "post", "put", "delete", "patch", "head", "request", "options"}
NET_CTORS = {
    "IMAP4",
    "IMAP4_SSL",
    "SMTP",
    "SMTP_SSL",
    "POP3",
    "POP3_SSL",
}
RULES = ("net_timeout", "except_swallow", "wall_clock", "state_write")


def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _has_timeout(call: ast.Call) -> bool:
    return any(k.arg == "timeout" or k.arg is None for k in call.keywords)


def scan_source(source: str, rel: str) -> list[tuple[str, int]]:
    """Return (rule, lineno) violations for one source text."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    parts = set(Path(rel).parts)
    clock_scope = any(p in parts for p in CLOCK_PACKAGES)
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _dotted(node.func)
            last = name.rsplit(".", 1)[-1]
            if (
                (name.startswith("requests.") and last in REQUESTS_METHODS)
                or last == "urlopen"
                or last in NET_CTORS
                or name == "subprocess.run"
            ) and not _has_timeout(node):
                out.append(("net_timeout", node.lineno))
            if clock_scope and name in {"datetime.now", "datetime.datetime.now", "time.time"}:
                out.append(("wall_clock", node.lineno))
            if last == "write_text":
                out.append(("state_write", node.lineno))
            elif name == "open":
                mode = None
                if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                    mode = node.args[1].value
                for k in node.keywords:
                    if k.arg == "mode" and isinstance(k.value, ast.Constant):
                        mode = k.value.value
                if isinstance(mode, str) and any(c in mode for c in "wax"):
                    out.append(("state_write", node.lineno))
        elif isinstance(node, ast.ExceptHandler):
            t = node.type
            broad = t is None or (
                isinstance(t, ast.Name) and t.id in {"Exception", "BaseException"}
            )
            if (
                broad
                and node.body
                and all(isinstance(s, (ast.Pass, ast.Continue)) for s in node.body)
            ):
                out.append(("except_swallow", node.lineno))
    return out


def scan_repo() -> dict[str, int]:
    counts: dict[str, int] = {}
    for d in SCAN_DIRS:
        for path in sorted((ROOT / d).rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            try:
                src = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for rule, _ in scan_source(src, rel):
                key = f"{rule}::{rel}"
                counts[key] = counts.get(key, 0) + 1
    return counts


def load_allowlist() -> dict:
    return json.loads(ALLOWLIST_PATH.read_text(encoding="utf-8"))


def ratchet_failures(
    current: dict[str, int], allowed: dict[str, int], frozen_total: int
) -> list[str]:
    """Pure ratchet logic: only new violations or growth fail."""
    fails = []
    for key, n in sorted(current.items()):
        cap = allowed.get(key, 0)
        if n > cap:
            fails.append(f"{key}: {n} > allowed {cap}")
    live_allowed_total = sum(min(current.get(k, 0), v) for k, v in allowed.items())
    if sum(allowed.values()) > frozen_total:
        fails.append(f"allowlist total {sum(allowed.values())} > frozen {frozen_total}")
    if live_allowed_total > frozen_total:  # pragma: no cover - defensive
        fails.append("live total exceeds frozen")
    return fails


# --------------------------------------------------------------------- tests


def test_repo_matches_ratchet():
    data = load_allowlist()
    fails = ratchet_failures(scan_repo(), data["entries"], data["frozen_total"])
    assert not fails, "New Boer-guard violations (fix, do not allowlist):\n" + "\n".join(fails)


def test_allowlist_is_well_formed():
    data = load_allowlist()
    assert data["frozen_total"] >= sum(data["entries"].values())
    for key, n in data["entries"].items():
        rule, _, rel = key.partition("::")
        assert rule in RULES and rel and isinstance(n, int) and n > 0


# Negative synthetic fixtures: each rule must fire.

_SYNTH = {
    "net_timeout": (
        "import requests, subprocess, imaplib\n"
        "requests.get('x')\nsubprocess.run(['a'])\nimaplib.IMAP4_SSL('h')\n"
        "from urllib.request import urlopen\nurlopen('u')\n",
        "skills/ecom_ops/x.py",
        4,
    ),
    "except_swallow": (
        "try:\n    f()\nexcept Exception:\n    pass\n"
        "for i in x:\n    try:\n        f()\n    except:\n        continue\n",
        "skills/ecom_ops/x.py",
        2,
    ),
    "wall_clock": (
        "import time\nfrom datetime import datetime\na = datetime.now()\nb = time.time()\n",
        "skills/ecom_ops/wp_ops/x.py",
        2,
    ),
    "state_write": (
        "from pathlib import Path\nPath('p').write_text('x')\n"
        "open('p', 'w')\nopen('p', mode='a')\n",
        "skills/ecom_ops/x.py",
        3,
    ),
}


def test_each_rule_fires_on_synthetic_violation():
    for rule, (src, rel, expected) in _SYNTH.items():
        hits = [r for r, _ in scan_source(src, rel) if r == rule]
        assert len(hits) == expected, (rule, hits)


def test_compliant_code_is_clean():
    src = (
        "import requests, subprocess\n"
        "requests.get('x', timeout=5)\nsubprocess.run(['a'], timeout=3)\n"
        "try:\n    f()\nexcept Exception:\n    log()\n"
        "try:\n    f()\nexcept ValueError:\n    pass\n"
        "open('p')\nopen('p', 'r')\n"
    )
    assert scan_source(src, "skills/ecom_ops/wp_ops/x.py") == []
    # wall clock outside the target packages is not rule (c)
    assert scan_source("import time\ntime.time()\n", "skills/ecom_ops/other/x.py") == []


def test_ratchet_fails_on_new_and_growth_and_tolerates_removed():
    allowed = {"net_timeout::a.py": 2, "except_swallow::gone.py": 3}
    assert ratchet_failures({"net_timeout::a.py": 2}, allowed, 5) == []
    assert ratchet_failures({"net_timeout::a.py": 1}, allowed, 5) == []
    assert ratchet_failures({"net_timeout::a.py": 3}, allowed, 5)  # growth
    assert ratchet_failures({"net_timeout::new.py": 1}, allowed, 5)  # new file
    assert ratchet_failures({}, allowed, 4)  # allowlist grew past frozen total


def _regenerate() -> None:  # pragma: no cover
    counts = scan_repo()
    if ALLOWLIST_PATH.exists():
        old = load_allowlist()
        counts = {k: min(v, old["entries"].get(k, v)) for k, v in counts.items()}
        frozen = old["frozen_total"]
    else:
        frozen = sum(counts.values())
    ALLOWLIST_PATH.write_text(
        json.dumps({"frozen_total": frozen, "entries": dict(sorted(counts.items()))}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    print(f"wrote {len(counts)} entries, total {sum(counts.values())}, frozen {frozen}")


if __name__ == "__main__":  # pragma: no cover
    _regenerate()
