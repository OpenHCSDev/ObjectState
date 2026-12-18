"""Qualify real registry mutations and history flushes across atomic lifetimes."""

import argparse
import asyncio
import json
from pathlib import Path

import objectstate
from objectstate import (
    ObjectState,
    ObjectStateRegistry,
    Timeline,
    set_base_config_type,
    set_global_config,
)


def prepare_state() -> ObjectState:
    ObjectStateRegistry.clear()
    set_base_config_type(Timeline)
    set_global_config(Timeline, Timeline("global", "head", "base", created_at=0.0))
    state = ObjectState(
        Timeline("qualification", "head", "base", created_at=1.0),
        scope_id="qualification",
    )
    ObjectStateRegistry.register(state)
    ObjectStateRegistry.ensure_baseline_snapshot()
    return state


def history_size() -> int:
    return len(ObjectStateRegistry.get_branch_history())


def final_history(state: ObjectState, expected_value: str, expected_size: int) -> dict:
    history = ObjectStateRegistry.get_branch_history()
    assert state.to_object().description == expected_value
    assert len(history) == expected_size
    assert ObjectStateRegistry.current_atomic_block() is None
    if expected_size > 1:
        assert history[-1].all_states["qualification"].parameters["description"] == expected_value
        assert history[-1].triggering_scope == "qualification"
    return {"snapshots": len(history), "description": expected_value}


def qualify_nested(outer, inner) -> dict:
    state = prepare_state()
    with outer("outer"):
        state.update_parameter("description", "outer")
        with inner("inner"):
            state.update_parameter("description", "nested")
        assert history_size() == 1
    result = final_history(state, "nested", 2)
    assert ObjectStateRegistry.get_branch_history()[-1].label == "outer [qualification]"
    return result


async def qualify_inherited(outer, inner, child_finishes_first: bool) -> dict:
    state = prepare_state()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def child():
        with inner("child"):
            state.update_parameter("description", "child entered")
            entered.set()
            await release.wait()
            state.update_parameter("description", "child left")
            assert history_size() == 1
        assert (ObjectStateRegistry.current_atomic_block() is None) == (not child_finishes_first)

    with outer("parent"):
        state.update_parameter("description", "parent")
        task = asyncio.create_task(child())
        await entered.wait()
        if child_finishes_first:
            release.set()
            await task
            assert history_size() == 1
    assert ObjectStateRegistry.current_atomic_block() is None
    if not child_finishes_first:
        assert history_size() == 1
        release.set()
        await task
    result = final_history(state, "child left", 2)
    assert ObjectStateRegistry.get_branch_history()[-1].label == "parent [qualification]"
    return result


def qualify_exception(factory, expected_size: int) -> dict:
    state = prepare_state()
    try:
        with factory("failing body"):
            state.update_parameter("description", "changed before error")
            raise RuntimeError("qualification body failure")
    except RuntimeError as error:
        assert str(error) == "qualification body failure"
    else:
        raise AssertionError("Atomic body error did not propagate")
    return final_history(state, "changed before error", expected_size)


def qualify_clear(outer, inner) -> dict:
    prepare_state()
    with outer("outer clear"):
        with inner("inner clear"):
            ObjectStateRegistry.clear()
        assert ObjectStateRegistry.current_atomic_block() is None
    assert ObjectStateRegistry.current_atomic_block() is None
    assert history_size() == 0
    return {"snapshots": 0}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    modes = (
        ("atomic", ObjectStateRegistry.atomic),
        ("atomic_success", ObjectStateRegistry.atomic_success),
    )
    cases = []
    for outer_name, outer in modes:
        for inner_name, inner in modes:
            cases.append({
                "case": "nested", "outer": outer_name, "inner": inner_name,
                **qualify_nested(outer, inner),
            })
            for child_finishes_first in (True, False):
                cases.append({
                    "case": "inherited task", "outer": outer_name, "inner": inner_name,
                    "child_finishes_first": child_finishes_first,
                    **asyncio.run(qualify_inherited(outer, inner, child_finishes_first)),
                })
            cases.append({
                "case": "clear during nested block", "outer": outer_name, "inner": inner_name,
                **qualify_clear(outer, inner),
            })
        cases.append({
            "case": "body failure", "outer": outer_name,
            **qualify_exception(outer, 2 if outer_name == "atomic" else 1),
        })
    report = {"source": objectstate.__file__, "case_count": len(cases), "cases": cases}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
