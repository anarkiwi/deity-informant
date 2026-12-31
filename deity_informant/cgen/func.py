"""A function of the optimized MLIR: the intervals and points of its values, its addresses,
what its operations may touch, and the copy index carried through it."""

from __future__ import annotations

import operator
import re
from collections import Counter

import networkx as nx
import numpy as np
from deity_informant_analysis import strided
from deity_informant_6502.isa import addressing
from deity_informant_emitc.ir import type_list

from . import mlir, regions
from .mlir import Op

BINOP = {
    "arith.addi": "+",
    "arith.subi": "-",
    "arith.muli": "*",
    "arith.divui": "/",
    "arith.remui": "%",
    "arith.andi": "&",
    "arith.ori": "|",
    "arith.xori": "^",
    "arith.shli": "<<",
    "arith.shrui": ">>",
}


#: Operations on signed operands, printed on ``intN_t`` casts.
SIGNED = {"arith.shrsi": ">>", "arith.divsi": "/", "arith.remsi": "%"}


#: ``min``/``max``: the predicate under which each picks its first operand.
MINMAX = {"arith.maxui": 8, "arith.minui": 6, "arith.maxsi": 4, "arith.minsi": 2}


def twos(v, width):
    """``v`` of ``width`` bits read as two's complement."""
    half = 1 << (width - 1)
    return (v ^ half) - half


#: The lift's checks: calls computing a value with no effect.
CHECKS = ("@codechk",)


def meet(a, b):
    """The intersection of intervals ``a`` and ``b`` (``a`` where they do not meet)."""
    return strided.meet(a, b) or a


NUMPY = {
    "arith.addi": operator.add,
    "arith.subi": operator.sub,
    "arith.muli": operator.mul,
    "arith.divui": operator.floordiv,
    "arith.remui": operator.mod,
    "arith.andi": operator.and_,
    "arith.ori": operator.or_,
    "arith.xori": operator.xor,
}


NUMPY_CMP = {
    0: operator.eq,
    1: operator.ne,
    2: operator.lt,
    3: operator.le,
    4: operator.gt,
    5: operator.ge,
    6: operator.lt,
    7: operator.le,
    8: operator.gt,
    9: operator.ge,
}


LOOP_STEPS = 256


#: Most values :meth:`Func.points` follows.
POINTS = 16


class Unknown(Exception):
    """A value depends on something other than the given block arguments."""


CASTS = {"arith.extui", "arith.index_castui", "arith.index_cast", "arith.trunci"}


REMAT = {"arith.constant", "ub.poison", "memref.get_global"}


#: The value ``x`` takes when ``op(x, c)`` is ``k``, for the invertible operations.
OFFSETS = {
    "arith.addi": lambda k, c: k - c,
    "arith.subi": lambda k, c: k + c,
    "arith.xori": lambda k, c: k ^ c,
}


STEPS = ("arith.addi", "arith.subi")


#: The pure operations whose intervals :meth:`Func.iv` derives from their operands'.
DERIVED = CASTS | set(BINOP) | set(SIGNED) | set(MINMAX) | {"arith.select", "arith.extsi"}


#: A ``cmpi`` predicate with its operands swapped, and negated.
SWAPPED = {0: 0, 1: 1, 2: 4, 3: 5, 4: 2, 5: 3, 6: 8, 7: 9, 8: 6, 9: 7}


NEGATED = {0: 1, 1: 0, 2: 5, 3: 4, 4: 3, 5: 2, 6: 9, 7: 8, 8: 7, 9: 6}


def solution(pred, n, width):
    """The interval ``(lo, hi)`` of the ``width``-bit ``x`` for which ``x pred n`` holds, or
    None where it is no interval (``!=``, or a signed range across the sign bit)."""
    top, half = (1 << width) - 1, 1 << (width - 1)
    if pred in (2, 3, 4, 5):
        k = twos(n, width)
        lo, hi = {2: (-half, k - 1), 3: (-half, k), 4: (k + 1, half - 1), 5: (k, half - 1)}[pred]
        return (lo & top, hi & top) if lo <= hi and (lo < 0) == (hi < 0) else None
    return {0: (n, n), 6: (0, n - 1), 7: (0, n), 8: (n + 1, top), 9: (n, top)}.get(pred)


def _resolve(sub, v):
    """``v`` through the substitution ``sub`` to a value it does not replace."""
    while v in sub:
        v = sub[v]
    return v


def held_runs(addrs):
    """The runs ``[(lo, hi)]`` (inclusive) of the ascending addresses ``addrs``."""
    out = []
    for a in addrs:
        if out and out[-1][1] + 1 == a:
            out[-1] = (out[-1][0], a)
        else:
            out.append((a, a))
    return out


def is_write(o):
    """Whether ``o`` writes memory: a store or an ``io_write`` call."""
    return o.name == "memref.store" or o.prop("callee") == "@io_write"


def site_pc(o):
    """The instruction ``o`` was emitted for, of an instance call (no instruction's) its copy's
    entry (its ``site``); None where it has neither."""
    return o.pc or (o.name == "func.call" and o.prop("site") and o.int_prop("site")) or None


class Found:
    """What the functions of a module cached of their intervals while one was assumed."""

    def __init__(self):
        self.made = None

    def keep(self, cache, key, val):
        """``val``, kept in ``cache`` at ``key``; under an assumption, until it fails."""
        cache[key] = val
        if self.made is not None:
            self.made.append((cache, key))
        return val

    def assuming(self, held):
        """Whether ``held()`` finds an assumed interval true; where not, everything kept while
        finding out is dropped, as it may rest on the assumption."""
        outer, self.made = self.made, []
        ok = held()
        made, self.made = self.made, outer
        if not ok:
            for cache, key in made:
                cache.pop(key, None)
        elif outer is not None:
            outer += made
        return ok


