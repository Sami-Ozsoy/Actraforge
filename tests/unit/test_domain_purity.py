"""Enforce the domain import allowlist and ban impure names and builtins."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

ALLOWED_STDLIB = {
    "__future__",
    "abc",
    "collections",
    "collections.abc",
    "dataclasses",
    "datetime",
    "decimal",
    "enum",
    "functools",
    "hashlib",
    "itertools",
    "json",
    "re",
    "types",
    "typing",
    "unicodedata",
}
FORBIDDEN_NAMES = {
    "now",
    "utcnow",
    "today",
    "uuid4",
    "getenv",
    "environ",
    "getcontext",
    "setcontext",
    "localcontext",
    "lru_cache",
    "cache",
}
FORBIDDEN_BUILTINS = {
    "open",
    "print",
    "input",
    "__import__",
    "eval",
    "exec",
    "compile",
    "breakpoint",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
    "hash",
    "id",
}
DOMAIN_PACKAGE = "actraforge.domain"
DOMAIN_DIR = Path(__file__).resolve().parents[2] / "src" / "actraforge" / "domain"


def _imported_modules(node: ast.Import | ast.ImportFrom, package: str) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]

    module = resolve_name("." * node.level + (node.module or ""), package)
    if module == "actraforge":
        return [f"{module}.{alias.name}" for alias in node.names]
    return [module]


def _context_hash_initializers(tree: ast.Module) -> set[ast.Attribute]:
    """Recognize the three G-D assignments in the frozen context's initializer."""
    assignments = {
        f"object.__setattr__(self, '{name}_hash', {name}_hash(self.{name}))"
        for name in ("definition", "profile", "payload")
    }
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != "TransitionContext":
            continue
        for method in node.body:
            if isinstance(method, ast.FunctionDef) and method.name == "__post_init__":
                return {
                    stmt.value.func
                    for stmt in method.body
                    if isinstance(stmt, ast.Expr)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Attribute)
                    and ast.unparse(stmt.value) in assignments
                }
    return set()


def _purity_violations(
    source: str, package: str = DOMAIN_PACKAGE, *, module: str = ""
) -> list[str]:
    tree = ast.parse(source)
    initializers = (
        _context_hash_initializers(tree) if module == f"{DOMAIN_PACKAGE}.state_machine" else set()
    )
    violations = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for module in _imported_modules(node, package):
                if (
                    module not in ALLOWED_STDLIB
                    and module != DOMAIN_PACKAGE
                    and not module.startswith(f"{DOMAIN_PACKAGE}.")
                ):
                    violations.append(f"line {node.lineno}: forbidden import {module}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__") and node not in initializers:
                violations.append(f"line {node.lineno}: forbidden dunder attribute {node.attr}")
            elif isinstance(node.value, ast.Name) and node.value.id == "builtins":
                violations.append(f"line {node.lineno}: forbidden attribute builtins.{node.attr}")
            elif node.attr in FORBIDDEN_NAMES:
                violations.append(f"line {node.lineno}: forbidden attribute {node.attr}")
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, (ast.Load, ast.Del)) and node.id in FORBIDDEN_BUILTINS:
                violations.append(f"line {node.lineno}: forbidden builtin {node.id}")
            elif node.id in FORBIDDEN_NAMES:
                violations.append(f"line {node.lineno}: forbidden name {node.id}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "astimezone"
            and not node.args
            and not node.keywords
        ):
            violations.append(f"line {node.lineno}: forbidden astimezone without tz")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            violations.append(f"line {node.lineno}: forbidden global statement")
    return violations


def test_domain_modules_remain_pure() -> None:
    paths = sorted(DOMAIN_DIR.rglob("*.py"))
    assert paths, f"No domain modules found under {DOMAIN_DIR}"
    violations: list[str] = []
    for path in paths:
        package = ".".join((DOMAIN_PACKAGE, *path.parent.relative_to(DOMAIN_DIR).parts))
        violations.extend(
            f"{path.relative_to(DOMAIN_DIR)}:{violation}"
            for violation in _purity_violations(
                path.read_text(encoding="utf-8"), package, module=f"{package}.{path.stem}"
            )
        )
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize(
    ("source", "violation"),
    [
        ("import os", "forbidden import os"),
        ("import enum.zzz", "forbidden import enum.zzz"),
        ("from .. import infrastructure", "forbidden import actraforge.infrastructure"),
        (
            "from actraforge.domain_extra import recovery",
            "forbidden import actraforge.domain_extra",
        ),
        ("datetime.now()", "forbidden attribute now"),
        ("getenv('HOME')", "forbidden name getenv"),
        ("open('x')", "forbidden builtin open"),
        ("reader = open", "forbidden builtin open"),
        ("print(1)", "forbidden builtin print"),
        ("input()", "forbidden builtin input"),
        ("__import__('os')", "forbidden builtin __import__"),
        ("eval('x')", "forbidden builtin eval"),
        ("exec('x')", "forbidden builtin exec"),
        ("compile('x', '<string>', 'eval')", "forbidden builtin compile"),
        ("breakpoint()", "forbidden builtin breakpoint"),
        ("globals()", "forbidden builtin globals"),
        ("locals()", "forbidden builtin locals"),
        ("vars()", "forbidden builtin vars"),
        ("import builtins", "forbidden import builtins"),
        ("builtins.len", "forbidden attribute builtins.len"),
        ("getattr(x, 'field')", "forbidden builtin getattr"),
        ("setattr(x, 'field', 1)", "forbidden builtin setattr"),
        ("delattr(x, 'field')", "forbidden builtin delattr"),
        ("hash(x)", "forbidden builtin hash"),
        ("id(x)", "forbidden builtin id"),
        ("f = id", "forbidden builtin id"),
        ("object.__subclasses__()", "forbidden dunder attribute __subclasses__"),
        ("x.__class__", "forbidden dunder attribute __class__"),
        ("decimal.getcontext()", "forbidden attribute getcontext"),
        ("setcontext(value)", "forbidden name setcontext"),
        ("localcontext()", "forbidden name localcontext"),
        ("functools.lru_cache", "forbidden attribute lru_cache"),
        ("cache(function)", "forbidden name cache"),
        ("x.astimezone()", "forbidden astimezone without tz"),
        ("global value", "forbidden global statement"),
        ("nonlocal value", "forbidden global statement"),
    ],
)
def test_purity_checker_rejects_forbidden_source(source: str, violation: str) -> None:
    assert _purity_violations(source) == [f"line 1: {violation}"]


@pytest.mark.parametrize(
    ("method", "field", "module"),
    [
        ("update", "payload_hash", "state_machine"),
        ("__post_init__", "payload", "state_machine"),
        ("__post_init__", "payload_hash", "outcome"),
    ],
)
def test_purity_checker_rejects_setattr_outside_gd_initializers(
    method: str, field: str, module: str
) -> None:
    source = (
        f"class TransitionContext:\n    def {method}(self):\n"
        f"        object.__setattr__(self, {field!r}, payload_hash(self.payload))"
    )
    assert _purity_violations(source, module=f"{DOMAIN_PACKAGE}.{module}") == [
        "line 3: forbidden dunder attribute __setattr__"
    ]


@pytest.mark.parametrize(
    "source",
    [
        "from .recovery import RecoveryContext\nfrom .. import domain",
        "import collections.abc",
        "class P:\n    id: str",
        "x.astimezone(tz)",
        "x.astimezone(tz=tz)",
    ],
)
def test_purity_checker_accepts_pure_source(source: str) -> None:
    assert _purity_violations(source) == []
