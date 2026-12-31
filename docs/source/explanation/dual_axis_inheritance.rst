How Dual-Axis Inheritance Resolves Configuration Fields
=======================================================

``objectstate`` resolves omitted configuration fields across two orthogonal hierarchies without copying values between layers or erasing which scope supplied each setting.

Two Orthogonal Axes: Class Specificity and Scope Depth
------------------------------------------------------

1. **Class specificity (MRO axis)**: Configuration classes can specialize a shared base dataclass through standard Python inheritance (for example, ``StepFilterConfig(BaseFilterConfig)``). Python's C3 method resolution order ranks classes from most specific to least specific.
2. **Context depth (layer axis)**: Active ``config_context`` blocks push ``ContextLayer`` frames onto ``context_layer_stack`` from outermost (global defaults) to innermost (pipeline, step, or view override).

Why MRO Runs Outside the Context-Layer Walk
-------------------------------------------

``resolve_with_provenance(container_type, field_name)`` iterates over ``container_type.__mro__`` in the outer loop and walks ``ContextLayerStack.layers`` from innermost to outermost in the inner loop:

- For the most specific configuration class first, every active layer from innermost to outermost is checked for a stored instance of that class whose raw field value is not ``None``.
- Only if no active layer supplies a non-``None`` value for that specific class does resolution step up to the parent class in ``__mro__``.
- If no active layer supplies a value for any class in ``__mro__``, ``declared_default`` returns the field default declared on the concrete base dataclass.

Putting MRO on the outer loop guarantees that a specific ``StepFilterConfig`` authored at the pipeline layer takes precedence over a generic ``BaseFilterConfig`` present on an inner object, while an inner ``StepFilterConfig`` override still shadows an outer ``StepFilterConfig``.

``None`` as Inheritance Signal vs Masking Boundaries
----------------------------------------------------

On a lazy dataclass instance, ``object.__getattribute__(instance, field_name)`` stores ``None`` whenever a field is left unauthored so that attribute access delegates to ``resolve_in_stack``. When a caller enters ``config_context(..., mask_with_none=True)``, that layer sets ``masks_outer_layers=True``: a raw ``None`` on that layer stops the outward layer walk so outer scopes cannot leak values across an explicit reset boundary.

Live Working State vs Saved Compilation Baselines
-------------------------------------------------

Each ``ObjectState`` keeps two resolved snapshots side by side:

- **Live state** reflects unsaved parameter edits immediately so interactive forms, placeholders, and dependent child scopes update as the user types.
- **Saved state** updates only on ``mark_saved()`` (or rolls back on ``restore_saved()``). Headless compilation via ``ObjectState.resolve_saved_object`` reads saved global state so background builds remain isolated from half-edited UI forms.
