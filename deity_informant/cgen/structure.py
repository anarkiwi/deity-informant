"""Structuring over the dominator tree (Ramsey, ICFP 2022) with short-circuit conditions:
fall-through, ``if``/``else``, natural loops with ``break``/``continue``, ``return``, and a
``goto`` for every other edge; branch conditions are BDDs.

Statements: ``ops``, ``copy``, ``return``, ``break``, ``continue``, ``goto`` ``(node,
source)``, ``label`` ``(node)``, ``if`` ``(f, ctx, then, else, source)``, ``switch``
``(family, arms, source)`` and ``loop`` ``(body, head)``: ``source`` the node whose branch
it prints.
"""

from __future__ import annotations

import heapq
import itertools
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import networkx as nx
from dd import cudd

#: The stack and recursion limit :func:`deep` runs a structuring under: it recurses once per
#: level of the dominator tree, which a long chain of branches makes deep.
STACK, DEPTH = 1 << 28, 100_000


def deep(fn, *args, **kw):
    """``fn(*args, **kw)`` on a thread of a :data:`STACK`-byte stack under a recursion limit of at
    least :data:`DEPTH`."""
    limit, stack = sys.getrecursionlimit(), threading.stack_size()
    sys.setrecursionlimit(max(limit, DEPTH))
    threading.stack_size(STACK)
    try:
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(fn, *args, **kw).result()
    finally:
        threading.stack_size(stack)
        sys.setrecursionlimit(limit)


class Conds:
    """Branch conditions as BDD variables: an ``i1`` value ``("c", v)``, or an atom
    ``("e", family, k)`` (selector ``family`` equals ``k``); a family's atoms exclude each
    other (:meth:`under`)."""

    def __init__(self):
        self.bdd = cudd.BDD()
        self.bdd.configure(reordering=True)
        self.keys, self.vars, self.families = {}, {}, {}
        #: The declared variables' names.
        self.names = set()
        #: Per family the condition that none of its atoms holds, and that no two do.
        self.none, self.own = {}, {}
        self.memo = {}

    def reads(self, f):
        """What condition ``f`` reads: each family of its atoms, each other key."""
        return {k[:2] if k[0] == "e" else k for k in map(self.keys.__getitem__, f.support)}

    def exclusive(self, reads):
        """The condition that no two atoms of one family among ``reads`` hold together."""
        out = self.bdd.true
        for k in reads:
            if k[0] == "e":
                out &= self.own[k[1]]
        return out

    def possible(self, f):
        """Whether condition ``f`` can hold."""
        return f & self.exclusive(self.reads(f)) != self.bdd.false

    def var(self, key):
        """The BDD variable of ``key``, declared at the next level on first use."""
        if key not in self.vars:
            name = f"x{len(self.vars)}"
            self.bdd.declare(name)
            new = self.bdd.var(name)
            if key[0] == "e":
                self.families.setdefault(key[1], []).append(key[2])
                none = self.none.get(key[1], self.bdd.true)
                self.own[key[1]] = self.own.get(key[1], self.bdd.true) & (~new | none)
                self.none[key[1]] = none & ~new
            self.vars[key], self.keys[name] = new, key
            self.names.add(name)
        return self.vars[key]

    def close(self):
        """Release every BDD so the manager can go."""
        self.vars, self.memo, self.none, self.own = {}, {}, {}, {}
        self.bdd = None

    def sel(self, fam, k):
        """The condition that selector ``fam`` is ``k``; ``None``: none of its atoms."""
        if k is not None:
            return self.var(("e", fam, k))
        return self.none.get(fam, self.bdd.true)

    def cover(self, f, ctx):
        """An irredundant sum of products (Minato-Morreale ISOP) equal to ``f`` where ``ctx``
        holds: ``[[(key, polarity), ...], ...]``, literals and cubes in the order the
        variables were declared, as the conditions are evaluated (reordering moves levels)."""
        cubes = sorted(sorted(c) for c in self._isop(f & ctx, f | ~ctx)[0])
        return [[(self.keys[f"x{i}"], p) for i, p in c] for c in cubes]

    def _isop(self, lo, hi):
        bdd = self.bdd
        if lo == bdd.false:
            return (), bdd.false
        if hi == bdd.true:
            return ((),), bdd.true
        if (lo, hi) in self.memo:
            return self.memo[(lo, hi)]
        level = min(lo.level, hi.level)
        name = bdd.var_at_level(level)
        l0, l1 = _cof(lo, level)
        h0, h1 = _cof(hi, level)
        c0, f0 = self._isop(l0 & ~h1, h0)
        c1, f1 = self._isop(l1 & ~h0, h1)
        cs, fs = self._isop((l0 & ~f0) | (l1 & ~f1), h0 & h1)
        v, i = bdd.var(name), int(name[1:])
        cubes = tuple(((i, False),) + c for c in c0)
        cubes += tuple(((i, True),) + c for c in c1) + cs
        out = cubes, (~v & f0) | (v & f1) | fs
        self.memo[(lo, hi)] = out
        return out


