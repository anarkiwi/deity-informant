"""The conditions a call of play takes each of its ways under, by the state it found.

A condition is a BDD over the bits of places: the bytes a call found, each eight variables, the
highest first. A test of bytes is read by its value for each of the 256 a byte may be, so
whatever a call computes of one byte before it tests it, the condition is of the byte it found.
What no place names is a place of its own, one the condition is quantified over where it is
written (:meth:`Paths.spelled`).
"""

from __future__ import annotations

from functools import lru_cache, reduce
from itertools import accumulate, product
from math import prod

import networkx as nx
import numpy as np
from dd import cudd

from .arithmetic import CASTS

#: Ways a value is known in; one of more is known as itself alone.
WAYS = 8
#: Nodes a condition is read on in; one of more is known as itself alone.
NODES = 256
#: Alternatives a condition is written in; one of more is written with less of it named.
MOST = 16

#: Where a call ends, past every block.
END = ""
#: The index of the element a move is of, in the places its condition reads.
OWN = "own"
#: What is unknown of a condition kept shorter, and of a loop inside: the turn that comes last.
SHORT, TURN = "short", "turn"

_COMPARE = dict(
    enumerate(
        (
            np.equal,
            np.not_equal,
            np.less,
            np.less_equal,
            np.greater,
            np.greater_equal,
            np.less,
            np.less_equal,
            np.greater,
            np.greater_equal,
        )
    )
)
_SIGNED = range(2, 6)
_BINARY = {
    "arith.addi": np.add,
    "arith.subi": np.subtract,
    "arith.muli": np.multiply,
    "arith.andi": np.bitwise_and,
    "arith.ori": np.bitwise_or,
    "arith.xori": np.bitwise_xor,
    "arith.shli": np.left_shift,
    "arith.shrui": np.right_shift,
}


#: The casts, and what passes its operand on.
_UNARY = {*CASTS, "arith.extsi", "llvm.freeze"}


