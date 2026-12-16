"""Typed UI visibility markers for configuration classes."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from typing import TypeVar


T = TypeVar("T", bound=type)

_hidden_ui_types: set[type] = set()
_special_ui_fields_by_owner: dict[type, frozenset[str]] = {}


@dataclass(frozen=True)
class UIParameterVisibilityRequest:
    """Visibility request for one parameter field."""

    owner_type: type | None
    field_name: str
    field_type_candidate: object
    field_metadata_hidden: bool = False


def mark_ui_hidden_config(config_type: T) -> T:
    """Register a config class as hidden from UI form/navigation surfaces."""

    _hidden_ui_types.add(config_type)
    return config_type


def is_ui_hidden_config_type(config_type: type) -> bool:
    """Return True when a config class is explicitly hidden from UI surfaces."""

    return config_type in _hidden_ui_types


def mark_ui_special_fields(*field_names: str):
    """Decorator registering fields handled by custom UI editors."""

    def decorator(owner_type: T) -> T:
        if not field_names:
            raise ValueError("UI special field registration requires at least one field")
        declared = frozenset(field_names)
        registered = _special_ui_fields_by_owner.get(owner_type)
        if registered is not None and registered != declared:
            raise ValueError(
                f"{owner_type.__qualname__} already declares UI special fields "
                f"{sorted(registered)!r}; it cannot also declare {sorted(declared)!r}."
            )
        _special_ui_fields_by_owner[owner_type] = declared
        return owner_type

    return decorator


def should_hide_ui_parameter(request: UIParameterVisibilityRequest) -> bool:
    """Return True when a parameter should be omitted from generic UI forms."""

    owner_type = request.owner_type
    has_special = (
        owner_type in _special_ui_fields_by_owner
        and request.field_name in _special_ui_fields_by_owner[owner_type]
    )
    is_hidden_candidate = (
        inspect.isclass(request.field_type_candidate)
        and request.field_type_candidate in _hidden_ui_types
    )
    return has_special or request.field_metadata_hidden or is_hidden_candidate
