"""Shared value comparison semantics for declaration and state reconciliation."""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Set
from dataclasses import fields, is_dataclass
from functools import singledispatch
from typing import cast


def _declares_mro_eq(cls: type) -> object | None:
    for base in cls.__mro__[:-1]:
        if "__eq__" in base.__dict__:
            return base.__dict__["__eq__"]
    return None


def _uses_structural_dataclass_equality(cls: type) -> bool:
    raw_eq = _declares_mro_eq(cls)
    if raw_eq is None:
        return True
    return inspect.isfunction(raw_eq) and raw_eq.__code__.co_filename == "<string>"


def _dataclass_fields_equal(left: object, right: object) -> bool:
    include_all = _declares_mro_eq(type(left)) is None
    return all(
        semantic_values_equal(getattr(left, f.name), getattr(right, f.name))
        for f in fields(left)  # type: ignore[arg-type]
        if include_all or f.compare
    )


@singledispatch
def _same_type_container_equal(left: object, right: object) -> bool | None:
    del left, right
    return None


@_same_type_container_equal.register(Mapping)
def _(left: Mapping[object, object], right: object) -> bool | None:
    other = cast(Mapping[object, object], right)
    return left.keys() == other.keys() and all(
        semantic_values_equal(left[k], other[k]) for k in left
    )


@_same_type_container_equal.register(tuple)
def _(left: tuple[object, ...], right: object) -> bool | None:
    other = cast(tuple[object, ...], right)
    return len(left) == len(other) and all(
        semantic_values_equal(a, b) for a, b in zip(left, other, strict=True)
    )


@_same_type_container_equal.register(list)
def _(left: list[object], right: object) -> bool | None:
    other = cast(list[object], right)
    return len(left) == len(other) and all(
        semantic_values_equal(a, b) for a, b in zip(left, other, strict=True)
    )


@_same_type_container_equal.register(Set)
def _(left: Set[object], right: object) -> bool | None:
    other = cast(Set[object], right)
    if len(left) != len(other):
        return False
    return all(any(semantic_values_equal(item, cand) for cand in other) for item in left)


def _is_comparable_dataclass_pair(left: object, right: object) -> bool:
    cls = type(left)
    if cls is not type(right) or cls is type:
        return False
    return is_dataclass(cls) and _uses_structural_dataclass_equality(cls)


def semantic_values_equal(left: object, right: object) -> bool:
    """Compare nested values without requiring hashability or dataclass ``eq=True``."""
    if left is right:
        return True
    if _is_comparable_dataclass_pair(left, right):
        return _dataclass_fields_equal(left, right)
    if type(left) is type(right):
        by_container = _same_type_container_equal(left, right)
        if by_container is not None:
            return by_container
    try:
        comparison = left == right
    except Exception:
        return False
    try:
        return bool(comparison)
    except (TypeError, ValueError):
        return False
