"""Shared value comparison semantics for declaration and state reconciliation."""

from __future__ import annotations

import inspect
from collections.abc import Mapping, Set
from dataclasses import fields, is_dataclass
from functools import singledispatch

_NO_CUSTOM_EQ = object()


def _uses_structural_dataclass_equality(cls: type) -> bool:
    raw_eq: object = cls.__eq__
    if raw_eq is object.__eq__:
        return True
    return inspect.isfunction(raw_eq) and raw_eq.__code__.co_filename == "<string>"


def _dataclass_fields_equal(left: object, right: object) -> bool:
    cls = type(left)
    if not is_dataclass(cls):
        return False
    include_all = cls.__eq__ is object.__eq__
    return all(
        semantic_values_equal(getattr(left, f.name), getattr(right, f.name))
        for f in fields(cls)
        if include_all or f.compare
    )


@singledispatch
def _container_tag(val: object) -> int:
    del val
    return 0


@_container_tag.register(Mapping)
def _(_val: Mapping[object, object]) -> int:
    return 1


@_container_tag.register(tuple)
def _(_val: tuple[object, ...]) -> int:
    return 2


@_container_tag.register(list)
def _(_val: list[object]) -> int:
    return 3


@_container_tag.register(Set)
def _(_val: Set[object]) -> int:
    return 4


@_container_tag.register(type)
def _(_val: type) -> int:
    return 5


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
def _same_tag_container_equal(left: object, right: object) -> bool:
    del left, right
    return False


@_same_tag_container_equal.register(Mapping)
def _(left: Mapping[object, object], right: object) -> bool:
    other = dict(_keyed_pairs(right))
    return left.keys() == other.keys() and all(
        semantic_values_equal(left[k], other[k]) for k in left
    )


@_same_tag_container_equal.register(tuple)
def _(left: tuple[object, ...], right: object) -> bool:
    other = _sequence_or_set_elements(right)
    return len(left) == len(other) and all(
        semantic_values_equal(a, b) for a, b in zip(left, other, strict=True)
    )


@_same_tag_container_equal.register(list)
def _(left: list[object], right: object) -> bool:
    other = _sequence_or_set_elements(right)
    return len(left) == len(other) and all(
        semantic_values_equal(a, b) for a, b in zip(left, other, strict=True)
    )


@_same_tag_container_equal.register(Set)
def _(left: Set[object], right: object) -> bool:
    other = _sequence_or_set_elements(right)
    if len(left) != len(other):
        return False
    return all(any(semantic_values_equal(item, cand) for cand in other) for item in left)


@_same_tag_container_equal.register(type)
def _(left: type, right: object) -> bool:
    return left is right


def _is_comparable_dataclass_pair(left: object, right: object) -> bool:
    cls_l = type(left)
    cls_r = type(right)
    if not (issubclass(cls_l, cls_r) and issubclass(cls_r, cls_l)):
        return False
    return is_dataclass(cls_l) and _uses_structural_dataclass_equality(cls_l)


def semantic_values_equal(left: object, right: object) -> bool:
    """Compare parameter/live values structurally across dataclasses and containers."""
    if left is right:
        return True
    left_tag = _container_tag(left)
    right_tag = _container_tag(right)
    if left_tag or right_tag:
        return left_tag == right_tag and _same_tag_container_equal(left, right)
    if _is_comparable_dataclass_pair(left, right):
        return _dataclass_fields_equal(left, right)
    try:
        return bool(left == right)
    except Exception:
        return False
