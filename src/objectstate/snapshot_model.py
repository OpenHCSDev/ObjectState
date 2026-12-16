"""
Snapshot and Timeline dataclasses for git-like time-travel history.

This module provides typed data structures for the ObjectStateRegistry's
time-travel system, replacing the tuple-based implementation.

Design Philosophy: Correct by Construction
- No Optional fields for required data
- Immutable snapshots (frozen dataclass)
- UUID-based identity for snapshots
- Direct attribute access (no getattr fallbacks)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from typing import Dict, Optional
from objectstate.construction_binding import StateConstructionBinding
import uuid
import time


@dataclass(frozen=True)
class StateSnapshot:
    """Immutable snapshot of a single ObjectState's data.

    Captures the resolved values, parameters, and provenance at a point in time.
    Construction declarations are typed values, never live lifecycle resources.
    """

    saved_resolved: Dict
    live_resolved: Dict
    parameters: Dict  # Current concrete values
    saved_parameters: Dict  # Concrete values at last save (for concrete dirty detection)
    provenance: Dict
    construction: StateConstructionBinding
    meta: Dict = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    """Immutable snapshot of ALL ObjectStates at a point in time.

    Analogous to a git commit - captures the entire system state.
    """

    id: str  # UUID string
    timestamp: float
    label: str
    triggering_scope: Optional[str]  # scope_id that triggered the snapshot
    parent_id: Optional[str]  # UUID of parent snapshot (None for root)
    all_states: Dict[str, StateSnapshot]  # scope_id → StateSnapshot

    @classmethod
    def create(
        cls,
        label: str,
        all_states: Dict[str, StateSnapshot],
        triggering_scope: Optional[str] = None,
        parent_id: Optional[str] = None,
    ) -> Snapshot:
        """Create a new snapshot with auto-generated ID and timestamp."""
        return cls(
            id=str(uuid.uuid4()),
            timestamp=time.time(),
            label=label,
            triggering_scope=triggering_scope,
            parent_id=parent_id,
            all_states=all_states,
        )

    def has_valid_parent(self, snapshots: Mapping[str, Snapshot]) -> bool:
        """Whether this snapshot is either a root or links to a known parent."""
        return self.parent_id is None or self.parent_id in snapshots

    def to_dict(self) -> Dict:
        """Export the typed snapshot document payload."""
        state_fields = fields(StateSnapshot)
        return {
            **{f.name: getattr(self, f.name) for f in fields(self) if f.name != "all_states"},
            "states": {
                scope_id: {f.name: getattr(ss, f.name) for f in state_fields}
                for scope_id, ss in self.all_states.items()
            },
        }

    @classmethod
    def from_dict(cls, data: Dict) -> Snapshot:
        """Import a typed snapshot document payload."""
        state_fields = fields(StateSnapshot)
        all_states = {
            scope_id: StateSnapshot(**{f.name: state_data[f.name] for f in state_fields})
            for scope_id, state_data in data["states"].items()
        }
        return cls(
            **{f.name: data[f.name] for f in fields(cls) if f.name != "all_states"},
            all_states=all_states,
        )


@dataclass
class Timeline:
    """Named branch of history - analogous to a git branch.

    Points to a head snapshot and tracks its base (branch point).
    """

    name: str
    head_id: str  # UUID of current head snapshot
    base_id: str  # UUID of snapshot this timeline branched from
    created_at: float = field(default_factory=time.time)
    description: str = ""

    def to_dict(self) -> Dict:
        """Export to JSON-serializable dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict) -> Timeline:
        """Require all declared fields and ignore unknown document keys."""
        return cls(**{item.name: data[item.name] for item in fields(cls)})
