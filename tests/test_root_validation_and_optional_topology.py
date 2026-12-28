"""Regression tests for root-level dataclass validation (#47) and optional dataclass topology (#48)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Optional

from annotated_types import Ge
import pytest
from python_introspect import AnnotatedDataclassValidationMixin, AnnotationValidationError

from objectstate import ObjectState, ObjectStateRegistry


@pytest.fixture(autouse=True)
def _clear_registry() -> None:
    ObjectStateRegistry.clear()
    yield
    ObjectStateRegistry.clear()


@dataclass
class _ValidatedInner(AnnotatedDataclassValidationMixin):
    count: Annotated[int, Ge(1)] = 1


@dataclass
class _ValidatedRoot(AnnotatedDataclassValidationMixin):
    count: Annotated[int, Ge(1)] = 1
    inner: _ValidatedInner = field(default_factory=_ValidatedInner)


@dataclass
class _OptionalLeaf:
    depth: int = 1


@dataclass
class _OptionalHolder:
    extra: Optional[_OptionalLeaf] = None


def test_root_and_nested_parameter_updates_enforce_identical_validation() -> None:
    state = ObjectState(_ValidatedRoot(), scope_id="validated_root")

    with pytest.raises((AnnotationValidationError, ValueError)):
        state.update_parameter("inner.count", 0)
    assert state.parameters["inner.count"] == 1
    assert state.dirty_fields == set()

    with pytest.raises((AnnotationValidationError, ValueError)):
        state.update_parameter("count", 0)
    assert state.parameters["count"] == 1
    assert state.dirty_fields == set()
    assert state.to_object() == _ValidatedRoot(count=1, inner=_ValidatedInner(count=1))

    state.update_parameter("count", 3)
    assert state.parameters["count"] == 3
    assert state.to_object().count == 3


def test_optional_dataclass_transitions_between_none_and_populated_children() -> None:
    state = ObjectState(_OptionalHolder(extra=None), scope_id="opt_from_none")
    assert "extra.depth" not in state.parameters

    state.update_parameter("extra", _OptionalLeaf(depth=5))
    assert state.parameters["extra.depth"] == 5
    assert state.to_object() == _OptionalHolder(extra=_OptionalLeaf(depth=5))

    populated = ObjectState(_OptionalHolder(extra=_OptionalLeaf(depth=1)), scope_id="opt_to_none")
    populated.update_parameter("extra.depth", 7)
    assert populated.parameters["extra.depth"] == 7

    populated.update_parameter("extra", None)
    assert "extra.depth" not in populated.parameters
    assert populated.parameters["extra"] is None
    assert populated.to_object().extra is None
