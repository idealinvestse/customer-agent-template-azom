"""Static engineering evidence from the installed package and selected repository tests.

The package path and interface probes are fixed here. Neither mission arguments nor
model data select paths, test names, imports or commands. Never execute parsed code.
"""

from __future__ import annotations

import ast
import stat
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from os import stat_result
from pathlib import Path

from ecom_ops.rbac import Permission

from .capabilities import Capability, Context, Evidence, read_text

_PACKAGE = Path(__file__).absolute().parents[1]
_FILE_LIMIT = 512 * 1024
_BYTE_LIMIT = 20 * 1024 * 1024
_ENTRY_LIMIT = 4096
_MODULE_LIMIT = 640

# Fixed paths prevent traversal into unrelated test fixtures or checkout data.
# A matching call and assertion are static indicators, never proof of coverage.
_PROBES = (
    ("behörighet", "test_rbac_escalation.py", "require_permission"),
    ("kundutskick", "test_auto_send_rails.py", "should_auto_send"),
    ("inloggning", "test_dashboard_auth.py", "_authenticate"),
    ("Telegram", "test_telegram_actors.py", "resolve_telegram_actor"),
    ("Messenger", "test_messenger_queue.py", "reconcile_running"),
    ("modellval", "test_model_router.py", "complete_route"),
    ("orkestrering", "test_mission_runtime.py", "control"),
    ("research", "test_research_security_and_guard.py", "check_query"),
    ("kampanjbeslut", "test_marketing_google.py", "approve_and_mutate"),
    ("produktionssättning", "wp/test_wp_staging_promotion.py", "promote_to_production"),
)


