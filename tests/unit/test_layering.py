"""ADR 0007 §2 layer boundaries and structural target adapter compatibility."""

import ast
from inspect import signature
from pathlib import Path
from sys import stdlib_module_names

from test_lab_imports import _domain_import_violations, _imports, _module_sources

from actraforge import domain
from actraforge.application.ports import TargetAdapter

SRC = Path(__file__).resolve().parents[2] / "src" / "actraforge"


def test_inner_layers_never_import_outer_layers_and_src_never_imports_lab() -> None:
    forbidden = {
        "domain": {"application", "infrastructure", "interfaces"},
        "application": {"infrastructure", "interfaces"},
        "infrastructure": {"interfaces"},
    }
    violations = []
    for path in sorted(SRC.rglob("*.py")):
        owner = ".".join(("actraforge", *path.relative_to(SRC).with_suffix("").parts))
        layer = owner.split(".")[1]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            for module, _ in _imports(node, owner):
                parts = module.split(".")
                if parts[0] == "lab" or (
                    parts[0] == "actraforge"
                    and len(parts) > 1
                    and parts[1] in forbidden.get(layer, set())
                ):
                    violations.append(f"{path.relative_to(SRC)}:{node.lineno}: {module}")
    assert not violations, "\n".join(violations)


def _module_imports(source: str, owner: str) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for module, names in _imports(node, owner):
                if (
                    module
                    in {
                        "actraforge.infrastructure",
                        "actraforge.infrastructure.temporal",
                        "temporalio",
                    }
                    and names
                ):
                    modules.update(f"{module}.{name}" for name in names)
                else:
                    modules.add(module)
    return modules


def test_application_imports_only_stdlib_and_internal_layers() -> None:
    violations = [
        f"{owner}: {module}"
        for owner, source in _module_sources()
        if owner.startswith("actraforge.application.")
        for module in _module_imports(source, owner)
        if module.partition(".")[0] not in stdlib_module_names | {"actraforge"}
    ]
    assert not violations, "\n".join(violations)


def test_codec_transitively_imports_only_stdlib_and_domain() -> None:
    sources = {
        owner.removesuffix(".__init__"): (owner, source) for owner, source in _module_sources()
    }
    todo = ["actraforge.infrastructure.codec", "actraforge", "actraforge.infrastructure"]
    checked: set[str] = set()
    violations = []
    while todo:
        name = todo.pop()
        if name in checked:
            continue
        checked.add(name)
        owner, source = sources[name]
        for module in _module_imports(source, owner):
            if module.partition(".")[0] in stdlib_module_names:
                continue
            if module == "actraforge.domain" or module.startswith("actraforge.domain."):
                package = sources.get(module)
                # Relative imports in the domain may name the package or a leaf module.
                if package is not None:
                    todo.append(module)
            else:
                violations.append(f"{owner}: {module}")
    assert not violations, "\n".join(violations)


def test_temporal_workflow_and_messages_import_only_sandbox_safe_modules() -> None:
    prefix = "actraforge.infrastructure.temporal"
    allowed = {
        "actraforge.domain",
        "actraforge.infrastructure.codec",
        f"{prefix}.messages",
        "temporalio.workflow",
        "temporalio.common",
        "temporalio.exceptions",
    }
    violations = [
        f"{owner}: {module}"
        for owner, source in _module_sources()
        if owner in {f"{prefix}.workflow", f"{prefix}.messages"}
        for module in _module_imports(source, owner)
        if module not in allowed and module.partition(".")[0] not in stdlib_module_names
    ]
    assert not violations, "\n".join(violations)


def test_runtime_imports_only_the_domain_public_api() -> None:
    public = frozenset(domain.__all__)
    violations = [
        violation
        for owner, source in _module_sources()
        if owner.startswith("actraforge.") and owner.split(".")[1] != "domain"
        for violation in _domain_import_violations(source, owner, public)
    ]
    assert not violations, "\n".join(violations)


def test_device_adapter_structurally_satisfies_the_port() -> None:
    from lab.adapters.device import DeviceAdapter

    adapter: type[TargetAdapter] = DeviceAdapter
    for method in ("render", "write", "read_state", "operation_status", "effect_events"):
        assert signature(getattr(adapter, method)) == signature(getattr(TargetAdapter, method))
