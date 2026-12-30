"""Shared semantic value comparison contracts."""

from dataclasses import dataclass, field

from objectstate import ObjectState, semantic_values_equal, set_base_config_type


class AmbiguousEquality:
    """Value whose comparison result cannot be reduced to one truth value."""

    def __eq__(self, other: object):
        del other
        return self

    def __bool__(self) -> bool:
        raise ValueError("ambiguous")


@dataclass(frozen=True, slots=True, eq=False)
class EqFalsePhysicsModel:
    cutoff: float = 4.5
    weight: float = 0.45


@dataclass(frozen=True)
class OuterWorkflowConfig:
    name: str = "3k99"
    physics: EqFalsePhysicsModel = EqFalsePhysicsModel()
    chain: tuple[EqFalsePhysicsModel, ...] = ()
    scratch_note: str = field(default="a", compare=False)


@dataclass
class CustomEqDataclass:
    token: str

    def __eq__(self, other: object) -> bool:
        return isinstance(other, CustomEqDataclass) and self.token.casefold() == other.token.casefold()


def test_semantic_values_equal_compares_nested_unhashable_declarations() -> None:
    assert semantic_values_equal(
        {"channel": ["A", {"threshold": 2}]},
        {"channel": ["A", {"threshold": 2}]},
    )
    assert not semantic_values_equal(
        {"channel": ["A", {"threshold": 2}]},
        {"channel": ["A", {"threshold": 3}]},
    )


def test_semantic_values_equal_treats_ambiguous_equality_as_changed() -> None:
    assert not semantic_values_equal(AmbiguousEquality(), AmbiguousEquality())


def test_semantic_values_equal_handles_eq_false_and_compare_false_dataclasses() -> None:
    m1 = EqFalsePhysicsModel(cutoff=4.5, weight=0.45)
    m2 = EqFalsePhysicsModel(cutoff=4.5, weight=0.45)
    assert m1 != m2  # Python identity == is False
    assert semantic_values_equal(m1, m2)
    assert not semantic_values_equal(m1, EqFalsePhysicsModel(cutoff=5.0, weight=0.45))

    o1 = OuterWorkflowConfig(
        physics=EqFalsePhysicsModel(4.5, 0.45),
        chain=(EqFalsePhysicsModel(2.0, 1.0),),
        scratch_note="first",
    )
    o2 = OuterWorkflowConfig(
        physics=EqFalsePhysicsModel(4.5, 0.45),
        chain=(EqFalsePhysicsModel(2.0, 1.0),),
        scratch_note="second",
    )
    assert semantic_values_equal(o1, o2)
    assert semantic_values_equal(CustomEqDataclass("AbC"), CustomEqDataclass("abc"))


def test_objectstate_dirty_and_early_exit_with_eq_false_nested_dataclasses() -> None:
    set_base_config_type(OuterWorkflowConfig)
    state = ObjectState(OuterWorkflowConfig())
    assert state.dirty_fields == set()
    assert state.signature_diff_fields == set()

    # Updating with a distinct eq=False instance carrying identical field values is a no-op
    changed = state.update_parameter("physics", EqFalsePhysicsModel(cutoff=4.5, weight=0.45))
    assert changed == set()
    assert state.dirty_fields == set()
    assert state.signature_diff_fields == set()
    assert not state.is_raw_dirty

    # Real nested edit marks dirty, and restoring fresh equivalent instance clears dirty
    changed2 = state.update_parameter("physics", EqFalsePhysicsModel(cutoff=6.0, weight=0.45))
    assert "physics.cutoff" in changed2
    assert "physics.cutoff" in state.dirty_fields

    state.update_parameter("physics", EqFalsePhysicsModel(cutoff=4.5, weight=0.45))
    assert state.dirty_fields == set()
    assert state.signature_diff_fields == set()
    assert not state.is_raw_dirty