def _file_info(path: Path) -> stat_result | None:
    """Refuse symlinks, Windows reparse points, and other special files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("unsafe_project_source")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ValueError("unsafe_project_source")
    return info


def _modules(package: Path) -> dict[str, Path]:
    """Visit only Python packages, pruning non-package and hidden subdirectories."""
    if (
        package.name != "ecom_ops"
        or not _file_info(package.parent)
        or not _file_info(package)
        or not _file_info(package / "__init__.py")
    ):
        return {}
    packages = [package]
    files = {}
    visited = size = 0
    while packages:
        directory = packages.pop()
        for path in directory.iterdir():
            visited += 1
            if visited > _ENTRY_LIMIT:
                raise ValueError("project_too_large")
            if path.name.startswith(".") or path.name == "__pycache__":
                continue
            if path.suffix != ".py" and not path.name.isidentifier():
                continue
            info = _file_info(path)
            if info is None:
                raise ValueError("project_changed")
            if stat.S_ISDIR(info.st_mode):
                if path.name.isidentifier() and _file_info(path / "__init__.py"):
                    packages.append(path)
                continue
            if path.suffix != ".py" or not path.stem.isidentifier():
                continue
            size += info.st_size
            if info.st_size > _FILE_LIMIT or size > _BYTE_LIMIT or len(files) >= _MODULE_LIMIT:
                raise ValueError("project_too_large")
            relative = path.relative_to(package.parent)
            parts = (
                relative.parts[:-1]
                if path.name == "__init__.py"
                else relative.with_suffix("").parts
            )
            module = ".".join(parts)
            if module in files:
                raise ValueError("ambiguous_module")
            files[module] = path
    return files


def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(read_text(path, _FILE_LIMIT).removeprefix("\ufeff"), filename="<project>")
    except (SyntaxError, UnicodeError, RecursionError, OverflowError):
        return None


def _dependencies(tree: ast.Module, package: str, modules: dict[str, Path]) -> set[str]:
    """Resolve explicit module-level imports, excluding deferred and conditional imports."""
    result = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            try:
                base = resolve_name("." * node.level + (node.module or ""), package)
            except ImportError:
                # A relative import beyond the package is an unresolved local dependency.
                result.add("ecom_ops.<invalid>")
                continue
            for alias in node.names:
                submodule = f"{base}.{alias.name}"
                result.add(submodule if submodule in modules else base)
    return {name for name in result if name == "ecom_ops" or name.startswith("ecom_ops.")}


def read_codebase(ctx: Context) -> Evidence:
    modules = _modules(ctx.checkout / "skills" / "ecom_ops" if ctx.checkout else _PACKAGE)
    if not modules:
        return Evidence(
            "unknown", "Paketets källkod saknas. Kör kontrollen i en källkodsinstallation."
        )
    graph = {}
    invalid = missing = edges = 0
    for name, path in sorted(modules.items()):
        tree = _parse(path)
        if tree is None:
            invalid += 1
            continue
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        dependencies = _dependencies(tree, package, modules)
        graph[name] = dependencies.intersection(modules)
        missing += len(dependencies.difference(modules))
        edges += len(graph[name])
    cycle = 0
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        # The cycle path repeats its starting node. Do not expose module identifiers.
        cycle = len(exc.args[1]) - 1
    text = (
        f"Statisk paketanalys. Pythonmoduler {len(modules)}, direkta interna importberoenden {edges}, "
        f"tolkningsfel {invalid}, olösta beroenden {missing}."
    )
    if cycle:
        return Evidence(
            "warning", text + f" Kontrollera en möjlig importcykel med {cycle} moduler."
        )
    if invalid or missing:
        return Evidence("warning", text + " Kontrollera källkoden och paketets installation.")
    return Evidence("info", text + " Inga cykler syns bland direkta importer på modulnivå.")


def _call_name(node: ast.Call) -> str:
    if isinstance(node.func, ast.Name):
        return node.func.id
    if isinstance(node.func, ast.Attribute):
        return node.func.attr
    return ""


def _probe(tree: ast.Module, interface: str) -> bool:
    """Check a named top-level pytest function for both a call and a check."""
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not fn.name.startswith(
            "test_"
        ):
            continue
        pending = list(fn.body)
        invoked = checked = False
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(node, ast.Call) and _call_name(node) == interface:
                invoked = True
            if isinstance(node, ast.Assert) and not isinstance(node.test, ast.Constant):
                checked = True
            if isinstance(node, ast.withitem) and isinstance(node.context_expr, ast.Call):
                if _call_name(node.context_expr) == "raises":
                    checked = True
            if invoked and checked:
                return True
            pending.extend(ast.iter_child_nodes(node))
    return False


def read_verification(ctx: Context) -> Evidence:
    # Wheels and deployed source copies need not contain the repository test suite.
    package = ctx.checkout / "skills" / "ecom_ops" if ctx.checkout else _PACKAGE
    root = package.parent.parent
    tests = root / "tests"
    if (
        package.name != "ecom_ops"
        or package.parent.name != "skills"
        or not _file_info(root)
        or not _file_info(package.parent)
        or not _file_info(package)
        or not _file_info(root / "pyproject.toml")
        or not (root / "pyproject.toml").is_file()
        or not _file_info(tests)
        or not tests.is_dir()
    ):
        return Evidence(
            "unknown", "Projektets testsvit saknas i installationen. Inga tester kördes."
        )
    gaps = []
    for label, relative, interface in _PROBES:
        path = tests / relative
        tree = None
        if _file_info(path.parent) and _file_info(path) and path.is_file():
            tree = _parse(path)
        if tree is None or not _probe(tree, interface):
            gaps.append(label)
    found = len(_PROBES) - len(gaps)
    text = (
        f"Statisk testinventering. För {found} av {len(_PROBES)} utvalda gränssnitt hittades "
        "anropsnamn och kontroll i samma testfunktion. Inga tester kördes."
    )
    if gaps:
        return Evidence("warning", text + " Granska först " + ", ".join(gaps[:3]) + ".")
    return Evidence("info", text + " Bekräfta resultatet med projektets testsvit.")


_OSCAR = (Permission.CODE_EDIT, Permission.ADMIN)
CAPABILITIES = (
    Capability("codebase", "Kodbas och importberoenden", _OSCAR, read_codebase),
    Capability("verification", "Test av kritiska gränssnitt", _OSCAR, read_verification),
)
