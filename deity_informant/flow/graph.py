"""The program graphs the dataflow solver runs over (docs/flow.md, *Graphs*).

A :class:`Graph` holds nodes, each node's forms, its successors, the entries, the calls (a
call node's callees and return node), the returns and each callee's ``maydef`` registers.
"""

from __future__ import annotations

import collections
from functools import cached_property

from jennings import isa

from .semantics import of, role

RETURNS = ("rts", "rti")

__all__ = ["Graph", "UnionFind", "branch_target", "operand"]


def branch_target(pc, opd):
    """The taken target of a branch at ``pc`` of offset ``opd``, None where it is unknown."""
    return None if opd is None else (pc + 2 + (opd - 256 if opd > 127 else opd)) & 0xFFFF


def operand(mem, pc, n, fixed):
    """The operand of an ``n``-byte instruction at ``pc``, None where a byte is not ``fixed``."""
    if n == 1 or not all(fixed(pc + k) for k in range(1, n)):
        return None
    return mem[pc + 1] if n == 2 else mem[pc + 1] | mem[pc + 2] << 8


class Graph:  # pylint: disable=too-many-instance-attributes
    """Nodes in order with their ``forms`` and ``succ``; ``entries``; ``calls`` ``{node:
    (callees, return node)}``; ``rets`` ``{node: callees}``; ``maydef`` ``{callee: regs}``."""

    def __init__(
        self, nodes, succ, entries, forms=None, calls=None, rets=None, maydef=None
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self.nodes = list(nodes)
        self.succ = succ
        self.entries = list(entries)
        self.forms = forms if forms is not None else {}
        self.calls = calls or {}
        self.rets = rets or {}
        self.maydef = maydef or {}
        self.exits = frozenset()

    def reversed(self):
        """The graph of the reversed edges (calls as edges, each node's a set), every node an
        entry."""
        pred = collections.defaultdict(set)
        for n in self.nodes:
            for q in self.out(n):
                pred[q].add(n)
        return Graph(self.nodes, pred, self.nodes, self.forms)

    def out(self, n):
        """Every node ``n`` leads to: its successors, then a call's callees and return node."""
        if n in self.calls:
            callees, ret = self.calls[n]
            return [*self.succ.get(n, ()), *callees, ret]
        return self.succ.get(n, ())

    @cached_property
    def pred(self):
        """``{node: [node]}``: the nodes leading to each (:meth:`out`)."""
        pred = collections.defaultdict(list)
        for n in self.nodes:
            for q in self.out(n):
                pred[q].append(n)
        return pred

    @cached_property
    def rpo(self):
        """The nodes in reverse postorder of a depth-first walk from each entry (every entry a
        root), those it misses after them in node order."""
        order, seen = [], set(self.entries)
        for h in self.entries:
            stack = [(h, iter(self.out(h)))]
            while stack:
                n, it = stack[-1]
                q = next(it, None)
                if q is None:
                    order.append(n)
                    stack.pop()
                elif q not in seen:
                    seen.add(q)
                    stack.append((q, iter(self.out(q))))
        return order[::-1] + [n for n in self.nodes if n not in seen]

    @cached_property
    def index(self):
        """``{node: position in rpo}``."""
        return {n: i for i, n in enumerate(self.rpo)}

    @cached_property
    def heads(self):
        """The loop heads: targets of an edge from no earlier node in :attr:`rpo`."""
        ix = self.index
        return frozenset(q for n in self.nodes for q in self.out(n) if q in ix and ix[q] <= ix[n])

    def block(self, n):
        """The straight run through node ``n``: back while each node is its one predecessor's
        one successor, then on likewise, a cycle once round."""
        pred = self.pred

        def straight(a, b):
            return list(self.out(a)) == [b] and pred.get(b) == [a]

        head = n
        while len(pred.get(head, ())) == 1 and straight(pred[head][0], head):
            head = pred[head][0]
            if head == n:
                break
        run, q = [head], head
        while len(self.out(q)) == 1 and straight(q, self.out(q)[0]):
            q = self.out(q)[0]
            if q == head:
                break
            run.append(q)
        return run

    @cached_property
    def blocks(self):
        """``{head: [node]}``: the straight runs (:meth:`block`) covering the nodes."""
        out, seen = {}, set()
        for n in self.nodes:
            if n not in seen:
                run = self.block(n)
                seen.update(run)
                out.setdefault(run[0], run)
        return out

    @classmethod
    def of_lift(
        cls, image, starts, constant, jumps, sets, funcs, entries
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        """``(graph, consts)`` of a lift: its instruction ``starts`` decoded from ``image``, a
        byte not ``constant`` taking the opcodes ``sets`` gives it (unknown where none), the
        computed transfers ``jumps``; each ``JSR`` a call returning past it, ``funcs``'
        ``maydef``; ``consts`` the instructions' ``constant`` bytes."""
        mem, constant, jumps = bytes(image), frozenset(constant), dict(jumps or {})
        forms, succ, calls, consts = {}, {}, {}, {}
        for pc in sorted(starts):
            ops = [mem[pc]] if pc in constant else sorted((sets or {}).get(pc, ()))
            got, nxt = [], []
            for op in ops or [mem[pc]]:
                r = role(op)
                opd = operand(mem, pc, r.len, constant.__contains__)
                form = (r.mn, r.mode, opd) if ops else ("?", "impl", None)
                got.append(form)
                consts.update((a, mem[a]) for a in range(pc, pc + r.len) if a in constant)
                if r.ctrl[0] == "jsr" and ops:
                    targets = [opd] if opd is not None and pc not in jumps else jumps.get(pc, [])
                    calls[pc] = (sorted(set(targets)), (pc + 3) & 0xFFFF)
                    continue
                nxt += (
                    _flow(pc, r, opd, jumps) if ops else [(pc + r.len) & 0xFFFF, *jumps.get(pc, ())]
                )
            forms[pc], succ[pc] = sorted(set(got)), sorted(set(nxt))
        may = collections.defaultdict(set)
        for fn in funcs:
            regs = fn.get("maydef")
            may[fn["pc"]] |= {0, 1, 2} if regs is None else {r for r in regs if r < 3}
        g = cls(sorted(forms), succ, sorted(set(entries)), forms, calls, {}, dict(may))
        g.rets = _returns(g, jumps)
        return g, consts

    @classmethod
    def of_facts(cls, P):
        """The certified runs' graph of :class:`deity_informant.extents.Program` ``P``: each
        executed instruction in each form its fetches held, over the executed edges, its
        ``exits`` the instructions ending a call (``RTS``, ``RTI``, ``BRK``) with no edge."""
        forms = {}
        for pc, fs in P.insn.items():
            got = []
            for v in fs:
                n = isa.MODE_LEN[v["mode"]]
                got.append((v["mn"], v["mode"], operand(P.mem, pc, n, lambda a: a not in P.stored)))
            forms[pc] = sorted(set(got))
        succ = {pc: sorted(qs) for pc, qs in P.succ.items()}
        g = cls(list(P.insn), succ, list(P.entries), forms)
        g.exits = frozenset(
            pc
            for pc, v in P.insn.items()
            if not P.succ.get(pc) and of(v[0]["mn"], v[0]["mode"]).ctrl[0] in (*RETURNS, "brk")
        )
        return g

    def called(self):
        """This graph of executed edges with its calls modelled: each ``JSR`` of one executed
        target a call of it returning past it, each ``RTS`` its bodies reach a return, where
        every edge the runs take from each such return reaches a return node of a caller of a
        callee reaching it (else that callee's calls stay edges); each callee's ``maydef`` the
        registers its body and its callees' may write."""
        forms, succ = self.forms, self.succ

        def ctrl(pc):
            kinds = {of(mn, mode).ctrl[0] for mn, mode, _ in forms.get(pc, ())}
            return kinds.pop() if len(kinds) == 1 else None

        rts = {pc for pc in self.nodes if ctrl(pc) == "rts"}
        calls = {
            pc: ([opd], (pc + 3) & 0xFFFF)
            for pc in self.nodes
            if ctrl(pc) == "jsr"
            and len(forms[pc]) == 1
            and (opd := forms[pc][0][2]) is not None
            and list(succ.get(pc, ())) == [opd]
        }
        while True:
            g = Graph(
                self.nodes,
                {pc: [] if pc in rts or pc in calls else qs for pc, qs in succ.items()},
                self.entries,
                forms,
                calls,
            )
            g.rets = _returns(g, {})
            if any(pc not in rts for pc in g.rets):
                bad = {f for pc in g.rets if pc not in rts for f in g.rets[pc]}
            else:
                bad = {
                    f
                    for pc, fs in g.rets.items()
                    if not set(succ.get(pc, ()))
                    <= {calls[q][1] for q in calls if calls[q][0][0] in fs}
                    for f in fs
                }
            if not bad:
                break
            calls = {q: c for q, c in calls.items() if c[0][0] not in bad}
        for pc in rts - set(g.rets):
            g.succ[pc] = list(succ.get(pc, ()))
        g.maydef = _maydef(g)
        g.exits = self.exits
        return g

    @classmethod
    def of_ir(cls, fn):
        """The block graph of lifted function ``fn`` (``fn["blocks"]``, :mod:`.cgen.emit`):
        a block falls through to the next unless it ends in a branch, a return, an indirect
        branch (to its table's blocks), a call that never returns or a trap."""
        blocks = fn["blocks"]
        succ = {}
        for b, blk in enumerate(blocks):
            nxt, ends = [], False
            for op in blk["ops"]:
                name = op[0]
                if name in ("BRANCH", "CBRANCH"):
                    nxt.append(op[3])
                    if name == "BRANCH":
                        ends = True
                        break
                elif name == "BRANCHIND":
                    nxt += [blk_ for _, blk_ in fn["tables"][op[3]]]
                    ends = True
                    break
                elif name == "RETURN" or (
                    name == "CALLOTHER" and op[3] not in ("codechk", "objchk")
                ):
                    ends = True
                    break
            if not ends:
                nxt.append(b + 1)
            succ[b] = [q for q in nxt if q < len(blocks)]
        return cls(range(len(blocks)), succ, [0] if blocks else [])


def _flow(pc, r, opd, jumps):
    """The successors of an instruction of role ``r`` at ``pc`` but calls and returns."""
    more = list(jumps.get(pc, ()))
    kind = r.ctrl[0]
    if kind == "br":
        return [(pc + 2) & 0xFFFF, *([] if opd is None else [branch_target(pc, opd)]), *more]
    if kind == "jmp":
        return [opd] if opd is not None else more
    if kind in ("jmpind", "jsr", "rts", "rti", "brk", "jam"):
        return more
    return [(pc + r.len) & 0xFFFF]


def _returns(g, jumps):
    """Per return instruction (no computed transfer) the callees whose bodies reach it."""
    rets = collections.defaultdict(set)
    for f in {f for callees, _ in g.calls.values() for f in callees}:
        seen, todo = {f}, [f]
        while todo:
            pc = todo.pop()
            if pc not in g.forms:
                continue
            if pc not in jumps and any(
                of(mn, mode).ctrl[0] in RETURNS for mn, mode, _ in g.forms[pc]
            ):
                rets[pc].add(f)
            nxt = [g.calls[pc][1]] if pc in g.calls else g.succ.get(pc, ())
            for q in nxt:
                if q not in seen:
                    seen.add(q)
                    todo.append(q)
    return dict(rets)


def _maydef(g):
    """``{callee: registers}`` of ``g``'s calls: the indexes (A 0, X 1, Y 2) of the registers
    an instruction its body reaches, or a callee it calls, may write."""
    body = {}
    for f in {f for callees, _ in g.calls.values() for f in callees}:
        seen, todo, regs, inner = {f}, [f], set(), set()
        while todo:
            pc = todo.pop()
            if pc in g.calls:
                inner.update(g.calls[pc][0])
                nxt = [g.calls[pc][1]]
            else:
                for mn, mode, _ in g.forms.get(pc, ()):
                    regs |= {i for i, r in enumerate("AXY") if r in of(mn, mode).writes}
                nxt = g.succ.get(pc, ())
            for q in nxt:
                if q not in seen:
                    seen.add(q)
                    todo.append(q)
        body[f] = (regs, inner)
    may = {f: set(regs) for f, (regs, _) in body.items()}
    changed = True
    while changed:
        changed = False
        for f, (_, inner) in body.items():
            got = may[f].union(*(may.get(c, {0, 1, 2}) for c in inner))
            if got != may[f]:
                may[f], changed = got, True
    return may


class UnionFind:
    """Union-find with offsets: ``find(v)`` is ``(root, d)`` with ``v`` at offset ``d`` of the
    root's region; ``union(a, b, d)`` places ``b`` at offset ``d`` of ``a``."""

    def __init__(self):
        self.parent = {}

    def find(self, v):
        """``(root, offset)`` of ``v``."""
        p, d = self.parent.get(v, (v, 0))
        if p == v:
            return v, 0
        r, e = self.find(p)
        self.parent[v] = (r, d + e)
        return r, d + e

    def union(self, a, b, d=0):
        """Merge; False when ``b`` is already in ``a``'s region at another offset."""
        (ra, da), (rb, db) = self.find(a), self.find(b)
        if ra == rb:
            return db - da == d
        if da + d - db >= 0:
            self.parent[rb] = (ra, da + d - db)
        else:
            self.parent[ra] = (rb, db - da - d)
        return True

    def groups(self, items):
        """``{root: {item: offset}}`` over ``items``."""
        out = collections.defaultdict(dict)
        for v in items:
            r, d = self.find(v)
            out[r][v] = d
        return dict(out)
