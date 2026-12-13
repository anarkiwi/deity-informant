"""The dataflow solver: a fixpoint of a transfer over a :class:`.graph.Graph` (docs/flow.md).

``transfer(n, state)`` gives ``[(tag, out)]``, one out-state per form of node ``n`` (tag
``"return"``: a return to its callers); ``refine(n, tag, q, out, state)`` the state on the edge
to ``q``, None where it is infeasible.
"""

from __future__ import annotations

import collections
import heapq
from dataclasses import dataclass, field

__all__ = ["Result", "Summaries", "solve"]


@dataclass
class Summaries:
    """Calls by callee summaries: ``enter(state)`` starts a callee, ``leave(state, exit, f)``
    returns from callee ``f``'s joined ``exit`` to a caller in ``state``, ``unknown(state)``
    returns from a call of no modelled callee."""

    enter: object
    leave: object
    unknown: object


def _same(_n, _tag, _q, out, _s):
    """No refinement: an edge takes the out-state."""
    return out


@dataclass
class Result:  # pylint: disable=too-many-instance-attributes
    """A fixpoint: ``IN`` per reached node, ``exit`` per callee, ``stats`` per node its steps."""

    IN: dict
    exit: dict = field(default_factory=dict)
    stats: collections.Counter = field(default_factory=collections.Counter)
    transfer: object = None
    refine: object = _same
    join: object = None

    def edge(self, n, q):
        """The state on the edge from ``n`` to ``q``, joined over ``n``'s forms; None where
        no form takes it."""
        got = None
        for tag, out in self.transfer(n, self.IN[n]):
            s = self.refine(n, tag, q, out, self.IN[n])
            if s is not None:
                got = s if got is None else self.join(got, s)
        return got


class _Run:  # pylint: disable=too-many-instance-attributes
    """One solve's worklist."""

    def __init__(self, g, lattice, transfer, refine, calls, order, widen):
        self.g, self.lat, self.transfer, self.refine = g, lattice, transfer, refine
        self.calls, self.order, self.widen = calls, order, widen
        self.IN, self.exit, self.stats = {}, {}, collections.Counter()
        self.nodes = frozenset(g.nodes)
        self.work, self.queued = collections.deque() if order == "fifo" else [], set()
        self.callers = collections.defaultdict(set)
        for n, (callees, _) in g.calls.items():
            for f in callees:
                self.callers[f].add(n)

    def push(self, n):
        """Queue node ``n``: once at a time but in ``lifo``, a stack of every change."""
        if self.order == "lifo":
            self.work.append(n)
        elif n not in self.queued:
            self.queued.add(n)
            if self.order == "rpo":
                heapq.heappush(self.work, (self.g.index.get(n, len(self.g.index)), n))
            else:
                self.work.append(n)

    def pop(self):
        """The next node to step."""
        if self.order == "lifo":
            return self.work.pop()
        n = heapq.heappop(self.work)[1] if self.order == "rpo" else self.work.popleft()
        self.queued.discard(n)
        return n

    def join(self, n, old, s):
        """``old`` joined with ``s`` at node ``n``, widened at a loop head where widening."""
        if old is None:
            return s
        new = self.lat.join(old, s)
        return self.lat.widen(old, new) if self.widen and n in self.g.heads else new

    def put(self, n, s):
        """Join ``s`` into node ``n``'s state, queueing it on a change."""
        if s is None or n not in self.nodes:
            return
        old = self.IN.get(n)
        new = self.join(n, old, s)
        if old is not None and new == old:
            return
        self.IN[n] = new
        self.push(n)

    def returned(self, n, s):
        """The state at call ``n``'s return node from the state ``s`` before it."""
        callees, _ = self.g.calls[n]
        if not callees or any(f not in self.nodes for f in callees):
            return self.calls.unknown(s)
        got = None
        for f in callees:
            e = self.exit.get(f)
            if e is not None:
                r = self.calls.leave(s, e, f)
                got = r if got is None else self.lat.join(got, r)
        return got

    def leave(self, f, s):
        """Join ``s`` into callee ``f``'s exit; only on a change requeue its callers' returns."""
        old = self.exit.get(f)
        new = s if old is None else self.lat.join(old, s)
        if old is not None and new == old:
            return
        self.exit[f] = new
        for q in self.callers[f]:
            if q in self.IN:
                self.put(self.g.calls[q][1], self.returned(q, self.IN[q]))

    def step(self, n):
        """Propagate node ``n``'s state along its edges."""
        self.stats[n] += 1
        s, g = self.IN[n], self.g
        if n in g.calls:
            callees, ret = g.calls[n]
            for f in callees:
                self.put(f, self.calls.enter(s))
            self.put(ret, self.returned(n, s))
            return
        for tag, out in self.transfer(n, s):
            if tag == "return":
                for f in g.rets[n]:
                    self.leave(f, out)
                continue
            for q in g.succ.get(n, ()):
                self.put(q, self.refine(n, tag, q, out, s))

    def run(self, init, orphan):
        """Step to the fixpoint from ``init``; then, while some node no reached node leads to
        is unreached, again from ``orphan`` at each such node."""
        for n, s in init.items():
            self.put(n, s)
        while True:
            while self.work:
                self.step(self.pop())
            if orphan is None:
                return
            pred = self.g.pred
            got = [
                n
                for n in self.g.nodes
                if n not in self.IN and not any(p in self.IN for p in pred.get(n, ()))
            ]
            if not got:
                return
            for n in got:
                self.put(n, orphan)


def _rounds(
    g, lattice, transfer, refine, init
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Round-robin in :attr:`Graph.rpo`, each node's state recomputed from its predecessors'
    edges, until a round changes no out-state."""
    IN, out, stats = collections.defaultdict(lambda: lattice.bottom), {}, collections.Counter()
    pred = g.pred
    for n in g.rpo:
        out[n] = [(None, lattice.bottom)]
    changed = True
    while changed:
        changed = False
        for q in g.rpo:
            stats[q] += 1
            s = init.get(q, lattice.bottom)
            for n in pred.get(q, ()):
                for tag, o in out[n]:
                    e = refine(n, tag, q, o, IN[n])
                    if e is not None:
                        s = lattice.join(s, e)
            IN[q] = s
            o = list(transfer(q, s))
            if o != out[q]:
                out[q], changed = o, True
    return IN, stats


def solve(  # pylint: disable=too-many-arguments
    graph,
    lattice,
    transfer,
    init,
    direction="forward",
    *,
    refine=None,
    calls=None,
    widen=False,
    order="rpo",
    orphans=None,
):
    """The fixpoint (:class:`Result`) of ``transfer`` over ``graph`` from ``init`` ``{node:
    state}``, ``direction`` forward or backward, ``calls`` :class:`Summaries`, ``widen`` at
    loop heads, ``order`` rpo, fifo, lifo or rounds, ``orphans`` the state of unreached nodes."""
    if direction == "backward":
        graph = graph.reversed()
    refine = _same if refine is None else refine
    if order == "rounds":
        IN, stats = _rounds(graph, lattice, transfer, refine, init)
        return Result(IN, {}, stats, transfer, refine, lattice.join)
    run = _Run(graph, lattice, transfer, refine, calls, order, widen)
    run.run(init, orphans)
    return Result(run.IN, run.exit, run.stats, transfer, refine, lattice.join)