class Known:
    """A conjunction of conditions as independent factors ``parts``: per key read
    (:meth:`Conds.reads`) the ``(condition, reads)`` of its factor, None when none can hold.
    A factor that shares no key with a condition decides neither whether the two can hold
    together nor the condition's :meth:`Conds.cover`, so neither builds the whole."""

    def __init__(self, conds, parts):
        self.conds, self.parts = conds, parts

    def under(self, f):
        """``(condition, reads)``: the factors sharing a key with condition ``f``, no two atoms
        of a family they or ``f`` read holding together."""
        if self.parts is None:
            return self.conds.bdd.false, frozenset()
        reads = self.conds.reads(f)
        near = {id(p): p for k in sorted(reads, key=str) if (p := self.parts.get(k))}.values()
        out = self.conds.exclusive(reads.difference(*(ks for _, ks in near)))
        for c, ks in near:
            out &= c
            reads |= ks
        return out, reads

    def met(self, f):
        """This and condition ``f``."""
        ctx, reads = self.under(f)
        part = ctx & f, reads
        if part[0] == self.conds.bdd.false:
            return Known(self.conds, None)
        return Known(self.conds, {**self.parts, **dict.fromkeys(reads, part)})


def _cof(f, level):
    """The cofactors of ``f`` at ``level``."""
    if f.level != level:
        return f, f
    lo, hi = f.low, f.high
    return (~lo, ~hi) if f.negated else (lo, hi)


class Graph:
    """Nodes of statements, edges ``[target, condition]`` (None: unconditional) and an
    entry."""

    def __init__(self, conds, ids):
        self.conds, self.ids = conds, ids
        self.items, self.succ = {}, {}
        self.entry, self.composed, self.back = None, set(), set()
        self.effects, self.selectors = {}, {}

    def add(self, items, succ=()):
        """A new node."""
        n = next(self.ids)
        self.items[n], self.succ[n] = list(items), [list(e) for e in succ]
        return n

    def cond(self, c):
        """Edge condition ``c`` as a BDD."""
        return self.conds.bdd.true if c is None else c

    def preds(self):
        """``{node: [predecessor, ...]}``, each once."""
        out = {n: [] for n in self.items}
        for n, es in self.succ.items():
            for t, _ in es:
                if n not in out[t]:
                    out[t].append(n)
        return out

    def dfs(self, entry=None, within=None, key=None):
        """``(preorder, postorder, back edges)`` from ``entry`` in edge order (by ``key`` of
        the targets when given)."""
        entry = self.entry if entry is None else entry
        pre, post, back, state = [entry], [], set(), {entry: 1}
        succ = (
            self.succ
            if key is None
            else {n: sorted(es, key=lambda e: key(e[0])) for n, es in self.succ.items()}
        )
        stack = [(entry, iter(succ[entry]))]
        while stack:
            n, it = stack[-1]
            for t, _ in it:
                if within is not None and t not in within:
                    continue
                s = state.get(t)
                if s is None:
                    state[t] = 1
                    pre.append(t)
                    stack.append((t, iter(succ[t])))
                    break
                if s == 1:
                    back.add((n, t))
            else:
                stack.pop()
                state[n] = 2
                post.append(n)
        return pre, post, back

    def dominators(self, pre):
        """``{node: [child, ...]}`` of the dominator tree, children in preorder ``pre``."""
        g = nx.DiGraph()
        g.add_node(self.entry)
        g.add_edges_from((n, t) for n, es in self.succ.items() for t, _ in es)
        rank = {n: i for i, n in enumerate(pre)}
        kids = {n: [] for n in pre}
        idom = nx.immediate_dominators(g, self.entry)
        for n in pre:
            if idom.get(n, n) != n:
                kids[idom[n]].append(n)
        assert all(n in rank for n in idom)
        return kids

    def remove(self, nodes):
        """Drop ``nodes``."""
        for n in nodes:
            del self.items[n], self.succ[n]


def subtree(kids, n):
    """The nodes of ``n``'s dominator subtree."""
    out, work = set(), [n]
    while work:
        x = work.pop()
        out.add(x)
        work += kids.get(x, ())
    return out


def _ret_key(g, t):
    """What node ``t`` does when it only returns (the values it returns) or only copies into
    one successor (the copies and the successor), else ``t``."""
    items, succ = g.items[t], g.succ[t]
    if len(items) != 1:
        return t
    if not succ and items[0][0] == "return":
        return ("return", tuple(v[0] if isinstance(v, tuple) else v for v in items[0][1]))
    if items[0][0] == "copy" and len(succ) == 1 and succ[0][1] is None:
        return ("copy", tuple((d, v) for d, v, _ in items[0][1]), succ[0][0])
    return t


def short_circuit(g, hoistable, exprable=lambda items: False):
    """Compose each conditional branch ``b`` entered only from ``a`` that shares a target with
    ``a``'s other edges into ``a`` (``a && b``, ``a || b``), to a fixpoint: ``b``'s operations
    are ``hoistable`` (they may run before ``a``'s test), or ``exprable`` effects of its one
    test literal (:func:`_verify`); two edges to returns or copies of the same values meet."""
    changed = True
    while changed:
        changed = False
        preds = g.preds()
        for a in sorted(g.items):
            if a not in g.items:
                continue
            if len(g.succ[a]) != 2:
                continue
            others = {_ret_key(g, t) for t, _ in g.succ[a]}
            for b, cab in g.succ[a]:
                if (
                    b in (a, g.entry)
                    or preds[b] != [a]
                    or len(g.succ[b]) < 2
                    or not others & {_ret_key(g, t) for t, _ in g.succ[b]}
                ):
                    continue
                pure = all(hoistable([it]) for it in g.items[b])
                if (pure or exprable(g.items[b])) and _try(g, a, b, g.cond(cab), pure):
                    changed = True
                    break
            if changed:
                break


