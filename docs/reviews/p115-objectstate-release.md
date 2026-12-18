# ObjectState P115 release review and atomic-context repair

## Reviewed source

Full `v5.0.4..a5c4e4893397b36d46e389e2ae2027ca545ea091` source/test diff read: 4,567 lines. Whole release delta: 30 paths, 573 additions and 2,643 deletions including the coverage badge. The review includes the namespace-preservation fix, structural collapses, deleted APIs/tests, and inherited-default preparation helper.

One demonstrated regression was found in `09fb63c8`: `AtomicBlock.token` made context-local reset ownership part of the block shared with inherited asyncio tasks. If the opening parent exits before its child, the child becomes the last participant and resets the parent's token from another Context. Both `atomic` and `atomic_success` raise `ValueError`.

The admitted task inheritance is explicit in `AtomicBlock`'s existing documentation. The same public-API interleaving passes on `v5.0.4`; no private state assignment or monkeypatch is needed to reproduce it.

## Repair

`AtomicBlock` retains only shared transaction/coalescing state. `AtomicBlockEntry` owns one invocation's optional ContextVar token. The opening invocation resets its own token whenever it leaves, independently of shared depth. Inherited/nested invocations never receive that token. The final participant still decides the single history flush using the existing block depth, label, scope and mutation signature.

Both public context managers use the same entry owner. No exception is swallowed and no task inheritance is prohibited.

## Executable qualification

`tools/qualify_atomic_contexts.py --out REPORT.json` exercises actual `ObjectState`, `ObjectStateRegistry`, and the package's `Timeline` dataclass, using public config initialization, parameter mutation and history APIs. It performs no file/data processing beyond writing its own report and runs no pytest.

The 18 cases cover:

- All four ordinary nested `atomic`/`atomic_success` combinations.
- All four parent/child mode combinations, each with child-first and parent-first exit order. No intermediate snapshot is published; exactly one final snapshot contains both mutations under the parent's label and receiving scope.
- Clearing the registry inside all four nested-mode combinations, without resurrecting the cleared block or recording a snapshot.
- Body errors propagating unchanged: ordinary atomic records its mutation; success-only atomic publishes no failed-body snapshot.

The same 18-case driver passes on both a retained `v5.0.4` source archive and this repaired source. The narrower original regression probe passes four baseline cases and fails the two parent-first cases on unmodified `a5c4e489`; those two failures disappear with the repair.

## Other reviewed changes

No second concrete source defect was established in the remaining diff:

- The inherited-default helper extracts the previous decorator operation unchanged.
- Factory method generation and parameter reconstruction are relocated with their operations preserved; reconstruction callers consistently consume the new parameter/structure pair.
- Named resolution values replace tuple-shaped records, and edited package callers use their declared fields. Native multi-repository resolution queries found no additional direct external resolution callers requiring tuple conversion.
- Snapshot field-driven serialization keeps the prior document keys, including `states` for `all_states`. Time-travel mapping/reconciliation/parent helpers preserve their old conditions and order.
- Container notifications now use the existing structural-leaf notification authority.
- Visibility stores preserve exact-class registration and duplicate rejection. Path conversion moves to `DottedFieldPath.__str__`.
- Placeholder formatting explicitly recognizes Enum/dataclass values, reads raw declared fields, and no longer hides formatting failures.
- Removed prototype/cache/resolver/convenience surfaces are real removals, not compatibility shims. This review does not complete the separate ArrayPipe/OpenHCS caller-migration inventory or certify arbitrary external callers.

Publication, dependency-floor integration, and application-wide release acceptance remain with the P115 integrator. This source review and focused lifecycle qualification do not claim the scientific pipeline has run.
