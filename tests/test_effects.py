"""Memory independence over disjoint cells."""

from types import SimpleNamespace

from deity_informant.cgen import mlir, recompute
from deity_informant.effects import Effects


def test_dependencies():
    load = Effects(reads=frozenset({1, 2}))
    store = Effects(writes=frozenset({2, 3}))
    assert load.independent(load)
    assert load.conflicts(store) == store.conflicts(load) == {2}
    assert store.conflicts(store) == {2, 3}
    assert store.independent(Effects(reads=frozenset({1})))
    assert not load.independent(Effects(barrier=True))
    assert not store.independent(load)


def test_recompute_across_recursive_calls():
    def call(name):
        return mlir.Op("func.call", [], [], f"callee = @{name}", [])

    store = mlir.Op("memref.store", [], [], "", [])
    scalar = mlir.Op("memref.store", [], [], "", [])

    def function(*ops):
        return SimpleNamespace(
            walk=lambda: ops,
            promoted={id(scalar): ("s", 31)},
            dropped=set(),
            addr_iv=lambda x: (32, 38),
        )

    root = function()
    mod = SimpleNamespace(
        by_name={
            "a": function(call("b"), scalar),
            "b": function(call("a"), store),
            "c": function(call("unknown")),
        },
        compact=False,
        pointer_flow=True,
        write_spans=None,
    )
    check = recompute.Recompute(SimpleNamespace(f=root, mod=mod, owned_blocks=list))
    for name in ("a", "b"):
        assert check.writes(call(name), ("s", 31))
        assert check.writes(call(name), 38)
        assert not check.writes(call(name), 39)
        assert not check.writes(call(name), 30)
    assert check.writes(call("c"), 0xFFFF)
    assert check.writes(call("unknown"), 0)