def _try(g, a, b, cab, pure):
    """Compose ``b`` into ``a`` unless an effect of the result fails :func:`_verify`; one
    with effects (not ``pure``) makes its statements the effects of its test literal."""
    conds = g.conds
    fx = [(its, key, cab & reached) for its, key, reached in g.effects.get(b, ())]
    if not pure:
        sup = set().union(*(g.cond(c).support for _, c in g.succ[b]))
        if len(sup) != 1:
            return False
        fx.append((list(g.items[b]), conds.keys[next(iter(sup))], cab))
    saved = [list(e) for e in g.succ[a]], list(g.items[a]), set(g.composed)
    keep = {n: (g.items[n], g.succ[n]) for n in {b, *(t for t, _ in g.succ[b])}}
    _compose(g, a, b, cab)
    if not pure:
        g.items[a] = saved[1]
    fx = list(g.effects.get(a, ())) + fx
    if not fx or _verify(g, a, fx):
        if fx:
            g.effects[a] = fx
        g.effects.pop(b, None)
        return True
    g.succ[a], g.items[a], g.composed = saved
    for n, (its, es) in keep.items():
        g.items[n], g.succ[n] = its, es
    return False


def _verify(g, a, fx):
    """Whether ``a``'s two edge conditions, printed as sums of products and evaluated left to
    right (C's ``&&``/``||``) with no don't-cares, read each effectful literal once, exactly
    where its statements ran in the machine code."""
    conds = g.conds
    if len(g.succ[a]) != 2:
        return False
    covers = [conds.cover(g.cond(c), conds.bdd.true) for _, c in g.succ[a]]
    return all(_evaluated_once(conds, cv, key, reached) for cv in covers for _, key, reached in fx)


def _evaluated_once(conds, cubes, key, reached):
    """Whether ``key`` appears once in ``cubes`` (a sum of products evaluated left to right)
    and is evaluated exactly where ``reached`` holds."""
    hits = [(i, j) for i, c in enumerate(cubes) for j, (k, _) in enumerate(c) if k == key]
    if len(hits) != 1:
        return False
    i, j = hits[0]
    at = conds.bdd.true
    for c in cubes[:i]:
        at &= ~_cube(conds, c)
    at &= _cube(conds, cubes[i][:j])
    return not conds.possible((at & ~reached) | (reached & ~at))


def _cube(conds, lits):
    out = conds.bdd.true
    for k, p in lits:
        v = conds.vars[k]
        out &= v if p else ~v
    return out


def split_tails(g, tail):
    """Give each edge into a tail call its own copy, so it prints in place as a call then
    ``return``: a node whose statements ``tail`` holds (calls and copies only) that returns or
    continues unconditionally into such a node, unless every path from its immediate dominator
    reaches it or halts, some halting (:func:`_rejoined`), when it follows them once. Each copy
    starts with ``("site", pred)``."""
    tails, grown = set(), True
    while grown:
        grown = False
        for n, es in g.succ.items():
            ok = (
                not es
                and g.items[n][-1][0] == "return"
                or (len(es) == 1 and es[0][1] is None and es[0][0] in tails)
            )
            if n not in tails and n != g.entry and ok and tail(g.items[n]):
                tails.add(n)
                grown = True
    flow = nx.DiGraph([(n, u) for n, es in g.succ.items() for u, _ in es])
    flow.add_node(g.entry)
    idom = nx.immediate_dominators(flow, g.entry)
    work = sorted(t for t in tails if not _rejoined(g, t, idom))
    while work:
        t = work.pop()
        base = [it for it in g.items[t] if it[0] != "site"]
        preds = [p for p in sorted(g.items) if any(u == t for u, _ in g.succ[p])]
        for i, p in enumerate(preds):
            n = t if i == 0 else g.add(base, g.succ[t])
            g.items[n] = [("site", p, n), *base]
            if n != t:
                g.succ[p] = [[n if u == t else u, c] for u, c in g.succ[p]]
                work += [u for u, _ in g.succ[n] if u not in work]


def _rejoined(g, t, idom):
    """Whether every path from ``t``'s immediate dominator reaches ``t`` or halts (calls
    ``trap``), some halt and none returns to the dominator: with the halting paths noreturn
    exits, ``t`` is where the others rejoin, so it follows them once."""
    d = idom.get(t, t)
    if d == t:
        return False
    seen, work, halts = {d}, [u for u, _ in g.succ[d]], False
    while work:
        n = work.pop()
        if n == d:
            return False
        if n == t or n in seen:
            continue
        seen.add(n)
        if not g.succ[n]:
            if g.items[n][-1:] != [("halt",)]:
                return False
            halts = True
        work += [u for u, _ in g.succ[n]]
    return halts


def ending_tails(g, keep):
    """``{node: its region}`` of each join ``keep`` holds (two or more predecessors) whose
    region, the nodes it reaches, has no cycle and no node but it entered from outside the
    region: code that ends the procedure and is entered only at its head, so a copy of it in
    place of a jump into it runs the same."""
    preds = g.preds()
    out = {}
    for t in g.items:
        if len(preds[t]) < 2 or t == g.entry or not keep(t):
            continue
        region, work = {t}, [t]
        while work:
            for u, _ in g.succ[work.pop()]:
                if u not in region:
                    region.add(u)
                    work.append(u)
        if any(p not in region for u in region - {t} for p in preds[u]):
            continue
        if nx.is_directed_acyclic_graph(nx.DiGraph([(n, u) for n in region for u, _ in g.succ[n]])):
            out[t] = region
    return out


