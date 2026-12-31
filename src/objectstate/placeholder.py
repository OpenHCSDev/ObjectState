"""
Generic lazy placeholder service for UI integration.

Provides placeholder text resolution for lazy configuration dataclasses
using contextvars-based context management.
"""

from enum import Enum

from objectstate.field_access import DataclassFieldAccess, is_dataclass_instance


class LazyDefaultPlaceholderService:
    """Placeholder text formatter for resolved configuration values."""

    PLACEHOLDER_PREFIX = "Default"
    NONE_VALUE_TEXT = "(none)"

    @staticmethod
    def _format_scalar(value: object) -> str:
        """Format one non-dataclass resolved value for placeholder display."""
        if isinstance(value, Enum):
            return f"{type(value).__name__}.{value.name}"
        return str(value)

    @staticmethod
    def _format_placeholder_text(resolved_value: object, prefix: str) -> str | None:
        """Format resolved value into placeholder text."""
        if resolved_value is None:
            value_text = LazyDefaultPlaceholderService.NONE_VALUE_TEXT
        elif is_dataclass_instance(resolved_value):
            value_text = LazyDefaultPlaceholderService._format_nested_dataclass_summary(
                resolved_value
            )
        else:
            value_text = LazyDefaultPlaceholderService._format_scalar(resolved_value)

        if not prefix:
            return value_text
        if prefix.endswith(": "):
            return f"{prefix}{value_text}"
        if prefix.endswith(":"):
            return f"{prefix} {value_text}"
        return f"{prefix}: {value_text}"

    @staticmethod
    def _format_nested_dataclass_summary(dataclass_instance: object) -> str:
        """Format nested dataclass with all field values for user-friendly placeholders."""
        class_name = dataclass_instance.__class__.__name__
        all_fields = DataclassFieldAccess.ordered_field_names(dataclass_instance)

        field_summaries = []
        for field_name in all_fields:
            value = DataclassFieldAccess.raw_value(dataclass_instance, field_name)
            if value is None:
                continue
            if isinstance(value, str) and len(value) > 20:
                formatted_value = f"{value[:17]}..."
            elif is_dataclass_instance(value):
                formatted_value = f"{value.__class__.__name__}(...)"
            else:
                formatted_value = LazyDefaultPlaceholderService._format_scalar(value)
            field_summaries.append(f"{field_name}={formatted_value}")

        if field_summaries:
            return ", ".join(field_summaries)
        return f"{class_name} (default settings)"