class Paths:
    """The conditions of the ways through the body of a :class:`playloop._Loop`, and what each
    value is in them: ``{(place, values): condition}``, the ``values`` it has for each of the
    byte or word the call found at ``place``, or one where that is None. Blocks and values are
    read once each, in the order a call takes them. ``name`` gives a place as it is written, None
    one that has no name."""

    def __init__(self, loop, name):
        self.loop, self.blocks, self.name = loop, {b.name: b for b in loop.blocks}, name
        loop.paths = self
        self.bdd = cudd.BDD()
        self.bdd.configure(reordering=False)
        self.always, self.never = self.bdd.true, self.bdd.false
        #: The variables of each place, the highest bit's first, and the place of each.
        self.vars, self.place, self.tables, self.said = {}, {}, {}, {}
        self.split, self.taken, self.since, self.turns = {}, {}, {}, set()
        graph, first = flow(loop.blocks)
        order = list(nx.dfs_postorder_nodes(graph, first))[::-1]
        self.rank = rank = {name: i for i, name in enumerate(order)}
        ends = [(b, END) for b in order if first in graph.succ[b] or not graph.succ[b]]
        graph.remove_edges_from([(b, first) for b, _ in ends])
        self.after = _after(graph, rank)
        graph.add_edges_from(ends)
        #: The blocks a call that comes to its end takes.
        self.graph = graph.subgraph({first} | nx.descendants(graph, first)).copy()
        self.graph = self.graph.subgraph(nx.ancestors(self.graph, END) | {END}).copy()
        order = [b for b in order if b in self.graph]
        #: The last block every way to each takes.
        self.over = nx.immediate_dominators(self.graph, first) | {first: None}
        under = nx.immediate_dominators(self.graph.reverse(copy=False), END)
        self.memo, self.known, self.truth = {first: self.always}, {}, {}
        moved = {a for at in loop.cells.values() for a in at} | loop.stores.keys()
        #: The state bytes a call leaves as it found them.
        self.kept = {a for v in loop.defs for a in loop.start(v)} - moved
        #: The first blocks of the loops inside.
        self.heads = {
            s
            for b in loop.blocks
            for s, *_ in b.ops[-1].edges()
            if s != first and self._turns(b.ops[-1], s)
        }
        for block in order:
            if block != first:
                self.memo[block] = self._reached(block, under)
            self._read(self.blocks[block])

    def close(self):
        """Release every BDD so the manager can go."""
        self.place.clear()
        all_held = self.vars, self.tables, self.said, self.split, self.taken, self.since
        for held in (*all_held, self.memo, self.known, self.truth):
            held.clear()
        self.loop = self.bdd = self.always = self.never = None

    def either(self, conditions):
        """The condition that any of ``conditions`` holds."""
        return reduce(cudd.Function.__or__, conditions, self.never)

    def both(self, conditions):
        """The condition that all ``conditions`` hold."""
        return reduce(cudd.Function.__and__, conditions, self.always)

    def add(self, held, key, when):
        """Add to the conditions ``held`` that ``key`` is so under ``when`` too."""
        held[key] = held[key] | when if key in held else when

    def bits(self, place, width=8):
        """The variables of ``place``, declared at the next levels on first use."""
        if place not in self.vars:
            names = [f"x{len(self.place) + i}" for i in range(width)]
            self.bdd.declare(*names)
            self.place |= dict.fromkeys(names, place)
            self.vars[place] = [self.bdd.var(n) for n in names]
        return self.vars[place]

    def unknown(self, what):
        """The condition of ``what`` nothing more is known of."""
        return self.bits(("?", what), 1)[0]

    def _reached(self, block, under):
        """The condition a call that comes to the last block every way to ``block`` takes comes
        to ``block`` under: always where every way on from there takes it."""
        at = under[self.over[block]]
        while at not in (block, END):
            at = under[at]
        if at == block:
            return self.always
        ways = [self.blocks[p].ops[-1] for p in self.graph.pred[block]]
        when = self.either(
            self.edge(o, {block}, top=self.over[block]) for o in ways if not self._turns(o, block)
        )
        if any(self._turns(o, block) and not self._over(block, o) for o in ways):
            when |= self.unknown((TURN, block))
        return self.short(when, block)

    def _over(self, block, o):
        """Whether every way to terminator ``o`` takes ``block``."""
        at = self.loop.where[id(o)][0].name
        while at not in (block, None):
            at = self.over[at]
        return at == block

    def unnamed(self, when):
        """The variables of condition ``when`` of places with no name."""
        return {x for x in when.support if not self.name(self.place[x])}

    def lasting(self, when):
        """What condition ``when`` of one turn of a loop inside says of every other."""
        return self.bdd.exist(self.unnamed(when), when)

    def then(self, when, way):
        """The condition of a value there is under ``when`` where it is one there is under
        ``way``, of a turn before where that goes back to one."""
        return (when if self.turns.isdisjoint(way.support) else self.lasting(when)) & way

    def short(self, when, what):
        """Condition ``when`` of ``what``, or in :data:`NODES` less that is known of it."""
        if when.dag_size <= NODES:
            return when

        def fits(may, must):
            return (may, must) if may.dag_size + must.dag_size <= NODES else None

        may, must = self._fewer(when, fits)
        return must | may & self.unknown((SHORT, what))

    def reach(self, block, top=None):
        """The condition a call comes to ``block`` under, one that comes to the block named
        ``top`` before."""
        name = block.name
        if name not in self.memo:
            return self.unknown(name)
        above, todo = self.since.setdefault(top, {None: self.always, top: self.always}), []
        while name not in above:
            todo.append(name)
            name = self.over[name]
        out = above[name]
        for name in reversed(todo):
            above[name] = out = self.short(out & self.memo[name], (top, name))
        return out

    def before(self, o, p):
        """Whether operation ``o`` may run before ``p`` in one call."""
        (a, i), (b, j) = (self.loop.where[id(x)] for x in (o, p))
        later = self.after.get(a.name, 0) >> self.rank.get(b.name, 0) & 1
        return a is b and i < j or bool(later)

    def edge(self, o, to, case=..., top=None):
        """The condition a call takes terminator ``o`` to one of the blocks ``to`` under, or
        its way of ``case``, one that comes to block ``top`` before."""
        block = self.loop.where[id(o)][0]
        here = self.reach(block, top)
        succ = self.graph.succ.get(block.name, ()) if block.name in self.graph else ()
        live = [(s, k) for s, _, k in o.edges() if s in succ or s in to]
        took = {k for s, k in live if s in to and case in (..., k)}
        if len(live) == len(took):
            return here
        if o.name == "cf.cond_br":
            return here & self.true(o.args[0], True in took)
        ones = (1 << self.loop.width(o.args[0])) - 1
        cases = tuple(k & ones for _, _, k in o.edges() if k is not None)
        return here & self.test(o.args[0], cases, {k if k is None else k & ones for k in took})

    def ways(self, v):
        """``[(value, condition)]`` of what an edge or a condition chooses ``v`` from, in
        :meth:`playloop._Loop.picked`'s order, where the call comes to what does."""
        loop, d = self.loop, self.loop.defs.get(v)
        if v in loop.arg_src:
            home = loop.arg_block[v].name
            return [(o.args[i], self._way(o, home, case)) for o, i, case in loop.arg_src[v]]
        if d.name == "arith.select":
            return [(x, self.true(d.args[0], yes)) for x, yes in zip(d.args[1:], (True, False))]
        return [(a, self.always) for a in d.args]

    def _way(self, o, home, case):
        """The condition of the way of ``case`` of terminator ``o`` to block ``home``: of a loop
        inside, the turn that comes last is more than is known, and what has no name need not
        be on it what it was on the one before."""
        key = id(o), home, case
        if key not in self.taken:
            when = self.edge(o, {home}, case, self.over.get(home))
            if self._turns(o, home):
                turn = self.unknown((TURN, id(o), case))
                self.turns |= turn.support
                when = self.lasting(when) & turn
            elif home in self.heads:
                when &= ~self.unknown((TURN, home))
            self.taken[key] = when
        return self.taken[key]

    def _turns(self, o, home):
        """Whether terminator ``o`` goes back to block ``home``."""
        return self.rank.get(self.loop.where[id(o)][0].name, len(self.rank)) >= self.rank.get(
            home, 0
        )

    def true(self, v, yes=True):
        """The condition that truth value ``v`` is ``yes``."""
        if (k := self.loop.const_of(v)) is not None:
            return self.always if bool(k) == yes else self.never
        if v not in self.truth:
            bit = self.unknown(v)
            self.truth[v] = ~bit, bit
        return self.truth[v][yes]

    def test(self, v, cases, took):
        """The condition that ``v`` is one of ``took`` of ``cases``, None any other value."""
        if self.loop.types.get(v) == "i1":
            return self.either(
                self.true(v, bool(k)) for k in (0, 1) if (k if k in cases else None) in took
            )
        others = [k for k in cases if (k not in took) == (None in took)]
        return self.either(
            when & self._held(place, np.isin(np.frombuffer(x, np.uint16), others) ^ (None in took))
            for (place, x), when in self.of(v).items()
        )

    def _held(self, place, held):
        """The condition of the truth values ``held`` of the value of ``place``."""
        if place is None or held.all() or not held.any():
            return self.always if held.all() else self.never
        key = place, held.tobytes()
        if key not in self.tables:
            if place[0] == "word":
                low, high = (self.bits(("cell", a)) for a in place[1:])
                bits = [*high, *low]
            else:
                bits = self.bits(place, len(held).bit_length() - 1)
            nodes, at = [self.never, self.always], held.astype(np.int64)
            for bit in reversed(bits):
                pairs, at = np.unique(at[::2] * len(nodes) + at[1::2], return_inverse=True)
                pairs = (divmod(int(k), len(nodes)) for k in pairs)
                nodes = [self.bdd.ite(bit, nodes[y], nodes[x]) for x, y in pairs]
            self.tables[key] = nodes[0]
        return self.tables[key]

    def of(self, v):
        """What value ``v`` is: ``{(place, values): condition}``."""
        if (k := self.loop.const_of(v)) is not None:
            return {_value(None, k & (1 << min(self.loop.width(v), 16)) - 1): self.always}
        if v in self.known:
            return self.known[v]
        if (at := self.loop.start(v)) and self.kept.issuperset(at):
            return {_state(at): self.always}
        return {(("?", v), _every(min(self.loop.width(v), 16))): self.always}

    def _read(self, block):
        """Learn what the arguments and results of ``block`` are."""
        loop = self.loop
        for a, t in block.args:
            if a in loop.cells:
                at = loop.cells[a]
                self.known[a] = {_state(at): self.always}
            elif a in loop.arg_src and t in ("i1", "i8", "i16"):
                if not any(self._turns(o, block.name) for o, *_ in loop.arg_src[a]):
                    self._chosen(a, self.ways(a))
        for o in block.ops:
            if o.res and loop.types[o.res[0]] in ("i1", "i8", "i16"):
                self._result(o, o.res[0])

    def _chosen(self, v, ways):
        """Learn that ``v`` is one of the values of ``ways``, ``[(value, condition)]``."""
        if self.loop.types[v] == "i1":
            self._judge(v, (self.either(c & self.true(x, yes) for x, c in ways) for yes in (0, 1)))
            return
        self._keep(v, ((k, c & when) for x, c in ways for k, when in self.of(x).items()))

    def _keep(self, v, found):
        """Know ``v`` as ``found``, ``[((place, values), condition)]``, where that is few."""
        out = {}
        for key, when in found:
            if when != self.never:
                self.add(out, key, when)
            if len(out) > WAYS or out.get(key, when).dag_size > NODES:
                return
        self.known[v] = out

    def _judge(self, v, ways):
        """Learn the conditions ``ways`` that truth value ``v`` is false and true."""
        no, yes = ways
        if max(no.dag_size, yes.dag_size) <= NODES:
            self.truth[v] = no, yes

    def _result(self, o, v):
        """Learn what the result ``v`` of operation ``o`` is."""
        loop = self.loop
        flag = loop.types[v] == "i1"
        if o.name == "arith.select":
            self._chosen(v, self.ways(v))
        elif o.name in ("llvm.load", "llvm.call"):
            if places := loop.places(o):
                self._keep(v, (((p, _every(8)), c) for p, c in places))
        elif o.name == "arith.cmpi":
            self._judge(v, self._compared(o))
        elif flag and o.name in ("arith.andi", "arith.ori"):
            no, yes = zip(*((self.true(a, False), self.true(a)) for a in o.args))
            some = o.name == "arith.ori"
            ways = self.both, self.either
            self._judge(v, (ways[not some](no), ways[some](yes)))
        elif flag and o.name == "arith.xori" and loop.const_of(o.args[1]):
            self.truth[v] = self.true(o.args[0]), self.true(o.args[0], False)
        elif flag and o.name == CASTS[0]:
            self._judge(v, self._tested(o, lambda x: x & 1 == 1))
        elif o.name in ("arith.extui", "arith.extsi") and loop.types[o.args[0]] == "i1":
            one = 1 if o.name == "arith.extui" else (1 << loop.width(v)) - 1
            ways = ((one, self.true(o.args[0])), (0, self.true(o.args[0], False)))
            self._keep(v, ((_value(None, k), c) for k, c in ways))
        elif not flag and (o.name in _BINARY or o.name in _UNARY):
            self._made(o, v)

    def _pairs(self, o):
        """``(place, operands' values, condition)`` of each way the operands of ``o`` are, the
        place that of one nothing names where they are of two."""
        known = [self.of(a) for a in o.args]
        wide = any(self.loop.width(a) > 16 for a in o.args)
        for ways in product(*(k.items() for k in known)):
            when = self.both(c for _, c in ways)
            places = {p for (p, _), _ in ways} - {None}
            if when == self.never:
                continue
            if len(places) > 1 or wide:
                yield ("?", (id(o), tuple(p for (p, _), _ in ways))), None, when
            else:
                yield next(iter(places), None), [
                    np.frombuffer(x, np.uint16).astype(np.int64) for (_, x), _ in ways
                ], when

    def _made(self, o, v):
        """Learn what sum, mask, shift or cast ``v`` is."""
        ones, found = (1 << self.loop.width(v)) - 1, []
        for place, args, when in self._pairs(o):
            if args is None:
                found.append(((place, _every(self.loop.width(v))), when))
                continue
            if o.name == "arith.extsi":
                args = [_signed(args[0], self.loop.width(o.args[0]))]
            out = _BINARY[o.name](*args) if o.name in _BINARY else args[0]
            found.append((_value(place, out & ones), when))
        self._keep(v, found)

    def _compared(self, o):
        """The conditions that comparison ``o`` is false and true."""
        loop, p = self.loop, o.int_prop("predicate")
        made = loop.defining(o.args[0], "arith.ori")
        if made and p < 2 and loop.const_of(o.args[1]) == 0:
            some = self.either(self.test(a, (0,), {None}) for a in made.args)
            none = self.both(self.test(a, (0,), {0}) for a in made.args)
            return (some, none) if p == 0 else (none, some)
        bits = loop.width(o.args[0])

        def holds(x, y):
            if p in _SIGNED:
                x, y = _signed(x, bits), _signed(y, bits)
            return _COMPARE[p](x, y)

        return self._tested(o, holds)

    def _tested(self, o, holds):
        """The conditions that ``holds``, of its operands' values, is false and true of ``o``."""
        out = ([], [])
        for place, args, when in self._pairs(o):
            if args is None:
                bit = self.bits(place, 1)[0]
                ways = ~bit, bit
            else:
                held = np.asarray(holds(*args))
                ways = (self._held(place, ~held), self._held(place, held))
            for side, way in zip(out, ways):
                side.append(when & way)
        return tuple(map(self.either, out))

    def own(self, when, index):
        """Condition ``when`` with the elements it reads at ``index`` known as the move's own."""
        names = {}
        for name in when.support:
            place = self.place[name]
            if place[0] == "element" and place[2] == index:
                mine = (*place[:2], OWN, None)
            elif place[0] == "stream" and place[3] == index:
                mine = (*place[:2], OWN, OWN)
            else:
                continue
            at = [x.var for x in self.bits(place)].index(name)
            names[name] = self.bits(mine)[at].var
        return self.bdd.let(names, when) if names else when

    def values(self, f, bits):
        """``{function: mask}``: what ``f`` is where its highest variables, ``bits``, are the
        values of ``mask``."""
        if not bits:
            return {f: 1}
        if (key := (f, bits[0].var)) in self.split:
            return self.split[key]
        half = 1 << len(bits) - 1
        if f.var != bits[0].var:
            out = {g: m << half | m for g, m in self.values(f, bits[1:]).items()}
            self.split[key] = out
            return out
        self.split[key] = out = {}
        for up, g in enumerate((f.low, f.high)):
            for x, m in self.values(~g if f.negated else g, bits[1:]).items():
                out[x] = out.get(x, 0) | m << half * up
        return out

    def cube(self, f):
        """``{place: mask}`` of values ``f`` holds for all of."""
        out = {}
        while f != self.always:
            place = self.place[f.var]
            ways = self.values(f, self.vars[place])
            f = next(g for g in ways if g != self.never)
            out[place] = ways[f]
        return out

    def cover(self, low, high):
        """``[{place: mask}]``, one of which holds where ``low`` does and none where ``high``
        does not, each of as few places as may be; None where that takes more than
        :data:`MOST` alternatives."""
        out, many = [], 0
        while low != self.never:
            cube = self.cube(low)
            held = [self._held(p, _truths(m)) for p, m in cube.items()]
            rest = [*accumulate(held[::-1], cudd.Function.__and__, initial=self.always)]
            wide = self.always
            for place, own, after in zip(list(cube), held, rest[-2::-1]):
                others = wide & after
                if others <= high:
                    del cube[place]
                    continue
                for mask in simpler(cube[place]):
                    if others & (more := self._held(place, _truths(mask))) <= high:
                        cube[place], own = mask, more
                        break
                wide &= own
            many += prod(len(terms(m)) for m in cube.values())
            if many > MOST:
                return None
            out.append(cube)
            low &= ~wide
        return out

    def _parts(self, when, unnamed):
        """The conditions ``when`` may and must hold under, whatever ``unnamed`` are."""
        return self.bdd.exist(unnamed, when), self.bdd.forall(unnamed, when)

    def spelled(self, when):
        """Condition ``when`` as a list of alternatives, each a list of ``[place, comparison,
        constant]``, None for what is not named: in :data:`MOST`, by as many of the places with
        a name as they are of, those whose loss leaves least of it lost first."""
        if when not in self.said:
            self.said[when] = self._fewer(when, self._spelled)
        return self.said[when]

    def _fewer(self, when, fits):
        """What ``fits`` makes of the conditions ``when`` may and must hold under, by as many of
        the places with a name as it makes anything of, those whose loss leaves least of it lost
        first."""
        may, must = self._parts(when, self.unnamed(when))
        if (out := fits(may, must)) is not None:
            return out

        def without(*places):
            less = {x.var for p in places for x in self.vars[p]}
            return self.bdd.exist(less, may), self.bdd.forall(less, must)

        read = sorted(may.support | must.support, key=lambda x: int(x[1:]))
        places = dict.fromkeys(self.place[x] for x in read)
        order = sorted(places, key=lambda p: sum(f.dag_size for f in without(p)))
        few, most = 0, len(order)
        while few < most:
            n = (few + most) // 2
            made = fits(*without(*order[: n + 1]))
            few, most, out = (n + 1, most, out) if made is None else (few, n, made)
        return out

    def _spelled(self, may, must):
        sure, more = self.cover(must, must), self.cover(may & ~must, may)
        if sure is None or more is None:
            return None
        out = []
        for cube, null in [*((c, []) for c in sure), *((c, [None]) for c in more)]:
            ways = [[]]
            for place, mask in cube.items():
                said = self.name(place)
                ways = [[*w, *([said, *t] for t in s)] for w in ways for s in terms(mask)]
            out += [[*w, *null] for w in ways]
        return out