def copy_tail(g, x, t, region):
    """Redirect the edge from ``x`` into tail ``t`` (its ``region``) to a copy of the tail;
    the copy's nodes."""
    m = {u: next(g.ids) for u in sorted(region & g.items.keys())}
    for u, n in m.items():
        g.items[n] = [
            ("site", m.get(it[1], x if u == t else it[1]), n) if it[0] == "site" else it
            for it in g.items[u]
        ]
        g.succ[n] = [[m.get(v, v), c] for v, c in g.succ[u]]
        if u in g.effects:
            g.effects[n] = g.effects[u]
        if u in g.composed:
            g.composed.add(n)
    g.succ[x] = [[m[t] if v == t else v, c] for v, c in g.succ[x]]
    return set(m.values())


def select_entries(g, place):
    """Give each cycle entered at two nodes from one two-way branch (through copies) a head
    choosing the entry by a selector variable: the branch's condition, saved on entry, and the
    entry each retreating edge into an entry takes. ``g.selectors``: ``{head: (lo, hi)}``."""
    nx_g = nx.DiGraph([(n, t) for n, es in g.succ.items() for t, _ in es])
    nx_g.add_nodes_from(g.items)
    preds = g.preds()
    for scc in sorted(nx.strongly_connected_components(nx_g), key=min):
        ins = {(p, t) for t in scc for p in nx_g.predecessors(t) if p not in scc}
        sides = set()
        for p, _ in ins:
            while _copies_only(g, p) and len(preds[p]) == 1:
                p = preds[p][0]
            sides.add(p)
        if len({t for _, t in ins}) != 2 or len(sides) != 1 or g.entry in scc:
            continue
        s = sides.pop()
        if len(g.succ[s]) != 2:
            continue
        (lo, _), (hi, chi) = sorted(g.succ[s], key=lambda e: place(e[0]))
        _, _, back = g.dfs(s, within=scc | {lo, hi}, key=place)
        back = {(n, t) for n, t in back if n in scc}
        if any(t in scc and t not in (lo, hi) and t in {u for _, u in ins} for _, t in back):
            continue
        conds = g.conds
        head = g.add([])
        var = conds.var(("v", head))
        g.succ[head] = [[hi, var], [lo, ~var]]
        g.succ[s] = [[g.add([("set", head, g.cond(chi))], [[head, None]]), None]]
        g.selectors[head] = (lo, hi)
        for n, t in sorted(back):
            if t in (lo, hi):
                val = conds.bdd.true if t == hi else conds.bdd.false
                b = g.add([("set", head, val)], [[head, None]])
                g.succ[n] = [[b if u == t else u, c] for u, c in g.succ[n]]


def _copies_only(g, n):
    """Whether node ``n`` only copies into one successor."""
    return len(g.succ[n]) == 1 and all(it[0] == "copy" for it in g.items[n])


def _compose(g, a, b, cab):
    """Move ``b`` (entered from ``a`` under ``cab``) into ``a``."""
    bdd = g.conds.bdd
    out = [[t, g.cond(c)] for t, c in g.succ[a] if t != b]
    for t, c in g.succ[b]:
        k = _ret_key(g, t)
        hit = next((e for e in out if _ret_key(g, e[0]) == k), None)
        if hit is None:
            out.append([t, cab & g.cond(c)])
        else:
            hit[1] |= cab & g.cond(c)
            if hit[0] != t:
                g.remove([t])
    g.succ[a] = [[t, None if c == bdd.true else c] for t, c in out]
    g.items[a] += g.items[b]
    g.composed.add(a)
    g.remove([b])


