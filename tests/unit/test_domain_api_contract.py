"""Check the public domain exports and types against DOMAIN_API.md."""

import re
from collections.abc import Iterator
from dataclasses import fields, is_dataclass
from importlib import import_module
from inspect import isfunction
from pathlib import Path
from sys import stdlib_module_names
from typing import Annotated, Literal, TypeAliasType, get_args, get_origin, get_type_hints

import actraforge.domain as domain

CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "DOMAIN_API.md"


def _section(number: int) -> str:
    _, heading, body = CONTRACT.read_text(encoding="utf-8").partition(f"\n## {number}. ")
    assert heading, f"Missing DOMAIN_API.md §{number}"
    return body.split("\n## ", 1)[0]


def _public_names() -> dict[str, str]:
    rows = [line for line in _section(3).splitlines() if line.startswith("|")]
    assert rows[:2] == ["| Name | Module | For |", "| --- | --- | --- |"]
    names: dict[str, str] = {}
    for row in rows[2:]:
        match = re.fullmatch(r"\| `(\w+)` \| (\w+) \| ([^|]+) \|", row)
        assert match is not None, row
        name, module, audiences = match.groups()
        assert name not in names, name
        assert all(
            audience.strip() in {"author", "adapter", "runtime", "all"}
            for audience in audiences.split(",")
        ), f"{name}: invalid For value {audiences!r}"
        names[name] = module
    assert names
    return names


def test_domain_exports_match_section_3() -> None:
    public = _public_names()
    assert set(domain.__all__) == public.keys()
    assert len(domain.__all__) == len(public)
    for name, module in public.items():
        assert getattr(domain, name) is getattr(import_module(f"{domain.__name__}.{module}"), name)


def test_section_4_names_are_only_importable_from_submodules() -> None:
    public = _public_names()
    entries = re.findall(r"^- (\w+): ([^\n]*(?:\n  [^\n]*)*)", _section(4), flags=re.M)
    assert entries
    for module, entry in entries:
        names = re.findall(r"`(\w+)`", entry)
        assert names, entry
        submodule = import_module(f"{domain.__name__}.{module}")
        if entry.startswith("every name"):
            assert module not in public.values(), f"{module} is entirely internal"
            # An imported dependency remains public through its own defining module.
            names.extend(
                name
                for name, value in vars(submodule).items()
                if not name.startswith("_")
                and (
                    name not in public
                    or value
                    is not getattr(import_module(f"{domain.__name__}.{public[name]}"), name)
                )
            )
        for name in names:
            assert not hasattr(domain, name), f"{module}.{name} is exposed on {domain.__name__}"
            assert hasattr(submodule, name), f"{module}.{name} is missing"


def _annotation_references(
    annotation: object, seen_aliases: set[TypeAliasType]
) -> Iterator[object]:
    if annotation is Ellipsis:
        return
    if isinstance(annotation, list):  # Callable argument types
        for argument in annotation:
            yield from _annotation_references(argument, seen_aliases)
        return
    origin = get_origin(annotation)
    if origin is not None:
        arguments = get_args(annotation)
        if origin is Annotated:
            yield from _annotation_references(arguments[0], seen_aliases)
            return
        yield from _annotation_references(origin, seen_aliases)
        for argument in arguments:
            reference = type(argument) if origin is Literal else argument
            yield from _annotation_references(reference, seen_aliases)
        return
    yield annotation
    if isinstance(annotation, TypeAliasType) and annotation not in seen_aliases:
        seen_aliases.add(annotation)
        yield from _annotation_references(annotation.__value__, seen_aliases)


def _assert_public_annotation(label: str, annotation: object, public: dict[str, object]) -> None:
    for reference in _annotation_references(annotation, set()):
        module = getattr(reference, "__module__", "").partition(".")[0]
        assert module in stdlib_module_names or any(
            reference is exported for exported in public.values()
        ), f"{label} references {reference!r}"


def test_public_dataclass_annotations_use_public_types() -> None:
    public = {name: getattr(domain, name) for name in _public_names()}
    for name, model in public.items():
        if not isinstance(model, type) or not is_dataclass(model):
            continue
        hints = get_type_hints(model)
        for field in fields(model):
            _assert_public_annotation(f"{name}.{field.name}", hints[field.name], public)


def _public_method_hints(model: type) -> Iterator[tuple[str, dict[str, object]]]:
    seen: set[str] = set()
    for base in model.__mro__:
        for name, descriptor in vars(base).items():
            if name in seen or (name.startswith("_") and name not in {"__new__", "__init__"}):
                continue
            seen.add(name)
            methods: tuple[object, ...]
            if isinstance(descriptor, staticmethod | classmethod):
                methods = (descriptor.__func__,)
            elif isinstance(descriptor, property):
                methods = (descriptor.fget, descriptor.fset, descriptor.fdel)
            else:
                methods = (descriptor,)
            for method in methods:
                if isfunction(method):
                    yield name, get_type_hints(method, localns=vars(base))


def test_public_function_and_method_annotations_use_public_types() -> None:
    public = {name: getattr(domain, name) for name in _public_names()}
    for name, exported in public.items():
        if isfunction(exported):
            for parameter, annotation in get_type_hints(exported).items():
                _assert_public_annotation(f"{name}.{parameter}", annotation, public)
        elif isinstance(exported, type):
            for method, hints in _public_method_hints(exported):
                for parameter, annotation in hints.items():
                    _assert_public_annotation(f"{name}.{method}.{parameter}", annotation, public)


def test_public_type_aliases_use_public_types() -> None:
    public = {name: getattr(domain, name) for name in _public_names()}
    for name, exported in public.items():
        if isinstance(exported, TypeAliasType):
            _assert_public_annotation(name, exported, public)