def flow(blocks):
    """``(graph, name)``: the ways between ``blocks``, and the first in a loop, of all if none."""
    graph = nx.DiGraph((b.name, s) for b in blocks for s, *_ in b.ops[-1].edges())
    graph.add_nodes_from(b.name for b in blocks)
    turns = set().union(*(c for c in nx.strongly_connected_components(graph) if len(c) > 1))
    turns |= set(nx.nodes_with_selfloops(graph))
    order = list(nx.dfs_postorder_nodes(graph, blocks[0].name))[::-1]
    return graph, next((b for b in order if b in turns), order[0])


def _after(graph, rank):
    """``{block: bits}``: the blocks that may run after each, a bit a ``rank``, itself where it
    is in a loop."""
    groups, out = nx.condensation(graph), {}
    for n in reversed(list(nx.topological_sort(groups))):
        members = groups.nodes[n]["members"]
        bits = [reduce(int.__or__, (1 << rank[b] for b in members if b in rank), 0)]
        loop = len(members) > 1 or graph.has_edge(*list(members) * 2)
        after = [bits[0]] if loop else []
        after += [out[m][0] | out[m][1] for m in groups.succ[n]]
        out[n] = bits[0], reduce(int.__or__, after, 0)
    return {b: out[n][1] for n in groups for b in groups.nodes[n]["members"]}