class Structurer:
    """A :class:`Graph` as statements, after Ramsey, "Beyond Relooper: recursive translation
    of unstructured control flow to structured control flow" (ICFP 2022): each node is
    followed by the nodes placed after it, in the layout order (:func:`_layout`, by
    ``place``): the joins it immediately dominates (two or more forward edges in), and when
    it heads a natural loop, the loop's follow. A loop's follow is the exit it dominates where
    execution continues after the loop (an exit that only copies into one successor leaving
    to that successor): of the exits that do not end the procedure, the one
    all the others reach, else the one most edges leave the loop to (each edge to another
    placed exit is a ``goto``), else the first in layout order. An edge to a node placed so,
    or a back edge, is a jump, any other edge the target's code in place. A jump to the
    innermost loop's head is ``continue``, to what follows it ``break``, to what runs next
    nothing when :meth:`structured`, else a ``goto``. Conditional branches entered from a
    branch sharing one of their targets are composed first (:func:`short_circuit`), so their
    shared target is reached by one edge. ``falls(p, y)``: whether an edge is the machine
    code's fall-through; ``hoistable(items)``: whether a block may run before the branch
    leading to it; ``quiet(items)``: whether it prints nothing."""

    def __init__(self, conds, quiet=lambda items: False, hoistable=lambda items: False,
                 falls=lambda p, y: False, place=lambda n: 0,
                 tail=lambda items: False, exprable=lambda items: False,
                 latchable=lambda items: False, shared=lambda n: False):  # fmt: skip
        self.conds, self.quiet, self.hoistable, self.falls = conds, quiet, hoistable, falls
        self.place, self.tail, self.exprable, self.latchable = place, tail, exprable, latchable
        self.shared = shared
        self.latch, self.cases, self.known = {}, {}, {}
        self.g = self.kids = self.loops = self.back = self.rank = None
        self.at, self.after, self.follows, self.idom = {}, {}, set(), {}

    def structure(self, g):
        """The statements of ``g`` (:meth:`finish`ed), with ``label`` statements where jumps
        go. A ``goto`` to a node of :func:`ending_tails` gets a copy of the tail in its place,
        one to a tail call continuing elsewhere (:meth:`calls_into`) a copy of the call, the
        ``goto`` then leaving it, and the graph is placed again, until no ``goto`` has a copy
        to take. A tail call has none where nothing else leads to it, a copy being jumped to
        as it is, or where the ``goto`` ends a chain of copies that starts at it or holds one
        of it: a cycle of tail calls is copied once along each way into it."""
        self.g = g
        short_circuit(g, self.hoistable, self.exprable)
        split_tails(g, self.tail)
        select_entries(g, self.place)
        tails, copies = ending_tails(g, self.shared), {}
        while True:
            out = self.finish(self.place_all())
            gotos = set(_walk(out, lambda it: it[1:] if it[0] == "goto" else None))
            preds = g.preds()
            hits = sorted(
                (
                    (t, x)
                    for t, x in gotos
                    if t in tails
                    or len(preds[t]) > 1
                    and copies.get(t, (t,))[-1] not in copies.get(x, (x,))
                    and self.calls_into(t)
                ),
                key=lambda e: (self.rank[e[0]], e[1]),
            )
            if not hits:
                return out
            for t, x in hits:
                if t in tails:
                    new = copy_tail(g, x, t, tails[t])
                else:
                    new = {g.add([], g.succ[t])}
                    (n,) = new
                    copies[n] = (*copies.get(x, (x,)), copies.get(t, (t,))[-1])
                    g.items[n] = [("site", x, n), *(it for it in g.items[t] if it[0] != "site")]
                    g.succ[x] = [[n if v == t else v, c] for v, c in g.succ[x]]
                for region in tails.values():
                    if x in region:
                        region.update(new)

    def calls_into(self, t):
        """Whether node ``t`` is a tail call's code (``tail``) continuing unconditionally into
        a node that does not reach it."""
        es = self.g.succ[t]
        return (
            len(es) == 1
            and es[0][1] is None
            and self.tail([it for it in self.g.items[t] if it[0] != "site"])
            and t not in self.reach(es[0][0], ())
        )

    def place_all(self):
        """The placed statements of the graph."""
        g = self.g
        while True:
            pre, _, back = g.dfs(key=self.place)
            g.remove(set(g.items) - set(pre))
            self.kids = g.dominators(pre)
            idom = {k: n for n, ks in self.kids.items() for k in ks}
            if not self.decided(pre, idom):
                break
        self.rank = _layout(g, pre, back, self.place)
        self.back = g.back = back
        fwd, latches, dg = dict.fromkeys(pre, 0), {}, nx.DiGraph()
        dg.add_nodes_from(pre)
        for n in pre:
            for t, _ in g.succ[n]:
                dg.add_edge(n, t)
                if (n, t) in back:
                    latches.setdefault(t, []).append(n)
                else:
                    fwd[t] += 1
        self.loops = {
            h: loop_nodes(dg, h, us)
            for h, us in latches.items()
            if all(_dominated(idom, u, h) for u in us)
        }
        self.at = {n: idom[n] for n in pre if fwd[n] > 1 or n in latches and n not in self.loops}
        self.follows = set()
        for h in sorted(self.loops, key=self.rank.__getitem__):
            f = self.follow(h, idom)
            if f is not None:
                self.at[f] = h
                self.follows.add(f)
        self.idom = idom
        self.latch = {}
        for h, lp in self.loops.items():
            u = self._latch(h, lp, back, fwd)
            if u is not None:
                self.latch[h] = u
                self.at[u] = h
        self.cases = {
            t: d
            for d, es in g.succ.items()
            if len(es) > 2
            for t, _ in es
            if self.at.get(t) == d and t not in self.follows and t not in latches
        }
        for t in self.cases:
            del self.at[t]
        self.after = {}
        for y in sorted(self.at, key=self.rank.__getitem__):
            self.after.setdefault(self.at[y], []).append(y)
        return self.simplify(self.tree(g.entry), frozenset(), None)

    def decided(self, pre, idom):
        """Drop the edges that contradict :attr:`known`, per node the condition every path to
        it takes: its immediate dominator's, and that of the edge from it where nothing else
        leads to the node; whether any was dropped."""
        g, preds, dropped = self.g, self.g.preds(), False
        self.known = {g.entry: Known(self.conds, {})}
        for n in pre:
            if n != g.entry:
                d = idom[n]
                alone = [g.cond(c) for t, c in g.succ[d] if t == n and preds[n] == [d]]
                self.known[n] = self.known[d].met(alone[0]) if alone else self.known[d]
        for n in pre:
            es = g.succ[n]
            if len(es) > 1 and n not in g.effects and self.known[n].parts is not None:
                keep = [e for e in es if self.known[n].met(g.cond(e[1])).parts is not None]
                if len(keep) < len(es):
                    g.succ[n], dropped = keep if len(keep) > 1 else [[keep[0][0], None]], True
        return dropped

    def _latch(self, h, lp, back, fwd):
        """The latch of the loop headed by ``h`` printed as its ``do``/``while`` condition
        (``continue`` goes to it): the one branch the back edge leaves (through copies), its
        other edge leaving the loop, entered by two or more forward edges, ``latchable``."""
        srcs = {n for n, t in back if t == h}
        if len(srcs) != 1:
            return None
        (u,) = srcs
        if _copies_only(self.g, u):
            preds = [p for p, es in self.g.succ.items() if any(t == u for t, _ in es)]
            u = preds[0] if len(preds) == 1 else None
        if u is None or u == h or fwd.get(u, 0) < 2 or u in self.g.effects:
            return None
        es = self.g.succ[u]
        if len(es) != 2 or sum(t in lp for t, _ in es) != 1 or not self.latchable(self.g.items[u]):
            return None
        return u

    def follow(self, h, idom):
        """The follow of the loop headed by ``h``, or None."""
        loop, g = self.loops[h], self.g

        def through(t):
            # An exit that only copies into its one successor leaves to that successor: its
            # copies print before the ``break``.
            while _copies_only(g, t) and _dominated(idom, g.succ[t][0][0], h):
                t = g.succ[t][0][0]
            return t

        edges = Counter(
            through(t)
            for n in loop
            for t, _ in g.succ[n]
            if t not in loop and _dominated(idom, t, h) and through(t) not in self.follows
        )
        going = [t for t in edges if not self.terminal(t)]
        if not going:
            return None
        reach = {t: self.reach(t, loop) for t in going}
        return min(
            going,
            key=lambda t: (
                not all(t in reach[u] for u in going),
                -edges[t],
                self.rank[t],
            ),
        )

    def structured(self, x, t):
        """Whether the edge from ``x`` to ``t`` has a structured form where ``t`` runs next:
        the machine code's fall-through, or the end of an arm of the branch nearest ``x``
        (``x``'s own, else its nearest dominator's) whose paths rejoin at ``t``."""
        if self.falls(x, t):
            return True
        b = x
        while len(self.g.succ[b]) < 2 and b in self.idom:
            b = self.idom[b]
        return len(self.g.succ[b]) < 2 or self.rejoins(b, t)

    def rejoins(self, x, y):
        """Whether the paths from ``x`` meet at ``y`` (its post-dominator): none reaches what
        follows ``y`` without passing it, a back edge, an edge into a loop's latch (the
        loop continues), an exit of ``x``'s innermost loop and a jump to a node placed after
        ``y`` ending a path."""
        inner = min((lp for lp in self.loops.values() if x in lp), key=len, default=None)
        latches = {u for u, _ in self.back} | set(self.latch.values())

        def walk(work, stop):
            seen = set()
            while work:
                n = work.pop()
                if n in seen or n == stop:
                    continue
                seen.add(n)
                for t, _ in self.g.succ[n]:
                    if (n, t) not in self.back and (inner is None or t in inner):
                        later = stop is not None and t in self.at and self.rank[t] > self.rank[y]
                        if (t not in latches or t == stop) and not later:
                            work.append(t)
            return seen

        return not walk([t for t, _ in self.g.succ[x]], y) & walk([y], None)

    def terminal(self, t):
        """Whether every forward edge from ``t``'s dominator subtree stays in it: its code
        ends the procedure or continues an enclosing loop."""
        sub = subtree(self.kids, t)
        return all(u in sub or (n, u) in self.back for n in sub for u, _ in self.g.succ[n])

    def reach(self, t, avoid):
        """The nodes forward edges reach from ``t`` outside ``avoid``."""
        seen, work = {t}, [t]
        while work:
            n = work.pop()
            for u, _ in self.g.succ[n]:
                if u not in seen and u not in avoid and (n, u) not in self.back:
                    seen.add(u)
                    work.append(u)
        return seen

    def tree(self, x):
        """The statements of ``x`` and the nodes placed after it."""
        ys = self.after.get(x, [])
        body = [("label", x), *self.g.items[x], *self.term(x)]
        if x not in self.loops:
            return body + [it for y in ys for it in self.tree(y)]
        u = self.latch.get(x)
        if u is not None:
            inside = [it for y in ys if y in self.loops[x] and y != u for it in self.tree(y)]
            outside = [it for y in ys if y not in self.loops[x] for it in self.tree(y)]
            exit_ = next(t for t, _ in self.g.succ[u] if t not in self.loops[x] and t != x)
            loop = ("loop", [*body, *inside, ("label", u)], x, u)
            return [loop, *self.branch(u, exit_), *outside]
        inside = [it for y in ys if y in self.loops[x] for it in self.tree(y)]
        outside = [it for y in ys if y not in self.loops[x] for it in self.tree(y)]
        return [("loop", body + inside, x), *outside]

    def term(self, x):
        """``x``'s branch: an ``if`` chain over its edges' conditions, the last taken else."""
        es = self.g.succ[x]
        if not es:
            return []
        es = sorted(
            es,
            key=lambda e: (
                e[1] is not None and None in (self.atoms(e[1]) or [0, [None]])[1],
                self.place(e[0]) if len(es) > 2 else 0,
            ),
        )
        ctx, tests = self.known[x], []
        for t, c in es[:-1]:
            whole = x in self.g.effects
            tests.append((t, c, self.conds.bdd.true if whole else ctx.under(c)[0]))
            ctx = ctx.met(~c)
        out = self.branch(x, es[-1][0])
        for t, c, known in reversed(tests):
            out = [("if", c, known, self.branch(x, t), out, x)]
        return out

    def branch(self, x, t):
        """The edge from ``x`` to ``t``: a jump, or ``t``'s code in place."""
        if (x, t) in self.back:
            return [("continue", t, x) if t in self.loops else ("goto", t, x)]
        if t in self.at or self.cases.get(t, x) != x:
            return [("goto", t, x)]
        return self.tree(t)

    def simplify(self, items, nxt, loop):
        """``items`` with each jump to a label control reaches next (``nxt`` after the last)
        dropped, and as ``continue``/``break`` of the innermost loop ``loop`` ``(head, labels
        after it)`` where it is one."""
        out = []
        for i, it in enumerate(items):
            kind = it[0]
            follow = (
                _labels(items[i + 1 :], nxt) if kind in ("goto", "continue", "if", "loop") else nxt
            )
            if kind in ("goto", "continue"):
                t = it[1]
                if t in follow and (kind == "continue" or self.structured(it[2], t)):
                    continue
                if loop is not None and t == loop[0]:
                    it = ("continue",)
                elif loop is not None and t in loop[1]:
                    it = ("break",)
                else:
                    it = ("goto", t, it[2])
            elif kind == "if":
                then, els = self.simplify(it[3], follow, loop), self.simplify(it[4], follow, loop)
                it = (*it[:3], then, els, it[5])
            elif kind == "loop":
                top = it[3] if len(it) > 3 else it[2]
                it = ("loop", self.simplify(it[1], frozenset([top]), (top, follow)), *it[2:])
            out.append(it)
        return out

    def atoms(self, f):
        """``(family, outcomes)`` when ``f`` is a selector family taking one of
        ``outcomes`` (atoms of one family, ``None`` none of them), else None."""
        conds = self.conds
        keys = {conds.keys[n] for n in f.support}
        if not keys or any(k[0] != "e" for k in keys) or len({k[1] for k in keys}) > 1:
            return None
        fam = next(iter(keys))[1]
        # Under mutual exclusion each outcome fixes the entire support. An absent
        # selector has the same truth value as the all-false assignment.
        valid = f & conds.own[fam]
        default = (valid & conds.sel(fam, None)) != conds.bdd.false
        selected = {k: (valid & conds.sel(fam, k)) != conds.bdd.false for _, _, k in keys}
        return fam, [k for k in [*conds.families[fam], None] if selected.get(k, default)]

    def finish(self, items):
        """The statements of a function through :meth:`chains`, the labels no ``goto`` names
        dropped."""
        out = items
        for step in (lambda x: x, lambda x: self.chains(x, frozenset())):
            out = step(out)
            out = _unlabel(out, set(_walk(out, lambda it: it[1] if it[0] == "goto" else None)))
        return out

    def chains(self, items, nxt):
        """``items`` with each chain of three or more ``if``/``else`` tests of one selector
        family against sets of its constants as a ``switch``, a ``goto`` in an arm to what
        follows the switch its ``break``; ``nxt``: the labels reached after ``items``."""
        out = []
        for i, it in enumerate(items):
            follow = _labels(items[i + 1 :], nxt)
            if it[0] == "if":
                arms, rest, fam, srcs = [], [it], None, []
                while True:
                    shown = [x for x in rest if not self.quiet([x])]
                    head = shown[0] if len(shown) == 1 and shown[0][0] == "if" else None
                    head = None if head and head[5] in self.g.effects else head
                    hit, a = (head[3], self.atoms(head[1])) if head else (None, None)
                    if head and a is None:
                        hit, a = head[4], self.atoms(~head[1])
                    if a is None or fam not in (None, a[0]) or None in a[1]:
                        break
                    fam = a[0]
                    arms.append((a[1], hit))
                    srcs.append(head[5])
                    rest = head[4] if hit is head[3] else head[3]
                arms += [([None], rest)] if rest else []
                cases = [k for c, _ in arms for k in c]
                if (
                    len(arms) >= 3
                    and len(set(cases)) == len(cases)
                    and not any(_breaks(b) for _, b in arms)
                ):
                    arms = self.arm_order(arms, srcs + srcs[-1:])
                    arms = [(c, _arm_breaks(self.chains(b, follow), follow)) for c, b in arms]
                    arms = [
                        (c, _fall_into(b, arms[j + 1][1] if j + 1 < len(arms) else []))
                        for j, (c, b) in enumerate(arms)
                    ]
                    it = ("switch", fam, arms, it[5])
                else:
                    it = (*it[:3], self.chains(it[3], follow), self.chains(it[4], follow), it[5])
            elif it[0] == "loop":
                it = ("loop", self.chains(it[1], frozenset()), *it[2:])
            out.append(it)
        return out

    def arm_order(self, arms, srcs):
        """The ``arms`` ``[(cases, items)]`` of a switch in the order of their targets in the
        machine code, an arm reached from its branch ``srcs`` by the edge its first case takes
        (the default by the edge none takes), so an arm running into the next is followed by
        it; as they are when an arm's edge is not found."""
        at, targets = [], {}
        for (ks, _), x in zip(arms, srcs):
            if x not in targets:
                targets[x] = {}
                for t, c in self.g.succ.get(x, ()):
                    for k in self._cases(c):
                        targets[x].setdefault(k, []).append(t)
            ts = targets[x].get(ks[0], ())
            if len(ts) != 1:
                return arms
            at.append(self.place(ts[0]))
        return [arms[j] for j in sorted(range(len(arms)), key=at.__getitem__)]

    def _cases(self, c):
        """The constants of the selector family an edge's condition ``c`` takes (None: none
        of them), the ``[None]`` of an unconditional edge."""
        a = self.atoms(c) if c is not None else None
        return a[1] if a else [None]


