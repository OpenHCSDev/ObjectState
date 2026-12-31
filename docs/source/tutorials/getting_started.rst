Getting Started with Lazy Configs and ObjectState
=================================================

This tutorial walks through declaring a concrete configuration dataclass, generating its lazy counterpart, resolving inherited fields inside an active ``config_context``, tracking live edits in ``ObjectState``, and exporting authored overrides as Python code.

1. Declare a Base Configuration and Generate Its Lazy Counterpart
-----------------------------------------------------------------

Register the application root configuration type with ``set_base_config_type`` and build a lazy counterpart class with ``LazyDataclassFactory.make_lazy_simple``:

.. code-block:: python

   from dataclasses import dataclass
   from objectstate import (
       LazyDataclassFactory,
       config_context,
       set_base_config_type,
   )

   @dataclass
   class AppConfig:
       output_dir: str = "/tmp/runs"
       workers: int = 4
       verbose: bool = False

   set_base_config_type(AppConfig)
   LazyAppConfig = LazyDataclassFactory.make_lazy_simple(AppConfig)

   with config_context(AppConfig(output_dir="/data/experiment", workers=8)):
       step_cfg = LazyAppConfig(verbose=True)
       assert step_cfg.output_dir == "/data/experiment"
       assert step_cfg.workers == 8
       assert step_cfg.verbose is True

Fields omitted from ``LazyAppConfig(verbose=True)`` hold raw ``None`` on the instance and read ``"/data/experiment"`` and ``8`` from the active ``config_context``.

2. Track Live Edits, Provenance, and Saved Baselines
----------------------------------------------------

Wrap a configuration object in ``ObjectState`` and register it in ``ObjectStateRegistry`` to separate unsaved working edits from the saved baseline:

.. code-block:: python

   from objectstate import ObjectState, ObjectStateRegistry, set_global_config

   ObjectStateRegistry.clear()
   set_global_config(AppConfig, AppConfig(output_dir="/data/global", workers=4))

   global_state = ObjectState(AppConfig(output_dir="/data/global", workers=4), scope_id="")
   ObjectStateRegistry.register(global_state)

   step_state = ObjectState(LazyAppConfig(), scope_id="pipeline::step_0")
   ObjectStateRegistry.register(step_state)

   assert step_state.get_resolved_value("workers") == 4
   step_state.update_parameter("workers", 16)
   assert "workers" in step_state.dirty_fields

   step_state.mark_saved()
   assert step_state.dirty_fields == set()

3. Export Clean Python Source with PyCodify
-------------------------------------------

Import ``objectstate.codegen`` to register the lazy-dataclass formatter with ``pycodify``. Clean mode emits only explicitly authored overrides so inherited fields stay ``None`` when reloaded:

.. code-block:: python

   import objectstate.codegen
   from pycodify import Assignment, generate_python_source

   authored = LazyAppConfig(workers=16)
   code = generate_python_source(Assignment("step_cfg", authored), clean_mode=True)
   assert "workers=16" in code
   assert "output_dir" not in code
