"""Enforce the one-way boundary between decisions and lifecycle observations."""

import ast
import importlib
import inspect
from pathlib import Path
from types import ModuleType
from typing import TypeAliasType, get_args, get_type_hints

from actraforge import domain
from actraforge.domain import AdmissionResult, EventDetail, LifecycleEvent, TransitionResult

DOMAIN_DIRECTORY = Path(domain.__file__).resolve().parent
OBSERVER_TYPES = (LifecycleEvent, EventDetail, TransitionResult, AdmissionResult)


def _mentions_event(annotation: object, aliases: frozenset[TypeAliasType] = frozenset()) -> bool:
    if any(annotation is event_type for event_type in OBSERVER_TYPES):
        return True
    if isinstance(annotation, TypeAliasType):
        return annotation not in aliases and _mentions_event(
            annotation.__value__, aliases | {annotation}
        )
    return any(_mentions_event(argument, aliases) for argument in get_args(annotation))


def _domain_modules() -> tuple[ModuleType, ...]:
    return tuple(
        importlib.import_module(f"{domain.__name__}.{path.stem}")
        for path in sorted(DOMAIN_DIRECTORY.glob("*.py"))
        if path.stem != "__init__"
    )


def test_st7_and_section_10_4_events_never_enter_decisions() -> None:
    public: list[object] = [getattr(domain, name) for name in domain.__all__]
    for module in _domain_modules():
        public.extend(
            func
            for name, func in inspect.getmembers(module, inspect.isfunction)
            if not name.startswith("_") and func.__module__ == module.__name__
        )
    for value in public:
        if any(value is observer_type for observer_type in OBSERVER_TYPES):
            continue
        constructor_or_function = value.__init__ if inspect.isclass(value) else value
        if not inspect.isfunction(constructor_or_function):
            continue
        for parameter, annotation in get_type_hints(constructor_or_function).items():
            if parameter != "return":
                assert not _mentions_event(annotation), (
                    constructor_or_function,
                    parameter,
                    annotation,
                )


def test_sequence_reads_are_limited_to_validation_and_event_numbering() -> None:
    for path in DOMAIN_DIRECTORY.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        for access in ast.walk(tree):
            if not isinstance(access, ast.Attribute) or access.attr != "sequence":
                continue
            assert isinstance(access.ctx, ast.Load)
            scope = parent[access]
            while not isinstance(scope, ast.FunctionDef):
                scope = parent[scope]
            assert path.stem == "state_machine"
            match scope.name:
                case "__post_init__":
                    owner = parent[scope]
                    assert isinstance(owner, ast.ClassDef)
                    assert owner.name in {"ActionState", "LifecycleEvent"}
                    assert isinstance(access.value, ast.Name)
                    assert access.value.id == "self"
                case "derive_event":
                    assert isinstance(access.value, ast.Name)
                    assert access.value.id == "after"
                case "apply":
                    increment = parent[access]
                    assert isinstance(increment, ast.BinOp)
                    assert isinstance(increment.op, ast.Add)
                    assert increment.left is access
                    assert isinstance(increment.right, ast.Constant)
                    assert increment.right.value == 1
                    argument = parent[increment]
                    assert isinstance(argument, ast.keyword)
                    assert argument.arg == "sequence"
                    assert isinstance(access.value, ast.Name)
                    assert access.value.id == "state"
                case "event_id_for":
                    continue
                case _:
                    raise AssertionError(f"Sequence read in {scope.name} at {path}:{access.lineno}")
