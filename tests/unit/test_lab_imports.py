"""Check every lab module and enforce the caller/simulator boundary."""

import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path
from sys import stdlib_module_names

import pytest

import actraforge.domain as domain

ROOT = Path(__file__).resolve().parents[2]
STDLIB_IMPORTS = frozenset(
    {
        "__future__",
        "collections",
        "collections.abc",
        "dataclasses",
        "enum",
        "hashlib",
        "heapq",
        "itertools",
        "json",
        "types",
        "typing",
    }
)
WIRE = "lab.simulator.wire"
CLOCK = "lab.simulator.clock"
SCHEDULE = "lab.simulator.schedule"
PLAN = "lab.simulator.plan"
TRANSPORT = "lab.simulator.transport"
SERVER = "lab.server"
RUNTIME = "lab.runtime"
WIRE_IMPORTS = {
    WIRE: frozenset({"Transport", "Delivered", "TimedOut"}),
    CLOCK: frozenset({"Clock", "ManualClock"}),
}
MODULE_IMPORTS = {
    "lab.adapters.device": frozenset({"actraforge.domain", WIRE, CLOCK}),
    "lab.scenarios.definitions": frozenset({"actraforge.domain"}),
    "lab.scenarios.driver": frozenset(
        {
            "actraforge.domain",
            "lab.adapters.device",
            "lab.scenarios.definitions",
            WIRE,
            CLOCK,
        }
    ),
}
REFLECTION = frozenset({"__import__", "getattr", "setattr", "delattr", "vars", "eval", "exec"})


