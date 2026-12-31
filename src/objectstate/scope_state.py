"""ObjectState scopes whose ordered parents are a native Python inheritance graph."""

from __future__ import annotations

from collections.abc import Iterator
from typing import ClassVar, Generic, TypeVar
from weakref import WeakKeyDictionary

from objectstate.object_state import ObjectState
from objectstate.scope_key import ScopeKey

Author = TypeVar("Author", bound="ScopeState")


class _ScopeClass:
    """One scope declaration; Python owns its parent order and C3 linearization."""

    _states_by_provider: ClassVar[WeakKeyDictionary[type, ScopeState]] = WeakKeyDictionary()

    @classmethod
    def states(cls) -> Iterator[ScopeState]:
        seen: set[ScopeState] = set()
        for provider in cls.__mro__:
            if provider is _ScopeClass:
                break
            state = cls._states_by_provider.get(provider)
            if state is not None and state not in seen:
                seen.add(state)
                yield state


class ScopeState(ObjectState):
    """An independently editable scope inheriting fields from ordered parent scopes.

    Each scope declares its values once on a provider class. Its read class inherits
    that provider and its parents' read classes. A viewed author can therefore share
    its provider without importing another view's ancestry. Python's C3 MRO supplies
    precedence; ObjectState owns values, provenance and live/saved snapshots.
    """

    scope_id: str

    def __init__(
        self,
        object_instance: object,
        *,
        scope_id: str,
        parents: tuple[ScopeState, ...] = (),
    ) -> None:
        self._scope_provider: type[_ScopeClass] = type(
            type(self).__name__, (_ScopeClass,), {}
        )
        _ScopeClass._states_by_provider[self._scope_provider] = self
        self._scope_class: type[_ScopeClass] = type(
            type(self).__name__, (self._scope_provider, *self._scope_bases(parents)), {}
        )
        _ScopeClass._states_by_provider[self._scope_class] = self
        super().__init__(object_instance, scope_id=scope_id)
        for parent in self.parent_scopes:
            parent.on_state_changed(self._ancestor_changed)

    def _author_provider(self) -> type[_ScopeClass]:
        return self._scope_provider

    def _scope_bases(self, parents: tuple[ScopeState, ...]) -> tuple[type[_ScopeClass], ...]:
        return tuple(parent._scope_class for parent in parents)

    @property
    def parent_scopes(self) -> tuple[ScopeState, ...]:
        """The direct parents declared once in this scope's native base list."""
        result: list[ScopeState] = []
        for parent in self._scope_class.__bases__:
            if parent is self._scope_provider:
                continue
            state = _ScopeClass._states_by_provider.get(parent)
            if state is not None:
                result.append(state)
        return tuple(result)

    @property
    def scope_mro(self) -> tuple[ScopeState, ...]:
        """This scope, then its parents and shared ancestors in Python's C3 order."""
        return tuple(self._scope_class.states())

    def resolution_ancestors(self) -> tuple[tuple[ScopeKey, ObjectState], ...]:
        return tuple(
            (ScopeKey(state.scope_id), state)
            for state in reversed(self.scope_mro[1:])
        )

    def _ancestor_changed(self, paths: set[str]) -> None:
        """A parent's raw or saved state changed; notify only fields that resolve differently."""
        self.resolve_again_if_sources_changed()

    def release_context(self) -> None:
        """A saved provider is borrowed by a view, not retired with it."""

    def close(self) -> None:
        """Retire this scope's inheritance subscriptions and change listeners."""
        for parent in self.parent_scopes:
            parent.off_state_changed(self._ancestor_changed)
        self._on_state_changed_callbacks.clear()
        self._on_resolved_changed_callbacks.clear()


class ScopeContextState(ScopeState, Generic[Author]):
    """One view of an authored scope, with its own inherited values and caches.

    The declaration inherits its author from the first parent. Editors can write
    that author while reading this context's inherited values. The ordinary local
    ObjectState layer remains available for transient context overrides; its raw
    parameters and resolved snapshots are never confused with the author's.
    """

    def __init__(
        self,
        object_instance: object,
        *,
        scope_id: str,
        author: Author,
        parents: tuple[ScopeState, ...] = (),
    ) -> None:
        self._author: Author = author
        super().__init__(object_instance, scope_id=scope_id, parents=(author, *parents))

    def _author_provider(self) -> type[_ScopeClass]:
        return self._author._author_provider()

    def _scope_bases(self, parents: tuple[ScopeState, ...]) -> tuple[type[_ScopeClass], ...]:
        author, *inherited = parents
        return (
            author._author_provider(),
            *(parent._scope_class for parent in inherited),
        )

    @property
    def author(self) -> Author:
        """The authoring provider inherited through native attribute lookup."""
        return self._author

    @property
    def edit_state(self) -> Author:
        return self._author

    def release_context(self) -> None:
        """Release this view's subscriptions without closing its saved author."""
        super().close()
