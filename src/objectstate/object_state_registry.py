"""
ObjectStateRegistry: Singleton registry of all ObjectState instances.
Replaces LiveContextService._active_form_managers as the single source of truth.
"""

from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, replace
import logging
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
    TYPE_CHECKING,
    Generator,
    Iterable,
    TypeAlias,
)
import copy

from objectstate.field_access import is_dataclass_instance
from objectstate.object_state_metadata import ObjectStateMetadataStore
from objectstate.construction_binding import StateConstructionBinding
from objectstate.scope_key import ScopeKey
from objectstate.parameter_owner import ParameterOwner
from objectstate.snapshot_model import Snapshot, StateSnapshot, Timeline
from objectstate.time_travel_profile import TimeTravelProfiler
from objectstate.transaction_checkpoint import ObjectStateTransactionCheckpoint

if TYPE_CHECKING:
    from objectstate.object_state import ObjectState

TimeTravelStateEntry: TypeAlias = Tuple[str, "ObjectState"]
TimeTravelCompleteCallback: TypeAlias = Callable[[List[TimeTravelStateEntry], Optional[str]], None]
RegistryCallback: TypeAlias = Callable[..., None]
RegistryMutationSignature: TypeAlias = Tuple[
    Tuple[str, int, Dict[str, Any], Dict[str, Any], StateConstructionBinding], ...
]
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SnapshotReach:
    """The objects one scope's values reached when ``capture`` was taken of them.

    ``held`` keeps those objects alive while this is kept, so an identity in
    ``identities`` stays theirs and is never another object's reused id.
    """

    identities: frozenset
    held: list
    capture: object = None

    def of(self, capture: object) -> "SnapshotReach":
        return SnapshotReach(self.identities, self.held, capture)


class ObjectStateRegistrySubscription:
    """Idempotent ownership handle for one registry callback registration."""

    def __init__(self, release: Callable[[], bool] | None) -> None:
        self._release = release

    def release(self) -> bool:
        """Release this registration once, returning whether it was active."""

        release = self._release
        if release is None:
            return False
        self._release = None
        return release()


@dataclass(frozen=True)
class TimeTravelTransaction:
    """Nominal request to move the registry to one snapshot."""

    snapshot_id: str
    snapshot: Snapshot
    source_snapshot_id: Optional[str]
    snapshot_scopes: Set[str]
    current_scopes: Set[str]


@dataclass(frozen=True)
class TimeTravelScopeReconciliation:
    """Scope membership changes required before restoring snapshot values."""

    moved_to_limbo: Set[str]
    restored_scopes: Set[str]


@dataclass(frozen=True)
class PreparedStateRestore:
    """Prevalidated construction and historical values for one scope."""

    snapshot: StateSnapshot
    state: "ObjectState"
    schema: "ObjectState"
    diff: "TimeTravelStateDiff"
    construction_changed: bool


@dataclass(frozen=True)
class TimeTravelScopeChange:
    """Per-scope facts produced by restoring one ObjectState."""

    changed_paths: Set[str]
    changed_param_keys: Set[str]
    meta_changed_keys: Set[str]
    is_concrete_dirty: bool
    construction_changed: bool = False

    @property
    def needs_navigation(self) -> bool:
        return bool(self.changed_paths or self.meta_changed_keys or self.construction_changed)


@dataclass(frozen=True)
class TimeTravelStateDiff:
    """Per-state snapshot delta used to keep time-travel restores targeted."""

    changed_paths: Set[str]
    changed_param_values: Dict[str, Tuple[Any, Any]]
    notification_changed_values: Dict[str, Tuple[Any, Any]]
    meta_changed_values: Dict[str, Tuple[Any, Any]]
    saved_parameters_changed: bool
    saved_resolved_changed: bool
    provenance_changed: bool

    @property
    def requires_snapshot_apply(self) -> bool:
        return bool(
            self.changed_paths
            or self.changed_param_values
            or self.meta_changed_values
            or self.saved_parameters_changed
            or self.saved_resolved_changed
            or self.provenance_changed
        )


@dataclass(frozen=True)
class TimeTravelChangeSet:
    """Authoritative result of a completed time-travel restore."""

    triggering_scope: Optional[str]
    scope_changes: Dict[str, TimeTravelScopeChange]

    def states_needing_navigation(
        self, states: dict[str, 'ObjectState']
    ) -> list[TimeTravelStateEntry]:
        """Return the registered states this restore changed, as completion callbacks take them."""
        return [
            (scope_key, states[scope_key])
            for scope_key, change in self.scope_changes.items()
            if change.needs_navigation and scope_key in states
        ]


@dataclass(frozen=True)
class DeferredFieldInvalidation:
    """One coalescible live-cache invalidation request."""

    scope_id: str
    changed_type: ParameterOwner
    field_name: str
    invalidate_saved: bool = False
    include_origin: bool = True


@dataclass
class AtomicBlock:
    """One open ``atomic`` / ``atomic_success`` block: the undo step being coalesced.

    The block belongs to the context that opened it, exactly as a
    ``config_context`` layer does: a new thread starts outside every block, and
    an asyncio task started inside a block inherits it.
    """

    label: str
    triggering_scope: str | None
    entry_signature: RegistryMutationSignature
    depth: int = 1
    snapshot_requested: bool = False


# Which block, and how many deferrals, the running context is inside. These
# answer "whose block is this", so they live where ``config_context`` keeps its
# scope (``contextvars``, see ``context_manager``). What the blocks act on, the
# registered states, the history and the queue of owed invalidations, is one
# per process and stays on ``ObjectStateRegistry``.
_atomic_block: ContextVar[AtomicBlock | None] = ContextVar(
    "objectstate_atomic_block", default=None
)
_live_invalidation_deferrals: ContextVar[int] = ContextVar(
    "objectstate_live_invalidation_deferrals", default=0
)