def _fall_into(items, nxt):
    """A switch arm ending with a ``goto`` to the label the next arm ``nxt`` starts with, as
    a fall-through into it."""
    if not nxt or nxt[0][0] != "label" or not items:
        return items
    last = items[-1]
    if last[0] == "goto" and last[1] == nxt[0][1]:
        return [*items[:-1], ("fall",)]
    if last[0] == "if":
        for then, els, f in ((last[3], last[4], last[1]), (last[4], last[3], ~last[1])):
            inner = _fall_into(then, nxt)
            if inner is not then and _ends(els):
                return [*items[:-1], ("if", ~f, last[2], els, [], last[5]), *inner]
    return items


def _ends(items):
    """Whether control never runs past ``items``."""
    if not items:
        return False
    last = items[-1]
    if last[0] in ("return", "halt", "goto", "continue", "break"):
        return True
    return last[0] == "if" and _ends(last[3]) and _ends(last[4])


def _rewrite(items, fn, nested=True):
    """``items`` with each statement ``s`` as ``fn(s)``, dropped where that is None, through
    ``if`` arms and (``nested``) loop bodies and switch arms."""
    out = []
    for it in items:
        it = fn(it)
        if it is None:
            continue
        if it[0] == "if":
            it = (*it[:3], _rewrite(it[3], fn, nested), _rewrite(it[4], fn, nested), it[5])
        elif nested and it[0] == "loop":
            it = ("loop", _rewrite(it[1], fn), *it[2:])
        elif nested and it[0] == "switch":
            it = ("switch", it[1], [(c, _rewrite(b, fn)) for c, b in it[2]], it[3])
        out.append(it)
    return out