def _within(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


def _caller(owner: str) -> bool:
    return _within(owner, "lab.adapters") or _within(owner, "lab.scenarios")


def _forbidden(owner: str, module: str, names: tuple[str, ...]) -> str | None:
    if _within(module, "importlib") or (module == "sys" and "modules" in names):
        return "SL-5"
    if module == "builtins" and REFLECTION.intersection(names):
        return "SL-5"
    if _within(owner, "actraforge"):
        if _within(module, "lab"):
            return "SL-1"
        return None
    if (_within(module, SERVER) and not _within(owner, SERVER)) or (
        _within(module, RUNTIME) and not _within(owner, RUNTIME)
    ):
        return "SL-2"
    if _within(owner, SERVER):
        if any(
            _within(module, prefix) for prefix in ("actraforge", "lab.adapters", "lab.scenarios")
        ):
            return "SL-2"
        if _within(module, "lab.simulator") or _within(module, SERVER):
            return None
        return _process_dependency(module, names)
    if _within(owner, RUNTIME):
        return _runtime_dependency(module, names)
    if module in STDLIB_IMPORTS:
        return None if "*" not in names else "SL-4"
    if _within(owner, "lab.simulator"):
        if any(
            _within(module, prefix) for prefix in ("actraforge", "lab.adapters", "lab.scenarios")
        ):
            return "SL-2"
        if _within(module, "lab.simulator"):
            if owner in {CLOCK, WIRE, "lab.simulator.truth", SCHEDULE}:
                return "§2"
            if owner == PLAN and module != TRANSPORT:
                return "§2"
            return None
    if _caller(owner):
        if _within(module, "lab.simulator") and (
            module not in WIRE_IMPORTS or not names or not WIRE_IMPORTS[module].issuperset(names)
        ):
            return "SL-3"
        if module in MODULE_IMPORTS.get(owner, ()):
            return None if "*" not in names else "§2"
        if _within(module, "lab") or _within(module, "actraforge"):
            return "§2"
    return "SL-4"


def _process_dependency(module: str, names: tuple[str, ...]) -> str | None:
    if module.partition(".")[0] not in stdlib_module_names:
        return "§2"
    return "§2" if "*" in names else None


def _runtime_dependency(module: str, names: tuple[str, ...]) -> str | None:
    if _within(module, "lab.simulator"):
        allowed = WIRE_IMPORTS.get(module, frozenset()) - {"ManualClock"}
        return None if names and allowed.issuperset(names) else "SL-3"
    if module == "actraforge.infrastructure.temporal":
        return None if names == ("create_worker_from_env",) else "§2"
    if (module, names) in {
        ("actraforge.application", ("ports",)),
        ("lab.scenarios", ("definitions",)),
    }:
        return None
    if module in {
        "actraforge.domain",
        "actraforge.application.ports",
        "lab.scenarios.definitions",
    } or any(_within(module, prefix) for prefix in ("lab.adapters", RUNTIME, "httpx")):
        return "§2" if "*" in names else None
    return _process_dependency(module, names)


def _from_module(node: ast.ImportFrom, owner: str) -> str:
    package = (
        owner.removesuffix(".__init__") if owner.endswith(".__init__") else owner.rpartition(".")[0]
    )
    return resolve_name("." * node.level + (node.module or ""), package)


def _imports(node: ast.Import | ast.ImportFrom, owner: str) -> list[tuple[str, tuple[str, ...]]]:
    if isinstance(node, ast.Import):
        return [(alias.name, ()) for alias in node.names]
    module = _from_module(node, owner)
    names = tuple(alias.name for alias in node.names)
    if module in {"lab", "actraforge"}:
        return [(f"{module}.{name}", ()) for name in names]
    return [(module, names)]


def _violations(source: str, owner: str) -> list[str]:
    violations: list[str] = []
    tree = ast.parse(source)
    if owner.startswith("lab.") and owner.endswith(".__init__"):
        match tree.body:
            case [ast.Expr(value=ast.Constant(value=str()))]:
                pass
            case _:
                violations.append("§2: lab package initializers must contain only a docstring")
    nodes = list(ast.walk(tree))
    sys_names = {"sys"} | {
        alias.asname
        for node in nodes
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "sys" and alias.asname is not None
    }
    for node in nodes:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            match node:
                case ast.Name(id=name) if name in REFLECTION:
                    violations.append(f"SL-5: line {node.lineno}: {name}")
                case ast.Attribute(value=value, attr=name) if (
                    name in REFLECTION
                    or (name == "modules" and isinstance(value, ast.Name) and value.id in sys_names)
                    or (
                        _caller(owner)
                        and name.startswith("_")
                        and not (isinstance(value, ast.Name) and value.id == "self")
                    )
                ):
                    violations.append(f"SL-5: line {node.lineno}: {ast.unparse(node)}")
            continue
        for module, names in _imports(node, owner):
            if (rule := _forbidden(owner, module, names)) is not None:
                violations.append(
                    f"{rule}: line {node.lineno}: {module} {', '.join(names)}".rstrip()
                )
    return violations


def _module_sources() -> Iterator[tuple[str, str]]:
    for directory in (ROOT, ROOT / "src"):
        package = "lab" if directory == ROOT else "actraforge"
        paths = sorted((directory / package).rglob("*.py"))
        assert paths
        for path in paths:
            owner = ".".join(path.relative_to(directory).with_suffix("").parts)
            yield owner, path.read_text(encoding="utf-8")


def test_lab_import_boundaries_sl_1_through_sl_5() -> None:
    violations = [
        f"{owner}: {violation}"
        for owner, source in _module_sources()
        for violation in _violations(source, owner)
    ]
    assert not violations, "\n".join(violations)


def _domain_bindings(imports: list[ast.Import | ast.ImportFrom], owner: str) -> dict[str, set[str]]:
    bindings: dict[str, set[str]] = {"actraforge": set(), domain.__name__: set()}
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.partition(".")[0]
                module = alias.name if alias.asname else root
                if module in bindings:
                    bindings[module].add(alias.asname or root)
        elif _from_module(node, owner) == "actraforge":
            bindings[domain.__name__].update(
                alias.asname or alias.name for alias in node.names if alias.name == "domain"
            )
    return bindings


def _internal_domain_attribute(
    node: ast.AST, bindings: dict[str, set[str]], public: frozenset[str]
) -> bool:
    match node:
        case ast.Attribute(value=ast.Name(id=root), attr=member):
            domain_access = root in bindings[domain.__name__]
        case ast.Attribute(
            value=ast.Attribute(value=ast.Name(id=root), attr="domain"), attr=member
        ):
            domain_access = root in bindings["actraforge"]
        case _:
            return False
    return domain_access and (member.startswith("_") or member not in public)


def _annotations(nodes: list[ast.AST]) -> Iterator[ast.expr]:
    for node in nodes:
        match node:
            case ast.arg(annotation=annotation) | ast.AnnAssign(annotation=annotation):
                if annotation is not None:
                    yield annotation
            case ast.FunctionDef(returns=annotation) | ast.AsyncFunctionDef(returns=annotation):
                if annotation is not None:
                    yield annotation
            case ast.TypeAlias(value=annotation):
                yield annotation


def _internal_string_annotation(
    annotation: str, bindings: dict[str, set[str]], public: frozenset[str]
) -> bool:
    try:
        tree = ast.parse(annotation.strip(), mode="eval")
    except SyntaxError:
        return False
    return any(
        _internal_domain_attribute(node, bindings, public)
        or (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _internal_string_annotation(node.value, bindings, public)
        )
        for node in ast.walk(tree)
    )


def _domain_import_violations(source: str, owner: str, public: frozenset[str]) -> list[str]:
    violations: list[str] = []
    nodes = list(ast.walk(ast.parse(source)))
    imports = [node for node in nodes if isinstance(node, (ast.Import, ast.ImportFrom))]
    for imported in imports:
        for module, names in _imports(imported, owner):
            if module.startswith(f"{domain.__name__}.") or (
                module == domain.__name__
                and any(name.startswith("_") or name not in public for name in names)
            ):
                violations.append(f"{owner}:{imported.lineno}: {ast.unparse(imported)}")
    bindings = _domain_bindings(imports, owner)
    for node in nodes:
        if isinstance(node, ast.Attribute) and _internal_domain_attribute(node, bindings, public):
            violations.append(f"{owner}:{node.lineno}: {ast.unparse(node)}")

    # A forward reference can spell out the package without binding it in the module.
    bindings["actraforge"].add("actraforge")
    for annotation in _annotations(nodes):
        for node in ast.walk(annotation):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and _internal_string_annotation(node.value, bindings, public)
            ):
                violations.append(f"{owner}:{node.lineno}: {ast.unparse(node)}")
    return violations


