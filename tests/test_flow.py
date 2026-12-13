"""The dataflow framework (``deity_informant.flow``): lattice laws, graphs, the solver forward
and backward, edge refinement, call summaries, widening and the memory oracles."""

import itertools
import random
from types import SimpleNamespace

import numpy as np
import pytest

from deity_informant.flow import (
    BYTES,
    Bits,
    ByteSet,
    CodeOnly,
    Flat,
    Graph,
    Interval,
    Links,
    Map,
    MustSet,
    NOTHING,
    Product,
    Stack,
    Summaries,
    Tags,
    UnionFind,
    Why,
    check,
    solve,
)
from deity_informant.flow.memory import held_values, operand_values
from deity_informant import ranges

RNG = random.Random(7)


def _bytesets(n):
    return [0, ByteSet.top] + [RNG.getrandbits(256) & RNG.getrandbits(256) for _ in range(n)]


SAMPLES = {
    "bits": (Bits(), [0, -1, 1, 6, 12, 0b1011]),
    "bytes": (BYTES, _bytesets(4)),
    "interval": (Interval(), [None, (0, 255), (3, 9), (5, 20), (40, 40)]),
    "must": (MustSet(), [None, frozenset(), frozenset({1}), frozenset({1, 2}), frozenset({2, 3})]),
    "tags": (Tags(), [{}, {"a": 1}, {"b": 2}, {"a": 3, "c": 4}]),
    "flat": (Flat(), [NOTHING, None, 1, 2, (1, 2)]),
    "why": (Why(BYTES), [(0, frozenset()), (3, frozenset({"x"})), (12, frozenset({"y"}))]),
    "map": (
        Map(Why(BYTES)),
        [{}, {1: (3, frozenset({"x"}))}, {1: (5, frozenset()), 2: (1, frozenset())}],
    ),
    "closed": (Map(Bits(), "bottom"), [{}, {1: 3}, {1: 4, 2: 1}]),
    "stack": (Stack(Bits(), 3), [NOTHING, None, (), (1,), (2,), (1, 4)]),
    "product": (Product(Bits(), MustSet()), [(0, None), (1, frozenset({1})), (2, frozenset())]),
    "links": (
        Links(),
        [
            None,
            Links.top,
            Links.root(Links.top, "A", "r", 0b110),
            Links.root(Links.root(Links.top, "A", "r", 0b110), "Y", "q", 0b11),
            ({"r": 0b10}, {"A": ("r", {1: 0b10, 2: 0b100}), "Y": ("r", {3: 0b10})}),
        ],
    ),
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_each_lattice_joins_as_a_semilattice(name):
    """Join is idempotent, commutative and associative up to the order, an upper bound
    of both sides, bottom its unit; meet is a lower bound; widen bounds the join."""
    lat, xs = SAMPLES[name]
    assert lat.join(lat.bottom, xs[1]) == xs[1] or lat.leq(xs[1], lat.join(lat.bottom, xs[1]))
    for a, b, c in itertools.product(xs, repeat=3):
        ab = lat.join(a, b)
        assert lat.leq(a, ab) and lat.leq(b, ab)
        assert lat.leq(ab, lat.join(b, a)) and lat.leq(lat.join(b, a), ab)
        assert lat.leq(lat.join(ab, c), lat.join(a, lat.join(b, c)))
        assert lat.leq(lat.join(a, lat.join(b, c)), lat.join(ab, c))
        assert lat.leq(lat.join(a, a), a)
        m = lat.meet(a, b)
        assert lat.leq(m, a) and lat.leq(m, b)
        w = lat.widen(a, b)
        assert w is lat.top or lat.leq(ab, w) or lat.leq(lat.join(a, b), w)


def test_links_narrow_every_slot_of_a_root():
    """Slots linked to one root hold one root value's entries together: narrowing one keeps
    the root to the values it allows and every other slot to their entries, nothing where none
    is left; a new root of the same name unlinks the slots of the old one."""
    a = Links.root(Links.top, "A", "r", 0b1110)
    a = Links.link(a, "Y", ("r", Links.mapped(a[1]["A"][1], lambda v: 1 << (v * 10))))
    assert Links.values(a, "Y") == 1 << 10 | 1 << 20 | 1 << 30
    b, changed = Links.narrow(a, "Y", 1 << 20 | 1 << 30)
    assert Links.values(b, "A") == 0b1100 and changed == {"A": 0b1100, "Y": 1 << 20 | 1 << 30}
    assert Links.narrow(a, "Y", 1 << 5) is None
    assert Links.narrow(a, "X", 0) == (a, {}) and Links.values(a, "X") is None
    c = Links.root(a, "X", "r", 0b1)
    assert set(c[1]) == {"X"} and Links.values(c, "X") == 0b1
    assert Links.drop(a, lambda k: k == "A")[1].keys() == {"A"}
    assert Links.link(a, "Q", None) is a


def test_a_byteset_maps_its_bytes():
    """``image``, ``pairs``, ``roll``, ``below``, ``stride`` and ``high`` agree with the
    bytes they are of."""
    s = ByteSet.of(np.isin(np.arange(256), [1, 7, 13, 250]))
    assert ByteSet.values(s) == (1, 7, 13, 250) and ByteSet.high(s) == 250
    assert ByteSet.values(ByteSet.image(s, np.arange(256) * 2)) == (2, 14, 26, 244)
    assert ByteSet.values(ByteSet.roll(s, 10)) == (4, 11, 17, 23)
    assert ByteSet.values(ByteSet.roll(s, -2)) == (5, 11, 248, 255)
    got = ByteSet.pairs(ByteSet.one(3), ByteSet.one(5) | ByteSet.one(6), np.bitwise_or)
    assert ByteSet.values(got) == (7,)
    assert ByteSet.values(ByteSet.below(3)) == (0, 1, 2, 3) and ByteSet.high(0) == -1
    assert ByteSet.stride(ByteSet.of(np.arange(256) % 7 == 0)) == 7
    assert np.array_equal(ByteSet.mask(s), np.isin(np.arange(256), [1, 7, 13, 250]))
    assert Bits.members(0b10110) == [1, 2, 4]


def test_a_stack_pushes_and_pops_within_its_depth():
    """A push past the depth or onto an unknown stack is unknown; a pop of more than it
    holds is unknown."""
    st = Stack(Bits(), 2)
    assert st.push(st.push((), 1), 2) == (1, 2) and st.push((1, 2), 3) is None
    assert Stack.pop((1, 2), 2) == () and Stack.pop((1,), 2) is None
    assert st.join((1,), (2,)) == (3,) and st.join((1,), ()) is None


#: A loop: 0 -> 1 -> 2 -> 1, 2 -> 3; node 4 unreachable.
LOOP = Graph(range(5), {0: [1], 1: [2], 2: [1, 3], 3: []}, [0], {n: () for n in range(5)})


def _gen(n, s):
    return [(None, s | 1 << n)]


@pytest.mark.parametrize("order", ["rpo", "fifo", "lifo"])
def test_a_forward_solve_reaches_the_least_fixpoint_in_any_order(order):
    """Each node sees the nodes on some path to it, in every order the solver takes."""
    res = solve(LOOP, Bits(), _gen, {0: 0}, order=order)
    assert {n: res.IN[n] for n in range(4)} == {0: 0, 1: 0b111, 2: 0b111, 3: 0b111}
    assert res.IN.get(4, 0) == 0
    assert sum(res.stats.values()) >= 4


def test_the_rpo_order_steps_each_node_of_a_loop_at_most_twice():
    """In reverse postorder the loop's nodes settle on their second visit."""
    assert LOOP.rpo == [0, 1, 2, 3, 4] and LOOP.heads == {1}
    res = solve(LOOP, Bits(), _gen, {0: 0})
    assert max(res.stats.values()) <= 2


def test_a_backward_solve_runs_over_the_reversed_edges():
    """Backward, each node sees the nodes it leads to (liveness-like)."""
    res = solve(LOOP, Bits(), _gen, {3: 0}, "backward")
    assert res.IN[3] == 0 and res.IN[2] == res.IN[0] == 0b1110 and res.IN[1] == 0b1110
    assert 4 not in res.IN


def test_a_refined_edge_no_state_takes_leaves_its_target_unreached():
    """An edge the refinement makes infeasible carries nothing: its only target stays
    unreached though a predecessor is reached, so no orphan state starts it, while a node
    no reached node leads to starts from the orphan state."""

    def edge(n, _, q, out, __):
        return None if (n, q) == (2, 3) else out

    res = solve(LOOP, Bits(), _gen, {0: 0}, refine=edge, orphans=1 << 9)
    assert 3 not in res.IN and res.IN[4] == 1 << 9
    assert res.edge(1, 2) == 0b111 and res.edge(2, 3) is None


#: main: 0 calls f (10) returning to 1, 1 calls f again returning to 2; f: 10 -> 11 (return).
CALLS = Graph(
    [0, 1, 2, 10, 11],
    {0: [], 1: [], 2: [], 10: [11], 11: []},
    [0],
    {n: ("x",) for n in (0, 1, 2, 10, 11)},
    {0: ([10], 1), 1: ([10], 2)},
    {11: {10}},
)


def test_calls_return_their_callee_summary_and_requeue_only_on_a_change():
    """A call starts its callee and returns the callee's exit joined with what the caller
    keeps; the callee runs again only when a call brings it something new."""

    def transfer(n, s):
        return [("return" if n == 11 else None, s | 1 << n)]

    calls = Summaries(enter=lambda s: s, leave=lambda s, e, f: s | e | 1 << 20, unknown=None)
    res = solve(CALLS, Bits(), transfer, {0: 0}, calls=calls)
    assert res.exit[10] & (1 << 10 | 1 << 11) == 1 << 10 | 1 << 11
    assert res.IN[2] & 1 << 20 and res.IN[2] & 1 << 11 and not res.IN[2] & 1 << 1
    assert res.stats[10] <= 2


def test_a_call_of_no_modelled_callee_returns_the_unknown_state():
    """A call whose callee is no node returns what ``unknown`` gives."""
    g = Graph([0, 1], {0: [], 1: []}, [0], {0: (), 1: ()}, {0: ([99], 1)})
    calls = Summaries(enter=lambda s: s, leave=None, unknown=lambda s: s | 1 << 5)
    assert solve(g, Bits(), _gen, {0: 0}, calls=calls).IN[1] == 1 << 5


def test_widening_at_a_loop_head_stops_a_counting_loop():
    """A counter stepped round a loop reaches its limit at once under widening; without
    widening the exact fixpoint takes a step per value."""
    lat = Interval(0, 255)

    def step(n, s):
        return [(None, s if n != 2 else (min(s[0] + 1, 255), min(s[1] + 1, 255)))]

    exact = solve(LOOP, lat, step, {0: (0, 0)})
    wide = solve(LOOP, lat, step, {0: (0, 0)}, widen=True)
    assert exact.IN[3] == wide.IN[3] == (1, 255) and exact.IN[1] == wide.IN[1] == (0, 255)
    assert sum(wide.stats.values()) < sum(exact.stats.values())


def test_a_graph_has_straight_runs_and_reverses():
    """``block`` walks a straight run both ways, a cycle once round; ``reversed`` swaps the
    edges; a call node leads to its successors, callees and return node."""
    g = Graph(range(6), {0: [1], 1: [2], 2: [3, 4], 3: [], 4: [5], 5: [4]}, [0])
    assert g.block(1) == [0, 1, 2] and g.block(5) == [4, 5]
    assert g.blocks == {0: [0, 1, 2], 3: [3], 4: [4, 5]}
    assert g.reversed().succ[2] == {1} and g.reversed().succ[4] == {2, 5}
    assert CALLS.out(0) == [10, 1] and CALLS.pred[1] == [0]


def test_a_lift_graph_models_calls_returns_and_unknown_opcodes():
    """``of_lift`` decodes each start, a ``JSR`` a call returning past it, an ``RTS`` its
    callees' return, a byte of no known opcode an unknown form."""
    img = bytearray(0x10000)
    img[0x1000:0x1006] = bytes([0x20, 0x10, 0x10, 0xEA, 0x00, 0x00])
    img[0x1010:0x1012] = bytes([0xE8, 0x60])
    starts = [0x1000, 0x1003, 0x1004, 0x1010, 0x1011]
    constant = set(range(0x10000)) - {0x1004}
    g, consts = Graph.of_lift(
        img, starts, constant, {}, {}, [{"pc": 0x1010, "maydef": [1]}], [0x1000]
    )
    assert g.calls == {0x1000: ([0x1010], 0x1003)} and g.rets == {0x1011: {0x1010}}
    assert g.forms[0x1004] == [("?", "impl", None)] and g.maydef == {0x1010: {1}}
    assert consts[0x1001] == 0x10 and 0x1004 not in consts


def test_an_ir_graph_follows_branches_tables_and_ends():
    """``of_ir`` falls through but after a branch, return, indirect branch (to its table)
    or trap."""
    fn = {
        "blocks": [
            {"ops": [("CBRANCH", None, None, 2)]},
            {"ops": [("BRANCHIND", None, None, 0)]},
            {"ops": [("RETURN",)]},
            {"ops": [("CALLOTHER", None, None, "trap")]},
            {"ops": [("CALLOTHER", None, None, "codechk")]},
        ],
        "tables": [[(0, 3), (1, 7)]],
    }
    g = Graph.of_ir(fn)
    assert g.succ == {0: [2, 1], 1: [3], 2: [], 3: [], 4: []} and g.entries == [0]


def test_union_find_keeps_offsets():
    """A union places one region at an offset of another, refusing a contradiction."""
    uf = UnionFind()
    assert uf.union(1, 2, 3) and uf.union(2, 4, 1) and not uf.union(1, 4, 0)
    assert uf.find(4) == (1, 4) and uf.groups([1, 2, 4]) == {1: {1: 0, 2: 3, 4: 4}}


def test_check_reports_runs_outside_a_range():
    """``check`` lists each site a run indexes outside the range the code gives it."""
    got = {5: ranges.Range((0, 1), ()), 9: ranges.Range((), ())}
    assert check(got, {(5, False): {0, 2}, (9, True): set(), (7, False): {3}}) == [
        ((5, False), [2])
    ]


def test_the_memory_oracles_hold_the_code_and_the_runs_values():
    """The code-only oracle follows no stack or volatile byte; the facts' gives a stored byte
    its cells' values, any other its start image's, an indexed load a row per index."""
    assert not CodeOnly({}, [(0xD400, 0xD420)]).held(0xD401) and not CodeOnly().held(0x1FF)
    img = bytearray(0x10000)
    img[0x2000:0x2004] = bytes([4, 5, 6, 7])
    img[0x1000:0x1003] = bytes([0xBD, 0x00, 0x20])
    P = SimpleNamespace(
        volatile=[(0xD400, 0xD420)],
        stored={0x2003},
        f=SimpleNamespace(cells={0x2003: {9}}, fetches={}, states=[{}], state_slots=None),
        mem=bytes(img),
        memories=[bytes(img)],
        insn={0x1000: [{"mn": "LDA", "mode": "absx"}]},
    )
    P.f.states = [{(0x1000, False): frozenset({0x2000, 0x2003})}]
    assert held_values(P, 0x2003, img) == 1 << 9 and held_values(P, 0xD401, img) is None
    values, rows = operand_values(P)
    assert ByteSet.values(values[0x1000]) == (4, 9)
    assert rows[0x1000][0] == 1 << 4 and rows[0x1000][3] == 1 << 9
    assert rows[0x1000][1] == ByteSet.top