def _arm_breaks(items, follow):
    """A switch arm's ``items`` with each ``goto`` to a label of ``follow`` (what runs after
    the switch), outside loops and switches nested in the arm, as ``break``."""
    return _rewrite(
        items, lambda it: ("break",) if it[0] == "goto" and it[1] in follow else it, False
    )


def _breaks(items):
    """Whether ``items`` hold a ``break`` of the enclosing loop."""
    for it in items:
        if it[0] == "break":
            return True
        if it[0] == "if" and (_breaks(it[3]) or _breaks(it[4])):
            return True
        if it[0] == "switch" and any(_breaks(b) for _, b in it[2]):
            return True
    return False


def _walk(items, fn):
    """``fn(statement)`` over ``items`` and the statements nested in them, yielding each
    result that is not None."""
    for it in items:
        r = fn(it)
        if r is not None:
            yield r
        if it[0] == "if":
            yield from _walk(it[3], fn)
            yield from _walk(it[4], fn)
        elif it[0] == "loop":
            yield from _walk(it[1], fn)
        elif it[0] == "switch":
            for _, b in it[2]:
                yield from _walk(b, fn)


def _unlabel(items, used):
    """``items`` without the labels not in ``used``."""
    return _rewrite(items, lambda it: None if it[0] == "label" and it[1] not in used else it)