def test_lab_imports_only_the_domain_public_api() -> None:
    public = frozenset(domain.__all__)
    violations = [
        violation
        for owner, source in _module_sources()
        if _within(owner, "lab")
        for violation in _domain_import_violations(source, owner, public)
    ]
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize(
    ("owner", "source"),
    [
        ("lab.scenarios.driver", "import actraforge.domain.evaluation as evaluator"),
        ("lab.adapters.device", "from actraforge.domain import evaluation"),
        ("lab.adapters.device", "from actraforge.domain import _private as public"),
        ("actraforge.application", "from .domain.evaluation import evaluate"),
        ("actraforge.interfaces.__init__", "from ..domain import RecoveryContext"),
    ],
)
def test_domain_import_boundary_rejects_internal_imports(owner: str, source: str) -> None:
    assert _domain_import_violations(source, owner, frozenset(domain.__all__)) == [
        f"{owner}:1: {source}"
    ]


@pytest.mark.parametrize(
    ("owner", "source", "expression"),
    [
        (
            "lab.scenarios.driver",
            "from actraforge import domain\ndomain.evaluation.evaluate",
            "domain.evaluation",
        ),
        ("lab.adapters.device", "import actraforge.domain as dm\ndm.evaluation", "dm.evaluation"),
        (
            "lab.adapters.device",
            "import actraforge.domain\nactraforge.domain.evaluation.evaluate",
            "actraforge.domain.evaluation",
        ),
        ("actraforge.application", "from . import domain\ndomain.evaluation", "domain.evaluation"),
        (
            "actraforge.interfaces.__init__",
            "from .. import domain as dm\ndm._private",
            "dm._private",
        ),
        (
            "actraforge.application",
            "import actraforge as af\naf.domain.evaluation",
            "af.domain.evaluation",
        ),
        (
            "lab.adapters.device",
            "def inspect_result() -> 'actraforge.domain.evaluation.EvaluationResult': ...",
            "'actraforge.domain.evaluation.EvaluationResult'",
        ),
        (
            "lab.adapters.device",
            "import actraforge.domain as dm\nvalue: list['dm.evaluation.EvaluationResult']",
            "'dm.evaluation.EvaluationResult'",
        ),
    ],
)
def test_domain_import_boundary_rejects_internal_references(
    owner: str, source: str, expression: str
) -> None:
    assert _domain_import_violations(source, owner, frozenset(domain.__all__)) == [
        f"{owner}:{len(source.splitlines())}: {expression}"
    ]


