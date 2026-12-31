API Reference
=============

Declared Record Structures
--------------------------

.. openhcsdev-dataclass-fields:: objectstate.dual_axis_resolver:ResolvedField

.. openhcsdev-dataclass-fields:: objectstate.edit_session:ObjectStateEditSession

.. openhcsdev-dataclass-fields:: objectstate.lazy_factory:ConfigInjection

Dual-Axis Resolver
------------------

.. automodule:: objectstate.dual_axis_resolver
   :members: resolve_with_provenance, declared_default, record_resolved_fields, ResolvedField

Context Management
------------------

.. automodule:: objectstate.context_manager
   :members: ContextLayer, ContextLayerStack, NoActiveContextError, config_context, extract_all_configs, get_base_global_config, get_current_temp_global, merge_configs

Lazy Dataclass Factory
----------------------

.. automodule:: objectstate.lazy_factory
   :members: LazyDataclassFactory, LazyResolutionDataclass, bind_lazy_resolution_to_class, has_lazy_resolution, get_base_type_for_lazy, get_lazy_type_for_base, retain_only_authored_paths

Scope Inheritance and Edit Sessions
-----------------------------------

.. automodule:: objectstate.scope_state
   :members: ScopeState, ScopeContextState

.. automodule:: objectstate.edit_session
   :members: ObjectStateEditSession

PyCodify Code Generation
------------------------

.. automodule:: objectstate.codegen
   :members: LazyResolutionFormatter, LazyDataclassFormatter

Base Configuration
------------------

.. automodule:: objectstate.config
   :members: set_base_config_type, get_base_config_type, has_base_config_type
