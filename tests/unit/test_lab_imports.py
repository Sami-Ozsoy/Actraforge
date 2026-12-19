"""Check every lab module and enforce the caller/simulator boundary."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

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
WIRE_IMPORTS = {
    WIRE: frozenset({"Transport", "Delivered", "TimedOut"}),
    CLOCK: frozenset({"ManualClock"}),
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


def _violations(source: str, owner: str) -> list[str]:
    package = (
        owner.removesuffix(".__init__") if owner.endswith(".__init__") else owner.rpartition(".")[0]
    )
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
        imports: list[tuple[str, tuple[str, ...]]]
        if isinstance(node, ast.Import):
            imports = [(alias.name, ()) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            names = tuple(alias.name for alias in node.names)
            if module in {"lab", "actraforge"}:
                imports = [(f"{module}.{name}", ()) for name in names]
            else:
                imports = [(module, names)]
        else:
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
        for module, names in imports:
            if (rule := _forbidden(owner, module, names)) is not None:
                violations.append(
                    f"{rule}: line {node.lineno}: {module} {', '.join(names)}".rstrip()
                )
    return violations


def test_lab_import_boundaries_sl_1_through_sl_5() -> None:
    violations: list[str] = []
    for directory in (ROOT, ROOT / "src"):
        package = "lab" if directory == ROOT else "actraforge"
        paths = sorted((directory / package).rglob("*.py"))
        assert paths
        for path in paths:
            owner = ".".join(path.relative_to(directory).with_suffix("").parts)
            violations.extend(
                f"{owner}: {violation}"
                for violation in _violations(path.read_text(encoding="utf-8"), owner)
            )
    assert not violations, "\n".join(violations)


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
        ("lab.adapters.device", "from ..simulator.wire import Transport, Delivered, TimedOut"),
        ("lab.scenarios.driver", "from lab.simulator.wire import Transport"),
        ("lab.adapters.device", "self._x"),
        ("lab.simulator.target", "from .truth import GroundTruth"),
        (SCHEDULE, "from heapq import heappush"),
        (PLAN, "from .transport import WriteFault"),
        ("lab.simulator.__init__", '"""Simulator."""'),
        ("actraforge.domain.foo", "from .. import domain"),
    ],
)
def test_checker_accepts_allowed_source(owner: str, source: str) -> None:
    assert _violations(source, owner) == []