def _labels(rest, nxt):
    """The labels control reaches first after a statement followed by ``rest``: those
    starting ``rest`` (or the loop it starts with), with ``nxt`` when nothing else does."""
    out = set()
    for it in rest:
        if it[0] == "loop":
            return frozenset(out) | _labels(it[1], frozenset())
        if it[0] != "label":
            return frozenset(out)
        out.add(it[1])
    return frozenset(out) | nxt


def _layout(g, pre, back, place):
    """``{node: rank}``: a topological order of the forward edges taking, of the nodes
    ready, the one ``place`` (the machine code's address) puts first."""
    deg = dict.fromkeys(pre, 0)
    for n in pre:
        for t, _ in g.succ[n]:
            if (n, t) not in back:
                deg[t] += 1
    ready = [(place(g.entry), g.entry)]
    rank = {}
    while ready:
        _, n = heapq.heappop(ready)
        rank[n] = len(rank)
        for t, _ in g.succ[n]:
            if (n, t) not in back:
                deg[t] -= 1
                if not deg[t]:
                    heapq.heappush(ready, (place(t), t))
    return rank


def _dominated(idom, n, h):
    """Whether ``h`` dominates ``n``."""
    while n != h and n in idom:
        n = idom[n]
    return n == h


def loop_nodes(dg, h, latches):
    """The loop of ``h`` in ``networkx`` graph ``dg``: the nodes reachable from ``h`` that
    reach a latch without ``h``."""
    body = dg.subgraph(nx.descendants(dg, h) - {h})
    return {h}.union(latches, *(nx.ancestors(body, u) for u in latches if u != h))


def new_ids():
    """A node id counter."""
    return itertools.count()