class Func(mlir.Values):  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """One ``func.func`` of the optimized module: its values, their ranges and uses."""

    def __init__(self, op, mod):
        self.op, self.mod = op, mod
        self.name = op.prop("sym_name")
        self.block_of = {b.name: b for b in op.regions[0]}
        self.found = Found() if mod is None else mod.found
        self.ivs = self.ivs0 = {}
        self.kparam, self.kvals, self.ktabs, self.kmemo, self.kiv = None, None, {}, {}, {}
        self.knowns, self.symbols = {}, None
        super().__init__(op.regions[0])
        self.idom = self.dominators()
        #: The places in the register file of its parameters and results.
        self.takes, self.gives = (
            list(range(len(x))) for x in (self.blocks[0].args, self.results())
        )

    @property
    def private(self):
        """Whether this is a lifted function kept as a call, not an entry."""
        return self.op.prop("sym_visibility") == "private"

    def yields(self):
        """Make an entry return nothing: its caller takes no register."""
        for o in self.walk():
            if o.name == "func.return":
                o.args, o.types = [], ((), ())
        self.op.props = re.sub(
            r"(function_type = \(.*?\) -> )(\(.*?\)|[^,]+)", r"\1()", self.op.props
        )
        self.reindex()

    def results(self):
        """The result types of the function."""
        ft = self.op.prop("function_type")
        return type_list(ft.split("->", 1)[1])

    def index(self):
        super().index()
        self.contexts, self.preds, self.kmemo = {}, None, {}
        self.edge_args, self.latches, self.sinks = {}, {}, {}
        self.globals, self.flags, self.addr_edges = set(), set(), set()
        for o in self.walk():
            if o.name == "memref.get_global" and o.prop("name") == "@G":
                self.symbols = o.res[0]
            elif o.name == "memref.get_global":
                self.globals.add(o.res[0])
            elif o.name == "cf.switch" and o.types[0][0] == "i16":
                self.flags.add(o.args[0])

    def reindex(self):
        """Record definitions, types and uses again after operations were rewritten: every
        interval of the module is found again (:meth:`Module.forget`)."""
        self.index()
        self.mod.forget()

    def forget(self):
        """Drop the intervals found, per value, per instance index, per block and the
        constants loads read by them."""
        self.ivs = self.ivs0 = {}
        self.kiv, self.contexts, self.knowns = {}, {}, {}

    def iv0(self, v):
        """The interval of value ``v`` in no context (no instance index, no block): what
        another function's interval or a cached fact may read, whichever context this
        function's intervals are switched to (:meth:`kivs`, :meth:`iv_at`)."""
        if self.ivs is self.ivs0:
            return self.iv(v)
        saved, self.ivs = self.ivs, self.ivs0
        try:
            return self.iv(v)
        finally:
            self.ivs = saved

    def instance(self, kpos):
        """Take block argument ``kpos`` as the instance index when every call site passes
        a constant for it: its values are ``kvals``."""
        sites = self.mod.sites.get(self.name) or ()
        vals = [f.const_of(o.args[kpos]) for f, o in sites]
        if vals and None not in vals:
            self.kparam = self.blocks[0].args[kpos][0]
            self.kvals = np.array(sorted({v & 0xFF for v in vals}), dtype=np.int64)

    def kvec(self, v):
        """The value of ``v`` for each instance index (``kvals``) when it depends on the
        index alone, else None."""
        if self.kparam is None:
            return None
        try:
            r = self.evaluate(v, {self.kparam: self.kvals}, self.kmemo)
        except Unknown:
            return None
        return np.broadcast_to(r, self.kvals.shape)

    def kivs(self, v):
        """The interval of ``v`` for each instance index, or None outside an instance."""
        if self.kparam is None:
            return None
        saved, out = self.ivs, []
        try:
            for k in self.kvals.tolist():
                self.ivs = self.kiv.setdefault(k, {self.kparam: (k, k)})
                out.append(self.iv(v))
        finally:
            self.ivs = saved
        return out

    def values(self, v, env):
        """:meth:`evaluate` of ``v`` over the values ``env``, or None where it reads others."""
        try:
            return self.evaluate(v, env, {})
        except (Unknown, IndexError):
            return None

    def after(self, a, b):
        """Whether operation ``b`` runs after ``a`` on every path: later in its block, or in a
        block ``a``'s block dominates."""
        (ba, ia), (bb, ib) = self.where[id(a)], self.where[id(b)]
        return ib > ia if ba is bb else self.dominates(ba.name, bb.name)

    def kfold(self):
        """Give each value computed from the instance index alone (not a condition: a
        condition of the index alone tests such a value) one definition at the entry per
        distinct set of per-index values: the least value plus a ``arith.kfam`` of the index,
        8 bits wide where the offsets fit, which prints as ``base + k`` where it steps by one
        with the index, else as a constant table."""
        if self.kparam is None:
            return
        self.kmerge()
        new = {}
        self.mark_addresses()
        for o in list(self.walk()):
            if (
                len(o.res) == 1
                and self.types[o.res[0]] not in ("index", "i1")
                and self.kvec(o.res[0]) is not None
            ):
                continue
            for i, a in enumerate(o.args):
                t = self.types.get(a)
                if a == self.kparam or t not in ("i8", "i16"):
                    continue
                vec = self.kvec(a)
                if vec is None or (vec == self.kvals).all() or self.const_of(a) is not None:
                    continue
                o.args[i] = self.kdefine(t, vec, new, o.pc, (id(o), i) in self.addr_edges)
        if new:
            self.prepend(new)
            self.reindex()

    def kedges(self, blk):
        """Per instance index the edge ``(terminator id, case)`` into block ``blk`` that the
        index takes from ``blk``'s immediate dominator (None where it does not reach
        ``blk``), when the index alone decides every branch on the way; else None."""
        top = self.idom.get(blk)
        if top is None or top == blk:
            return None
        out = []
        for k in self.kvals.tolist():
            env, memo, b, seen, edge = {self.kparam: np.int64(k)}, {}, top, set(), None
            while b not in seen:
                seen.add(b)
                term = self.block_of[b].ops[-1]
                es = term.edges()
                if not es:
                    break
                try:
                    c = int(self.evaluate(term.args[0], env, memo)) if len(es) > 1 else None
                except Unknown:
                    return None
                if term.name == "cf.cond_br":
                    e = es[0] if c else es[1]
                elif term.name == "cf.switch":
                    e = next((x for x in es[1:] if x[2] == c), es[0])
                else:
                    e = es[0]
                if e[0] == blk:
                    edge = (id(term), e[2])
                    break
                b = e[0]
            else:
                return None
            out.append(edge)
        return out

    def kshape(self, v, blk, memo):
        """The form of value ``v`` as seen from block ``blk``: ``("k", v)`` where it depends on
        the instance index alone, ``("op", op, args)`` of a pure operation's operands' forms
        (an equality of a difference with zero read as the equality of its operands), else
        ``("v", v)`` where it is defined where ``blk`` is dominated; None otherwise (``memo``
        holds the forms made)."""
        if v not in memo:
            memo[v] = self.kform(v, blk, memo)
        return memo[v]

    def kform(self, v, blk, memo):
        """:meth:`kshape` of ``v``, made."""
        if self.types.get(v) in ("i8", "i16") and self.kvec(v) is not None:
            return ("k", v)
        d = self.defs.get(v)
        if d is None or len(d.res) != 1 or not d.name.startswith("arith."):
            home = self.arg_block[v].name if d is None else self.where[id(d)][0].name
            return ("v", v) if self.dominates(home, blk) else None
        args = d.args
        if d.name == "arith.cmpi" and d.int_prop("predicate") in (0, 1):
            x = self.defs.get(args[0])
            if x is not None and x.name == "arith.subi" and self.const_of(args[1]) == 0:
                args = x.args
        forms = [self.kshape(a, blk, memo) for a in args]
        return None if None in forms else ("op", d, forms)

    def kunify(self, forms, blk, entry, made):
        """The value of the per-index ``forms`` (``[(index position, form)]``) alike up to
        their per-index leaves: a value they share, the per-index leaves' values chosen by the
        index (a constant where they agree, else an ``arith.kfam`` among the entry's new
        operations ``entry``) or the operation of those, appended to ``made`` (``blk``'s new
        operations); None where they differ."""
        kinds = {f[0] for _, f in forms}
        if len(kinds) != 1:
            return None
        kind = kinds.pop()
        if kind != "op" and len({f[1] for _, f in forms}) == 1:
            return forms[0][1][1]
        if kind == "v":
            return None
        if kind == "k":
            t = self.types[forms[0][1][1]]
            if any(self.types[f[1]] != t for _, f in forms):
                return None
            vec = np.zeros(len(self.kvals), dtype=np.int64)
            vec[:] = self.kvec(forms[0][1][1])[forms[0][0]]
            for i, f in forms:
                vec[i] = self.kvec(f[1])[i]
            if (vec == vec[0]).all():
                props = f"value = {vec[0]} : {t}"
                return self.kop(entry, "arith.constant", [], t, None, props, prefix="%m")
            offs = tuple(vec.tolist())
            return self.kop(entry, "arith.kfam", [self.kparam], t, None, offs=offs, prefix="%m")
        d, args = forms[0][1][1], []
        if all(f[1] is d for _, f in forms) and self.dominates(self.where[id(d)][0].name, blk):
            return d.res[0]
        if len({(f[1].name, f[1].props, len(f[2])) for _, f in forms}) != 1:
            return None
        for j in range(len(forms[0][1][2])):
            a = self.kunify([(i, f[2][j]) for i, f in forms], blk, entry, made)
            if a is None:
                return None
            args.append(a)
        res = f"%m{len(self.defs)}.{len(made)}"
        made.append(Op(d.name, [res], args, d.props, [], d.types, pc=d.pc))
        self.types[res] = d.types[1][0]
        return res

    def kmerge(self):
        """Read each block argument the instance index alone chooses (every edge into its
        block decided by the index from the block's immediate dominator, none a back edge)
        whose values on those edges are alike up to per-index values, as the operation of
        the values the index chooses: a compare some copies have (``CMP #k``) and the others'
        zero test are then one compare with a per-copy value, ``v == k`` or a constant
        table, as each copy's code compares."""
        sub, entry = {}, {}
        for blk in self.blocks[1:]:
            srcs = [self.arg_src.get(v, []) for v, _ in blk.args]
            if not blk.args or any(
                self.dominates(blk.name, o.parent.name) for ss in srcs for o, _, _ in ss
            ):
                continue
            edges = self.kedges(blk.name)
            if edges is None:
                continue
            made, memo = [], {}
            for (v, _), ss in zip(blk.args, srcs):
                by = {(id(o), case): o.args[i] for o, i, case in ss}
                if len(by) < 2:
                    continue
                forms = [
                    (i, self.kshape(by[e], blk.name, memo)) for i, e in enumerate(edges) if e in by
                ]
                if not forms or any(f is None for _, f in forms):
                    continue
                n = len(made)
                r = self.kunify(forms, blk.name, entry, made)
                if r is None or r == v:
                    del made[n:]
                else:
                    sub[v] = r
            blk.ops[0:0] = made
            for o in made:
                o.parent = blk
        if not sub:
            return
        self.prepend(entry)
        self.substitute(sub)
        self.reindex()

    def kdefine(self, t, vec, out, pc, address):
        """The value ``vec`` (per instance index) of type ``t`` as new operations ``out``: the
        least value split off a 16-bit one or an ``address`` (it prints relative to its
        region), the rest from the index."""
        lo = int(vec.min()) if address or t == "i16" else 0
        offs = vec - lo
        kt = "i8" if offs.max() <= 0xFF else t
        if (offs == self.kvals).all():
            kt, name = self.types[self.kparam], self.kparam
        else:
            name = self.kop(out, "arith.kfam", [self.kparam], kt, pc, offs=tuple(offs.tolist()))
        if kt != t:
            name = self.kop(out, "arith.extui", [name], t, pc)
        if lo:
            c = self.kop(out, "arith.constant", [], t, pc, props=f"value = {lo} : {t}")
            name = self.kop(out, "arith.addi", [c, name], t, pc)
        return name

    def kop(self, out, name, args, t, pc, props="", offs=None, prefix="%k"):
        """The result of operation ``name`` of ``args`` (type ``t``) among the new operations
        ``out`` (``{key: op}``), added unless there (``offs``: an ``arith.kfam``'s values),
        named ``prefix`` and its number."""
        key = (name, tuple(args), t, props, offs)
        if key not in out:
            res = f"{prefix}{len(out)}"
            if offs is not None:
                self.ktabs[res] = tab = np.zeros(int(self.kvals.max()) + 1, dtype=np.int64)
                tab[self.kvals] = offs
            self.types[res] = t
            types = (tuple(self.types[a] for a in args), (t,))
            out[key] = Op(name, [res], list(args), props, [], types, pc=pc)
        return out[key].res[0]

    def substitute(self, sub):
        """Replace every operand ``a`` in ``sub`` by what it resolves to."""
        for o in self.walk():
            o.args = [_resolve(sub, a) for a in o.args]

    def pred_counts(self):
        """Each block's number of predecessor edges, kept until the next :meth:`index`."""
        if self.preds is None:
            self.preds = Counter(s for b in self.blocks for s in b.ops[-1].succs)
        return self.preds

    def prepend(self, new):
        """Put the new operations ``new`` (``{key: op}``) first in the entry block."""
        self.insert(self.blocks[0], list(new.values()))

    def insert(self, blk, ops, at=0):
        """Put the new single-result operations ``ops`` at ``at`` in block ``blk``, recording
        their definitions, uses and the block's positions."""
        blk.ops[at:at] = ops
        for i, o in enumerate(blk.ops):
            self.where[id(o)] = (blk, i)
        for o in ops:
            o.parent = blk
            self.defs[o.res[0]] = o
            for a in o.args:
                self.uses[a] = self.uses.get(a, 0) + 1
                self.users.setdefault(a, []).append(o)

    def return_columns(self):
        """One tuple per result, over exits reachable without passing through a trap."""
        exits, seen, todo = [], set(), [self.blocks[0].name]
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            block = self.block_of[name]
            if self.traps(block):
                continue
            term = block.ops[-1]
            if term.name == "func.return":
                exits.append(term.args)
            else:
                todo.extend(term.succs)
        return tuple(zip(*exits, strict=True))

    def param_of(self, v, through, seen):
        """The index of the parameter value ``v`` always equals, or None: the parameter, a
        block argument every edge gives one, or a call's result its callee returns from the
        parameter (``through``) the call passes one."""
        params = [a for a, _ in self.blocks[0].args]
        if v in params:
            return params.index(v)
        if v in seen:
            return None
        seen.add(v)
        d = self.defs.get(v)
        if d is None:
            srcs = self.arg_src.get(v)
            ps = {self.param_of(o.args[i], through, seen) for o, i, _ in srcs or ()}
            return ps.pop() if len(ps) == 1 else None
        if d.name == "func.call":
            p = through.get(d.prop("callee")[1:], {}).get(d.res.index(v))
            return None if p is None else self.param_of(d.args[p], through, seen)
        return None

    def dominators(self):
        """``{block name: immediate dominator name}``."""
        g = nx.DiGraph()
        g.add_node(self.blocks[0].name)
        for b in self.blocks:
            g.add_edges_from((b.name, s) for s in b.ops[-1].succs)
        return nx.immediate_dominators(g, self.blocks[0].name)

    def context(self, blk):
        """``(ivs, values)`` wherever block ``blk`` runs: ``ivs`` the intervals the branches
        every path to it takes imply (into each block of its dominator chain entered by that
        edge alone) and the other operands' of ``values``, the pure values computed from those
        bounded, whose intervals :meth:`iv` derives from ``ivs``."""
        if blk in self.contexts:
            return self.contexts[blk]
        if self.ivs is not self.ivs0:
            saved, self.ivs = self.ivs, self.ivs0
            try:
                return self.context(blk)
            finally:
                self.ivs = saved
        preds, facts, b = self.pred_counts(), {}, blk
        while (d := self.idom.get(b, b)) != b:
            term = self.block_of[d].ops[-1]
            if preds[b] == 1 and term.name in ("cf.cond_br", "cf.switch"):
                case = next(c for s, _, c in term.edges() if s == b)
                if term.name == "cf.cond_br":
                    self.implied(term.args[0], case, facts)
                elif case is not None:
                    k = case & (1 << self.width(term.args[0])) - 1
                    self.narrow(term.args[0], (k, k), facts)
            b = d
        ivs = {v: meet(self.iv(v), r) for v, r in facts.items()}
        values, work = set(ivs), list(ivs)
        while work:
            for o in self.users.get(work.pop(), ()):
                if o.name in DERIVED and len(o.res) == 1 and o.res[0] not in values:
                    values.add(o.res[0])
                    work.append(o.res[0])
        for v in values - set(ivs):
            for a in self.defs[v].args:
                if a not in values:
                    ivs[a] = self.iv(a)
        self.contexts[blk] = ivs, values
        return ivs, values

    def implied(self, c, holds, facts):
        """Meet into ``facts`` the intervals truth value ``c`` being ``holds`` implies: of the
        operand of a compare with a constant, through its negation and the operands of an
        ``||`` false or an ``&&`` true."""
        d = self.defs.get(c)
        if d is None:
            return
        k = [self.const_of(a) for a in d.args]
        if d.name == "arith.xori" and k[1] is not None and k[1] & 1:
            self.implied(d.args[0], not holds, facts)
        elif d.name == ("arith.andi" if holds else "arith.ori") and self.width(c) == 1:
            for a in d.args:
                self.implied(a, holds, facts)
        elif d.name == "arith.cmpi" and None in k and k != [None, None]:
            pred, x = d.int_prop("predicate"), d.args[k.index(None)]
            pred = pred if k[1] is not None else SWAPPED.get(pred)
            pred = pred if holds else NEGATED.get(pred)
            top = (1 << self.width(x)) - 1
            n = next(v for v in k if v is not None) & top
            r = solution(pred, n, self.width(x))
            if pred == 1:
                lo, hi = self.iv(x)
                r = (lo + 1, hi) if n == lo else (lo, hi - 1) if n == hi else None
            if r is not None and r[0] <= r[1]:
                self.narrow(x, r, facts)

    def narrow(self, v, r, facts):
        """Meet interval ``r`` of value ``v`` into ``facts``, and the interval it gives the value
        ``v`` extends or offsets by a constant (where that does not wrap)."""
        while True:
            facts[v] = meet(facts.get(v, r), r)
            d = self.defs.get(v)
            if d is None:
                return
            if d.name in ("arith.extui", "arith.index_castui"):
                top = (1 << self.width(d.args[0])) - 1
                if r[0] > top:
                    return
                v, r = d.args[0], (r[0], min(r[1], top))
                continue
            k = [self.const_of(a) for a in d.args]
            if d.name not in ("arith.addi", "arith.subi") or k.count(None) != 1:
                return
            j = k.index(None)
            if d.name == "arith.subi" and j:
                return
            off = k[1 - j] if d.name == "arith.addi" else -k[1]
            top = (1 << self.width(v)) - 1
            lo, hi = (r[0] - off) & top, (r[1] - off) & top
            if hi - lo != r[1] - r[0]:
                return
            v, r = d.args[j], (lo, hi)

    def code_iv(self, o):
        """The interval of load ``o`` of an opcode cell (:attr:`Module.opcodes`): the hull of
        the opcodes the code stores in it; else None. The lift's other value sets are of the
        program's data, which the ``.c`` does not depend on."""
        vals = self.mod.opcodes.get(self.const_of(self.address(o)))
        return (vals[0], vals[-1]) if vals else None

    def iv_at(self, v, blk):
        """The interval of value ``v`` wherever block ``blk`` runs (:meth:`context`)."""
        ivs, values = self.context(blk)
        if v not in values:
            return self.iv(v)
        saved, self.ivs = self.ivs, ivs
        try:
            return self.iv(v)
        finally:
            self.ivs = saved

    def addr_iv(self, o):
        """The interval of access ``o``'s address where it runs."""
        return self.iv_at(self.address(o), self.where[id(o)][0].name)

    def dominates(self, a, b):
        """Whether block ``a`` dominates block ``b`` (names)."""
        while True:
            if a == b:
                return True
            if self.idom.get(b, b) == b:
                return False
            b = self.idom[b]

    def iv(self, v):  # pylint: disable=too-many-return-statements,too-many-branches
        """The interval ``(lo, hi)`` of value ``v`` modulo its width."""
        if v in self.ivs:
            return self.ivs[v]
        w = self.width(v)
        top = (1 << w) - 1
        o = self.defs.get(v)
        full = (0, top)
        if o is None:
            r = self.iv_joined(v)
        elif o.name == "memref.load" and (k := self.named(o)) is not None and self.exact(o):
            r = (k, k)
        elif o.name == "memref.load" and w == 8:
            a = self.address(o)
            pts = self.points(a)
            r = self.mod.fx(self.name).sets.get(self.const_of(a)) or (
                self.mod.mem.hull(*self.iv(a)) if pts is None else self.mod.mem.hull_at(pts)
            )
            r = meet(r, self.mod.loaded_iv(self, o) or r)
        elif o.name == "func.call":
            r = self.mod.result_iv(o.prop("callee")[1:], o.res.index(v)) or full
        elif o.name == "memref.load":
            r = full
        elif o.name == "arith.constant":
            c = o.int_prop("value") & top
            r = (c, c)
        elif o.name == "ub.poison":
            r = (0, 0)
        elif o.name == "arith.kfam":
            lo, hi = self.iv(o.args[0])
            ks = self.kvals[(self.kvals >= lo) & (self.kvals <= hi)]
            vals = self.ktabs[v][ks]
            r = (int(vals.min()), int(vals.max())) if len(vals) else full
        elif o.name in CASTS:
            r = self.iv(o.args[0])
            r = r if r[1] <= top else full
        elif o.name == "arith.select" or o.name in MINMAX:
            a, b = self.iv(o.args[-2]), self.iv(o.args[-1])
            r = (min(a[0], b[0]), max(a[1], b[1]))
            if o.name in ("arith.maxui", "arith.minui"):
                pick = max if o.name == "arith.maxui" else min
                r = (pick(a[0], b[0]), pick(a[1], b[1]))
        elif o.name == "arith.extsi":
            r, w0 = self.iv(o.args[0]), self.width(o.args[0])
            if r[0] >> (w0 - 1) == r[1] >> (w0 - 1):
                r = (twos(r[0], w0) & top, twos(r[1], w0) & top)
            else:
                r = full
        elif o.name == "arith.shrsi" and self.iv(o.args[0])[1] < (top + 1) // 2:
            a, b = self.iv(o.args[0]), self.iv(o.args[1])
            r = (a[0] >> b[1], a[1] >> b[0])
        elif o.name in ("arith.addi", "arith.subi"):
            a, b = self.iv(o.args[0]), self.iv(o.args[1])
            lo, hi = (
                (a[0] + b[0], a[1] + b[1]) if o.name == "arith.addi" else (a[0] - b[1], a[1] - b[0])
            )
            if hi - lo > top:
                r = full
            else:
                lo2, hi2 = lo & top, hi & top
                r = (lo2, hi2) if lo2 <= hi2 else full
        elif o.name == "arith.andi":
            a, b = sorted((self.iv(o.args[0]), self.iv(o.args[1])), key=lambda x: x[0] != x[1])
            m = a[0]
            if a[0] == a[1] and not m & (m + 1) and b[0] & ~m == b[1] & ~m:
                r = (b[0] & m, b[1] & m)
            elif a[0] == a[1]:
                p = (b[0] ^ b[1]).bit_length()
                kept = (b[0] >> p << p) & m
                r = meet((kept, kept | m & ((1 << p) - 1)), (0, min(a[1], b[1])))
            else:
                r = (0, min(a[1], b[1]))
        elif o.name == "arith.muli":
            a, b = self.iv(o.args[0]), self.iv(o.args[1])
            r = (a[0] * b[0], a[1] * b[1]) if a[1] * b[1] <= top else full
        elif o.name == "arith.divui":
            a, b = self.iv(o.args[0]), self.iv(o.args[1])
            r = (a[0] // b[1], a[1] // b[0]) if b[0] else full
        elif o.name == "arith.remui":
            a, b = self.iv(o.args[0]), self.iv(o.args[1])
            r = (0, min(a[1], b[1] - 1)) if b[0] else full
        elif o.name in ("arith.ori", "arith.xori"):
            a, b = sorted((self.iv(o.args[0]), self.iv(o.args[1])), key=lambda x: x[0] != x[1])
            c = a[0]
            if a[0] == a[1] and b[0] == b[1]:
                r = ((c | b[0]) if o.name == "arith.ori" else (c ^ b[0]),) * 2
            elif a[0] == a[1] and c and b[1] < c & -c:
                r = (c + b[0], c + b[1])
            else:
                hi = min((1 << max(a[1], b[1]).bit_length()) - 1, a[1] + b[1])
                r = (max(a[0], b[0]) if o.name == "arith.ori" else 0, hi)
        elif o.name in ("arith.shli", "arith.shrui"):
            a, b = self.iv(o.args[0]), self.iv(o.args[1])
            if b[0] != b[1]:
                r = full
            elif o.name == "arith.shrui":
                r = (a[0] >> b[0], a[1] >> b[0])
            else:
                r = (a[0] << b[0], a[1] << b[0]) if a[1] << b[0] <= top else full
        else:
            r = full
        return self.found.keep(self.ivs, v, r)

    def points(self, v):
        """The values ``v`` takes, ascending, when they are at most :data:`POINTS` that its
        constants decide (a constant, a select or a cast of such, an operation of two such),
        else None: what an access at such an address reads is the bytes at them, not their
        hull."""
        d, top = self.defs.get(v), (1 << self.width(v)) - 1
        if d is None:
            return None
        if d.name == "arith.constant":
            return np.array([d.int_prop("value") & top])
        if d.name in CASTS:
            x = self.points(d.args[0])
            return None if x is None else np.unique(x & top)
        if d.name == "arith.select" or d.name in NUMPY:
            xs = [self.points(a) for a in d.args[-2:]]
            if any(x is None for x in xs):
                return None
            vals = (
                np.union1d(*xs)
                if d.name == "arith.select"
                else np.unique(NUMPY[d.name](xs[0][:, None], xs[1][None, :]) & top)
            )
            return vals if len(vals) <= POINTS else None
        return None

    def iv_joined(self, v):
        """The interval of a block argument: the hull of what flows into it, where a value
        carried around a loop that stays within its entering interval keeps it."""
        srcs = self.arg_src.get(v, [])
        full = (0, (1 << self.width(v)) - 1)
        if not srcs:
            return self.param_iv(v, full)
        self.ivs[v] = full
        home = self.arg_block[v].name
        if home not in self.latches:
            preds = {term.parent.name for term, _, _ in srcs}
            self.latches[home] = {b for b in preds if self.dominates(home, b)}
        latches = self.latches[home]
        back, fwd = [], []
        for edge in srcs:
            (back if edge[0].parent.name in latches else fwd).append(edge)
        ivs = [self.iv(o.args[i]) for o, i, _ in fwd]
        first = (min(lo for lo, _ in ivs), max(hi for _, hi in ivs)) if ivs else full
        if not back:
            return first
        exact = self.loop_iv(v, back, first)
        if exact is not None:
            return exact
        self.ivs[v] = first

        def held():
            ivs = (self.iv(o.args[i]) for o, i, _ in back)
            return all(first[0] <= lo and hi <= first[1] for lo, hi in ivs)

        return first if self.found.assuming(held) else full

    def param_iv(self, v, full):
        """The hull of the arguments a lifted function's call sites pass for parameter
        ``v`` (``full`` for an entry's, or while recursion reaches it)."""
        names = [a for a, _ in self.blocks[0].args]
        sites = self.mod.sites.get(self.name) if self.private and v in names else None
        if not sites:
            return full
        self.ivs[v] = lift = self.mod.entry_iv(self.name, self.takes[names.index(v)]) or full
        ivs = [f.iv0(o.args[names.index(v)]) for f, o in sites]
        return meet((min(lo for lo, _ in ivs), max(hi for _, hi in ivs)), lift)

    def loop_iv(self, v, back, init):
        """The hull of the values block argument ``v`` takes from ``init`` around the loop
        edges ``back`` (:meth:`closure`)."""
        seen = np.zeros(1 << self.width(v), dtype=bool)
        seen[init[0] : init[1] + 1] = True
        vals = self.closure(v, back, seen)
        return None if vals is None else (int(vals[0]), int(vals[-1]))

    def closure(self, v, back, seen):
        """The values block argument ``v`` takes from those ``seen`` (a mask) around the loop
        edges ``back``, when their conditions and values depend on ``v`` alone: the set of
        values is iterated to its fixpoint, every member evaluated at once; else None."""
        new = np.flatnonzero(seen)
        try:
            for _ in range(LOOP_STEPS):
                memo, outs = {}, []
                for o, i, case in back:
                    nxt = np.broadcast_to(self.evaluate(o.args[i], {v: new}, memo), new.shape)
                    if o.name == "cf.cond_br":
                        go = np.broadcast_to(self.evaluate(o.args[0], {v: new}, memo), new.shape)
                        nxt = nxt[(go != 0) == case]
                    outs.append(nxt)
                vals = np.unique(np.concatenate(outs))
                new = vals[~seen[vals]]
                if not new.size:
                    return np.flatnonzero(seen)
                seen[new] = True
        except Unknown:
            return None
        return None

    def byte_index(self, o):
        """``(c, w)`` of access ``o`` at a constant ``c`` plus the zero-extended byte ``w``,
        else None."""
        c, rest = self.split(self.address(o))
        d = self.defs.get(rest)
        if rest is None or d is None or d.name != "arith.extui" or self.width(d.args[0]) != 8:
            return None
        return c, d.args[0]

    def physical_load(self, o):
        """Whether this load indexes the physical address space."""
        return o.name == "memref.load" and o.args[-2] in self.globals

    def evaluate(self, v, env, memo, known=False):  # pylint: disable=too-many-branches
        """The values of ``v`` (an array or scalar) for the block arguments ``env``; with
        ``known`` a byte load reads the bytes holding one value whenever this function runs
        (:meth:`Module.known`)."""
        if v in env:
            return env[v]
        if v in memo:
            return memo[v]
        d = self.defs.get(v)
        if known and d is not None and self.physical_load(d):
            a = np.asarray(self.evaluate(self.address(d), env, memo, known), dtype=np.int64)
            got = [self.mod.known(self.name, int(x) & 0xFFFF) for x in a.ravel()]
            if None in got:
                raise Unknown(v)
            memo[v] = r = np.array(got, dtype=np.int64).reshape(a.shape)
            return r
        if d is None or not d.name.startswith(("arith.", "ub.")) or len(d.res) != 1:
            raise Unknown(v)
        top = (1 << self.width(v)) - 1
        name = d.name
        if name == "arith.constant":
            r = np.int64(d.int_prop("value") & top)
        elif name == "ub.poison":
            r = np.int64(0)
        elif name == "arith.select":
            c, a, b = (self.evaluate(x, env, memo, known) for x in d.args)
            r = np.where(c != 0, a, b)
        else:
            args = [np.asarray(self.evaluate(x, env, memo, known), dtype=np.int64) for x in d.args]
            if name == "arith.kfam":
                r = self.ktabs[v][args[0]]
            elif name in CASTS:
                r = args[0] & top
            elif name == "arith.extsi":
                r = twos(args[0], self.width(d.args[0])) & top
            elif name in MINMAX or name in SIGNED:
                a, b, w = *args, self.width(d.args[0])
                if name in MINMAX:
                    a, b = (twos(a, w), twos(b, w)) if MINMAX[name] in (2, 4) else (a, b)
                    r = np.where(NUMPY_CMP[MINMAX[name]](a, b), a, b) & top
                elif name == "arith.shrsi":
                    r = np.where(b < w, twos(a, w) >> np.minimum(b, 63), -(a >> (w - 1))) & top
                else:
                    a, b = twos(a, w), twos(b, w)
                    q = np.trunc(a / np.where(b == 0, 1, b)).astype(np.int64)
                    r = (q if name == "arith.divsi" else a - q * b) & top
            elif name in NUMPY:
                r = NUMPY[name](args[0], args[1]) & top
            elif name in ("arith.shli", "arith.shrui"):
                a, b = args
                sh = np.minimum(b, 63)
                r = np.where(b < self.width(v), (a << sh if name == "arith.shli" else a >> sh), 0)
                r = r & top
            elif name == "arith.cmpi":
                pred, w = d.int_prop("predicate"), self.width(d.args[0])
                a, b = args
                if pred in (2, 3, 4, 5):
                    half = 1 << (w - 1)
                    a, b = (a ^ half) - half, (b ^ half) - half
                r = NUMPY_CMP[pred](a, b).astype(np.int64)
            else:
                raise Unknown(v)
        memo[v] = r
        return r

    def free_args(self, v, seen=None):
        """The block arguments value ``v`` is computed from, through operations and the
        addresses of the loads among them."""
        seen = set() if seen is None else seen
        if v in seen:
            return set()
        seen.add(v)
        d = self.defs.get(v)
        if d is None:
            return {v}
        args = [self.address(d)] if d.name == "memref.load" else d.args
        return set().union(*(self.free_args(a, seen) for a in args)) if args else set()

    def fold_known_addresses(self):
        """Rewrite the 16-bit address of each memory access computed from one byte index (a
        block argument of an arithmetic progression, or the instance index) through loads of
        bytes holding one value whenever this function runs (a pointer pair init leaves,
        ``Module.known``) as the constant plus the index it equals for every value of the
        index: the access indexes what the pointers address, and the pointers are not read."""
        changed = False
        for blk in self.blocks:
            for o in list(blk.ops):
                if o.name not in ("memref.load", "memref.store") or o.args[-2] not in self.globals:
                    continue
                a = self.address(o)
                if self.width(a) != 16 or self.split(a)[1] is None:
                    continue
                free = self.free_args(a)
                v = free.pop() if len(free) == 1 else None
                if v is None or self.types.get(v) != "i8":
                    continue
                vals = self.index_values(v, a)
                if vals is None:
                    continue
                try:
                    self.evaluate(a, {v: vals}, {})
                    continue
                except Unknown:
                    pass
                try:
                    got = self.evaluate(a, {v: vals}, {}, True)
                except Unknown:
                    continue
                c = set(((np.broadcast_to(got, vals.shape) - vals) & 0xFFFF).tolist())
                if len(c) != 1:
                    continue
                self.rebase(blk, blk.ops.index(o), o, c.pop(), v)
                changed = True
        if changed:
            self.reindex()

    def index_values(self, v, a):
        """The values byte ``v`` takes where address ``a`` is computed from it: the instance
        index's, a block argument's arithmetic progression, or the values the lift finds ``X``
        holding at a ``(zp,X)`` instruction one of whose pointer loads ``a`` reads at ``v``
        plus its operand (every copy's); else None."""
        if v == self.kparam:
            return self.kvals
        if (got := self.mod.records.spaced(self, v)) is not None and got.values is not None:
            return got.values
        mod, regs = self.mod, self.mod.fx(self.name).regs
        for d in self.loads_in(a):
            b = self.address(d)
            c, rest = self.split(b)
            pcs = mod.copy_pcs.get(self.name, {}).get(d.pc, [d.pc])
            if rest != v or None in pcs or self.width(b) != 8:
                continue
            ok = all(
                mod.fixed[q]
                and addressing(mod.mem.image[q]).pointer_index is not None
                and mod.mem.image[(q + 1) & 0xFFFF] == c & 0xFF
                and q in regs
                for q in pcs
            )
            if ok:
                vals = set().union(
                    *(regs[q][addressing(mod.mem.image[q]).pointer_index] for q in pcs)
                )
                return np.array(sorted(vals), dtype=np.int64) if vals else None
        return None

    def loads_in(self, v, seen=None):
        """The loads value ``v`` is computed from."""
        seen = set() if seen is None else seen
        d = self.defs.get(v)
        if v in seen or d is None:
            return []
        seen.add(v)
        args = [self.address(d)] if d.name == "memref.load" else d.args
        out = [d] if d.name == "memref.load" else []
        return out + [x for a in args for x in self.loads_in(a, seen)]

    def rebase(self, blk, i, o, c, v):
        """Make access ``o`` (at ``i`` in ``blk``) address constant ``c`` plus byte ``v``."""
        n = f"%rb{len(self.defs)}.{i}"
        ops = [
            Op("arith.constant", [n + "c"], [], f"value = {c} : i16", [], ((), ("i16",))),
            Op("arith.extui", [n + "e"], [v], "", [], (("i8",), ("i16",))),
            Op("arith.addi", [n + "a"], [n + "c", n + "e"], "", [], (("i16", "i16"), ("i16",))),
            Op("arith.index_castui", [n + "i"], [n + "a"], "", [], (("i16",), ("index",))),
        ]
        for x in ops:
            x.parent, x.pc, x.loc, x.where = blk, o.pc, o.loc, o.where
            self.defs[x.res[0]], self.types[x.res[0]] = x, x.types[1][0]
        blk.ops[i:i] = ops
        o.args[-1] = n + "i"

    def address(self, o):
        """The 16-bit address value of a memory access or I/O call ``o``."""
        if o.name == "func.call":
            return o.args[0]
        idx = o.args[-1]
        d = self.defs.get(idx)
        return d.args[0] if d is not None and d.name == "arith.index_castui" else idx

    def proven_iv(self, o):
        """The interval of load or store ``o``'s address met with the hull the lift proves of
        its instruction (every copy's: the bounds of the bytes its index comes from, or the
        addresses the certified runs take), or None."""
        lo, hi = self.addr_iv(o)
        direct = o.name in ("memref.load", "memref.store")
        h = self.mod.reach_of(self, o, "proven") if direct else None
        if h is None or hi - lo >= regions.BOUNDED or h[0] > hi or lo > h[1]:
            return None
        return max(lo, h[0]), min(hi, h[1])

    def named(self, o):
        """The value load ``o`` reads when it is of one byte holding one value whenever this
        function runs (:meth:`Module.known`) that the ``.h`` names (:meth:`Module.konst`),
        else None: no access of memory."""
        if o.name == "memref.load" and o.args[0] == self.symbols:
            return self.mod.symbols[self.const_of(o.args[1])][1]
        if not self.physical_load(o):
            return None
        if id(o) not in self.knowns:
            lo, hi = self.iv0(self.address(o))
            k = self.mod.known(self.name, lo) if lo == hi else None
            self.found.keep(self.knowns, id(o), k)
        return self.knowns[id(o)]

    def exact(self, o):
        """Whether named load ``o`` (:meth:`named`) stands for a constant of the code: a
        symbol, or an instruction's operand byte the lift reads as data init leaves constant
        (``Module.folded``), as the code would hold it."""
        return o.args[0] == self.symbols or self.mod.folded[2][self.iv0(self.address(o))[0]]

    def accesses(self):
        """``[(op, (lo, hi), per)]`` of the memory accesses and I/O calls: the interval of
        the address and, in an instance, ``per`` index (else None); a load the ``.h`` names
        (:meth:`named`) is none."""
        out = []
        for o in self.walk():
            if o.name in ("memref.load", "memref.store") and o.args[-2] in self.globals:
                if self.named(o) is not None:
                    continue
                a = self.address(o)
            elif o.name == "func.call" and o.prop("callee") in ("@io_read", "@io_write"):
                a = o.args[0]
            else:
                continue
            out.append((o, self.addr_iv(o), self.kivs(a)))
        return out

    def mark_addresses(self):
        """Mark the operand edges ``(op, index)`` through which a value reaches the address
        of a memory access or a computed jump's target, so constants on them print relative
        to their region (a jump's or-ed in high byte too)."""
        work, jumps = [], []
        for o in self.walk():
            if o.name in ("memref.load", "memref.store") and o.args[-2] in self.globals:
                work.append((o, len(o.args) - 1))
            elif o.name == "func.call" and o.prop("callee") in ("@io_read", "@io_write"):
                work.append((o, 0))
            elif o.name == "cf.switch":
                jumps.append((o, 0))
        for work, ors in ((work, False), (jumps, True)):
            while work:
                o, i = work.pop()
                if (id(o), i) in self.addr_edges:
                    continue
                self.addr_edges.add((id(o), i))
                work += self.sources(o.args[i], ors)

    def sources(self, v, ors=False):
        """The operand edges a value ``v`` is computed from, as far as addresses flow (with
        ``ors`` through ``|`` too)."""
        d = self.defs.get(v)
        if d is None:
            return [(o, i) for o, i, _ in self.arg_src.get(v, [])]
        if (
            d.name in CASTS
            or d.name in ("arith.addi", "arith.subi")
            or ors
            and d.name == "arith.ori"
        ):
            return [(d, i) for i in range(len(d.args))]
        if d.name == "arith.select":
            return [(d, 1), (d, 2)]
        return []

    def traps(self, b):
        """Whether block ``b`` calls ``trap``, which does not return."""
        return any(o.name == "func.call" and o.prop("callee") == "@trap" for o in b.ops)

    def split(self, a):
        """``(constant, rest)`` of an address value: ``rest`` is None or a value."""
        d, top = self.defs.get(a), (1 << self.width(a)) - 1
        if d is not None and d.name == "arith.constant":
            return d.int_prop("value") & top, None
        if d is not None and d.name == "arith.addi":
            for x, y in (d.args, d.args[::-1]):
                if self.const_of(x) is not None:
                    return self.const_of(x) & top, y
        return 0, a

    def pointed(self, v):
        """Whether value ``v`` is 16 bits that extend no byte: a pointer, as an address's."""
        d = self.defs.get(v)
        byte = d is not None and d.name == "arith.extui" and self.width(d.args[0]) == 8
        return self.width(v) == 16 and not byte


def indexed_base(f, o):
    """The constant base of access ``o`` of function ``f`` where it is indexed: a load or
    store at a 16-bit address that is a constant plus a byte the code computes; else None."""
    if o.name not in ("memref.load", "memref.store"):
        return None
    a = f.address(o)
    c, rest = f.split(a)
    if rest is None or f.width(a) != 16:
        return None
    return None if f.pointed(rest) else c & 0xFFFF