def test_domain_import_boundary_accepts_public_references() -> None:
    source = """\
from . import domain
import actraforge as af
import actraforge.domain as dm

def result(state: af.domain.ActionState) -> 'dm.TransitionResult':
    return domain.apply(state)

message = 'actraforge.domain.evaluation.EvaluationResult'
"""
    violations = _domain_import_violations(
        source, "actraforge.application", frozenset(domain.__all__)
    )
    assert violations == []


@pytest.mark.parametrize(
    ("owner", "source", "rule"),
    [
        ("actraforge.domain.foo", "import lab.simulator", "SL-1"),
        ("actraforge.domain.foo", "from lab import simulator", "SL-1"),
        ("lab.simulator.target", "from actraforge import domain", "SL-2"),
        ("lab.simulator.target", "import lab.adapters.device", "SL-2"),
        ("lab.simulator.target", "from .. import scenarios", "SL-2"),
        ("lab.adapters.device", "import lab.simulator", "SL-3"),
        ("lab.adapters.device", "from lab import simulator", "SL-3"),
        ("lab.scenarios.driver", "from lab.simulator import truth", "SL-3"),
        ("lab.scenarios.driver", "from ..simulator import clock", "SL-3"),
        ("lab.scenarios.driver", "from .. import simulator", "SL-3"),
        ("lab.adapters.device", "from ..simulator.target import FakeDeviceTarget", "SL-3"),
        ("lab.adapters.device", "import lab.simulator.transport as transport", "SL-3"),
        ("lab.adapters.device", "from lab.simulator.transport import Transport", "SL-3"),
        ("lab.scenarios.driver", "from lab.simulator.transport import Delivered", "SL-3"),
        ("lab.adapters.device", "from ..simulator.transport import WriteFault as Fault", "SL-3"),
        ("lab.adapters.device", "from ..simulator.transport import *", "SL-3"),
        ("lab.adapters.device", "import lab.simulator.clock", "SL-3"),
        ("lab.adapters.device", "import lab.simulator.wire", "SL-3"),
        ("lab.adapters.device", "from ..simulator.wire import GroundTruth", "SL-3"),
        ("lab.scenarios.definitions", "from lab.simulator.clock import ManualClock", "§2"),
        ("lab.simulator.clock", "from .truth import GroundTruth", "§2"),
        (SCHEDULE, "from .clock import ManualClock", "§2"),
        (PLAN, "from .target import DeviceFeatures", "§2"),
        (PLAN, "import random", "SL-4"),
        ("lab.simulator.__init__", '"""Simulator."""\nfrom .truth import GroundTruth', "§2"),
        ("lab.adapters.device", "import importlib; importlib.import_module(name)", "SL-5"),
        (
            "actraforge.domain.foo",
            "from importlib import import_module as load; load(name)",
            "SL-5",
        ),
        ("actraforge.domain.foo", "import sys as s; s.modules[name]", "SL-5"),
        ("lab.adapters.device", "import sys; sys.modules[name]", "SL-5"),
        ("lab.adapters.device", "from sys import modules as loaded", "SL-5"),
        ("lab.adapters.device", "__import__(name)", "SL-5"),
        ("actraforge.domain.foo", "from builtins import __import__ as load", "SL-5"),
        ("lab.scenarios.driver", "adapter.transport._truth", "SL-5"),
        ("lab.scenarios.driver", "self.adapter.transport._truth", "SL-5"),
        ("lab.adapters.device", "getattr(adapter.transport, name)", "SL-5"),
        ("lab.scenarios.driver", "import subprocess", "SL-4"),
        ("actraforge.interfaces.api", "import lab.server", "SL-1"),
        ("lab.simulator.world", "from .. import server", "SL-2"),
        ("lab.runtime.worker", "from ..server import __main__", "SL-2"),
        ("lab.adapters.device", "from ..server import handlers", "SL-2"),
        ("lab.adapters.device", "from .. import server", "SL-2"),
        ("lab.server.__main__", "from actraforge import domain", "SL-2"),
        ("lab.server.__main__", "from .. import adapters", "SL-2"),
        ("lab.server.__main__", "import lab.scenarios.definitions", "SL-2"),
        ("lab.server.__main__", "from ..runtime import worker", "SL-2"),
        ("lab.server.__main__", "import httpx", "§2"),
        ("lab.server.__main__", "from importlib import import_module", "SL-5"),
        ("actraforge.infrastructure.codec", "getattr(value, name)", "SL-5"),
        ("lab.adapters.device", "from .. import runtime", "SL-2"),
        ("lab.scenarios.driver", "from ..runtime.transport import HttpTransport", "SL-2"),
        ("lab.simulator.world", "import lab.runtime.worker", "SL-2"),
        ("lab.runtime.transport", "from lab.simulator.clock import ManualClock", "SL-3"),
        ("lab.runtime.transport", "import lab.simulator.wire", "SL-3"),
        ("lab.runtime.worker", "from lab.simulator import world", "SL-3"),
        ("lab.runtime.worker", "from lab.scenarios.driver import ActionDriver", "§2"),
        ("lab.runtime.worker", "from actraforge.infrastructure.temporal import Activities", "§2"),
        ("lab.runtime.worker", "import actraforge.infrastructure.temporal", "§2"),
        ("lab.runtime.worker", "from actraforge.infrastructure.db import Repository", "§2"),
        ("lab.runtime.worker", "import temporalio", "§2"),
        ("lab.runtime.transport", "from sys import modules", "SL-5"),
    ],
)
def test_checker_rejects_violating_source(owner: str, source: str, rule: str) -> None:
    assert any(violation.startswith(f"{rule}:") for violation in _violations(source, owner))


