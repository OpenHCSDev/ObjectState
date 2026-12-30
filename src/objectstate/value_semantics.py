"""Shared value comparison semantics for declaration and state reconciliation."""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Set
from dataclasses import fields, is_dataclass
from functools import singledispatch

_NO_CUSTOM_EQ = object()


def _declares_mro_eq(cls: type) -> object:
    for base in cls.__mro__[:-1]:
        if "__eq__" in base.__dict__:
            eq_attr: object = base.__dict__["__eq__"]
            return eq_attr
    return _NO_CUSTOM_EQ


def _uses_structural_dataclass_equality(cls: type) -> bool:
    raw_eq = _declares_mro_eq(cls)
    if raw_eq is _NO_CUSTOM_EQ:
        return True
    return inspect.isfunction(raw_eq) and raw_eq.__code__.co_filename == "<string>"


def _dataclass_fields_equal(left: object, right: object) -> bool:
    cls = type(left)
    if not is_dataclass(cls):
        return False
    include_all = _declares_mro_eq(cls) is _NO_CUSTOM_EQ
    return all(
        semantic_values_equal(getattr(left, f.name), getattr(right, f.name))
        for f in fields(cls)
        if include_all or f.compare
    )


@singledispatch
def _keyed_pairs(val: object) -> tuple[tuple[object, object], ...]:
    del val
    return ()


@_keyed_pairs.register(Mapping)
def _(val: Mapping[object, object]) -> tuple[tuple[object, object], ...]:
    return tuple(val.items())


@_keyed_pairs.register(tuple)
def _(val: tuple[object, ...]) -> tuple[tuple[object, object], ...]:
    return tuple(enumerate(val))


@_keyed_pairs.register(list)
def _(val: list[object]) -> tuple[tuple[object, object], ...]:
    return tuple(enumerate(val))


@singledispatch
def _sequence_or_set_elements(val: object) -> tuple[object, ...]:
    del val
    return ()


@_sequence_or_set_elements.register(Set)
def _(val: Set[object]) -> tuple[object, ...]:
    return tuple(val)


@_sequence_or_set_elements.register(tuple)
def _(val: tuple[object, ...]) -> tuple[object, ...]:
    return val


@_sequence_or_set_elements.register(list)
def _(val: list[object]) -> tuple[object, ...]:
    return tuple(val)


@singledispatch
def _same_type_container_equal(left: object, right: object) -> object:
    del left, right
    return _NO_CUSTOM_EQ


@_same_type_container_equal.register(Mapping)
def _(left: Mapping[object, object], right: object) -> object:
    other = dict(_keyed_pairs(right))
    return left.keys() == other.keys() and all(
        semantic_values_equal(left[k], other[k]) for k in left
    )


@_same_type_container_equal.register(tuple)
def _(left: tuple[object, ...], right: object) -> object:
    other = _sequence_or_set_elements(right)
    return len(left) == len(other) and all(
        semantic_values_equal(a, b) for a, b in zip(left, other, strict=True)
    )


@_same_type_container_equal.register(list)
def _(left: list[object], right: object) -> object:
    other = _sequence_or_set_elements(right)
    return len(left) == len(other) and all(
        semantic_values_equal(a, b) for a, b in zip(left, other, strict=True)
    )


@_same_type_container_equal.register(Set)
def _(left: Set[object], right: object) -> object:
    other = _sequence_or_set_elements(right)
    if len(left) != len(other):
        return False
    return all(any(semantic_values_equal(item, cand) for cand in other) for item in left)


def _is_comparable_dataclass_pair(left: object, right: object) -> bool:
    cls = type(left)
    if cls is not type(right) or cls is type:
        return False
    return is_dataclass(cls) and _uses_structural_dataclass_equality(cls)


def semantic_values_equal(left: object, right: object) -> bool:
    """Compare parameter/live values structurally across dataclasses and containers."""
    if left is right:
        return True
    if _is_comparable_dataclass_pair(left, right):
        return _dataclass_fields_equal(left, right)
    if type(left) is type(right):
        container_eq = _same_type_container_equal(left, right)
        if container_eq is not _NO_CUSTOM_EQ:
            return bool(container_eq)
    try:
        return bool(left == right)
    except Exception:
        return False