class ObjectStateRegistry:
    """Singleton registry of all ObjectState instances.

    Replaces LiveContextService._active_form_managers as the single source of truth
    for all configuration state. Keyed by scope_id for efficient lookup.

    Lifecycle ownership:
    - PipelineEditor: registers when step added, unregisters when step removed
    - ImageBrowser: registers when opened, unregisters when closed
    - Config window: registers PipelineConfig/GlobalPipelineConfig

    One registry per process, by design: the registered states, the snapshot
    history, the callbacks and the queue of owed live-cache invalidations are
    class attributes, so two independent registries cannot exist.

    Per context (thread or asyncio task), like ``config_context``: the open
    ``atomic`` / ``atomic_success`` block and the ``defer_live_invalidations``
    nesting. A thread outside any block never sees another thread's block.

    Thread safety: the process-wide stores above are not synchronized; callers
    that mutate the registry from several threads must serialize those calls.
    """
    _states: Dict[str, 'ObjectState'] = {}  # Keys are always strings (None normalized to "")

    # Registration lifecycle callbacks - UI subscribes to sync list items with ObjectState lifecycle
    # Callbacks receive (scope_id: str, object_state: ObjectState)
    _on_register_callbacks: List[Callable[[str, 'ObjectState'], None]] = []
    _on_unregister_callbacks: List[Callable[[str, 'ObjectState'], None]] = []
    _deferred_invalidations: Set[DeferredFieldInvalidation] = set()
    _snapshot_dirty_scopes: Set[str] = set()
    # The objects each scope's values reached when it was last captured, with the capture
    # they belong to. A scope left clean since keeps that capture in the next snapshot and
    # reaches the same objects, so a snapshot walks only the scopes it captures to find
    # which clean ones share an object with them (`_record_snapshot_internal`).
    _snapshot_reach: dict[str, "SnapshotReach"] = {}

    # Time-travel completion callbacks - UI subscribes to reopen windows for dirty states
    # Callbacks receive (dirty_states, triggering_scope) where:
    # - dirty_states: list of (scope_id, ObjectState) tuples with unsaved changes
    # - triggering_scope: scope_id that triggered the snapshot (may be None)
    _on_time_travel_complete_callbacks: List[TimeTravelCompleteCallback] = []

    # History changed callbacks - fired when history is modified (snapshot added or time-travel)
    # Used by TimeTravelWidget to stay in sync without polling
    _on_history_changed_callbacks: List[Callable[[], None]] = []

    @classmethod
    def add_register_callback(
        cls,
        callback: Callable[[str, 'ObjectState'], None],
    ) -> ObjectStateRegistrySubscription:
        """Subscribe to registration events and return its ownership handle."""
        return cls._subscribe_callback(cls._on_register_callbacks, callback)

    @classmethod
    def remove_register_callback(
        cls,
        callback: Callable[[str, 'ObjectState'], None],
    ) -> bool:
        """Unsubscribe from ObjectState registration events."""
        return cls._remove_callback(cls._on_register_callbacks, callback)

    @classmethod
    def add_unregister_callback(
        cls,
        callback: Callable[[str, 'ObjectState'], None],
    ) -> ObjectStateRegistrySubscription:
        """Subscribe to unregistration events and return its ownership handle."""
        return cls._subscribe_callback(cls._on_unregister_callbacks, callback)

    @classmethod
    def remove_unregister_callback(
        cls,
        callback: Callable[[str, 'ObjectState'], None],
    ) -> bool:
        """Unsubscribe from ObjectState unregistration events."""
        return cls._remove_callback(cls._on_unregister_callbacks, callback)

    @classmethod
    def add_time_travel_complete_callback(
        cls,
        callback: TimeTravelCompleteCallback,
    ) -> ObjectStateRegistrySubscription:
        """Subscribe to time-travel completion events.

        Callback receives (dirty_states, triggering_scope) where:
        - dirty_states: list of (scope_id, ObjectState) tuples with unsaved changes
        - triggering_scope: scope_id that triggered the snapshot (may be None)
        """
        return cls._subscribe_callback(
            cls._on_time_travel_complete_callbacks,
            callback,
        )

    @classmethod
    def remove_time_travel_complete_callback(
        cls,
        callback: TimeTravelCompleteCallback,
    ) -> bool:
        """Unsubscribe from time-travel completion events."""
        return cls._remove_callback(cls._on_time_travel_complete_callbacks, callback)

    @classmethod
    def add_history_changed_callback(
        cls,
        callback: Callable[[], None],
    ) -> ObjectStateRegistrySubscription:
        """Subscribe to history changes and return its ownership handle."""
        return cls._subscribe_callback(cls._on_history_changed_callbacks, callback)

    @classmethod
    def remove_history_changed_callback(cls, callback: Callable[[], None]) -> bool:
        """Unsubscribe from history change events."""
        return cls._remove_callback(cls._on_history_changed_callbacks, callback)

    @classmethod
    def _subscribe_callback(
        cls,
        callbacks: list[RegistryCallback],
        callback: RegistryCallback,
    ) -> ObjectStateRegistrySubscription:
        if callback in callbacks:
            return ObjectStateRegistrySubscription(None)
        callbacks.append(callback)
        return ObjectStateRegistrySubscription(
            lambda: cls._remove_callback(callbacks, callback)
        )

    @staticmethod
    def _remove_callback(
        callbacks: list[RegistryCallback],
        callback: RegistryCallback,
    ) -> bool:
        if callback not in callbacks:
            return False
        callbacks.remove(callback)
        return True

    @classmethod
    def _fire_history_changed_callbacks(cls) -> None:
        """Fire all history changed callbacks."""
        cls._fire_callbacks(cls._on_history_changed_callbacks, "history_changed")

    @classmethod
    @contextmanager
    def defer_live_invalidations(cls) -> Generator[None, None, None]:
        """Queue descendant live-cache invalidations for an explicit later flush."""
        token = _live_invalidation_deferrals.set(_live_invalidation_deferrals.get() + 1)
        try:
            yield
        finally:
            _live_invalidation_deferrals.reset(token)

    @classmethod
    def has_deferred_invalidations(cls) -> bool:
        """Return whether live-cache invalidations are waiting to be flushed."""
        return bool(cls._deferred_invalidations)

    @classmethod
    def flush_deferred_invalidations(cls) -> None:
        """Apply queued descendant invalidations once, after edit bursts settle."""
        if not cls._deferred_invalidations:
            return

        requests = tuple(cls._deferred_invalidations)
        cls._deferred_invalidations.clear()
        token = _live_invalidation_deferrals.set(0)
        try:
            for request in requests:
                cls._invalidate_by_type_and_scope_now(
                    scope_id=request.scope_id,
                    changed_type=request.changed_type,
                    field_name=request.field_name,
                    invalidate_saved=request.invalidate_saved,
                    include_origin=request.include_origin,
                )
        finally:
            _live_invalidation_deferrals.reset(token)

    @classmethod
    def _fire_callbacks(cls, callbacks: List[Callable], role: str, *args: Any) -> None:
        """Fire callback family with uniform error handling."""
        for callback in callbacks:
            try:
                callback(*args)
            except Exception as e:
                logger.warning(f"Error in {role} callback: {e}")

    @classmethod
    def _fire_register_callbacks(cls, scope_key: str, state: 'ObjectState') -> None:
        """Fire all registered callbacks for ObjectState registration."""
        cls._fire_callbacks(cls._on_register_callbacks, "register", scope_key, state)

    @classmethod
    def _fire_unregister_callbacks(cls, scope_key: str, state: 'ObjectState') -> None:
        """Fire all registered callbacks for ObjectState unregistration."""
        cls._fire_callbacks(cls._on_unregister_callbacks, "unregister", scope_key, state)

    @classmethod
    def mark_snapshot_dirty_scope(cls, scope_id: Optional[str]) -> None:
        """Mark a scope whose materialized state must be copied into the next snapshot."""
        cls._snapshot_dirty_scopes.add(cls._normalize_scope_id(scope_id))

    @classmethod
    def _normalize_scope_id(cls, scope_id: str | None) -> ScopeKey:
        """Return the registry key: None and "" both represent the global scope."""
        return ScopeKey(scope_id)

    @classmethod
    def register(cls, state: 'ObjectState', _skip_snapshot: bool = False) -> None:
        """Register an ObjectState in the registry.

        Args:
            state: The ObjectState to register.
                   scope_id=None/"" for GlobalPipelineConfig (global scope).
                   scope_id=plate_path for PipelineConfig.
                   scope_id=plate_path::step_N for steps.
            _skip_snapshot: Internal flag for time-travel (don't record snapshot).
        """
        key = cls._normalize_scope_id(state.scope_id)

        if key in cls._states:
            logger.warning(f"Overwriting existing ObjectState for scope: {key}")

        cls._states[key] = state
        cls.mark_snapshot_dirty_scope(key)
        logger.debug(f"Registered ObjectState: scope={key}, type={type(state.object_instance).__name__}")
        cls.resolve_again_below((key,))

        # Fire callbacks for UI binding
        cls._fire_register_callbacks(key, state)

        # Structural registration is not a user-edit boundary. Callers that
        # create/delete user-visible objects record one explicit operation
        # snapshot around the mutation.

    @classmethod
    def unregister(cls, state: 'ObjectState', _skip_snapshot: bool = False) -> None:
        """Unregister an ObjectState from the registry.

        Args:
            state: The ObjectState to unregister.
            _skip_snapshot: Internal flag for time-travel (don't record snapshot).
        """
        key = cls._normalize_scope_id(state.scope_id)
        if key in cls._states:
            removed_state = cls._states.pop(key)

            # Move to graveyard instead of deleting - enables time travel to past snapshots
            # that reference this ObjectState. Graveyard persists for session lifetime.
            cls._graveyard[key] = removed_state
            logger.debug(f"Unregistered ObjectState: scope={key} (moved to graveyard)")
            cls.resolve_again_below((key,))

            # Fire callbacks for UI binding
            cls._fire_unregister_callbacks(key, state)

            # Structural unregistration is not a user-edit boundary. The
            # graveyard preserves state for explicit operation snapshots.

    @classmethod
    def global_config_state(cls, config_type: type) -> Optional['ObjectState']:
        """The state that holds the global config of ``config_type``: the one
        registered at the global scope, when its object is of exactly that type.

        ``objectstate.global_config`` reads and replaces the global config through
        this state while there is one, so registering it is all it takes to make its
        object the global config, and unregistering it (or time travel to a point
        where it was not registered) ends that at once.
        """
        state = cls._states.get("")
        if state is not None and type(state._extraction_target) is config_type:
            return state
        return None

    @classmethod
    def resolve_again_below(cls, changed_scopes: Iterable[ScopeKey]) -> None:
        """Tell registered states at or below ``changed_scopes`` that what they are
        resolved from may have changed (a registration, or a stored global config).

        Each state compares what it is resolved from now with what its resolved values
        were computed from (``ObjectState.resolve_again_if_sources_changed``), so a
        state whose ancestors are the same does no work. This call only makes the
        comparison happen now, so subscribers hear of changed values without waiting
        for the next read.
        """
        changed_scopes = tuple(changed_scopes)
        for state in tuple(cls._states.values()):
            if any(scope.contains(state.scope_id) for scope in changed_scopes):
                state.resolve_again_if_sources_changed()

    @classmethod
    def registered_ancestors(
        cls, scope_id: str | None
    ) -> tuple[tuple[ScopeKey, 'ObjectState'], ...]:
        """The states registered at the global scope, each prefix of ``scope_id`` and
        ``scope_id`` itself, least specific first.

        Resolved values of a state at ``scope_id`` are computed from these states.
        """
        return tuple(
            (ancestor_key, cls._states[ancestor_key])
            for ancestor_key in cls._normalize_scope_id(scope_id).ancestors()
            if ancestor_key in cls._states
        )

    @classmethod
    def unregister_scope_and_descendants(cls, scope_id: Optional[str], _skip_snapshot: bool = False) -> int:
        """Unregister an ObjectState and all its descendants from the registry.

        This is used when deleting a plate - we need to cascade delete all child
        ObjectStates (steps, functions) to prevent memory leaks.

        Example:
            When deleting plate "/path/to/plate", this unregisters:
            - "/path/to/plate" (the plate's PipelineConfig)
            - "/path/to/plate::step_0" (step ObjectStates)
            - "/path/to/plate::step_0::func_0" (function ObjectStates)
            - etc.

        Args:
            scope_id: The scope to unregister (along with all descendants).
            _skip_snapshot: Internal flag for time-travel (don't record snapshot).

        Returns:
            Number of ObjectStates unregistered.
        """
        scope_key = cls._normalize_scope_id(scope_id)

        # Find all scopes to delete: exact match + descendants
        scopes_to_delete = [
            key
            for key in cls._states.keys()
            if key == scope_key or (scope_key and scope_key.contains(key))
        ]

        # Delete all matching scopes and fire callbacks
        # NOTE: Unlike plain unregister(), this is often used for hierarchical deletes.
        # When history is enabled we must preserve removed states for time-travel (undo/redo),
        # otherwise snapshots may reference scopes that can no longer be resurrected.
        removed = [(key, cls._states.pop(key)) for key in scopes_to_delete]
        cls.resolve_again_below(scopes_to_delete)
        for key, state in removed:
            if cls._history_enabled:
                cls._graveyard[key] = state
                logger.debug(f"Unregistered ObjectState (cascade): scope={key} (moved to graveyard)")
            else:
                logger.debug(f"Unregistered ObjectState (cascade): scope={key}")
            # Fire callbacks for UI binding
            cls._fire_unregister_callbacks(key, state)

        if scopes_to_delete:
            logger.info(f"Cascade unregistered {len(scopes_to_delete)} ObjectState(s) for scope={scope_key}")
            # Structural unregister is not a user-edit boundary. User-visible
            # deletes wrap the full mutation in ObjectStateRegistry.atomic(...).

        return len(scopes_to_delete)

    @classmethod
    def get_by_scope(cls, scope_id: Optional[str]) -> Optional['ObjectState']:
        """Get ObjectState by scope_id.

        Args:
            scope_id: The scope identifier (e.g., "/path::step_0", or None/"" for global scope).

        Returns:
            ObjectState if found, None otherwise.
        """
        return cls._states.get(cls._normalize_scope_id(scope_id))

    @classmethod
    def get_object(cls, scope_id: Optional[str]) -> Optional[Any]:
        """Get object_instance for a scope, or None if not registered/in limbo.

        Convenience method for the common pattern of accessing the stored object.
        When ObjectState uses delegation (via __objectstate_delegate__), this still
        returns the original object_instance (e.g., orchestrator), not the delegate.

        Args:
            scope_id: The scope identifier.

        Returns:
            The object_instance if ObjectState is registered, None otherwise.
        """
        state = cls.get_by_scope(scope_id)
        return state.object_instance if state else None

    @classmethod
    def get_all(cls) -> List['ObjectState']:
        """Get all registered ObjectStates.

        Returns:
            List of all ObjectState instances. Used by LiveContextService.collect().
        """
        return list(cls._states.values())

    @classmethod
    def clear(cls) -> None:
        """Clear all registered state and history. For testing/session reset only."""
        cls._states.clear()
        cls._time_travel_limbo.clear()
        cls._graveyard.clear()
        cls._deferred_invalidations.clear()
        _live_invalidation_deferrals.set(0)
        cls._snapshot_dirty_scopes.clear()
        cls._snapshot_reach.clear()
        cls._snapshots.clear()
        cls._timelines.clear()
        cls._current_head = None
        cls._current_timeline = cls.MAIN_BRANCH
        _atomic_block.set(None)
        logger.debug("Cleared ObjectState registry, history, limbo, and graveyard")

    # ========== TOKEN MANAGEMENT AND CHANGE NOTIFICATION ==========

    _token: int = 0  # Cache invalidation token
    _change_callbacks: List[Callable[[], None]] = []  # Change listeners
    _resolved_changed_callbacks: List[Callable[[str, Set[str]], None]] = []

    @classmethod
    def get_token(cls) -> int:
        """Get current cache invalidation token."""
        return cls._token

    @classmethod
    def increment_token(cls, notify: bool = True) -> None:
        """Increment cache invalidation token.

        Args:
            notify: If True (default), notify listeners of the change.
                   Set to False when you need to invalidate caches but will
                   notify listeners later (e.g., after sibling refresh completes).
        """
        cls._token += 1
        if notify:
            cls._notify_change()

    @classmethod
    def _notify_change(cls) -> None:
        """Notify all listeners that something changed.

        UI-agnostic: No PyQt imports. If a callback's object was deleted,
        the RuntimeError is caught and the callback is removed.
        """
        logger.debug(f"🔔 _notify_change: notifying {len(cls._change_callbacks)} listeners")
        dead_callbacks = []
        for callback in cls._change_callbacks:
            try:
                callback()
            except RuntimeError as e:
                # "wrapped C/C++ object has been deleted" - mark for removal
                if "deleted" in str(e).lower():
                    logger.debug(f"  ⚠️  Callback's object was deleted, removing: {e}")
                    dead_callbacks.append(callback)
                else:
                    logger.warning(f"Change callback failed: {e}")
            except Exception as e:
                logger.warning(f"Change callback failed: {e}")

        # Clean up dead callbacks
        for cb in dead_callbacks:
            cls._change_callbacks.remove(cb)

    @classmethod
    def connect_listener(
        cls,
        callback: Callable[[], None],
    ) -> ObjectStateRegistrySubscription:
        """Connect a listener callback that's called on any change.

        The callback should debounce and call collect() to get fresh values.
        """
        subscription = cls._subscribe_callback(cls._change_callbacks, callback)
        if callback in cls._change_callbacks:
            logger.debug(f"Connected change listener: {callback}")
        return subscription

    @classmethod
    def disconnect_listener(cls, callback: Callable[[], None]) -> bool:
        """Disconnect a change listener."""
        removed = cls._remove_callback(cls._change_callbacks, callback)
        if removed:
            logger.debug(f"Disconnected change listener: {callback}")
        return removed

    @classmethod
    def add_resolved_changed_callback(
        cls,
        callback: Callable[[str, Set[str]], None],
    ) -> ObjectStateRegistrySubscription:
        """Subscribe to resolved changes and return its ownership handle."""
        return cls._subscribe_callback(cls._resolved_changed_callbacks, callback)

    @classmethod
    def remove_resolved_changed_callback(
        cls,
        callback: Callable[[str, Set[str]], None],
    ) -> bool:
        """Unsubscribe from registry-wide resolved-value changes."""
        return cls._remove_callback(cls._resolved_changed_callbacks, callback)

    @classmethod
    def notify_resolved_changed(
        cls,
        scope_id: Optional[str],
        changed_paths: Set[str],
    ) -> None:
        """Publish resolved changes through the registry-level authority."""
        if not changed_paths:
            return
        scope_key = cls._normalize_scope_id(scope_id)
        cls._fire_callbacks(
            cls._resolved_changed_callbacks,
            "resolved_changed",
            scope_key,
            set(changed_paths),
        )

    # ========== ANCESTOR OBJECT COLLECTION ==========

    @classmethod
    def get_ancestor_objects(cls, scope_id: Optional[str], use_saved: bool = False) -> List[Any]:
        """Get objects from this scope and all ancestors, least→most specific.

        Replaces LiveContextService.collect() + merge_ancestor_values() for simpler
        context stack building.

        Args:
            scope_id: The scope to get ancestors for (e.g., "/plate::step_0")
            use_saved: If True, return saved baseline (object_instance) instead of
                       live state (to_object()). Used when computing _saved_resolved
                       to ensure saved baseline only depends on other saved baselines.

        Returns:
            List of objects from ancestor scopes, ordered least→most specific.
            Each object is from state.object_instance (saved) or state.to_object() (live).
        """
        return [
            state.saved_object if use_saved else state.to_object(update_delegate=False)
            for _, state in cls.registered_ancestors(scope_id)
        ]

    @classmethod
    def get_ancestor_objects_with_scopes(
        cls,
        scope_id: Optional[str],
        use_saved: bool = False,
        skip_delegate_sync: bool = False,
    ) -> List[Tuple[str, Any]]:
        """Get (scope_id, object) tuples from this scope and all ancestors.

        Similar to get_ancestor_objects() but includes the scope_id for each object.
        Used for provenance tracking to determine which scope provided a resolved value.

        ARCHITECTURAL NOTE: This method provides object instances for type structure/MRO resolution,
        NOT for reading current parameter values. Actual parameter values come from the parameters dict.
        Using object_instance instead of to_object() avoids:
        - Expensive reconstruction from parameters
        - Side effects from delegate auto-sync
        - Re-entrant calls that invalidate caches mid-computation

        Args:
            scope_id: The scope to get ancestors for (e.g., "/plate::step_0")
            use_saved: If True, use saved baseline. If False, use current live state.
            skip_delegate_sync: If True, access _extraction_target directly without delegate sync.
                               Use True during cache recomputation to avoid re-entrant invalidation.
                               Use False (default) when you need current values with auto-sync.

        Returns:
            List of (scope_id, object) tuples from ancestor scopes, ordered least→most specific.
        """
        return [
            (
                ancestor_key,
                state.object_for_resolution(use_saved, sync_delegate=not skip_delegate_sync),
            )
            for ancestor_key, state in cls.registered_ancestors(scope_id)
        ]

    # ========== SCOPE + TYPE + FIELD AWARE INVALIDATION ==========

    @classmethod
    def invalidate_by_type_and_scope(
        cls,
        scope_id: Optional[str],
        changed_type: ParameterOwner,
        field_name: str,
        invalidate_saved: bool = False,
        include_origin: bool = True,
    ) -> None:
        """Invalidate a specific field in states that could inherit from changed_type at scope_id.

        PERFORMANCE: Three-tier filtering:
        1. SCOPE: State must be at or below changed scope (descendants inherit)
        2. TYPE: State's type tree must include changed_type
        3. FIELD: Only invalidate the specific field that changed

        If changing GlobalPipelineConfig.napari_streaming_config.window_size:
        - Only states with napari_streaming_config in their tree
        - Only the 'window_size' field is invalidated, not all 20+ fields
        - Steps without napari_streaming_config are NOT touched

        Args:
            scope_id: The scope that changed (None/"" for global scope)
            changed_type: The type of the ObjectState that was modified
            field_name: The specific field that changed
            invalidate_saved: If True, also invalidate saved_resolved cache for descendants
            include_origin: Whether to invalidate the state at ``scope_id`` as
                well as its descendants.
        """
        changed_scope = cls._normalize_scope_id(scope_id)
        if _live_invalidation_deferrals.get() > 0:
            cls._deferred_invalidations.add(
                DeferredFieldInvalidation(
                    scope_id=changed_scope,
                    changed_type=changed_type,
                    field_name=field_name,
                    invalidate_saved=invalidate_saved,
                    include_origin=include_origin,
                )
            )
            return

        cls._invalidate_by_type_and_scope_now(
            scope_id=changed_scope,
            changed_type=changed_type,
            field_name=field_name,
            invalidate_saved=invalidate_saved,
            include_origin=include_origin,
        )

    @classmethod
    def _invalidate_by_type_and_scope_now(
        cls,
        scope_id: Optional[str],
        changed_type: ParameterOwner,
        field_name: str,
        invalidate_saved: bool = False,
        include_origin: bool = True,
    ) -> None:
        """Immediate implementation for scope/type/field-aware invalidation."""
        from objectstate.lazy_factory import get_base_type_for_lazy
        changed_scope = cls._normalize_scope_id(scope_id)

        # Normalize to base type for comparison (LazyX → X)
        if isinstance(changed_type, type):
            base_changed_type = get_base_type_for_lazy(changed_type) or changed_type
        else:
            base_changed_type = changed_type


        for state in cls._states.values():
            state_scope = cls._normalize_scope_id(state.scope_id)
            is_self = state_scope == changed_scope
            if is_self and not include_origin:
                continue

            # SCOPE CHECK: must be at or below changed scope
            if not changed_scope.contains(state_scope):
                continue

            # TYPE + FIELD CHECK: find matching nested state and invalidate field
            cls._invalidate_field_in_matching_states(state, base_changed_type, field_name, invalidate_saved)

    @classmethod
    def _invalidate_field_in_matching_states(
        cls,
        state: 'ObjectState',
        target_base_type: ParameterOwner,
        field_name: str,
        invalidate_saved: bool = False
    ) -> None:
        """Find fields in state that could inherit from target_base_type and invalidate them.

        With flat storage, we scan _path_to_type to find all dotted paths whose
        container type matches or inherits from target_base_type.

        A field should be invalidated if:
        1. Its container type matches target_base_type exactly, OR
        2. Its container type inherits from target_base_type (has target_base_type in MRO)

        This handles sibling inheritance: when PartitionFilterConfig.partition_filter changes,
        both 'partition_filter_config.partition_filter' and
            'step_partition_filter_config.partition_filter'
        are invalidated (since StepPartitionFilterConfig inherits from PartitionFilterConfig).

        Args:
            state: ObjectState to check
            target_base_type: Normalized base type to match
            field_name: Field to invalidate
            invalidate_saved: If True, also invalidate saved_resolved cache for this field
        """
        invalidated_paths: set[str] = set()
        _debug = logger.isEnabledFor(logging.DEBUG)

        # DEBUG: Log entry into type matching
        if _debug:
            logger.debug(f"🔍 _invalidate_field_in_matching_states: state_scope={state.scope_id}, target_base_type={target_base_type.__name__}, field_name={field_name}")
            logger.debug(f"🔍   state.parameter_structure.owner_paths has {len(state.parameter_structure.owner_paths)} entries")

        for dotted_path in state.inheritance_field_paths(
            target_base_type,
            field_name,
        ):
            if _debug:
                logger.debug(f"🔄 INVALIDATING FIELD: {dotted_path} (in parameters)")
            state.invalidate_field(dotted_path)
            invalidated_paths.add(dotted_path)

        if invalidated_paths:
            if invalidate_saved:
                # Without recorded sources the saved snapshot is resolved again in full.
                state._resolved_from.pop(True, None)
            # Resolve now, so callbacks fire only for values that really changed (no
            # flash when Reset is clicked on a field that is already reset).
            changed_paths = state._ensure_live_resolved(notify_flash=False)
            state._sync_materialized_state(changed_value_fields=changed_paths)

    # ========== REGISTRY-LEVEL TIME-TRAVEL (DAG Model) ==========

    # Snapshots: Dict of all snapshots by ID (the DAG - snapshots are NEVER deleted)
    # Each Snapshot contains id, timestamp, label, triggering_scope, parent_id, all_states
    # The parent_id forms the DAG edges
    _snapshots: Dict[str, Snapshot] = {}

    # Current head: None = at branch head (live), snapshot_id = time-traveling to that snapshot
    _current_head: Optional[str] = None

    _history_enabled: bool = True
    _max_history_size: int = 1000  # Max snapshots in DAG (increased since we don't truncate branches)
    _in_time_travel: bool = False  # Flag for PFM to know to refresh widget values

    # Limbo: ObjectStates temporarily removed during time-travel
    # When traveling to a snapshot, ObjectStates not in that snapshot are moved here.
    # When traveling forward or to head, they're restored from here.
    _time_travel_limbo: Dict[str, 'ObjectState'] = {}

    # Graveyard: ObjectStates that were unregistered (deleted) but may be needed for time travel
    # Unlike limbo (cleared on diverge), graveyard persists for the session lifetime.
    # This allows time travel to snapshots that reference deleted objects.
    _graveyard: Dict[str, 'ObjectState'] = {}

    # Timelines (branches): Named branches that point to a head snapshot.
    # MAIN_BRANCH is created automatically on the first snapshot.
    # head_id always points to a valid key in _snapshots (guaranteed by construction)
    MAIN_BRANCH = "main"
    _timelines: Dict[str, Timeline] = {}
    _current_timeline: str = MAIN_BRANCH

    @classmethod
    @contextmanager
    def atomic(cls, label: str, scope_id: Optional[str] = None) -> Generator[None, None, None]:
        """Context manager for atomic operations that should be a single undo step.

        All ObjectState changes within this context are coalesced into a single
        snapshot when the context exits. Nested atomic blocks are supported -
        only the outermost block records the snapshot.

        Example:
            with ObjectStateRegistry.atomic("add step"):
                # Register step ObjectState
                ObjectStateRegistry.register(step_state)
                # Update pipeline's step_scope_ids
                pipeline_state.update_parameter("step_scope_ids", new_ids)
                # Register function ObjectState
                ObjectStateRegistry.register(func_state)
            # Single snapshot recorded here with label "add step"

        Args:
            label: Human-readable label for the coalesced snapshot
            scope_id: Optional semantic owner of the mutation. When omitted,
                the first scoped snapshot request inside the atomic block becomes
                the owner.
        """
        block, token = cls._enter_atomic_block(label, scope_id)
        try:
            yield
        finally:
            if cls._leave_atomic_block(block, token) and cls._atomic_should_record(block):
                cls.record_snapshot(block.label, block.triggering_scope)

    @classmethod
    @contextmanager
    def atomic_success(
        cls,
        label: str,
        scope_id: Optional[str] = None,
    ) -> Generator[None, None, None]:
        """Record one coalesced snapshot only when the atomic body succeeds.

        This shares the same coalescing state as ``atomic`` so nested ordinary
        atomic blocks defer into the outer success-only operation. If the body
        raises, the outermost success-only operation unwinds without recording
        a partial snapshot.
        """
        outermost = cls.current_atomic_block() is None
        snapshots_before = set(cls._snapshots) if outermost else None
        timelines_before = copy.deepcopy(cls._timelines) if outermost else None
        current_head_before = cls._current_head if outermost else None
        current_timeline_before = cls._current_timeline if outermost else None
        in_time_travel_before = cls._in_time_travel if outermost else None
        snapshot_dirty_scopes_before = (
            set(cls._snapshot_dirty_scopes) if outermost else None
        )

        block, token = cls._enter_atomic_block(label, scope_id)
        succeeded = False
        try:
            yield
            succeeded = True
        finally:
            if cls._leave_atomic_block(block, token):
                if succeeded:
                    if cls._atomic_should_record(block):
                        cls.record_snapshot(block.label, block.triggering_scope)
                elif snapshots_before is not None and timelines_before is not None:
                    for snapshot_id in set(cls._snapshots) - snapshots_before:
                        del cls._snapshots[snapshot_id]
                    cls._timelines = timelines_before
                    cls._current_head = current_head_before
                    cls._current_timeline = current_timeline_before or cls.MAIN_BRANCH
                    cls._in_time_travel = bool(in_time_travel_before)
                    if snapshot_dirty_scopes_before is not None:
                        cls._snapshot_dirty_scopes = snapshot_dirty_scopes_before

    @classmethod
    def current_atomic_block(cls) -> AtomicBlock | None:
        """Return the block the running context is inside, or None outside any block."""
        block = _atomic_block.get()
        if block is None or block.depth == 0:
            return None
        return block

    @classmethod
    def _enter_atomic_block(
        cls, label: str, scope_id: str | None
    ) -> tuple[AtomicBlock, Token[AtomicBlock | None] | None]:
        """Join the running context's block, opening one when it is outside any."""
        block = cls.current_atomic_block()
        if block is not None:
            block.depth += 1
            return block, None
        block = AtomicBlock(
            label=label,
            triggering_scope=scope_id,
            entry_signature=cls._registry_mutation_signature(),
        )
        return block, _atomic_block.set(block)

    @classmethod
    def _leave_atomic_block(
        cls, block: AtomicBlock, token: Token[AtomicBlock | None] | None
    ) -> bool:
        """Leave ``block``; return whether that closed it, so its step is now due.

        A block dropped by ``clear()`` while open is not due: its states are gone.
        """
        block.depth -= 1
        still_current = _atomic_block.get() is block
        if token is not None:
            _atomic_block.reset(token)
        return block.depth == 0 and still_current

    @classmethod
    def _registry_mutation_signature(
        cls,
    ) -> RegistryMutationSignature:
        """Return the active registry state used to suppress no-op atomics."""

        entries: list[Tuple[str, int, Dict[str, Any], Dict[str, Any], StateConstructionBinding]] = (
            []
        )
        for key, state in sorted(cls._states.items()):
            parameters, saved_parameters = state.copy_parameter_pair_preserving_callable_identity(
                state.parameters,
                state._saved_parameters,
            )
            entries.append(
                (key, id(state), parameters, saved_parameters, state.construction_binding())
            )
        return tuple(entries)

    @classmethod
    def _atomic_should_record(cls, block: AtomicBlock) -> bool:
        """Return whether the closed block produced a user-visible state change."""

        if block.snapshot_requested:
            return True
        return cls._registry_mutation_signature() != block.entry_signature

    @classmethod
    def ensure_baseline_snapshot(cls, label: str = "init") -> None:
        """Create the initial baseline snapshot when history is empty."""
        if not cls._history_enabled:
            return
        if cls._in_time_travel:
            return
        if cls._snapshots:
            return
        import time

        cls._record_snapshot_internal(label, time.time(), None, prepare_resolved=False)

    @classmethod
    def get_branch_history(cls, branch_name: Optional[str] = None) -> List[Snapshot]:
        """Get ordered history for a branch by walking parent_id chain.

        Args:
            branch_name: Branch to get history for. If None, uses current branch.

        Returns:
            List of snapshots from oldest to newest (root first, head last).
            Index 0 = oldest (root), index -1 = newest (head).
            Empty list if branch has no snapshots yet.
        """
        if branch_name is None:
            branch_name = cls._current_timeline

        if branch_name not in cls._timelines:
            return []

        head_id = cls._timelines[branch_name].head_id
        history = []
        current_id: Optional[str] = head_id

        while current_id is not None:
            snapshot = cls._snapshots[current_id]  # KeyError if bug
            history.append(snapshot)
            current_id = snapshot.parent_id

        history.reverse()  # [oldest, ..., newest] - natural timeline order
        return history

    @classmethod
    def get_current_snapshot_index(cls) -> int:
        """Get current position as index into branch history.

        Returns:
            -1 if at head (live), else index into get_branch_history() list.
            Index 0 = oldest, len-1 = head.
        """
        if cls._current_head is None:
            return -1

        history = cls.get_branch_history()
        for i, snapshot in enumerate(history):
            if snapshot.id == cls._current_head:
                return i

        logger.error(f"⏱️ BRANCH: current_head {cls._current_head} not in branch history")
        return -1

    @classmethod
    def record_snapshot(cls, label: str = "", scope_id: Optional[str] = None) -> None:
        """Record current state of ALL ObjectStates to history.

        Called automatically after significant state changes.
        Each snapshot captures the full system state at a point in time.

        Callers that mutate ObjectState values must create the initial baseline
        before applying the mutation. This method snapshots the current state
        as-is.

        Args:
            label: Human-readable label (e.g., "edit group_by", "save")
            scope_id: Optional scope that triggered the snapshot (for labeling)
        """
        if not cls._history_enabled:
            return

        # CRITICAL: Don't record snapshots during time-travel
        if cls._in_time_travel:
            return

        # ATOMIC OPERATIONS: Defer snapshot until atomic block exits
        # The atomic() context manager will call record_snapshot() when it completes
        block = cls.current_atomic_block()
        if block is not None:
            block.snapshot_requested = True
            if scope_id is not None and block.triggering_scope is None:
                block.triggering_scope = scope_id
            logger.debug(f"⏱️ ATOMIC: Deferring snapshot '{label}' (depth={block.depth})")
            return

        import time

        full_label = f"{label} [{scope_id}]" if scope_id else label
        cls._record_snapshot_internal(full_label, time.time(), scope_id)

    @classmethod
    def _record_snapshot_internal(
        cls,
        label: str,
        timestamp: float,
        triggering_scope: Optional[str],
        *,
        prepare_resolved: bool = True,
    ) -> None:
        """Internal method to record a snapshot without baseline logic.

        DAG Model:
        - Snapshots are added to _snapshots dict (never deleted)
        - If _current_head is not None (time-traveling), we're diverging
        - On diverge: create auto-branch for old future, new snapshot parents from _current_head
        - Branch head_id is updated to point to new snapshot
        """
        import uuid

        if prepare_resolved:
            if cls.has_deferred_invalidations():
                cls.flush_deferred_invalidations()
            cls._prepare_states_for_snapshot()

        # Determine parent_id for new snapshot
        if cls._current_head is not None:
            # We're in the past - diverging from _current_head
            parent_id = cls._current_head

            # Auto-branch: preserve old future before we diverge
            # The old branch head becomes an auto-saved branch
            if cls._current_timeline in cls._timelines:
                old_head_id = cls._timelines[cls._current_timeline].head_id
                if old_head_id != cls._current_head:
                    # There IS an old future to preserve
                    branch_name = f"auto-{old_head_id[:8]}"
                    if branch_name not in cls._timelines:
                        cls._timelines[branch_name] = Timeline(
                            name=branch_name,
                            head_id=old_head_id,
                            base_id=cls._current_head,
                            description=f"Auto-saved from diverge at {cls._current_head[:8]}",
                        )
                        old_snapshot = cls._snapshots[old_head_id]
                        logger.info(f"⏱️ AUTO-BRANCH: Created '{branch_name}' (was {old_snapshot.label})")

            # Move limbo contents to graveyard before clearing - enables time travel
            # to any snapshot that references these states (even on other branches)
            cls._graveyard.update(cls._time_travel_limbo)
            cls._time_travel_limbo.clear()
        else:
            # At branch head - parent is current branch's head (if exists)
            if cls._current_timeline in cls._timelines:
                parent_id = cls._timelines[cls._current_timeline].head_id
            else:
                parent_id = None

        parent_snapshot = cls._snapshots.get(parent_id) if parent_id is not None else None

        # Capture registered ObjectStates as StateSnapshot dataclasses.
        # Unchanged scopes reuse the parent snapshot's immutable StateSnapshot;
        # dirty/new scopes are copied. This keeps snapshots semantically
        # complete without revalidating and comparing every open step/config on
        # every edit.
        current_state_keys = set(cls._states)
        if parent_snapshot is None:
            all_states: Dict[str, StateSnapshot] = {}
            snapshot_candidate_keys = current_state_keys
        else:
            all_states = {
                key: state_snapshot
                for key, state_snapshot in parent_snapshot.all_states.items()
                if key in current_state_keys
            }
            snapshot_candidate_keys = (
                cls._snapshot_dirty_scopes & current_state_keys
            ) | (current_state_keys - set(parent_snapshot.all_states))

        for state in cls._states.values():
            state.validate_metadata_contracts("snapshot")

        def capture_values(key: str) -> StateSnapshot:
            state = cls._states[key]
            return StateSnapshot(
                saved_resolved=state._saved_resolved,
                live_resolved=state._live_resolved,
                parameters=state.parameters,
                saved_parameters=state._saved_parameters,
                provenance=state._live_provenance,
                construction=state.construction_binding(),
                meta=state.copy_metadata_for_snapshot(),
            )

        def walked(values: StateSnapshot) -> SnapshotReach:
            memo: dict[int, Any] = {}
            copy.deepcopy(values, memo)
            return SnapshotReach(
                frozenset(memo) - {id(memo), id(values), id(values.construction)},
                memo.get(id(memo), []),
            )

        # A changed scope also invalidates immutable snapshots that share a
        # copied object with it. Independent clean scopes retain structural
        # sharing; connected scopes are copied together with one graph memo.
        # Only the scopes being captured are walked: a clean scope reaches what
        # it reached when its kept capture was taken.
        values_of = {key: capture_values(key) for key in snapshot_candidate_keys}
        reach = {key: walked(values) for key, values in values_of.items()}
        for key in current_state_keys - snapshot_candidate_keys:
            kept = cls._snapshot_reach.get(key)
            if kept is not None and kept.capture is all_states.get(key):
                reach[key] = kept
            else:
                values_of[key] = capture_values(key)
                reach[key] = cls._snapshot_reach[key] = walked(values_of[key]).of(all_states[key])
        shared = set().union(*(reach[key].identities for key in snapshot_candidate_keys))
        clean = current_state_keys - snapshot_candidate_keys
        joined = True
        while joined:
            joined = {key for key in clean if not reach[key].identities.isdisjoint(shared)}
            clean -= joined
            snapshot_candidate_keys |= joined
            for key in joined:
                shared |= reach[key].identities
        captured = copy.deepcopy({
            key: values_of[key] if key in values_of else capture_values(key)
            for key in snapshot_candidate_keys
        })
        for key in snapshot_candidate_keys:
            cls._snapshot_reach[key] = reach[key].of(captured[key])
        for key in set(cls._snapshot_reach) - current_state_keys:
            del cls._snapshot_reach[key]

        with TimeTravelProfiler.phase(
            "objectstate.snapshot_capture_states",
            states=len(cls._states),
            has_parent=parent_snapshot is not None,
            candidates=len(snapshot_candidate_keys),
        ):
            for key in snapshot_candidate_keys:
                state = cls._states[key]
                state.validate_metadata_contracts("snapshot")
                all_states[key] = captured[key]
        cls._snapshot_dirty_scopes.clear()

        # Create new snapshot
        snapshot = Snapshot(
            id=str(uuid.uuid4()),
            timestamp=timestamp,
            label=label,
            triggering_scope=triggering_scope,
            parent_id=parent_id,
            all_states=all_states,
        )

        # Add to DAG
        cls._snapshots[snapshot.id] = snapshot

        # Update or create current branch to point to new snapshot
        if cls._current_timeline not in cls._timelines:
            cls._timelines[cls._current_timeline] = Timeline(
                name=cls._current_timeline,
                head_id=snapshot.id,
                base_id=snapshot.id,
                description="Main timeline" if cls._current_timeline == cls.MAIN_BRANCH else "",
            )
            logger.info(f"⏱️ BRANCH: Created '{cls._current_timeline}' timeline")
        else:
            cls._timelines[cls._current_timeline].head_id = snapshot.id

        # Return to head (live state) - we're no longer time-traveling
        cls._current_head = None

        # Enforce max DAG size (prune oldest snapshots not referenced by any branch)
        if len(cls._snapshots) > cls._max_history_size:
            cls._prune_unreachable_snapshots()

        logger.debug(f"⏱️ SNAPSHOT: Recorded '{label}' (id={snapshot.id[:8]})")
        cls._fire_history_changed_callbacks()

    @staticmethod
    def _copy_snapshot_mapping_with_parent_sharing(
        current: Dict[str, Any],
        parent: Optional[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Copy snapshot values while reusing unchanged parent snapshot entries."""
        if parent is None:
            return copy.deepcopy(current)

        snapshot: Dict[str, Any] = {}
        for key, value in current.items():
            if key in parent and parent[key] == value:
                snapshot[key] = parent[key]
            else:
                snapshot[key] = copy.deepcopy(value)
        return snapshot

    @classmethod
    def _prepare_states_for_snapshot(cls) -> None:
        """Synchronize resolved caches before immutable snapshot capture."""

        for _key, state in cls._states_by_dependency_order():
            state.prepare_for_snapshot_capture()

    @classmethod
    def _states_by_dependency_order(cls) -> tuple[tuple[str, 'ObjectState'], ...]:
        """Return states ordered so ancestors resolve before descendants."""

        return tuple(
            sorted(
                cls._states.items(),
                key=lambda item: (item[0].depth, item[0]),
            )
        )

    @classmethod
    def _prune_unreachable_snapshots(cls) -> None:
        """Remove snapshots not reachable from any branch head.

        Walks from each branch head to find all reachable snapshots,
        then removes any that aren't reachable.
        """
        reachable: Set[str] = set()

        for timeline in cls._timelines.values():
            current_id: Optional[str] = timeline.head_id
            while current_id is not None and current_id not in reachable:
                reachable.add(current_id)
                snapshot = cls._snapshots.get(current_id)
                current_id = snapshot.parent_id if snapshot else None

        # Remove unreachable
        unreachable = set(cls._snapshots.keys()) - reachable
        for snapshot_id in unreachable:
            del cls._snapshots[snapshot_id]

        if unreachable:
            logger.debug(f"⏱️ PRUNE: Removed {len(unreachable)} unreachable snapshots")

    @classmethod
    def _build_time_travel_transaction(cls, snapshot_id: str) -> TimeTravelTransaction | None:
        if snapshot_id not in cls._snapshots:
            logger.error(f"⏱️ TIME_TRAVEL: Snapshot {snapshot_id} not found")
            return None

        snapshot = cls._snapshots[snapshot_id]
        return TimeTravelTransaction(
            snapshot_id=snapshot_id,
            snapshot=snapshot,
            source_snapshot_id=cls._current_snapshot_id(),
            snapshot_scopes=set(snapshot.all_states.keys()),
            current_scopes=set(cls._states.keys()),
        )

    @classmethod
    def _current_snapshot_id(cls) -> Optional[str]:
        """Return the snapshot id that currently backs the live registry state."""

        if cls._current_head is not None:
            return cls._current_head
        timeline = cls._timelines.get(cls._current_timeline)
        if timeline is None:
            return None
        return timeline.head_id

    @classmethod
    def _navigation_triggering_scope(
        cls,
        transaction: TimeTravelTransaction,
    ) -> Optional[str]:
        """Return the semantic mutation owner for the time-travel transition.

        A snapshot's ``triggering_scope`` describes the operation that produced
        that snapshot from its parent. When moving backward, the operation being
        undone is the source snapshot, not the target snapshot. When moving
        forward, the operation being redone is the target snapshot.
        """

        source_snapshot = (
            cls._snapshots.get(transaction.source_snapshot_id)
            if transaction.source_snapshot_id is not None
            else None
        )
        target_snapshot = transaction.snapshot

        if source_snapshot is not None:
            if source_snapshot.parent_id == target_snapshot.id:
                return source_snapshot.triggering_scope
            if target_snapshot.parent_id == source_snapshot.id:
                return target_snapshot.triggering_scope

        return target_snapshot.triggering_scope or (
            source_snapshot.triggering_scope
            if source_snapshot is not None
            else None
        )

    @classmethod
    def _reconcile_time_travel_scopes(
        cls,
        transaction: TimeTravelTransaction,
        prepared: Dict[str, PreparedStateRestore],
    ) -> TimeTravelScopeReconciliation:
        moved_to_limbo: Set[str] = set()
        restored_scopes: Set[str] = set()

        for scope_key in transaction.current_scopes - transaction.snapshot_scopes:
            state = cls._states.pop(scope_key)
            cls._time_travel_limbo[scope_key] = state
            moved_to_limbo.add(scope_key)
            logger.debug(f"⏱️ TIME_TRAVEL: Moved to limbo: {scope_key}")

        for scope_key in transaction.snapshot_scopes - transaction.current_scopes:
            state = prepared[scope_key].state
            cls._time_travel_limbo.pop(scope_key, None)
            cls._graveyard.pop(scope_key, None)
            cls._states[scope_key] = state
            restored_scopes.add(scope_key)

        return TimeTravelScopeReconciliation(
            moved_to_limbo=moved_to_limbo,
            restored_scopes=restored_scopes,
        )

    @classmethod
    def _prepare_time_travel_states(cls, snapshot: Snapshot) -> Dict[str, PreparedStateRestore]:
        """Validate and construct the entire scope graph before publishing it."""

        values = copy.deepcopy(snapshot.all_states)
        prepared: Dict[str, PreparedStateRestore] = {}
        pending = dict(values)
        while pending:
            progressed = False
            for scope, state_snapshot in list(pending.items()):
                binding = state_snapshot.construction
                if not isinstance(binding, StateConstructionBinding):
                    raise ValueError(f"Missing typed construction binding at {scope!r}.")
                parent_scope = binding.parent_scope
                if parent_scope is not None and parent_scope not in values:
                    raise ValueError(f"Missing historical parent {parent_scope!r} for {scope!r}.")
                if parent_scope is not None and parent_scope not in prepared:
                    continue
                state = (
                    cls._states.get(scope)
                    or cls._time_travel_limbo.get(scope)
                    or cls._graveyard.get(scope)
                )
                parent = prepared[parent_scope].schema if parent_scope is not None else None
                schema = binding.prepare(scope, state, parent, state_snapshot.parameters)
                schema.metadata = ObjectStateMetadataStore.from_snapshot(
                    scope_id=scope, metadata=state_snapshot.meta
                )
                schema.validate_metadata_contracts("time_travel")
                state_snapshot = cls._reconcile_snapshot_schema(
                    schema,
                    state_snapshot,
                )
                cls._apply_time_travel_snapshot_state(schema, state_snapshot, materialize=False)
                binding.validate_scope_membership(schema, values.keys())
                schema._raw_dirty = schema.parameters != schema._saved_parameters
                schema._dirty_fields = schema._compute_dirty_fields()
                schema._signature_diff_fields = schema._compute_signature_diff_fields()
                prepared[scope] = PreparedStateRestore(
                    snapshot=state_snapshot,
                    state=state if state is not None else schema,
                    schema=schema,
                    diff=cls._time_travel_state_diff(
                        state if state is not None else schema, state_snapshot
                    ),
                    construction_changed=(
                        state is not None and state.construction_binding() != binding
                    ),
                )
                del pending[scope]
                progressed = True
            if not progressed:
                raise ValueError(f"Cyclic historical ObjectState parents: {sorted(pending)!r}.")
        return prepared

    @staticmethod
    def _reconcile_snapshot_schema(
        schema: "ObjectState",
        snapshot: StateSnapshot,
    ) -> StateSnapshot:
        """Project historical values onto the declaration's current field schema.

        Live and saved values each select their own nominal member fields.
        Removed declarations cannot survive as detached historical parameters.
        """
        saved = schema._extract_parameter_snapshot(
            schema.saved_object,
            exclude_params=schema.parameter_structure.exclusions,
            initial_values={
                name: value for name, value in snapshot.saved_parameters.items()
                if name.split(".", 1)[0] in schema.parameter_structure.declarations
            },
        )
        saved_resolved, _ = schema._resolve_parameter_snapshot(
            saved.parameters, saved.parameters, saved.structure,
            schema.saved_object, schema.scope_id,
            schema._resolution_sources(sync_delegates=False)[True].ancestors,
            use_saved=True,
        )

        def reconcile(current: dict, historical: dict) -> dict:
            return {
                key: historical[key] if key in historical else value
                for key, value in current.items()
            }

        return replace(
            snapshot,
            parameters=reconcile(schema.parameters, snapshot.parameters),
            saved_parameters=reconcile(
                saved.parameters,
                snapshot.saved_parameters,
            ),
            saved_resolved=reconcile(
                saved_resolved,
                snapshot.saved_resolved,
            ),
            live_resolved=reconcile(
                schema._live_resolved,
                snapshot.live_resolved,
            ),
            provenance=reconcile(
                schema._live_provenance,
                snapshot.provenance,
            ),
        )

    @classmethod
    def _restore_time_travel_states(
        cls,
        transaction: TimeTravelTransaction,
        reconciliation: TimeTravelScopeReconciliation,
        prepared: Dict[str, PreparedStateRestore],
    ) -> TimeTravelChangeSet:
        scope_changes: Dict[str, TimeTravelScopeChange] = {}

        for scope_key, restoration in prepared.items():
            state = restoration.state
            state_snap = restoration.snapshot
            binding = state_snap.construction
            parent = cls._states[binding.parent_scope] if binding.parent_scope is not None else None
            state.apply_prepared_construction(binding, restoration.schema, parent)

            with TimeTravelProfiler.phase("objectstate.restore_scope", scope=scope_key):
                scope_changes[scope_key] = cls._restore_time_travel_state(
                    scope_key=scope_key,
                    state=state,
                    state_snap=state_snap,
                    was_restored_from_limbo=scope_key in reconciliation.restored_scopes,
                    construction_changed=restoration.construction_changed,
                    diff=restoration.diff,
                )

        return TimeTravelChangeSet(
            triggering_scope=cls._navigation_triggering_scope(transaction),
            scope_changes=scope_changes,
        )

    @classmethod
    def _restore_time_travel_state(
        cls,
        *,
        scope_key: str,
        state: "ObjectState",
        state_snap: StateSnapshot,
        was_restored_from_limbo: bool,
        diff: TimeTravelStateDiff,
        construction_changed: bool = False,
    ) -> TimeTravelScopeChange:
        with TimeTravelProfiler.phase(
            "objectstate.scope_navigation_meta",
            scope=scope_key,
            changed_paths=len(diff.changed_paths),
        ):
            cls._apply_time_travel_navigation_state(
                scope_key=scope_key,
                state=state,
                changed_values=cls._time_travel_navigation_changed_values(
                    concrete_changed_values=diff.changed_param_values,
                    notification_changed_values=diff.notification_changed_values,
                ),
            )
            cls._log_time_travel_param_changes(
                scope_key=scope_key,
                changed_param_values=diff.changed_param_values,
                was_restored_from_limbo=was_restored_from_limbo,
            )
            cls._apply_time_travel_meta_state(
                scope_key=scope_key,
                state=state,
                meta_changed_values=diff.meta_changed_values,
            )

        with TimeTravelProfiler.phase(
            "objectstate.scope_apply_snapshot",
            scope=scope_key,
            changed_paths=len(diff.changed_paths),
        ):
            cls._apply_time_travel_snapshot_state(
                state, state_snap,
                materialize=(diff.requires_snapshot_apply or was_restored_from_limbo or construction_changed),
            )
        is_concrete_dirty = state.parameters != state._saved_parameters
        if is_concrete_dirty:
            cls._log_time_travel_concrete_dirty(scope_key, state)

        return TimeTravelScopeChange(
            changed_paths=diff.changed_paths,
            changed_param_keys=set(diff.changed_param_values.keys()),
            meta_changed_keys=set(diff.meta_changed_values.keys()),
            is_concrete_dirty=is_concrete_dirty,
            construction_changed=construction_changed,
        )

    @classmethod
    def _time_travel_state_diff(
        cls,
        state: 'ObjectState',
        state_snap: StateSnapshot,
    ) -> TimeTravelStateDiff:
        current_params = state.parameters.copy() if state.parameters else {}
        current_live = state._live_resolved.copy() if state._live_resolved else {}

        live_changed_paths = cls._time_travel_changed_paths(
            current_live=current_live,
            target_live=state_snap.live_resolved,
        )
        changed_param_values = cls._time_travel_changed_param_values(
            current_params=current_params,
            target_params=state_snap.parameters,
        )
        notification_changed_values = cls._time_travel_changed_live_values(
            current_live=current_live,
            target_live=state_snap.live_resolved,
            changed_paths=live_changed_paths,
        )
        notification_changed_values.update(changed_param_values)
        changed_paths = state.notification_fields_for_value_changes(
            notification_changed_values
        )

        return TimeTravelStateDiff(
            changed_paths=changed_paths,
            changed_param_values=changed_param_values,
            notification_changed_values=notification_changed_values,
            meta_changed_values=cls._time_travel_changed_meta_values(
                current_meta=state.metadata,
                target_meta=state_snap.meta,
            ),
            saved_parameters_changed=state._saved_parameters
            != state_snap.saved_parameters,
            saved_resolved_changed=state._saved_resolved
            != state_snap.saved_resolved,
            provenance_changed=state._live_provenance != state_snap.provenance,
        )

    @staticmethod
    def _time_travel_changed_paths(
        *,
        current_live: Dict,
        target_live: Dict,
    ) -> Set[str]:
        return {
            key
            for key in set(target_live.keys()) | set(current_live.keys())
            if target_live.get(key) != current_live.get(key)
        }

    @staticmethod
    def _time_travel_changed_param_values(
        *,
        current_params: Dict,
        target_params: Dict,
    ) -> Dict[str, Tuple[Any, Any]]:
        changed: Dict[str, Tuple[Any, Any]] = {}
        for param_key in set(target_params.keys()) | set(current_params.keys()):
            before = current_params.get(param_key)
            after = target_params.get(param_key)
            if is_dataclass_instance(before) or is_dataclass_instance(after):
                continue
            if before != after:
                changed[param_key] = (before, after)
        return changed

    @staticmethod
    def _time_travel_changed_live_values(
        *,
        current_live: Dict,
        target_live: Dict,
        changed_paths: Set[str],
    ) -> Dict[str, Tuple[Any, Any]]:
        return {
            path: (
                current_live.get(path),
                target_live.get(path),
            )
            for path in changed_paths
        }

    @classmethod
    def _time_travel_navigation_changed_values(
        cls,
        *,
        concrete_changed_values: Dict[str, Tuple[Any, Any]],
        notification_changed_values: Dict[str, Tuple[Any, Any]],
    ) -> Dict[str, Tuple[Any, Any]]:
        """Return concrete changed paths plus their structural descendants for navigation."""

        if not concrete_changed_values:
            return {}
        from objectstate.field_access import DottedFieldPath

        concrete_paths = tuple(
            DottedFieldPath(path)
            for path in concrete_changed_values
        )
        return {
            path: values
            for path, values in notification_changed_values.items()
            if any(
                concrete_path.contains_path(path)
                for concrete_path in concrete_paths
            )
        }

    @classmethod
    def _apply_time_travel_navigation_state(
        cls,
        *,
        scope_key: str,
        state: 'ObjectState',
        changed_values: Dict[str, Tuple[Any, Any]],
    ) -> None:
        if not changed_values:
            state._last_changed_field = None
            state._last_changed_concrete_paths = set()
            state._last_changed_paths = set()
            state._last_changed_values = {}
            logger.debug(f"⏱️ LAST_CHANGED_FIELD: {scope_key} field=None (no value changes)")
            return

        state._set_last_changed_values(changed_values)
        logger.debug(
            "⏱️ LAST_CHANGED_FIELD: %s field=%s total_changes=%d",
            scope_key,
            state._last_changed_field,
            len(changed_values),
        )

    @staticmethod
    def _log_time_travel_param_changes(
        *,
        scope_key: str,
        changed_param_values: Dict[str, Tuple[Any, Any]],
        was_restored_from_limbo: bool,
    ) -> None:
        if was_restored_from_limbo:
            return
        for param_key, (before, after) in changed_param_values.items():
            logger.debug(
                "⏱️ PARAM_CHANGE: %s param=%s before=%r after=%r",
                scope_key,
                param_key,
                before,
                after,
            )

    @staticmethod
    def _time_travel_changed_meta_values(
        *,
        current_meta: Dict,
        target_meta: Dict,
    ) -> Dict[str, Tuple[Any, Any]]:
        changed: Dict[str, Tuple[Any, Any]] = {}
        for meta_key in set(current_meta.keys()) | set(target_meta.keys()):
            before = current_meta.get(meta_key)
            after = target_meta.get(meta_key)
            if before != after:
                changed[meta_key] = (before, after)
        return changed

    @staticmethod
    def _apply_time_travel_meta_state(
        *,
        scope_key: str,
        state: 'ObjectState',
        meta_changed_values: Dict[str, Tuple[Any, Any]],
    ) -> None:
        state._last_changed_meta_keys = set(meta_changed_values.keys())
        state._last_changed_meta_values = meta_changed_values
        if meta_changed_values:
            logger.debug("⏱️ META_CHANGE: %s keys=%s", scope_key, sorted(meta_changed_values))

    @staticmethod
    def _apply_time_travel_snapshot_state(
        state: "ObjectState",
        state_snap: StateSnapshot,
        *,
        materialize: bool = True,
    ) -> None:
        # The complete historical graph was copied once during preparation.
        state._saved_resolved = state_snap.saved_resolved
        state._live_resolved = state_snap.live_resolved
        state._live_provenance = state_snap.provenance
        state.parameters = state_snap.parameters
        state.parameter_structure.index_parameters(state.parameters)
        state._saved_parameters = state_snap.saved_parameters
        state._cached_object = None
        state._cached_object_applied = False
        state.metadata = ObjectStateMetadataStore.from_snapshot(
            scope_id=state.scope_id,
            metadata=state_snap.meta,
        )
        if materialize:
            state._sync_materialized_state(emit_notifications=False)

    @staticmethod
    def _log_time_travel_concrete_dirty(scope_key: str, state: "ObjectState") -> None:
        for param_key in set(state.parameters.keys()) | set(state._saved_parameters.keys()):
            parameter_value = state.parameters.get(param_key)
            saved_value = state._saved_parameters.get(param_key)
            if parameter_value != saved_value:
                logger.debug(
                    "⏱️ CONCRETE_DIRTY: %s param=%s params=%r saved_params=%r",
                    scope_key,
                    param_key,
                    parameter_value,
                    saved_value,
                )

    @classmethod
    def _notify_time_travel_state_callbacks(cls, change_set: TimeTravelChangeSet) -> None:
        for scope_key, change in change_set.scope_changes.items():
            state = cls._states.get(scope_key)
            if state is None:
                continue
            if change.changed_paths:
                with TimeTravelProfiler.phase(
                    "objectstate.notify_resolved",
                    scope=scope_key,
                    changed_paths=len(change.changed_paths),
                ):
                    state._notify_resolved_changed(
                        change.changed_paths,
                        context="time_travel",
                    )

    @classmethod
    def _notify_time_travel_materialized_callbacks(
        cls,
        change_set: TimeTravelChangeSet,
    ) -> None:
        for scope_key, change in change_set.scope_changes.items():
            state = cls._states.get(scope_key)
            if state is None:
                continue
            if not (
                change.changed_paths
                or change.changed_param_keys
                or change.meta_changed_keys
                or change.construction_changed
            ):
                continue
            with TimeTravelProfiler.phase(
                "objectstate.notify_state_callback",
                scope=scope_key,
                changed_paths=len(change.changed_paths),
                changed_params=len(change.changed_param_keys),
                meta_changes=len(change.meta_changed_keys),
            ):
                state._notify_state_changed(
                    change.changed_paths | change.changed_param_keys
                )

    @classmethod
    def _fire_time_travel_complete_callbacks(
        cls,
        change_set: TimeTravelChangeSet,
    ) -> None:
        if not cls._on_time_travel_complete_callbacks:
            return

        states_with_changes = change_set.states_needing_navigation(cls._states)
        logger.debug(
            "⏱️ TIME_TRAVEL: Firing %d callback(s) with %d changed state(s)",
            len(cls._on_time_travel_complete_callbacks),
            len(states_with_changes),
        )
        for callback in cls._on_time_travel_complete_callbacks:
            with TimeTravelProfiler.phase(
                "objectstate.complete_callback",
                callback=f"{type(callback).__module__}.{type(callback).__qualname__}",
                changed_states=len(states_with_changes),
            ):
                callback(states_with_changes, change_set.triggering_scope)

    @classmethod
    def time_travel_to_snapshot(cls, snapshot_id: str) -> bool:
        """Travel ALL ObjectStates to a specific snapshot by ID.

        Full time-travel: ObjectStates are registered/unregistered to match the snapshot.
        ObjectStates not in the snapshot are moved to limbo. ObjectStates in snapshot
        but not in registry are restored from limbo.

        Args:
            snapshot_id: UUID of snapshot to travel to

        Returns:
            True if travel succeeded.
        """
        transaction = cls._build_time_travel_transaction(snapshot_id)
        if transaction is None:
            return False

        prepared = cls._prepare_time_travel_states(transaction.snapshot)
        states_before = dict(cls._states)
        limbo_before = dict(cls._time_travel_limbo)
        graveyard_before = dict(cls._graveyard)
        head_before = cls._current_head
        dirty_before = set(cls._snapshot_dirty_scopes)
        checkpoints = {
            scope: ObjectStateTransactionCheckpoint.capture(
                restoration.state, preserve_value_identity=True
            )
            for scope, restoration in prepared.items()
        }
        cls._current_head = snapshot_id
        cls._in_time_travel = True
        # Restored scopes hold copies of the snapshot's values, not what they reached before.
        cls._snapshot_reach.clear()
        try:
            with TimeTravelProfiler.phase(
                "objectstate.reconcile_scopes",
                snapshot=snapshot_id[:8],
            ):
                reconciliation = cls._reconcile_time_travel_scopes(transaction, prepared)
            with TimeTravelProfiler.phase(
                "objectstate.restore_states",
                snapshot=snapshot_id[:8],
                states=len(transaction.snapshot.all_states),
            ):
                change_set = cls._restore_time_travel_states(
                    transaction,
                    reconciliation,
                    prepared,
                )
        except Exception:
            try:
                for scope, restoration in reversed(list(prepared.items())):
                    checkpoints[scope].restore(restoration.state, emit_notifications=False)
            finally:
                cls._states = states_before
                cls._time_travel_limbo = limbo_before
                cls._graveyard = graveyard_before
                cls._current_head = head_before
                cls._snapshot_dirty_scopes = dirty_before
            raise
        finally:
            cls._in_time_travel = False

        cls._in_time_travel = True
        try:
            # Lifecycle subscribers only see a complete, rebound scope graph.
            for scope in reconciliation.moved_to_limbo:
                cls._fire_unregister_callbacks(scope, cls._time_travel_limbo[scope])
            for scope in reconciliation.restored_scopes:
                cls._fire_register_callbacks(scope, cls._states[scope])
            with TimeTravelProfiler.phase(
                "objectstate.notify_resolved_all",
                snapshot=snapshot_id[:8],
            ):
                cls._notify_time_travel_state_callbacks(change_set)
            with TimeTravelProfiler.phase(
                "objectstate.notify_state_all",
                snapshot=snapshot_id[:8],
            ):
                cls._notify_time_travel_materialized_callbacks(change_set)
            with TimeTravelProfiler.phase(
                "objectstate.complete_callbacks_all",
                snapshot=snapshot_id[:8],
            ):
                cls._fire_time_travel_complete_callbacks(change_set)
        finally:
            cls._in_time_travel = False

        with TimeTravelProfiler.phase("objectstate.history_callbacks"):
            cls._fire_history_changed_callbacks()
        logger.info(
            "⏱️ TIME_TRAVEL: Traveled to %s (%s)",
            transaction.snapshot.label,
            snapshot_id[:8],
        )
        return True

    @classmethod
    def time_travel_to(cls, index: int) -> bool:
        """Travel to a snapshot by index in current branch history.

        Convenience method for UI sliders. Uses get_branch_history() to map
        index to snapshot_id.

        Args:
            index: Index into branch history (0 = oldest/root, -1 = newest/head)

        Returns:
            True if travel succeeded.
        """
        history = cls.get_branch_history()
        if not history:
            logger.warning("⏱️ TIME_TRAVEL: No history")
            return False

        # Normalize negative index
        if index < 0:
            index = len(history) + index

        if index < 0 or index >= len(history):
            logger.warning(f"⏱️ TIME_TRAVEL: Index {index} out of range [0, {len(history) - 1}]")
            return False

        # Index len-1 = head (newest), returning to head means exit time-travel
        if index == len(history) - 1:
            return cls.time_travel_to_head()

        snapshot = history[index]
        return cls.time_travel_to_snapshot(snapshot.id)

    @classmethod
    def time_travel_back(cls) -> bool:
        """Travel one step back in history (toward older/lower index)."""
        history = cls.get_branch_history()
        if not history:
            return False

        current_index = cls.get_current_snapshot_index()
        if current_index == -1:
            # At head (len-1) - go one step back
            if len(history) < 2:
                return False
            return cls.time_travel_to_snapshot(history[-2].id)

        # Already time-traveling - go one step older (lower index)
        if current_index <= 0:
            return False  # Already at oldest
        return cls.time_travel_to_snapshot(history[current_index - 1].id)

    @classmethod
    def time_travel_forward(cls) -> bool:
        """Travel one step forward in history (toward newer/higher index)."""
        if cls._current_head is None:
            return False  # Already at head

        history = cls.get_branch_history()
        current_index = cls.get_current_snapshot_index()

        # Go one step toward head (higher index)
        next_index = current_index + 1
        if next_index >= len(history) - 1:
            # At or past head - return to head
            return cls.time_travel_to_head()

        return cls.time_travel_to_snapshot(history[next_index].id)

    @classmethod
    def time_travel_to_head(cls) -> bool:
        """Return to the latest state (exit time-travel mode).

        Restores state from current branch's head snapshot.
        """
        if cls._current_head is None:
            return True  # Already at head

        if cls._current_timeline not in cls._timelines:
            logger.warning("⏱️ TIME_TRAVEL: No current timeline")
            return False

        head_id = cls._timelines[cls._current_timeline].head_id
        result = cls.time_travel_to_snapshot(head_id)
        cls._current_head = None  # Mark as at head (not time-traveling)
        return result

    @classmethod
    def get_history_info(cls, filter_fn: Optional[Callable[[str], bool]] = None) -> List[Dict[str, Any]]:
        """Get human-readable history for UI display.

        Returns history for current branch, oldest first (index 0 = oldest, -1 = head).

        Args:
            filter_fn: Optional predicate function that takes a scope_id and returns True if the scope
                     should be included in visible state counts. If None, no filtering is applied.
                     Example: lambda scope_id: scope_id not in {"", "__plates__"}
        """
        import datetime
        history = cls.get_branch_history()
        current_index = cls.get_current_snapshot_index()
        head_index = len(history) - 1

        result = []
        for i, snapshot in enumerate(history):
            # Filter visible states based on caller-provided predicate
            if filter_fn is not None:
                visible_states = [scope_id for scope_id in snapshot.all_states.keys()
                                if filter_fn(scope_id)]
            else:
                visible_states = list(snapshot.all_states.keys())

            if not visible_states:
                # Skip this snapshot - no visible states
                continue

            is_head = (i == head_index)
            is_current = (current_index == -1 and is_head) or (i == current_index)
            result.append({
                'index': i,
                'id': snapshot.id,
                'timestamp': datetime.datetime.fromtimestamp(snapshot.timestamp).strftime('%H:%M:%S.%f')[:-3],
                'label': snapshot.label or f"Snapshot #{i}",
                'is_current': is_current,
                'is_head': is_head,
                'num_states': len(visible_states),
                'parent_id': snapshot.parent_id,
            })
        return result

    @classmethod
    def get_history_length(cls) -> int:
        """Get number of snapshots in current branch history."""
        return len(cls.get_branch_history())

    @classmethod
    def is_time_traveling(cls) -> bool:
        """Check if currently viewing historical state (not at head)."""
        return cls._current_head is not None

    @classmethod
    def is_restoring_snapshot(cls) -> bool:
        """Whether a snapshot restore is in progress, so views refresh restored values."""
        return cls._in_time_travel

    # ========== BRANCH OPERATIONS ==========

    @classmethod
    def create_branch(cls, name: str, description: str = "") -> Timeline:
        """Create a new branch at current position.

        Args:
            name: Branch name (must be unique)
            description: Optional description

        Returns:
            The created Timeline
        """
        # Branch from current position
        if cls._current_head is not None:
            # Time-traveling - branch from current position
            head_id = cls._current_head
        elif cls._current_timeline in cls._timelines:
            # At head of current branch
            head_id = cls._timelines[cls._current_timeline].head_id
        else:
            logger.error("⏱️ BRANCH: No snapshots to branch from")
            raise ValueError("No snapshots to branch from")

        timeline = Timeline(
            name=name,
            head_id=head_id,
            base_id=head_id,
            description=description,
        )
        cls._timelines[name] = timeline
        logger.info(f"⏱️ BRANCH: Created branch '{name}' at {head_id[:8]}")
        return timeline

    @classmethod
    def switch_branch(cls, name: str) -> bool:
        """Switch to a different branch.

        Args:
            name: Branch name

        Returns:
            True if switch succeeded
        """
        timeline = cls._timelines[name]  # KeyError if branch doesn't exist

        # If we're back in time on current branch, preserve the old future as auto-branch
        # before switching (same logic as diverge in record_snapshot)
        if cls._current_head is not None and cls._current_timeline in cls._timelines:
            old_head_id = cls._timelines[cls._current_timeline].head_id
            if old_head_id != cls._current_head:
                # There IS an old future to preserve
                branch_name = f"auto-{old_head_id[:8]}"
                if branch_name not in cls._timelines:
                    cls._timelines[branch_name] = Timeline(
                        name=branch_name,
                        head_id=old_head_id,
                        base_id=cls._current_head,
                        description=f"Auto-saved before switch from {cls._current_timeline} at {cls._current_head[:8]}",
                    )
                    old_snapshot = cls._snapshots[old_head_id]
                    logger.info(f"⏱️ AUTO-BRANCH: Created '{branch_name}' before branch switch (was {old_snapshot.label})")

        # Switch to branch and travel to its head
        cls._current_timeline = name
        result = cls.time_travel_to_snapshot(timeline.head_id)
        cls._current_head = None  # At head of new branch
        cls._fire_history_changed_callbacks()
        logger.info(f"⏱️ BRANCH: Switched to '{name}'")
        return result

    @classmethod
    def delete_branch(cls, name: str) -> None:
        """Delete a branch.

        Args:
            name: Branch name to delete

        Note: Snapshots are not deleted - they may be reachable from other branches.
              Unreachable snapshots are pruned automatically when DAG exceeds max size.
        """
        del cls._timelines[name]  # KeyError if branch doesn't exist
        logger.info(f"⏱️ BRANCH: Deleted branch '{name}'")
        cls._fire_history_changed_callbacks()

    @classmethod
    def list_branches(cls) -> List[Dict[str, Any]]:
        """List all branches.

        Returns:
            List of dicts with branch info
        """
        return [
            {
                'name': tl.name,
                'head_id': tl.head_id,
                'base_id': tl.base_id,
                'description': tl.description,
                'is_current': tl.name == cls._current_timeline,
            }
            for tl in cls._timelines.values()
        ]

    @classmethod
    def get_current_branch(cls) -> str:
        """Get current branch name."""
        return cls._current_timeline

    # ========== PERSISTENCE ==========

    @classmethod
    def export_history_to_dict(cls) -> Dict[str, Any]:
        """Export the complete typed history document payload.

        Returns:
            Dict with 'snapshots', 'timelines', 'current_head', 'current_timeline'.
        """
        return {
            'format_version': 2,
            'snapshots': {sid: snap.to_dict() for sid, snap in cls._snapshots.items()},
            'timelines': [tl.to_dict() for tl in cls._timelines.values()],
            'current_head': cls._current_head,
            'current_timeline': cls._current_timeline,
        }

    @classmethod
    def import_history_from_dict(cls, data: dict[str, Any]) -> None:
        """Import a complete typed history document payload.

        Version 2 includes exact construction declarations. Older documents
        cannot prove callable ownership and are rejected without mutation.

        Args:
            data: Dict with 'snapshots', 'timelines', 'current_head', 'current_timeline'.
        """
        document = copy.deepcopy(data)
        if document.get("format_version") != 2:
            raise ValueError(
                "Unsupported ObjectState history version; construction ownership is required."
            )
        snapshots = {
            sid: Snapshot.from_dict(payload) for sid, payload in document["snapshots"].items()
        }
        timelines = {
            timeline.name: timeline for timeline in map(Timeline.from_dict, document["timelines"])
        }
        for sid, snapshot in snapshots.items():
            if sid != snapshot.id or (
                snapshot.parent_id is not None and snapshot.parent_id not in snapshots
            ):
                raise ValueError(f"Invalid ObjectState snapshot ancestry at {sid!r}.")
        for sid, snapshot in snapshots.items():
            ancestry = set()
            ancestor = sid
            while ancestor is not None:
                if ancestor in ancestry:
                    raise ValueError(f"Cyclic ObjectState snapshot ancestry at {sid!r}.")
                ancestry.add(ancestor)
                ancestor = snapshots[ancestor].parent_id
            cls._prepare_time_travel_states(snapshot)
        for timeline in timelines.values():
            if timeline.head_id not in snapshots or timeline.base_id not in snapshots:
                raise ValueError(f"Invalid ObjectState timeline {timeline.name!r}.")
        if timelines and document["current_timeline"] not in timelines:
            raise ValueError("Missing current ObjectState timeline.")
        if document["current_head"] is not None and document["current_head"] not in snapshots:
            raise ValueError("Missing current ObjectState snapshot.")
        cls._snapshots = snapshots
        cls._timelines = timelines
        cls._current_timeline = document["current_timeline"]
        cls._current_head = document["current_head"]

    @classmethod
    def save_history_to_file(cls, filepath: str) -> None:
        """Save history as a type-preserving ObjectState document.

        The document is intended for trusted local persistence. Dill preserves
        arbitrary Python values and graph identity without a parallel type-tag
        registry.

        Args:
            filepath: Path to the binary ObjectState history document.
        """
        import dill

        with open(filepath, "wb") as history_file:
            dill.dump(cls.export_history_to_dict(), history_file)
        logger.info(f"⏱️ Saved {len(cls._snapshots)} snapshots to {filepath}")

    @classmethod
    def load_history_from_file(cls, filepath: str) -> None:
        """Load and materialize a trusted ObjectState history document.

        Args:
            filepath: Path to the binary ObjectState history document.
        """
        import dill

        previous_history = (
            cls._snapshots,
            cls._timelines,
            cls._current_timeline,
            cls._current_head,
        )
        try:
            with open(filepath, "rb") as history_file:
                cls.import_history_from_dict(dill.load(history_file))
            restored_at_head = cls._current_head is None
            snapshot_id = cls._current_snapshot_id()
            if snapshot_id is not None:
                if not cls.time_travel_to_snapshot(snapshot_id):
                    raise RuntimeError(
                        "Loaded ObjectState history could not restore its current snapshot."
                    )
                if restored_at_head:
                    cls._current_head = None
        except Exception:
            cls._snapshots, cls._timelines, cls._current_timeline, cls._current_head = (
                previous_history
            )
            raise
        logger.info(f"⏱️ Loaded {len(cls._snapshots)} snapshots from {filepath}")