@pytest.mark.parametrize(
    "module",
    [
        "random",
        "secrets",
        "time",
        "datetime",
        "uuid",
        "socket",
        "threading",
        "asyncio",
        "os",
        "subprocess",
        "pathlib",
        "third_party",
    ],
)
def test_checker_rejects_each_sl_4_module(module: str) -> None:
    assert _violations(f"import {module} as alias", "lab.simulator.target") == [
        f"SL-4: line 1: {module}"
    ]


@pytest.mark.parametrize(
    ("owner", "source"),
    [
        ("lab.adapters.device", "from ..simulator.clock import ManualClock"),
        ("lab.adapters.device", "from ..simulator.clock import Clock"),
        ("lab.adapters.device", "from ..simulator.wire import Transport, Delivered, TimedOut"),
        ("lab.scenarios.driver", "from lab.simulator.wire import Transport"),
        ("lab.adapters.device", "self._x"),
        ("lab.simulator.target", "from .truth import GroundTruth"),
        (SCHEDULE, "from heapq import heappush"),
        (PLAN, "from .transport import WriteFault"),
        ("lab.simulator.__init__", '"""Simulator."""'),
        ("actraforge.domain.foo", "from .. import domain"),
        ("lab.server.__init__", '"""HTTP simulator."""'),
        ("lab.server.__main__", "import http.server, threading, time, json, os"),
        ("lab.server.__main__", "from . import handlers"),
        ("lab.server.__main__", "import lab.server.handlers"),
        ("lab.server.__main__", "from ..simulator.world import SimulatedWorld"),
        ("lab.runtime.transport", "import httpx, time, uuid"),
        ("lab.runtime.transport", "from ..simulator.clock import Clock"),
        ("lab.runtime.transport", "from ..simulator.wire import Transport, Delivered, TimedOut"),
        ("lab.runtime.worker", "from actraforge.application.ports import TargetAdapter"),
        (
            "lab.runtime.worker",
            "from actraforge.infrastructure.temporal import create_worker_from_env",
        ),
        ("lab.runtime.worker", "from ..adapters.device import DeviceAdapter"),
        ("lab.runtime.worker", "from ..scenarios.definitions import FULL_PROFILE"),
        ("lab.runtime.worker", "from ..scenarios import definitions"),
        ("lab.runtime.worker", "from actraforge.application import ports"),
        ("lab.runtime.worker", "from .transport import HttpTransport"),
    ],
)
def test_checker_accepts_allowed_source(owner: str, source: str) -> None:
    assert _violations(source, owner) == []
