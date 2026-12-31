"""Structural and nominal subtype invariants for lazy dataclass declarations."""

from dataclasses import dataclass
import inspect

import objectstate.lazy_factory as lazy_factory
from objectstate.lazy_factory import LazyResolutionDataclass, bind_lazy_resolution_to_class


def test_no_lazy_class_is_looked_up_by_constructed_name() -> None:
    source = inspect.getsource(lazy_factory)
    assert "LAZY_CONFIG_PREFIX" not in source
    assert "getattr(sys.modules" not in source


def test_bound_concrete_class_registers_under_nominal_lazy_abc() -> None:
    @dataclass
    class BoundInvariantConfig:
        value: str | None = None

    bind_lazy_resolution_to_class(BoundInvariantConfig)
    assert issubclass(BoundInvariantConfig, LazyResolutionDataclass)