@lru_cache
def _every(bits):
    """The values a value of ``bits`` bits is known by where they are its own."""
    return np.arange(1 << bits, dtype=np.uint16).tobytes()


@lru_cache(1 << 12)
def _truths(mask):
    """The 256 truth values of the bits of ``mask``."""
    return (
        np.unpackbits(np.frombuffer(mask.to_bytes(32, "little"), np.uint8), bitorder="little") > 0
    )


def _state(at):
    """The key of the state byte or word, the low first, the call found ``at``."""
    return ("cell" if len(at) == 1 else "word", *at), _every(8 * len(at))


def _value(place, values):
    """The key a value is known by."""
    return place, np.asarray(values, np.uint16).tobytes()


def _signed(x, bits):
    """``x`` of ``bits`` as a signed integer."""
    half = 1 << bits - 1
    return (x + half & (1 << bits) - 1) - half


def _alike(xs):
    """``(bits, value)`` where the bytes ``xs`` are all those whose ``bits`` are ``value``."""
    if xs.size == 0:
        return None
    same = 255 & ~int(np.bitwise_or.reduce(xs ^ xs[0]))
    return (same, int(xs[0]) & same) if len(xs) == 1 << 8 - same.bit_count() else None


@lru_cache(1 << 12)
def terms(mask):
    """``[[(comparison, constant, ...)]]``: the ways a byte whose value has its bit set in
    ``mask`` is spelled, one of which holds, each by comparisons that all do."""
    held = _truths(mask)
    xs = np.flatnonzero(held)
    if len(xs) == 1:
        return [[("==", int(xs[0]))]]
    if len(xs) == 255:
        return [[("!=", int(np.flatnonzero(~held)[0]))]]
    masked, but = _alike(xs), _alike(np.flatnonzero(~held))
    if masked and masked[0] == 128:
        return [[("&", *masked)]]
    steps = np.flatnonzero(np.diff(np.concatenate(([0], held, [0])).astype(np.int8)))
    runs = [(int(a), int(b)) for a, b in steps.reshape(-1, 2)]
    if masked and len(runs) > 1:
        return [[("&", *masked)]]
    if but and len(runs) > but[0].bit_count():
        bits = (1 << i for i in range(8) if but[0] >> i & 1)
        return [[("&", bit, ~but[1] & bit)] for bit in bits]
    return [
        [(">=", a)] * (a > 0) + [("<", b)] * (b < 256) if b - a > 1 else [("==", a)]
        for a, b in runs
    ]


@lru_cache(1 << 12)
def simpler(mask):
    """The masks of more values than ``mask``'s that fewer :func:`terms` spell, fewest first."""
    held = np.flatnonzero(_truths(mask))
    low, high = int(held[0]), int(held[-1]) + 1
    same = 255 & ~int(np.bitwise_or.reduce(held ^ held[0]))
    bits = np.packbits((np.arange(256) ^ held[0]) & same == 0, bitorder="little").tobytes()
    below, above = (1 << high) - 1, (1 << 256) - (1 << low)

    def size(m):
        said = terms(m)
        return len(said), sum(map(len, said))

    found = {below, above, below & above, int.from_bytes(bits, "little")}
    return sorted((m for m in found if size(m) < size(mask)), key=lambda m: (size(m), m))
