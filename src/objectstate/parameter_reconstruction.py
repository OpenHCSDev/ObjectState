"""Reconstruct each raw or resolved dataclass using that snapshot's own members."""

from collections.abc import Mapping
from dataclasses import dataclass, is_dataclass

from python_introspect import UnifiedParameterAnalyzer

from objectstate.field_access import DottedFieldPath
from objectstate.lazy_factory import get_base_type_for_lazy
from objectstate.parameter_structure import ParameterStructure


@dataclass
class ParameterReconstruction:
    """Walk declared direct fields, never rescan the whole flat map per child."""

    target: object
    parameters: Mapping[str, object]
    structure: ParameterStructure

    def context_object(self) -> object:
        """Bind dataclass context fields to this epoch; opaque targets keep identity."""
        return self.at() if is_dataclass(type(self.target)) else self.target

    def constructor_type(self, value: object) -> type:
        return type(value)

    def value_for(self, path: str) -> object:
        return self.parameters[path]

    def at(self, prefix: str = "") -> object:
        value = self.parameters[prefix] if prefix else self.target
        if prefix and not is_dataclass(type(value)):
            return self.value_for(prefix)
        constructor = self.constructor_type(value)
        declarations = UnifiedParameterAnalyzer.analyze(
            value,
            exclude_params=self.structure.exclusions if not prefix else None,
        )
        owner_path = DottedFieldPath(prefix)
        fields = {}
        for name in declarations:
            path = owner_path.child(name).value
            raw_value = self.parameters[path]
            fields[name] = (
                self.at(path)
                if is_dataclass(type(raw_value))
                else self.value_for(path)
            )
        if not prefix:
            fields.update(self.structure.excluded_values)
        return constructor(**fields)


@dataclass
class ResolvedParameterReconstruction(ParameterReconstruction):
    resolved_values: Mapping[str, object]

    def constructor_type(self, value: object) -> type:
        actual_type = type(value)
        return get_base_type_for_lazy(actual_type) or actual_type

    def value_for(self, path: str) -> object:
        return self.resolved_values[path]
