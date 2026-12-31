Manage Scopes, Headless Resolution, and Snapshot History
========================================================

Compose Multi-Parent Scopes with C3 Inheritance
-----------------------------------------------

Use ``ScopeState`` when a scope inherits values from an ordered tuple of parent scopes (for example, built-in defaults, user preferences, and project overrides), and ``ScopeContextState`` when a view reads inherited context values while routing edits back to a saved author scope:

.. code-block:: python

   from dataclasses import dataclass
   from objectstate import LazyDataclassFactory, set_base_config_type
   from objectstate.scope_state import ScopeContextState, ScopeState

   @dataclass
   class EditorSettings:
       theme: str = "dark"
       tab_width: int = 4

   set_base_config_type(EditorSettings)
   LazyEditorSettings = LazyDataclassFactory.make_lazy_simple(EditorSettings)

   defaults = ScopeState(EditorSettings(theme="dark", tab_width=4), scope_id="defaults")
   user = ScopeState(LazyEditorSettings(tab_width=2), scope_id="user", parents=(defaults,))
   view = ScopeContextState(
       LazyEditorSettings(),
       scope_id="view::pane_1",
       author=user,
       parents=(defaults,),
   )

   assert view.edit_state is user
   assert view.scope_mro == (view, user, defaults)

Resolve Saved Objects Headlessly Without Registering Editors
------------------------------------------------------------

Batch compilers and worker processes can resolve a saved lazy object and inspect per-field provenance without constructing or registering live ``ObjectState`` editors:

.. code-block:: python

   from objectstate import ObjectState

   resolved, provenance = ObjectState.resolve_saved_object(
       LazyEditorSettings(),
       scope_id="job::step_0",
       ancestor_objects_with_scopes=(("job", EditorSettings(theme="light", tab_width=8)),),
   )
   assert resolved.theme == "light"
   assert provenance["theme"] == ("job", EditorSettings)

Group Edits Atomically and Navigate Snapshot Branches
-----------------------------------------------------

Use ``ObjectStateRegistry.atomic`` to record multi-scope mutations as a single snapshot node, and use ``time_travel_back``, ``time_travel_forward``, and ``create_branch`` to move across history without losing alternate timelines:

.. code-block:: python

   from objectstate import ObjectState, ObjectStateRegistry

   ObjectStateRegistry.clear()
   first = ObjectState(EditorSettings(theme="dark", tab_width=4), scope_id="pane_a")
   second = ObjectState(EditorSettings(theme="dark", tab_width=4), scope_id="pane_b")

   with ObjectStateRegistry.atomic("configure panes"):
       ObjectStateRegistry.register(first)
       ObjectStateRegistry.register(second)
       first.update_parameter("tab_width", 2)
       second.update_parameter("tab_width", 2)

   ObjectStateRegistry.time_travel_back()
   ObjectStateRegistry.create_branch("eight-space-indent")

Reconstruct Typed Objects Through ObjectStateEditSession
--------------------------------------------------------

``ObjectStateEditSession`` wraps an optional ``ObjectState`` provider with runtime nominal type verification when reconstructing the edited object:

.. code-block:: python

   from objectstate import ObjectState, ObjectStateEditSession

   backing_state = ObjectState(EditorSettings(theme="dark", tab_width=4), scope_id="editor")
   session = ObjectStateEditSession(
       state_provider=lambda: backing_state,
       expected_type=EditorSettings,
   )
   session.update_parameter("tab_width", 2)
   rebuilt = session.to_object()
   assert rebuilt.tab_width == 2
