"""One lifted function structured and converted to C statements and expressions."""

from __future__ import annotations

import copy
from collections import Counter
from dataclasses import dataclass, replace
from types import MappingProxyType

import numpy as np
from cloudchaymber.isa import OPCODES as OPS
from pycparser import c_ast
from wayward_eagle.c import is_helper, prototypes, reduce_function, stmt as cs
from wayward_eagle.c.reduce import fallthrough

from ..underlay import Unmapped
from . import cnodes as cn, deviceplan, deviceviews, playloop, recompute, regions, selection, ssa
from .exits import predicates as exit_predicates, simplify as simplify_exits
from .exprs import (
    BINOP,
    CMP,
    CTYPE,
    E,
    MINMAX,
    SIGNED,
    binary,
    cast,
    clean,
    compare,
    enum_lit,
    is_lit,
    join,
    lit,
    logic,
    named,
    negated,
    plus,
    scaled,
    stored,
    ternary,
    truth,
    twos,
)
from .func import CASTS, CHECKS, REMAT, Unknown, held_runs, indexed_base, is_write, site_pc
from .statements import (
    JUMPS,
    NORETURN,
    calling,
    conditionals,
    continues,
    expressions,
    goto_edges,
    iff,
    join_tail_calls,
    merge_tails,
    namer,
    negation,
    prune_projections,
    result_pieces,
    shared_jump,
    strip_continue,
    zeroed,
)
from .structure import Structurer


def _slots(mod, pc, write):
    """Separate the pointer bytes of indirect reads and writes from the data bus slot."""
    if write or not mod.modes(pc) <= {"indx", "indy"}:
        yield "data", mod.own_accesses(pc, write)
        return
    key = (pc, False)
    rest = set(mod.proof.accesses.get(key, ()))
    last = mod.access.last_slots(mod.proof).get(key, -1)
    for i in range(last + 1):
        at = mod.proof.slots.get((*key, i), ())
        if i < 2:
            yield ("pointer_low", "pointer_high")[i], at
        elif i == last:
            yield "data", at
        else:
            yield "unknown", at
        rest.difference_update(at)
    if rest:
        yield "unknown", rest


def _origin(f, op, pcs, interval, region=None):
    """Meet each instruction copy's bus slots with its SSA address interval."""
    mod, write = f.mod, is_write(op)
    slots = set()
    targets = set()
    for pc, (lo, hi) in mod.copy_ivs(f, op):
        matches = {}
        disjoint = set()
        for name, addresses in _slots(mod, pc, write):
            seen = {a for a in addresses if lo <= a <= hi}
            if region is not None:
                start, size = region
                if not any(start <= a < start + size for a in seen):
                    disjoint.update(seen)
                    continue
            if seen:
                matches.setdefault(name, set()).update(seen)
        if matches:
            slots.update(matches)
            targets.update(*matches.values())
        elif disjoint:
            slots.add("unknown")
            targets.update(disjoint)
    slot = slots.pop() if len(slots) == 1 else "unknown"
    role = "pointer" if slot in ("pointer_low", "pointer_high") else playloop.operation_role(f, op)
    return cn.Origin(tuple(pcs), write, interval, frozenset(targets), role, slot)


def by_instance(tab, ks):
    """Table ``tab`` indexed by every instance index up to the greatest of ``ks``, the
    instances called: an index no call passes takes the first called one's entry."""
    return np.where(np.isin(np.arange(tab.size), ks), tab, tab[ks[0]])


def line(pts, m):
    """``(a, s)`` with the points ``(k, v)`` on ``v = a + s * k`` modulo ``m + 1``, if any."""
    (k0, v0), rest = pts[0], [p for p in pts if p[1] != pts[0][1]]
    s = 0
    if rest:
        k1, v1 = rest[0]
        dv, dk = (v1 - v0) & m, k1 - k0
        if dv % dk:
            return None
        s = dv // dk
    a = (v0 - s * k0) & m
    return (a, s) if all((a + s * k) & m == v for k, v in pts) else None


@dataclass(frozen=True, slots=True)
class Access:
    """Memory representation chosen for a retained operation before structuring."""

    target: tuple
    interval: tuple[int, int]
    device: deviceplan.Raw | deviceplan.Fixed | deviceplan.Indexed | deviceviews.DeviceView | None


class CFunc:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """One C function: a lifted function or entry."""

    def __init__(self, func, graph):
        self.f, self.g, self.mod = func, graph, func.mod
        self.name = None
        #: The condition the store :meth:`mem_ref` last printed is made under, or None.
        self.guard = None
        #: The blocks the graph holds, and those only returning that it returns in place of.
        self.owned = {it[1].name for its in graph.items.values() for it in its if it[0] == "ops"}
        self.owned |= {
            s
            for b in list(self.owned)
            for s in func.block_of[b].ops[-1].succs
            if func.returns_only(func.block_of[s])
        }
        self.names, self.nvar, self.inline, self.memf, self.types = {}, 0, set(), {}, {}
        self.recompute = None
        #: Per access how it reaches memory (:meth:`decide`).
        self.accesses = MappingProxyType({})
        #: The steps of positions printed as assignments (:meth:`stepped`).
        self.steps = set()
        #: Each SSA value's congruence class representative (:class:`ssa.Coalescer`).
        self.classes = {}
        #: The C declaration of the function, once printed.
        self.head_decl = None
        self.uses, self.user, self.covers, self.copies = {}, {}, {}, {}
        self.body, self.head_text, self.labels = None, "", {}
        self.prov = {"gotos": [], "reduced": [], "loops": [], "conditions": [], "switches": []}
        self.edges, self.params = {}, []
        #: The operations the statement being printed prints, and the block visit it is in.
        self.printing, self.visit = None, (None, 0)
        #: The branch whose condition is being printed (its node's last operation).
        self.term = None

    def owned_blocks(self):
        """The function's blocks in :attr:`owned`, in order."""
        return [b for b in self.f.blocks if b.name in self.owned]

    def _accesses(self):
        """Bind each operation once, retaining its complete target for lowering and audit."""
        kept = (x for x in self.f.accesses() if id(x[0]) not in self.f.dropped)
        for o, iv, per in kept:
            how = self.decide(o, iv, per)
            form = None
            if how[0] == "io" and o.name == "func.call":
                form = deviceplan.choose(self.f, o)
                if not isinstance(form, deviceplan.Raw) and not selection.allowed(
                    type(form).__name__
                ):
                    form = deviceplan.Raw("disabled constructor")
                if isinstance(form, deviceplan.Indexed):
                    self.f.io_indices[id(o)] = form
            found = self.mapped(o) and how[0] not in ("checked", "io", "var")
            target = self.mapped_target(o, how) if found else how
            if target[0] == "region" and o.name != "func.call":
                self.mod.stack_view(self.f, o, how[1])
            yield o, Access(target, tuple(iv), form)

    def structure(self):
        """Freeze the function's accesses before structuring its graph."""
        self.accesses = MappingProxyType(dict(self._accesses()))
        s = Structurer(
            self.f.conds,
            self.f.quiet,
            self.f.hoistable,
            self.falls,
            lambda n: self.first_pc(n) or 0,
            self.f.tail,
            self.exprable,
            self.f.latchable,
            lambda n: self.first_pc(n) in self.mod.shared,
        )
        self.body = s.structure(self.g)

    def exprable(self, items):
        """Whether statements ``items`` are C expressions (:meth:`Func.exprable`) whose stores
        print as assignments: none tested against the bounds of the array or the regions it
        may write."""
        return self.f.exprable(items) and not any(
            o in self.accesses and self.target(o)[0] in ("set", "block", "patch")
            for o in items[0][1].ops[:-1]
            if id(o) not in self.f.dropped
        )

    # Values used and printed inline.

    def count(self):
        """Count the uses of each value by what prints, and mark the uses that directly
        follow their block."""
        work, seen = [], set()
        self.uses, self.user = {}, {}

        def use(v, who):
            self.uses[v] = self.uses.get(v, 0) + 1
            self.user[v] = who
            if self.uses[v] == 1:
                work.append(v)

        self.split_loads()
        for v, adj in self.item_refs(self.body, ()):
            use(v, ("adj" if adj else "far",))
        for b in self.owned_blocks():
            for o in b.ops[:-1]:
                if id(o) not in self.f.dropped and self.f.printed(o) and not self.f.pure(o):
                    for a in self.f.reads(o):
                        use(a, o)
                    if (
                        o.name == "memref.store"
                        and o in self.accesses
                        and self.target(o)[0] == "patch"
                    ):
                        use(self.f.split(self.f.address(o))[1], o)
        while work:
            d = self.f.defs.get(work.pop())
            if d is None or id(d) in seen or not self.f.pure(d) or id(d) in self.f.dropped:
                continue
            if self.f.where[id(d)][0].name not in self.owned:
                continue
            seen.add(id(d))
            for a in self.f.reads(d) * (1 + (d.name in MINMAX)):
                use(a, d)

    def item_refs(self, items, after):
        """``(value, adjacent)`` read by ``items``; ``after`` the blocks they directly follow
        (a block, then blocks with no effect)."""
        run = after
        for it in items:
            prev = run
            if it[0] != "ops":
                run = ()
            elif any(self.f.effect(o) for o in it[1].ops[:-1]):
                run = (it[1],)
            else:
                run = (*run, it[1])
            kind = it[0]
            if kind == "copy":
                yield from ((v, self.def_in(v, prev)) for _, v, _ in it[1])
            elif kind == "set":
                yield from ((v, self.def_in(v, prev)) for v in self.lit_values(it[2]))
            elif kind == "return":
                yield from (
                    (v[0] if isinstance(v, tuple) else v, self.def_in(v, prev)) for v in it[-1]
                )
            elif kind == "if":
                for v in self.cond_refs(it):
                    yield v, self.def_in(v, prev)
                yield from self.item_refs(it[3], prev)
                yield from self.item_refs(it[4], prev)
            elif kind == "switch":
                if isinstance(it[1], str):
                    yield it[1], self.def_in(it[1], prev)
                for _, body in it[2]:
                    yield from self.item_refs(body, ())
            elif kind == "loop":
                yield from self.item_refs(it[1], ())
                if len(it) > 3:
                    f, copies = self.latch_edge(it[3], it[2])
                    yield from ((v, False) for v in self.lit_values(f))
                    yield from self.item_refs(copies, ())

    def def_in(self, v, blks):
        """Whether value ``v`` is defined by an operation of one of the blocks ``blks``."""
        v = v[0] if isinstance(v, tuple) else v
        d = self.f.defs.get(v)
        return d is not None and any(self.f.where[id(d)][0] is b for b in blks)

    def lit_values(self, f):
        """The values the literals of ``f``'s cover read."""
        cubes = self.cover(f, self.f.conds.exclusive(self.f.conds.reads(f)))
        vals = (self.f.lit_value(key) for cube in cubes for key, _ in cube)
        return [v for v in vals if v is not None]

    def cond_refs(self, it):
        """The values the condition of ``if`` statement ``it`` reads."""
        out = []
        for cube in self.cover(it[1], it[2]):
            for key, _ in cube:
                v = self.f.lit_value(key)
                if v is not None:
                    out.append(v)
        return out

    def cover(self, f, ctx):
        """The cover of ``f`` where ``ctx`` holds, cached."""
        if (f, ctx) not in self.covers:
            self.covers[(f, ctx)] = self.f.conds.cover(f, ctx)
        return self.covers[(f, ctx)]

    def plan(self):
        """Choose the values printed inline: constants, values used once, casts of or
        constant offsets from variables (the root of a shared one is made a variable) and
        loads of a cell no write reaches before a use (:mod:`.recompute`)."""
        f, forced = self.f, set()
        ops = [o for b in self.owned_blocks() for o in b.ops[:-1]]
        for o in ops:
            if len(o.res) == 1 and (self.uses.get(o.res[0]) or 0) > 1:
                d = None if f.updated(o) else o
                while d is not None and self.offset_of(d) is not None:
                    root = self.offset_of(d)
                    forced.add(root)
                    d = f.defs.get(root)
        for o in ops:
            if len(o.res) != 1 or id(o) in f.dropped or not f.pure(o):
                continue
            v = o.res[0]
            if v in forced and self.offset_of(o) is None and o.name != "arith.constant":
                self.memf[v] = False
                continue
            mem = o.name == "memref.load" and f.named(o) is None
            mem = mem or any(self.memf.get(a) for a in o.args if a in self.inline)
            self.memf[v] = mem
            if f.carry(v):
                continue
            if o.name in ("arith.constant", "ub.poison") or f.named(o) is not None:
                self.inline.add(v)
                continue
            if self.uses.get(v) != 1:
                if not mem and not f.updated(o) and self.cheap(o):
                    (self.steps if self.stepped(o) else self.inline).add(v)
                continue
            if mem and not self.adjacent(o, self.user[v]):
                continue
            self.inline.add(v)
        self.recompute = recompute.Recompute(self)
        self.inline |= self.recompute.loads()

    def adjacent(self, d, who):
        """Whether the single use ``who`` of ``d``'s value sees memory as ``d`` does."""
        if isinstance(who, tuple):
            blk, i = self.f.where[id(d)]
            return who[0] == "adj" and not any(self.f.effect(x) for x in blk.ops[i + 1 :])
        return self.f.adjacent(d, who)

    def offset_of(self, o):
        """The operand of a cast or constant offset ``o``, or None."""
        if o.name in CASTS:
            return o.args[0]
        if o.name in ("arith.addi", "arith.subi"):
            rest = [a for a in o.args if self.f.const_of(a) is None]
            return rest[0] if len(rest) == 1 else None
        return None

    def merge(self):
        """Find the values that share a variable (:class:`ssa.Coalescer`). A step
        (:meth:`stepped`) that cannot take the variable of its position is printed inline."""
        self.classes = same = ssa.Coalescer(self).classes()
        roots = {v: self.offset_of(self.f.defs[v]) for v in self.steps}
        apart = {v for v, x in roots.items() if same.get(v, v) != same.get(x, x)}
        if apart:
            self.inline |= apart
            self.classes = ssa.Coalescer(self).classes()

    def stepped(self, o):
        """Whether ``o`` moves a block argument on by a constant to pass it on, an address
        computed from it too: a position, read through once stepped."""
        f, root = self.f, None if o.name in CASTS else self.offset_of(o)
        if root is None or f.width(o.res[0]) != 8 or not f.arg_src.get(root):
            return False
        users = {u.name for u in f.users.get(o.res[0], ())}
        return "arith.extui" in users and any(u.startswith("cf.") for u in users)

    def cheap(self, o):
        """Whether ``o`` is a cast of, or a constant offset from, a variable or constant."""
        if o.name in CASTS:
            args = o.args
        elif o.name in ("arith.addi", "arith.subi"):
            consts = [a for a in o.args if self.f.const_of(a) is not None]
            if not consts:
                return False
            args = [a for a in o.args if a not in consts] or consts[:1]
        else:
            return False
        for a in args:
            d = self.f.defs.get(a)
            if (
                a in self.inline
                and d is not None
                and not (d.name == "arith.constant" or self.cheap(d))
            ):
                return False
        return True

    # Expressions.

    def var_of(self, v, width=8):
        """The C variable of value ``v`` (or structuring variable), named on first use: one
        per congruence class (:mod:`.ssa`)."""
        v = self.classes.get(v, v)
        if v not in self.names:
            self.nvar += 1
            self.names[v] = f"{'c' if self.f.carry(v) else 'v'}{self.nvar}"
            self.types[self.names[v]] = "uint8_t *" if v in self.f.kptrs else CTYPE[width]
        return self.names[v]

    def fresh(self, width):
        """A new temporary of ``width`` bits."""
        self.nvar += 1
        name = f"v{self.nvar}"
        self.types[name] = CTYPE[width]
        return name

    def ex(self, v, edge=None):
        """The C expression of value ``v``, used as operand ``edge`` ``(op, index)``: a
        constant on an address edge relative to its region."""
        f = self.f
        w = f.width(v)
        if edge is not None and w == 16 and (id(edge[0]), edge[1]) in f.addr_edges:
            c = f.const_of(v)
            if c is not None:
                o, i = edge
                return self.based(c & 0xFFFF, o.args[1 - i] if o.name == "arith.addi" else None)
        if v in self.inline or (f.remat(v) and v not in self.names):
            return self.build(f.defs[v])
        lo, hi = f.iv(v)
        name = self.var_of(v, w)
        return E(cn.ident(name), lo=lo, hi=hi, uns=w == 16, refs=frozenset([name]))

    def reloc(self, c):
        """The constant address ``c`` relative to the region holding it."""
        sym, off = self.mod.mem.base(c)
        if sym is None:
            return lit(c, 16)
        node = cn.binop("+", cn.ident(sym), lit(off, 16).node) if off else cn.ident(sym)
        cn.prov(node).word_kind = "relocated"
        return E(node, c, c, True)

    def based(self, c, rest):
        """The constant ``c`` of an address that is ``c`` more than the value ``rest`` (None: of
        none): relocated (:meth:`reloc`), but as a number where ``rest`` is itself a pointer and
        no relocation moves ``c``, which then only displaces it."""
        apart = rest is not None and self.f.pointed(rest) and not self.mod.mem.moves(c)
        return lit(c, 16) if apart else self.reloc(c)

    def indexed(self, o):
        """``(base, index)`` expressions of the address of access ``o`` when it is a 16-bit
        value plus a zero-extended byte, else None."""
        bi = self.f.base_index(o)
        return None if bi is None else (self.addr(bi[0]).node, self.byte_index(o, bi[1]).node)

    def byte_index(self, o, v):
        """The expression of the byte ``v`` that indexes access ``o`` from its base
        (:meth:`Func.base_index`), reduced to it but where the values the run facts give it (at
        every copy of the instruction) show it never wraps."""
        e = self.ex(v)
        ys = self.mod.run_indices(self.f, o, self.f.const_of(self.f.base_index(o)[0]))
        if ys and max(e.hi - 0x100, -1) < min(ys) and max(ys) < min(e.lo, 0) + 0x100:
            return e
        return clean(e, 8)

    def base_tests(self, o, how):
        """Per choice of a pointer access ``o`` over regions and spans (``how``), a test of its
        base alone, when the base determines the choice: the bases that reach each choice's
        part of the address set (its addresses less the index's interval) are disjoint
        intervals, so the test holds for every index the base is used with. An access into
        the data block tests its address: what bases reach each part is the state's data."""
        bi = self.f.base_index(o)
        runs = self.mod.addr_set(self.f, o)
        if bi is None or not runs or self.mod.block(self.f, o):
            return None
        ylo, yhi = self.f.iv(bi[1])
        idx = np.concatenate([np.arange(lo, hi) for lo, hi in runs])
        mem, parts = self.mod.mem, []
        self.mod.whole_views.update([f"R{k}" for k in how[1]] + [f"C{j}" for j in how[2]])
        for k in how[1]:
            parts.append((f"R{k}", mem.regions[k][0], idx[mem.owner[idx] == k]))
        for j in how[2]:
            a, b = mem.held[j]
            inside = idx[(idx >= a) & (idx < b) & (mem.owner[idx] < 0)]
            parts.append((f"C{j}", a, inside))
        spans = [(int(p.min()) - yhi, int(p.max()) - ylo, n, org) for n, org, p in parts if p.size]
        if len(spans) != len(parts):
            return None
        order = sorted(spans)
        if any(x[1] >= y[0] for x, y in zip(order, order[1:])):
            return None
        base = self.addr(bi[0]).node
        tests = []
        for lo, hi, n, org in spans:
            d, ref = lo - org, cn.ident(n + "_ORG")
            if d:
                ref = cn.binop("+" if d > 0 else "-", ref, lit(abs(d), 16).node)
            off = cn.cast("uint16_t", cn.binop("-", base, ref))
            tests.append(cn.binop("<", off, lit(hi - lo + 1, 16).node))
        return tests

    def addr(self, a):
        """The address value ``a`` with its constant relocated (a zero-page one as is)."""
        c, rest = self.f.split(a)
        if self.f.width(a) < 16 and rest is not None:
            r = self.ex(rest) if c == 0 else binary("+", lit(c, 8), self.ex(rest), 8)
            return clean(r, 8)
        if self.f.width(a) < 16:
            return lit(c, 8)
        if rest is None:
            return self.reloc(c)
        if not c:
            return self.ex(rest)
        return binary("+", self.based(c, rest), self.ex(rest), 16)

    def hw_constant(self, address):
        """The fixed device arm of a mixed memory and I/O store."""
        form = deviceplan.fixed(self.mod.names, address)
        result = deviceplan.emit(form, self.mod.hw_names, self.ex)
        return None if result is None else result.node

    def hw_addr(self, o):
        """Emit the device address chosen before counting SSA uses."""
        form = self.accesses[o].device
        if isinstance(form, deviceviews.DeviceView):
            return deviceviews.emit(form, self.mod.hw_names, self.addr(o.args[0]))
        return deviceplan.emit(form, self.mod.hw_names, self.ex)

    def placed_read(self, o, bi, idx, name):
        """``name_AT(X, K)`` of block object read ``o`` (``bi`` its base and index, ``idx``
        printed): ``K`` its address's constant, ``X`` the rest; ``K`` is an offset from ``X``
        (a number), or the address itself (relocated) where there is no rest."""
        c, rest = self.f.split(self.f.address(o) if bi is None else bi[0])
        parts = ([] if rest is None else [self.ex(rest).node]) + ([] if bi is None else [idx.node])
        if not parts:
            return cn.call(f"{name}_AT", lit(0, 16).node, self.reloc(c).node)
        x = parts[0]
        for y in parts[1:]:
            x = cn.binop("+", x, y)
        return cn.call(f"{name}_AT", x, lit(c, 16).node)

    def target(self, o):
        """How access ``o`` reaches memory, as :meth:`structure` decided it."""
        return self.accesses[o].target

    def mapped(self, o):
        """Whether access ``o`` may reach a promoted cell, whose variable it then finds."""
        return id(o) in self.f.aware and bool(self.mod.var_at)

    def mapped_target(self, o, how):
        """Split a byte-indexed store between one scalar operand and a single
        region or device, otherwise use the general address lookup."""
        mod = self.mod
        if not is_write(o) or not self.f.byte_index(o) or mod.site_extent(self.f, o) is not None:
            return ("any",)
        targets = set(mod.certified(self.f, o) or ())
        cells = targets.intersection(mod.state.at)
        if len(cells) != 1 or cells == targets:
            return ("any",)
        (a,) = cells
        if mod.state.at[a] is not None or not mod.operands[a]:
            return ("any",)
        if how[0] in ("region", "held") and o.name == "memref.store":
            return ("patch", a, how)
        if o.name == "func.call" and mod.below is None and len(targets) == 2:
            (device,) = targets - cells
            if mod.mem.io[device]:
                return ("patch", a, ("io", device))
        return ("any",)

    def decide(self, o, iv, per):
        """How access ``o`` (address interval ``iv``, per copy ``per``) reaches memory:
        ``("region", k)``, ``("held", j)``, ``("io",)``,
        ``("code",)``, ``("set", regions, spans)`` (a pointer access with an address set over
        several, or into one region of the data block), ``("block", regions, spans)`` (into a
        data block of several, through its reader or writer) or ``("any",)``
        (``rd``/``wr``)."""
        if id(o) in self.f.promoted:
            return ("var",)
        if self.mod.below is not None and o.name == "func.call":
            # A device's address may be that of a region: only the helpers tell the device.
            kind, _, runs = self.mod.extent(self.f, o, iv, per, proven=True)
            return ("io",) if kind == "io" and not runs else ("any",)
        # An access through a per-copy pointer (:meth:`Func.kpointers`) lies in its array.
        if (place := self.f.kptrs.get(self.f.split(self.f.address(o))[1])) is not None:
            return place
        mod, mem, store = self.mod, self.mod.mem, is_write(o)
        kind, _, runs = mod.extent(self.f, o, iv, per, proven=True)
        if kind == "io" and not runs:
            return ("io",)
        if kind == "block" and mod.arrayed(runs):
            if (b := mem.block_of(runs[0][0], runs[-1][1])) is not None:
                return ("barray", b)
        run = self.f.wide.get(id(o))
        if run is not None and (j := mem.held_span(*run, wide=True)) is not None:
            return ("checked", "held", j)
        # The bytes proven to hold every address it takes, and how several regions of them
        # print: its data block's, its view's, the runs', the lift's, its instruction's.
        got, lift = mod.proven_set(self.f, o), per or [iv] if kind == "io" else runs
        aset = [(a, b - 1) for a, b in mod.addr_set(self.f, o)]
        for at, several in (
            (runs if kind == "block" else None, "block"),
            (self.view_run(o, got), None),
            (held_runs(got or ()), "block"),
            (lift, None),
            (aset, "set" if self.pointer(o) else None),
        ):
            if at and (how := mod.holder(at, store, several)) is not None:
                return how
        if mem.is_code(*iv):
            return ("code",)
        # Runs reading a device past the array are valid: only the helper reads both.
        apart = store or mod.reads_device(self.f, o)
        found = None if apart else mem.bounded(*iv)
        return ("any",) if found is None else ("bounded", *found)

    def view_run(self, o, got):
        """The one run indexed access ``o`` (:func:`indexed_base`) may reach from its base by
        its index's interval and the proven addresses ``got``: the code decides it, the facts
        only refuse it; None where it has no such base or wraps."""
        c = indexed_base(self.f, o) if self.mod.proof is not None else None
        if c is None:
            return None
        lo, hi = c, c + self.f.iv(self.f.split(self.f.address(o))[1])[1]
        if got:
            lo, hi = min(lo, got[0]), max(hi, got[-1])
        return [(lo, hi)] if hi <= 0xFFFF else None

    def pointer(self, o):
        """Whether access ``o``'s address is a constant plus a value no byte extends: a
        pointer, not an indexed constant base."""
        rest = self.f.split(self.f.address(o))[1]
        return rest is not None and self.f.pointed(rest)

    def terms(self, a, top=True):
        """``(constant, [values])`` summing to the 16-bit address value ``a``: its additions
        that print inline (all of ``a``'s own, as :meth:`split` reads them) taken apart."""
        f, d = self.f, self.f.defs.get(a)
        k = f.const_of(a)
        if k is not None:
            return k, []
        inline = top or a in self.inline or (f.remat(a) and a not in self.names)
        if d is None or d.name != "arith.addi" or not inline or f.width(a) != 16:
            return 0, [a]
        c, out = 0, []
        for x in d.args:
            cx, tx = self.terms(x, False)
            c, out = c + cx, out + tx
        return c & 0xFFFF, out

    def mem_ref(self, o, k, held=False):
        """The region element ``Rk[...]`` (with ``held`` the held constants' ``CODE[...]``)
        that access ``o`` addresses: the address modulo its width (16 bits, or 8 for a
        zero-page one), as the 6502 wraps it, less the origin."""
        if id(o) in self.f.stack_indices:
            sub = clean(self.ex(self.f.stack_indices[id(o)]), 8)
            node = self.sited(o, "machine_stack")
            cn.prov(node).access = (tuple(self.mod.copies_of(self.f.name, o.pc)), is_write(o))
            return E(cn.index(node, sub.node), 0, 255, False, True, sub.refs)
        name = f"C{k}" if held else f"R{k}"
        c, rest = self.f.split(self.f.address(o))
        if rest in self.f.kptrs:
            p = self.ex(rest)
            return E(cn.index(p.node, lit(c, 8).node), 0, 255, False, True, p.refs)
        pcs = self.mod.copy_pcs.get(self.f.name, {}).get(o.pc, [o.pc])
        w = self.f.width(self.f.address(o))
        iv = self.f.addr_iv(o)
        view = self.mod.view(self.f, o, ("held", k) if held else k)
        obj = view
        if self.mod.proof is None and not held and w == 16:
            obj = self.mod.base_object(k, c & 0xFFFF, pcs, iv)
        if obj is not None:
            name, org, n = obj
            sub = self.sub(o, self.f.address(o), k, held, (org, n, name))
        else:
            sub = self.sub(o, self.f.address(o), k, held)
        sub = clean(sub, 16) if sub.lo < 0 else sub
        if view is not None:
            sub, self.guard = self.mod.view_access(self.f, o, sub, view)
        node = cn.index(self.sited(o, name), sub.node)
        cn.prov(node.name).row = self.mod.rows.get(id(o)) if view is not None else None
        if view is None and self.mod.proof is not None and (not held or rest is not None):
            if held:
                start, end = self.mod.mem.held[k]
                span = start, end - start
            else:
                span = self.mod.mem.regions[k]
            cn.prov(node.name).origin = _origin(self.f, o, pcs, iv, span)
        if view is not None or iv[0] != iv[1] or is_write(o):
            cn.prov(node.name).access = (tuple(pcs), is_write(o))
        return E(node, 0, 255, False, True, sub.refs)

    def sited(self, o, name):
        """The identifier of array ``name`` access ``o`` indexes from its origin, its reach
        there recorded: the bytes a state's header keeps of the array, those of its own
        instruction's copies among them."""
        pcs = self.mod.copy_pcs.get(self.f.name, {}).get(o.pc, [o.pc])
        self.mod.view_pcs.setdefault(name, set()).update(pcs)
        v = o.res[0] if o.res else o.args[0]
        lo, end = self.f.addr_iv(o)
        end += self.f.width(v) // 8 - 1
        own = {q + i for q in pcs if q is not None for i in range(3) if lo <= q + i <= end}
        self.mod.view_operands.setdefault(name, set()).update(own)
        if None in pcs:
            self.mod.view_ends[name] = max(end, self.mod.view_ends.get(name, end))
        node = cn.ident(name)
        cn.prov(node).sited = True
        return node

    def relocated_ref(self, o, b):
        """Index an init-bound block object by its original byte index."""
        j = self.mod.object_of(b, self.f, o)
        if id(o) not in self.mod.displacements:
            return None
        delta = self.mod.displacements[id(o)]
        idx = self.byte_index(o, self.f.base_index(o)[1])
        sub = cn.binop("+", cn.const(delta), idx.node) if delta else idx.node
        return E(cn.index(cn.ident(f"O{b}_{j}"), sub), 0, 255, False, True, idx.refs)

    def block_ref(self, o, b):
        """The element ``Bb[...]`` of block array ``b`` access ``o`` addresses."""
        if ref := self.relocated_ref(o, b):
            return ref
        a = self.addr(self.f.address(o))
        return E(element(f"B{b}", a.node), 0, 255, False, True, a.refs)

    def sub(self, o, a, k, held, at=None):
        """The offset of address value ``a`` of access ``o`` into region ``k`` (or held span
        ``k``; ``at``: the ``(origin, length, name)`` of its object there): a constant inside
        it, wherever the additions place it, relative to its origin (a ``.h`` name, the
        object's where it has one, where the layout decides the distance), plus the rest."""
        name = f"C{k}" if held else f"R{k}"
        mem, f = self.mod.mem, self.f
        org, n = mem.held[k] if held else mem.regions[k]
        n = n - org if held else n
        org, n, origin = at or (org, n, name)
        sym = named(f"{origin}_ORG", org, org, True)
        c, rest = self.f.split(a)
        top = (1 << f.width(a)) - 1
        c &= top
        deep, parts = self.terms(a) if top == 0xFFFF else (c, [])
        rs, lo, hi = [], 0, 0
        if deep != c and 0 <= deep - org < n and parts:
            c, rs = deep, [self.ex(t) for t in parts]
            lo, hi = (sum(x) for x in zip(*(f.iv(t) for t in parts)))
        elif rest is not None:
            rs, (lo, hi) = [clean(self.ex(rest), f.width(rest))], f.iv(rest)
        # A fixed address in a region the image's relocation moves is offset by its origin.
        moved = not held and mem.moves(org, True) != mem.moves(c)
        if rest is None and moved:
            sub = binary("-", lit(c, 16), sym, 16)
        elif rest is None:
            sub = self.mod.offset(name, o.pc, c, org) if held else lit(c - org, 16)
        elif c == 0 and org:
            e = self.ex(rest)
            sub = binary("-", clean(e, 8) if f.width(rest) == 8 else e, sym, 16)
        else:
            if lo + c <= top < hi + c:
                rs, c = [clean(plus(lit(c, 16), *rs), f.width(a))], 0
            elif lo + c > top:
                c -= top + 1
            off = c - org
            if held and at is None and c and off >= 0 and self.mod.placed(c, org):
                sub = plus(self.mod.offset(name, o.pc, c, org), *rs)
            elif off < -0x100 or moved:
                # A constant that is no address near the region (a pointer plus one): its
                # origin stays symbolic, as relocation moves it.
                at = plus(*([lit(c, 16)] if c > 0 else []), *rs)
                at = binary("-", at, lit(-c, 16), 16) if c < 0 else at
                sub = binary("-", at, sym, 16)
            elif off > 0:
                sub = plus(lit(off, 16), *rs)
            elif off < 0:
                sub = binary("-", plus(*rs), lit(-off, 16), 16)
            else:
                sub = plus(*rs)
        return sub

    def var(self, o):
        """The promoted cell access ``o`` reaches (:meth:`Module.promote`): a scalar, or a
        struct's field of the element its copy index chooses."""
        p = self.f.promoted[id(o)]
        if p[0] == "s":
            return named(self.mod.var_name(p[1]), mem=True)
        _, s, d, e = p
        el = lit(e, 8) if isinstance(e, int) else self.ex(e)
        el = clean(el, 8)
        return E(cn.index(self.mod.field_name(s, d), el.node), 0, 255, False, True, el.refs)

    def load(self, o):
        """The C expression of a memory load ``o``: of a constant byte at a fixed address, its
        name in the ``.h`` (:meth:`Module.konst`)."""
        if o.args[0] == self.f.symbols:
            return named(self.mod.symbol(self.f.const_of(o.args[1])))
        if self.f.named(o) is not None:
            return named(self.mod.konst(self.f.iv(self.f.address(o))[0]))
        if id(o) in self.f.promoted:
            return self.var(o)
        return self.read(o, self.target(o))

    def read(self, o, how):
        """The C expression of memory load ``o`` reaching memory as ``how`` has it
        (:meth:`target`)."""
        if how[0] in ("region", "held"):
            return self.mem_ref(o, how[-1], how[0] == "held")
        if how[0] == "barray":
            if ref := self.relocated_ref(o, how[1]):
                return ref
            bi = self.f.base_index(o)
            if bi is not None:
                at, idx = bi[0], self.byte_index(o, bi[1])
            else:
                at, idx = self.f.address(o), lit(0, 8)
            p = self.addr(at)
            refs = p.refs | idx.refs
            j = self.mod.object_of(how[1], self.f, o)
            if j is not None:
                at = p.node if bi is None else cn.binop("+", p.node, idx.node)
                name = f"O{how[1]}_{j}"
                if self.mod.placing:
                    return E(self.placed_read(o, bi, idx, name), 0, 255, False, True, refs)
                off = cn.cast("uint16_t", cn.binop("-", at, cn.ident(f"{name}_ORG")))
                node = cn.index(cn.ident(name), off)
                k = self.mod.pointed.get(id(o))
                if k is not None and k < self.mod.mem.blocks[how[1]][0]:
                    cn.prov(node.name).row = None, k
                return E(node, 0, 255, False, True, refs)
            return E(cn.call(f"B{how[1]}r", p.node, idx.node), 0, 255, False, True, refs)
        a = self.addr(self.f.address(o))
        if how[0] == "checked":
            return self.checked(o, how[2], a)
        if how[0] == "bounded":
            # A constant base plus a byte inside one held span: its bounds-checked reader.
            if not how[1] and self.f.base_index(o) is not None:
                return self.checked(o, how[2][0], a)
            ((test, el),) = self.mod.choices(how[1], how[2], a.node, self.indexed(o))
            test = self.check("bounded", o, test)
            node = c_ast.TernaryOp(test, el, self.arm(cn.call("oob_rd", a.node)))
            return E(node, 0, 255, False, True, a.refs)
        if how[0] == "set":
            choices = self.mod.choices(
                how[1], how[2], a.node, self.indexed(o), self.base_tests(o, how)
            )
            node = choices[-1][1]
            for t, r in reversed(choices[:-1]):
                node = c_ast.TernaryOp(t, r, node)
            return E(node, 0, 255, False, True, a.refs)
        if how[0] == "block":
            name = self.mod.block_fn("rd", how[1], how[2])
            return E(cn.call(name, a.node), 0, 255, False, True, a.refs)
        fn = "oob_rd" if how[0] == "code" else "rd"
        node = self.check("oob" if how[0] == "code" else "rd", o, cn.call(fn, a.node))
        return E(node, 0, 255, False, True, a.refs)

    def split_loads(self):
        """Marks the loads printed as a base indexed by a byte, which read the base and the
        index (``split_reads``)."""
        f = self.f
        for x in (x for x in f.walk() if x.name == "memref.load" and x in self.accesses):
            how = self.target(x)[0]
            sure = how == "checked" and id(x) in f.sure and not self.mapped(x)
            if how == "barray" or sure:
                f.split_reads.add(id(x))

    def check(self, kind, o, node, trap=None):
        """Expression ``node`` marked as a check of access (or guard) ``o`` (*Translation
        cost*), ``trap`` the ``k`` its failure takes. One of RAM below a device is refused: the
        helpers find a device by its address (:class:`..underlay.Unmapped`)."""
        if self.mod.below is not None and o.name in ("memref.load", "memref.store"):
            lo, hi = self.f.addr_iv(o)
            how = self.mod.below.space(self.mod.copies_of(self.f.name, o.pc))
            if how in ("ram", "either") and self.mod.mem.io[lo : hi + 1].any():
                raise Unmapped(f"${o.pc:04X} may use RAM below a device no run fact places")
        return cn.marked(node, self.mod.marks.add(("check", kind, o, self.f.name, trap)))

    def arm(self, node):
        """Expression ``node`` marked as the failure arm of the check last marked."""
        return cn.marked(node, self.mod.marks.add(("arm", len(self.mod.marks.recs) - 1)))

    def trap_after(self, o):
        """The ``k`` of the ``trap(k)`` a branch on the value of call ``o`` leads to directly,
        through pure operations on it; None for no such branch or no result."""
        f = self.f
        work, seen = list(o.res), set()
        by_name = {b.name: b for b in f.blocks}
        while work:
            v = work.pop()
            for x in (x for b in f.blocks for x in b.ops if v in x.args):
                if x.name == "cf.cond_br":
                    traps = [
                        t
                        for b in (by_name[s] for s in x.succs if s in by_name)
                        for t in b.ops
                        if t.name == "func.call" and t.prop("callee") == "@trap"
                    ]
                    if traps:
                        return f.const_of(traps[0].args[0])
                elif f.pure(x) and x.res and x.res[0] not in seen:
                    seen.add(x.res[0])
                    work.append(x.res[0])
        return None

    def checked(self, o, j, a):
        """Pointer load ``o`` of address ``a`` (an expression) through held span ``j``'s
        bounds-checked reader ``rdCj(base, index)``: the address as a 16-bit base plus a byte
        (an index value, or a constant below 256), as ``(zp),Y`` forms it; the span's element
        there where the lift proves the address inside it."""
        sure = id(o) in self.f.sure and not self.mapped(o)
        bi = self.f.base_index(o)
        c, rest = self.f.split(self.f.address(o))
        if bi is not None:
            at, idx = bi[0], self.ex(bi[1])
        elif rest is not None and self.f.width(rest) == 16 and 0 < c < 0x100:
            at, idx = rest, lit(c, 8)
        else:
            at, idx = self.f.address(o), lit(0, 8)
        if sure:
            off = self.sub(o, at, j, True)
            node = cn.call("CGEN_IX", self.sited(o, f"C{j}"), off.node, clean(idx, 8).node)
            return E(node, 0, 255, False, True, join(off, idx)["refs"])
        base = self.addr(at) if bi is not None else a if at == self.f.address(o) else self.ex(at)
        refs = join(base, idx)["refs"]
        node = self.check("rdC", o, cn.call(f"rdC{j}", base.node, idx.node))
        return E(node, 0, 255, False, True, refs)

    def build(self, o):  # pylint: disable=too-many-return-statements
        """The C expression of the single-result pure operation ``o``."""
        if self.printing is not None:
            self.printing.append(o)
        name, w = o.name, self.f.width(o.res[0])
        if name == "arith.constant":
            return lit(o.int_prop("value"), w)
        if name == "ub.poison":
            return lit(0, w)
        if name == "memref.load":
            return self.load(o)
        if name == "arith.kfam":
            return self.kfam(o)
        if name == "func.call":
            a, v = self.addr(o.args[0]), self.ex(o.args[1])
            node = self.check("codechk", o, cn.call("codechk", a.node, v.node), self.trap_after(o))
            return E(node, 0, 1, **join(a, v))
        if name == "arith.ori" and w == 16 and (k := self.konst_pair(o)) is not None:
            word = named(k, hi=0xFFFF, uns=True)
            cn.prov(word.node).word_kind = "fixed"
            return word
        args = [self.ex(a, (o, i)) for i, a in enumerate(o.args)]
        if name in BINOP:
            sym = BINOP[name]
            a, b = args
            if sym == "+" and b.lo == b.hi and (1 << w) - b.lo < min(0x100, (1 << w) // 2):
                return binary("-", a, lit((1 << w) - b.lo, w), w)
            if sym in ("&", "|", "^") and w == 1:
                if sym == "^" and is_lit(b, 1):
                    return negated(truth(a))
                if sym == "^":
                    return binary(sym, a, b, 1)
                return binary({"&": "&&", "|": "||"}[sym], truth(a), truth(b), 1)
            return binary(sym, a, b, w)
        if name == "arith.cmpi" and (st := self.over_state(o.res[0])) is not None:
            return self.member(st[0], st[1], st[2] != 0)
        if name == "arith.cmpi":
            pred, w0 = o.int_prop("predicate"), self.f.width(o.args[0])
            if pred in (0, 1) and (k := self.f.const_of(o.args[1])) is not None:
                args[1] = self.called(o.args[0], k & (1 << w0) - 1, args[1])
            return self.cmpi(pred, *args, w0)
        if name in MINMAX:
            return ternary(self.cmpi(MINMAX[name], *args, w), *args)
        if name in SIGNED:
            sym = SIGNED[name]
            a, b = (cast(x, f"int{w}_t", w, True) for x in args)
            return cast(E(cn.binop(sym, a.node, b.node), **join(a, b)), CTYPE[w], w)
        if name == "arith.extsi":
            w0 = self.f.width(o.args[0])
            if w0 == 1:
                neg = E(c_ast.UnaryOp("-", args[0].node), -1, 0, **join(args[0]))
                return cast(neg, CTYPE[w], w)
            return cast(args[0], f"int{w0}_t", w0, True)
        if name in ("arith.extui", "arith.index_castui", "arith.index_cast"):
            return clean(args[0], self.f.width(o.args[0]))
        if name == "arith.trunci":
            return clean(args[0], w)
        if name == "arith.select":
            return scaled(*args) or ternary(truth(args[0]), args[1], args[2])
        raise NotImplementedError(name)

    def konst_pair(self, o):
        """The ``.h`` word (:meth:`Module.konst_word`) the ``|`` ``o`` builds of the named
        constant bytes at ``a`` and ``a + 1``, ``lo | hi << 8``; else None."""
        f = self.f

        def byte(v, shifted):
            d = f.defs.get(v)
            if shifted:
                if d is None or d.name != "arith.shli" or f.const_of(d.args[1]) != 8:
                    return None
                d = f.defs.get(d.args[0])
            while d is not None and d.name == "arith.extui":
                d = f.defs.get(d.args[0])
            if d is None or d.name != "memref.load" or d.args[0] == f.symbols:
                return None
            return f.iv(f.address(d))[0] if f.named(d) is not None else None

        for x, y in (o.args, o.args[::-1]):
            lo, hi = byte(x, False), byte(y, True)
            if lo is not None and hi == lo + 1:
                return self.mod.konst_word(lo)
        return None

    def kfam(self, o):
        """The C expression of an ``arith.kfam``: ``a + k`` or ``a - k`` where its values step
        by one with the instance index ``k``, else an element of a constant table indexed by
        ``k`` (one indexed load, where a stride would be a multiplication)."""
        f, w = self.f, self.f.width(o.res[0])
        tab, k = f.ktabs[o.res[0]], self.ex(o.args[0])
        if o.res[0] in f.kptrs:
            name = self.mod.pointers(f.kptrs[o.res[0]], by_instance(tab, f.kvals))
            return E(cn.index(name, k.node), 0, 0xFFFF, True, False, k.refs)
        m = (1 << w) - 1
        fit = line([(int(x), int(tab[x])) for x in f.kvals], m)
        if fit is None or fit[1] not in (1, m):
            name = self.mod.table(w, tab)
            lo, hi = int(tab[f.kvals].min()), int(tab[f.kvals].max())
            return E(cn.index(name, k.node), lo, hi, w == 16, False, k.refs)
        a, st = fit
        if st == m:
            return binary("-", lit(a, w), k, w)
        return binary("+", lit(a, w), k, w) if a else k

    @staticmethod
    def cmpi(pred, a, b, width):
        """An ``arith.cmpi`` of ``width``-bit operands: a signed one on ``intN_t`` casts, which
        reduce modulo ``N`` themselves."""
        sym = CMP[pred]
        if pred in (2, 3, 4, 5):
            k = b.lo if b.lo == b.hi else None
            st = f"int{width}_t"
            a = cast(a, st, width, True)
            if k is None:
                b = cast(b, st, width, True)
            else:
                k = twos(k, width)
                sym, k = {("<=", -1): ("<", 0), (">", -1): (">=", 0)}.get((sym, k), (sym, k))
                node = cn.const(k) if k >= 0 else c_ast.UnaryOp("-", cn.const(-k))
                b = E(node, lo=k, hi=k)
        else:
            a, b = clean(a, width), clean(b, width)
        if b.lo == b.hi and b.lo in (0, 1) and 0 <= a.lo and a.hi <= 1 and sym in ("==", "!="):
            return truth(a) if (sym == "==") == (b.lo == 1) else negated(truth(a))
        return compare(sym, a, b)

    def state_of(self, v):
        """The opcode cell (:meth:`Module.enum_of`) whose load value ``v`` is, or None."""
        d = self.f.defs.get(v)
        p = self.f.promoted.get(id(d)) if d is not None and d.name == "memref.load" else None
        return p[1] if p is not None and p[0] == "s" and self.mod.enum_of(p[1]) else None

    def over_state(self, v):
        """``(u, values, results)`` where value ``v`` is computed by arithmetic from the load
        ``u`` of one opcode cell alone: the cell's values and ``v``'s for each; else None."""
        if not self.mod.opcodes:
            return None
        leaves, work, seen = set(), [v], set()
        while work:
            x = work.pop()
            if x not in seen:
                seen.add(x)
                d = self.f.defs.get(x)
                if d is not None and d.name in REMAT:
                    continue
                if d is not None and d.name.startswith("arith.") and d.name != "arith.kfam":
                    work.extend(d.args)
                else:
                    leaves.add(x)
        u = leaves.pop() if len(leaves) == 1 else None
        a = self.state_of(u)
        if a is None:
            return None
        vals = np.array(self.mod.opcodes[a], dtype=np.int64)
        try:
            r = self.f.evaluate(v, {u: vals}, {})
        except Unknown:
            return None
        return u, vals, np.broadcast_to(r, vals.shape)

    def member(self, u, vals, hits):
        """The test that the opcode cell load ``u`` holds one of ``vals[hits]``, by name."""
        names, x = self.mod.enum_of(self.state_of(u)), self.ex(u)
        if hits.sum() * 2 <= len(vals):
            return logic("||", [compare("==", x, enum_lit(names, t)) for t in vals[hits]])
        return logic("&&", [compare("!=", x, enum_lit(names, t)) for t in vals[~hits]])

    def state_value(self, v, names, o):
        """The value ``v`` that ``o`` stores into an opcode cell of enumerators ``names``, as
        one of them: by the state the cell load it is computed from holds; None where ``v``
        may leave them or is that state, or that cell may be written before ``o``."""
        c = self.f.const_of(v)
        if c is not None:
            c &= 0xFF
            return enum_lit(names, c) if c in names else None
        st = self.over_state(v)
        if st is None or (st[2] == st[1]).all() or not set(st[2].tolist()) <= set(names):
            return None
        u, vals, r = st
        cell = "s", self.state_of(u)
        if u in self.inline and not self.recompute.clear(
            self.f.defs[u], cell, [self.f.where[id(o)]]
        ):
            return None
        outs = sorted(set(r.tolist()), key=lambda y: (-(r == y).sum(), y))
        e = enum_lit(names, outs[0])
        for y in outs[1:]:
            e = ternary(self.member(u, vals, r == y), enum_lit(names, y), e, lo=0, hi=255)
        return e

    def literal(self, key, pol):
        """The C condition of literal ``key`` with polarity ``pol``."""
        st = self.over_state(key[1]) if key[0] == "x" else None
        if key[0] == "c":
            e = truth(self.ex(key[1]))
        elif st is not None:
            e = self.member(st[0], st[1], st[2] == key[2])
        else:
            x = key[1]
            e = self.cmpi(0, self.ex(x), self.label(x, key[2]), self.f.width(x))
        return e if pol else negated(e)

    def label(self, x, k):
        """Case value ``k`` of selector ``x``: an address when ``x`` is a computed jump's, a
        state's name when an opcode cell's."""
        if x in self.f.flags:
            return self.reloc(k)
        names = self.mod.enum_of(self.state_of(x))
        if names and k in names:
            return enum_lit(names, k)
        return self.called(x, k, lit(k, self.f.width(x)))

    def called(self, x, k, e):
        """The constant ``e`` the C tests value ``x`` for, ``k``, carrying the named value it is
        (:meth:`enums.Enums.tested`)."""
        got = self.mod.enums and self.mod.enums.tested(self.f, x, k)
        return replace(e, node=calling(e.node, got)) if got else e

    def cond(self, f, ctx, fx=None):
        """The C condition of ``f`` where ``ctx`` holds; ``fx`` ``[(items, key, _)]``:
        statements evaluated with literal ``key``, as a comma expression before it."""
        cubes = self.cover(f, ctx)
        effects = {key: items for items, key, _ in fx or ()}

        def lit_of(k, p):
            e = self.literal(k, p)
            if k not in effects:
                return e
            parts = expressions(self.convert(effects[k]))
            refs = e.refs | frozenset().union(*(cs.names_in([x]) for x in parts))
            return E(c_ast.ExprList([*parts, e.node]), e.lo, e.hi, refs=refs)

        saved, self.printing, visit, term = self.printing, [], self.visit, self.term
        e = logic("||", [logic("&&", [lit_of(k, p) for k, p in c]) for c in cubes])
        got, self.printing, self.visit = self.printing, saved, visit
        if saved is not None:
            saved += got
            return e
        got = [o for o in (term,) if o is not None] + got
        if not any(o.pc for o in got):
            return e
        return replace(
            e, node=cn.marked(e.node, self.mod.marks.add(("pc", self.f.name, *self.visit, got)))
        )

    def branch_of(self, n):
        """The last operation of graph node ``n``: the branch its condition prints."""
        blocks = self.blocks(n)
        return blocks[-1].ops[-1] if blocks and blocks[-1].ops else None

    # Statements.

    def define(self, v, e, out):
        """Assign the variable of value ``v`` as ``e``: an assignment of a pure value
        (:meth:`Func.pure`) nothing printed reads is dropped, as an unread copy is."""
        w = self.f.width(v)
        d = self.f.defs.get(v)
        out.append(
            cn.assign(self.var_of(v, w), stored(e, w).node, d is not None and self.f.pure(d))
        )

    def stmt(self, o, out):
        """Append the statements of operation ``o``."""
        name, f = o.name, self.f
        if name == "memref.get_global" or id(o) in f.dropped:
            return
        if (
            name == "func.call"
            and o.prop("callee") in CHECKS
            or (name != "func.call" and f.pure(o))
        ):
            v = o.res[0]
            if v not in self.inline and self.uses.get(v):
                self.define(v, self.build(o), out)
            return
        if name == "memref.store":
            self.store(o, out)
        elif name == "func.call":
            self.call(o, out)
        else:
            raise NotImplementedError(name)

    def stack_halves(self, o, c):
        """The value ``c`` of a store ``o`` to a stack byte that, with a constant store to the
        byte below in its block, writes a return address the program holds: relative to it."""
        f = self.f
        me = f.stack_byte(f.address(o))
        if me is None:
            return None
        blk, _ = f.where[id(o)]
        for x in blk.ops:
            if x is o or x.name != "memref.store" or x.args[-2] not in f.globals:
                continue
            other, v = f.stack_byte(f.address(x)), f.const_of(x.args[0])
            if other is None or v is None or other[0] != me[0]:
                continue
            if (other[1] + 1) & 0xFF == me[1]:
                word, hi = (c & 0xFF) << 8 | v & 0xFF, True
            elif (me[1] + 1) & 0xFF == other[1]:
                word, hi = (v & 0xFF) << 8 | c & 0xFF, False
            else:
                continue
            if self.mod.mem.base(word)[0] is None:
                return None
            return self.half(self.reloc(word), hi)
        return None

    @staticmethod
    def half(e, hi):
        """The high (``hi``) or low byte of address ``e``, as a byte store writes it."""
        if hi:
            return E(cn.binop(">>", e.node, cn.const(8)), 0, 255)
        return E(cn.cast("uint8_t", e.node), 0, 255)

    def halves(self, o):
        """The value of a constant store ``o`` that, with a constant store to the other byte
        of a pointer pair in its block, writes an address: relative to its region."""
        f = self.f
        c, a = f.const_of(o.args[0]), self.f.split(f.address(o))
        if c is not None and a[1] is not None:
            return self.stack_halves(o, c)
        if c is None or a[1] is not None:
            return None
        pairs, a = self.mod.mem.pairs, a[0]
        cand = [(a, pairs[a])] if a in pairs else []
        cand += [(p, a) for p in self.mod.mem.pairs_to.get(a, ())]
        blk, i = f.where[id(o)]
        cells = {}
        for j, x in enumerate(blk.ops):
            if x.name == "memref.store" and x.args[-2] in f.globals:
                xa = self.f.split(f.address(x))
                if xa[1] is None:
                    cells.setdefault(xa[0], []).append((j, f.const_of(x.args[0])))
        found = []
        for lo, hi in cand:
            other = hi if a == lo else lo
            for j, v in cells.get(other, ()):
                between = any(
                    min(i, j) < k < max(i, j) for b in (lo, hi) for k, _ in cells.get(b, ())
                )
                if v is not None and not between:
                    found.append((abs(j - i), lo, hi, v))
        if not found:
            return None
        _, lo, hi, v = min(found)
        found = {a: c, (hi if a == lo else lo): v}
        word = found[lo] & 0xFF | (found[hi] & 0xFF) << 8
        sym, _ = self.mod.mem.base(word)
        if sym is None:
            return None
        return self.half(self.reloc(word), a != lo)

    def store(self, o, out):
        """A memory store (or an ``io_write`` that cannot reach I/O)."""
        val = o.args[1] if o.name == "func.call" else o.args[0]
        how, v = self.target(o), (o.name != "func.call" and self.halves(o)) or self.ex(val)
        v = stored(v, 8).node
        got = []
        self.write(o, how, val, v, got)
        out += got + self.mirrors(o, how, got)

    def mirrors(self, o, how, made):
        """The redundant assigns of store ``o`` of a promoted cell (``var``, :meth:`target`;
        ``made`` its statements) to the overrun entries of the table darc-cyty's mirror of it
        names (:meth:`Module.mirror_of`): the table's view keeps
        the value play stores there, the cell's, so its reads stay plain. Made where the
        address lies in the span, by the store's certified addresses (:meth:`Module.run_addrs`)
        where it runs, else its interval: none where none does, unguarded where all do, else
        guarded by the one bound test that can fail (:meth:`span_test`). A store whose span
        no view holds, or whose offset in it has no expression, is unmirrored, never dropped."""
        if how[0] != "var" or not made or not isinstance(made[-1], c_ast.Assignment):
            return []
        lo, hi = self.f.addr_iv(o)
        pts = self.mod.run_addrs(self.f.name, o.pc, lo, hi)
        m = self.mod.mirror_of(self.mod.copies_of(self.f.name, o.pc))
        if m is None:
            return []
        s0, s1 = m.span
        got = self.mod.mirror_view(m, min(max(pts) if pts else hi, s1))
        sub = None if got is None else self.cell_offset(o, got[1])
        self.mod.mirror_made[o.pc] = (m, None if sub is None else got[0])
        if sub is None:
            self.mod.unmirrored.add(o.pc)
            return []
        name, anchor = got
        st = cn.assign(cn.index(name, sub.node), copy.deepcopy(made[-1].lvalue))
        test = self.span_test(sub, anchor, (s0, s1), pts or (lo, hi))
        return [st] if test is None else [c_ast.If(test.node, st, None)]

    @staticmethod
    def span_test(sub, anchor, span, addrs):
        """The test that offset ``sub`` from ``anchor`` of a store whose addresses are
        ``addrs`` lies in ``span`` (inclusive), None where every address does: one bound
        where only it can fail and no address lies below ``anchor``, else the 16-bit
        unsigned distance from the span's base within its length."""
        s0, s1 = span
        below, above = min(addrs) < s0, max(addrs) > s1
        if not below and not above:
            return None
        whole = clean(sub, 16)
        if min(addrs) >= anchor and not below:
            return compare("<=", whole, lit(s1 - anchor, 16))
        if min(addrs) >= anchor and not above:
            return compare(">=", whole, lit(s0 - anchor, 16))
        if s0 != anchor:
            whole = clean(binary("-", sub, lit(s0 - anchor, 16), 16), 16)
        return compare("<=", whole, lit(s1 - s0, 16))

    def cell_offset(self, o, anchor):
        """The offset from ``anchor`` of the promoted cell store ``o`` writes: a scalar's
        address, or a struct field's at the element its copy index chooses where the copies'
        origins lie a constant step apart (or the element is constant); else None."""
        p = self.f.promoted[id(o)]
        if p[0] == "s":
            return lit((p[1] - anchor) & 0xFFFF, 16)
        _, s, d, e = p
        bases = self.mod.state.structs[s][0]
        if isinstance(e, int):
            return lit((bases[e] + d - anchor) & 0xFFFF, 16)
        steps = {b - a for a, b in zip(bases, bases[1:])}
        if len(steps) > 1:
            return None
        el = self.ex(e)
        el = clean(el, 8)
        step = steps.pop() if steps else 1
        if step != 1:
            el = binary("*", el, lit(step, 8), 16)
        at = (bases[0] + d - anchor) & 0xFFFF
        return plus(lit(at, 16), el) if at else el

    def array_store(self, o, how, v):
        """An indexed assignment, including any guard on its view."""
        self.guard = None
        ref = self.block_ref(o, how[1]) if how[0] == "barray" else None
        ref = ref or self.mem_ref(o, how[1], how[0] == "held")
        st = cn.assign(ref.node, v)
        return st if self.guard is None else c_ast.If(self.guard.node, st, None)

    def patch_store(self, o, how, v):
        """Select the operand by its offset within the indexed store's byte range."""
        _, a, other = how
        base, index = self.f.split(self.f.address(o))
        test = cn.binop("==", clean(self.ex(index), 8).node, lit((a - base) & 0xFFFF, 16).node)
        yes = cn.assign(self.mod.var_name(a), v)
        if other[0] == "io":
            addr = self.hw_constant(other[1]) or lit(other[1], 16).node
            no = cn.call("io_write", addr, v)
            cn.prov(no.name).access = (tuple(self.mod.copies_of(self.f.name, o.pc)), True)
        else:
            no = self.array_store(o, other, v)
        return c_ast.If(test, yes, no)

    def write(
        self, o, how, val, v, out
    ):  # pylint: disable=too-many-arguments,too-many-positional-arguments
        """The store of value ``val`` (printed ``v``) by ``o`` reaching memory as ``how`` has it
        (:meth:`target`), appended to ``out``."""
        k = self.f.const_of(val) if self.mod.enums and isinstance(v, c_ast.Constant) else None
        if k is not None and (got := self.mod.enums.stored(self.f, o, k & 0xFF)):
            v = calling(v, got)
        if how[0] == "patch":
            out.append(self.patch_store(o, how, v))
            return
        if how[0] == "var":
            ref, p = self.var(o), self.f.promoted[id(o)]
            names = self.mod.enum_of(p[1]) if p[0] == "s" else None
            got = self.state_value(val, names, o) if names else None
            out.append(cn.assign(ref.node, got.node if got else v))
            return
        if how[0] in ("region", "held", "barray"):
            out.append(self.array_store(o, how, v))
            return
        a = self.addr(self.f.address(o))
        if how[0] == "block":
            out.append(cn.call(self.mod.block_fn("wr", how[1], how[2]), a.node, v))
            return
        if how[0] == "set":
            choices = self.mod.choices(
                how[1], how[2], a.node, self.indexed(o), self.base_tests(o, how)
            )
            st = cn.assign(choices[-1][1], v)
            for t, r in reversed(choices[:-1]):
                st = c_ast.If(t, cn.assign(r, v), st)
            out.append(st)
            return
        fn = "oob_wr" if how[0] == "code" else "wr"
        out.append(self.check("oob" if how[0] == "code" else "wr", o, cn.call(fn, a.node, v)))

    def call(self, o, out):
        """A call of an external or lifted function."""
        f = self.f
        callee = o.prop("callee")[1:]
        if callee == "trap":
            k = f.const_of(o.args[0])
            st = cn.call("trap", self.ex(o.args[0]).node)
            cn.prov(st).rec = self.mod.marks.add(("trap", k, f.name))
            out.append(st)
            return
        if callee not in ("io_read", "io_write"):
            target = self.mod.mains[callee]
            args = [self.ex(a, (o, i)) for i, a in enumerate(o.args)]
            node = cn.call(self.mod.name_of(target, self), *(a.node for a in args))
            if not any(self.uses.get(r) for r in o.res):
                out.append(node)
            elif len(o.res) == 1:
                r = o.res[0]
                out.append(cn.assign(self.var_of(r, f.width(r)), node))
            else:
                self.nvar += 1
                temp = f"v{self.nvar}"
                self.types[temp] = self.mod.ret_type(target.f)
                out.append(cn.assign(temp, node))
                for r, (field, _) in zip(o.res, self.mod.outputs(target.f), strict=True):
                    if self.uses.get(r):
                        member = c_ast.StructRef(cn.ident(temp), ".", cn.ident(field))
                        out.append(cn.assign(self.var_of(r, f.width(r)), member))
            return
        how = self.target(o)
        if callee == "io_write":
            if how[0] == "io":
                a, v = self.hw_addr(o) or self.addr(o.args[0]), self.ex(o.args[1])
                node = cn.call("io_write", a.node, stored(v, 8).node)
                pcs = self.mod.copy_pcs.get(f.name, {}).get(o.pc, [o.pc])
                cn.prov(node.name).access = (tuple(pcs), True)
                out.append(node)
            else:
                self.store(o, out)
            return
        e = None
        if how[0] == "io":
            a = self.hw_addr(o) or self.addr(o.args[0])
            e = E(cn.call("io_read", a.node), hi=255, refs=a.refs)
        if self.uses.get(o.res[0]):
            self.define(o.res[0], e or self.load(o), out)
        elif how[0] == "io":
            out.append(e.node)
        elif how[0] == "any":
            out.append(cn.call("io_touch", self.addr(o.args[0]).node))

    def assign(self, pairs, out):
        """The parallel assignment of block arguments ``[(arg, value, edge)]``, sequenced:
        each copy once no other pending copy reads its destination, a cycle broken by saving
        one destination in a temporary the copies reading it read instead."""
        pend = []
        for a, v, edge in pairs:
            name, e = self.var_of(a, self.f.width(a)), self.ex(v, edge)
            if not (isinstance(e.node, c_ast.ID) and e.node.name == name):
                pend.append((name, self.f.width(a), stored(e, self.f.width(a))))
        reads = Counter(r for n, _, e in pend for r in e.refs if r != n)
        while pend:
            free = next((i for i, (n, _, _) in enumerate(pend) if not reads[n]), None)
            if free is not None:
                n, _, e = pend.pop(free)
                reads.subtract(e.refs - {n})
                out.append(cn.assign(n, e.node, True))
                continue
            n, w, _ = pend[0]
            t = self.fresh(w)
            out.append(cn.assign(t, cn.ident(n), True))
            pend = [pend[0]] + [
                (m, x, replace(e, node=cn.substitute(e.node, {n: t}), refs=e.refs - {n}))
                for m, x, e in pend[1:]
            ]
            del reads[n]

    def jump(self, vals):
        """The statements returning ``[(value, edge)]``."""
        if not vals:
            return [cn.ret()]
        es = [self.ex(v, edge) for v, edge in vals]
        if len(es) == 1:
            return [cn.ret(stored(es[0], self.f.width(vals[0][0])).node)]
        fields = [stored(e, self.f.width(v)).node for e, (v, _) in zip(es, vals, strict=True)]
        return [
            cn.ret(
                c_ast.CompoundLiteral(
                    cn.typename(self.mod.ret_type(self.f)), c_ast.InitList(fields), []
                )
            )
        ]

    def convert(self, items):  # pylint: disable=too-many-branches
        """The C statements of structured ``items``."""
        out = []
        for it in items:
            kind = it[0]
            if kind == "ops":
                self.visit = (it[1].name, self.mod.marks.visit())
                for o in it[1].ops[:-1]:
                    self.marked(out, lambda o=o: self.stmt(o, out), [o])
            elif kind == "copy":
                copies = [x for x in it[1] if self.f.defining(x[1], "ub.poison") is None]
                self.marked(out, lambda copies=copies: self.assign(copies, out), [], "copy")
            elif kind == "return":
                self.marked(out, lambda it=it: out.extend(self.jump(it[1])), [], "copy")
            elif kind == "halt":
                out.append(self.halt())
            elif kind == "site":
                self.tail_site(it[1], it[2])
            elif kind == "fall":
                out.append(fallthrough())
            elif kind in ("break", "continue"):
                out.append(c_ast.Break() if kind == "break" else c_ast.Continue())
            elif kind == "goto":
                q, img = self.first_pc(it[1]), self.mod.mem.image
                out.append(c_ast.Goto(self.goto_label(it[1])))
                cn.prov(out[-1]).edges = [
                    regions.edge(img, p, q) if p else [p, q] for p in self.source_pcs(it[2], it[1])
                ]
            elif kind == "label":
                out.append(c_ast.Label(self.goto_label(it[1]), c_ast.EmptyStatement()))
            elif kind == "if":
                out += self.convert_if(it)
            elif kind == "switch":
                out += self.convert_switch(it)
                self.prov["switches"].append(self.source_pc(it[3]))
            elif len(it) > 3:
                out.append(self.convert_latched(it))
                self.prov["loops"] += filter(None, [self.head_pc(it[2])])
            else:
                out.append(self.convert_loop(self.convert(it[1])))
                self.prov["loops"] += filter(None, [self.head_pc(it[2])])
        return merge_tails(out)

    def marked(self, out, emit, ops, file=None):
        """Run ``emit``, which appends statements to ``out``, and mark each it appends as
        printing ``ops`` and the operations it builds, else as artifact ``file``."""
        saved, self.printing, n = self.printing, list(ops), len(out)
        emit()
        got, self.printing = self.printing, saved
        for i in range(n, len(out)):
            out[i] = self.mark(out[i], got, file)

    def mark(self, st, ops, file=None):
        """Statement ``st`` marked as printing ``ops`` in the current visit, or as ``file``
        when it prints no instruction's; a jump, a statement already marked and one of
        neither as it is."""
        jump = isinstance(st, JUMPS) and not (isinstance(st, c_ast.Return) and st.expr)
        if cn.rec_of(st) is not None or jump:
            return st
        if any(o.pc for o in ops):
            rec = ("pc", self.f.name, *self.visit, ops)
        elif file and not isinstance(st, c_ast.Return):
            rec = ("tag", file)
        else:
            return st
        cn.prov(st).rec = self.mod.marks.add(rec)
        return st

    def latch_edge(self, u, h):
        """``(condition, copy items)`` of latch ``u``'s back edge to loop head ``h``."""
        for t, c in self.g.succ[u]:
            if t == h or [x for x, _ in self.g.succ.get(t, ())] == [h]:
                return self.g.cond(c), (
                    [i for i in self.g.items[t] if i[0] == "copy"] if t != h else []
                )
        raise AssertionError(u)

    def convert_latched(self, it):
        """A loop whose latch ``it[3]`` is its ``do``/``while`` condition: the latch's
        statements, its back edge's test and copies as one expression."""
        body = strip_continue(self.convert(it[1]))
        f, copies = self.latch_edge(it[3], it[2])
        pre = expressions(self.convert([i for i in self.g.items[it[3]] if i[0] == "ops"]))
        post = expressions(self.convert(copies))
        self.term = self.branch_of(it[3])
        c = self.cond(f, self.f.conds.exclusive(self.f.conds.reads(f))).node
        self.term = None
        if pre:
            c = c_ast.ExprList([*pre, c])
        if post:
            c = cn.binop("&&", c, c_ast.ExprList([*post, cn.const(1)]))
        return c_ast.DoWhile(c, cs.braced(body))

    def halt(self):
        """The return after a ``trap``, which does not return: zero results."""
        rt = self.mod.ret_type(self.f)
        if len(self.f.gives) > 1:
            return cn.ret(c_ast.CompoundLiteral(cn.typename(rt), c_ast.InitList([cn.const(0)]), []))
        return cn.ret() if rt == "void" else cn.ret(cn.const(0))

    def tail_site(self, p, t):
        """Record the tail call graph node ``p`` makes into node ``t``: the instruction taking
        the edge into the callee of ``t``'s first call."""
        src = self.source_pc(p, t)
        for o in (o for b in self.blocks(t) for o in b.ops if o.name == "func.call"):
            callee = o.prop("callee")[1:]
            if callee in self.mod.lifted and src:
                entry = self.mod.lifted[callee][0]
                self.prov.setdefault("calls", []).append(
                    [regions.edge(self.mod.mem.image, src, entry)[0], callee]
                )
                return

    def goto_label(self, node):
        """The C label of graph node ``node``, numbered on first use."""
        return self.labels.setdefault(node, f"L{len(self.labels) + 1}")

    def blocks(self, n):
        """The blocks graph node ``n`` holds, those of its condition's effects last."""
        items = self.g.items[n] + [it for fx in self.g.effects.get(n, ()) for it in fx[0]]
        return [it[1] for it in items if it[0] == "ops"]

    def own_pc(self, n):
        """The address of the first instruction graph node ``n`` itself runs, or None."""
        return next(filter(None, (site_pc(o) for b in self.blocks(n) for o in b.ops)), None)

    def first_pc(self, n):
        """The address of the first instruction graph node ``n`` runs, or for one of none (its
        copies, or the choice of where a loop entered at several places starts) the lowest
        of the nodes it leads to."""
        seen, todo, found = {n}, [n], []
        while todo:
            x = todo.pop()
            if pc := self.own_pc(x):
                found.append(pc)
                continue
            new = {t for t, _ in self.g.succ.get(x, ())} - seen
            seen |= new
            todo += new
        return min(found) if found else self.source_pc(n)

    def falls(self, p, y):
        """Whether the edge from graph node ``p`` to ``y`` is the machine code's fall-through
        into the next instruction (none into a node no instruction starts)."""
        img, a, q = self.mod.mem.image, self.source_pc(p, y), self.first_pc(y)
        if not a or not q:
            return False
        a, b = regions.edge(img, a, q)
        return b == regions.successors(img, a)[0] and OPS.get(img[a]) != ("JMP", "abs")

    def head_pc(self, h):
        """The address of the instruction loop head ``h`` starts at: its back edge's
        target, or the first of a loop entered at several places; None where no instruction
        starts it."""
        q = self.first_pc(h)
        for u, v in sorted(self.g.back) if self.own_pc(h) or not self.blocks(h) else ():
            p = self.source_pc(u, h) if v == h else None
            if p and q:
                img = self.mod.mem.image
                return regions.through(img, regions.edge(img, p, q)[1])
        return q

    def source_pcs(self, x, t):
        """The addresses of the instructions branching from graph node ``x`` to node ``t``:
        each branch composed into ``x`` (a short-circuit condition) with an edge toward it."""
        if not self.blocks(x):
            preds = [p for p, es in self.g.succ.items() if any(u == x for u, _ in es)]
            if len(preds) == 1 and preds[0] in self.g.composed:
                x = preds[0]
        if x not in self.g.composed:
            return [self.source_pc(x, t)]
        while not self.blocks(t) and len(self.g.succ.get(t, ())) == 1:
            t = self.g.succ[t][0][0]
        names = {b.name for b in self.blocks(t)}
        pcs = [b.ops[-1].pc for b in self.blocks(x) if names & set(b.ops[-1].succs)]
        return [p for p in pcs if p] or [self.source_pc(x, t)]

    def source_pc(self, x, t=None):
        """The address of the instruction branching from graph node ``x`` (to node ``t``):
        the last of its terminators with an edge to ``t``'s block, else its last."""
        terms = [b.ops[-1] for b in self.blocks(x)]
        terms += [e[0] for it in self.g.items[x] if it[0] in ("copy", "return") for *_, e in it[1]]
        while t is not None and not self.blocks(t) and len(self.g.succ.get(t, ())) == 1:
            t = self.g.succ[t][0][0]
        name = self.blocks(t)[0].name if t is not None and self.blocks(t) else None
        hit = [o for o in terms if name in o.succs] or terms
        for o in reversed(hit[-1].parent.ops if hit else ()):
            if o.pc:
                return o.pc
        return None

    def convert_if(self, it):
        """An ``if``; one whose then-branch jumps continues with its else-branch after it."""
        x = it[5]
        if x in self.g.composed and x not in self.prov.setdefault("composed", set()):
            self.prov["composed"].add(x)
            self.prov["conditions"].append([b.ops[-1].pc for b in self.blocks(x)])
        visit = self.visit
        (then, els), tail = shared_jump([self.convert(it[3]), self.convert(it[4])])
        self.visit = visit
        f = it[1]
        if not then and not els and x not in self.g.effects:
            return tail
        if not then and els:
            then, els, f = els, then, ~f
        fx = self.g.effects.get(x)
        self.term = self.branch_of(x)
        c, n = self.cond(f, it[2], fx), self.cond(~f, it[2], fx)
        self.term = None
        if c.lo == c.hi and not fx:
            # A condition of one value: its branch.
            return [*(then if c.lo else els), *tail]
        if not then and not els:
            return [cn.void(c.node), *tail]
        if els and cs.ends_in_jump(then):
            return [iff(c.node, then, [], n.node), *els, *tail]
        return [iff(c.node, then, els, n.node), *tail]

    def convert_switch(self, it):
        """A ``switch`` over a selector family, each arm leaving it by its own jump."""
        fam = it[1]
        saved, self.printing = self.printing, []
        sel = clean(self.ex(fam), self.f.width(fam)).node
        got, self.printing = self.printing, saved
        got = [o for o in (self.branch_of(it[3]),) if o is not None] + got
        if any(o.pc for o in got):
            sel = cn.marked(sel, self.mod.marks.add(("pc", self.f.name, *self.visit, got)))
        labels = [[None if k is None else self.label(fam, k).node for k in ks] for ks, _ in it[2]]
        bodies, tail = [self.convert(b) for _, b in it[2]], []
        if any(None in ks for ks in labels) and not any(
            isinstance(st, c_ast.Break)
            for b in bodies
            for st in cs.walk(b, (*cs.LOOPS, c_ast.Switch))
        ):
            bodies, tail = shared_jump(bodies)
        cases = []
        for ks, body in zip(labels, bodies):
            body = body if cs.ends_in_jump(body) else [*body, c_ast.Break()]
            *first, last = ks
            cases += [c_ast.Case(k, []) if k is not None else c_ast.Default([]) for k in first]
            arm = [cs.braced(body)]
            cases.append(c_ast.Case(last, arm) if last is not None else c_ast.Default(arm))
        return [c_ast.Switch(sel, cs.braced(cases)), *tail]

    @staticmethod
    def convert_loop(body):
        """A loop as ``while`` (an exit test first), ``do``/``while`` (an exit test last and
        no other ``continue``) or ``for (;;)``."""
        body = strip_continue(body)

        def exits(st, jump):
            if not isinstance(st, c_ast.If) or cs.block(st.iffalse):
                return False
            then = cs.block(st.iftrue)
            return len(then) == 1 and isinstance(then[0], jump)

        if body and exits(body[0], c_ast.Break):
            return c_ast.While(negation(body[0]), cs.braced(body[1:]))
        if body and exits(body[-1], c_ast.Break) and not continues(body[:-1]):
            return c_ast.DoWhile(negation(body[-1]), cs.braced(body[:-1]))
        if len(body) > 1 and isinstance(body[-1], c_ast.Break) and exits(body[-2], c_ast.Continue):
            if not continues(body[:-2]):
                return c_ast.DoWhile(body[-2].cond, cs.braced(body[:-2]))
        return c_ast.For(None, None, None, cs.braced(body))

    def head(self):
        """The C declaration of the function and its parameters' names."""
        f = self.f
        if not f.private:
            names = ["a", "p"][: 1 + f.reads_status()]
            for (arg, _), n in zip(f.blocks[0].args, names):
                self.names[self.classes.get(arg, arg)] = n
            return (
                cn.function(self.name, self.mod.ret_type(f), [(n, "uint8_t") for n in names]),
                names,
            )
        params = [a for a, _ in f.blocks[0].args]
        self.params = names = [self.var_of(p, f.width(p)) for p in params]
        ps = [(n, self.types.pop(n)) for n in names]
        return (
            cn.function(self.name, self.mod.ret_type(f), ps, ("static",)),
            names,
        )

    def definition(self):
        """The C definitions of the function: wayward-eagle's pieces of it, their
        prototypes first."""
        self.count()
        self.plan()
        self.merge()
        head, _ = self.head()
        body = self.convert(self.body)
        if len(self.f.gives) != 1:
            while body and isinstance(body[-1], c_ast.Return) and body[-1].expr is None:
                body.pop()
        structured = goto_edges(body)
        cn.settle(body)
        locals_ = [cn.decl(v, self.types[v]) for v in sorted(self.types, key=cs.order)]
        self.head_decl = head
        got = reduce_function(
            cn.define(head, [*locals_, *body]),
            NORETURN,
            cn.type_decl("uint8_t"),
            outer=self.mod.outer,
            name=namer(self.mod.hw_names),
        )
        if self.f.gives:
            result_pieces(got, self.mod.ret_type(self.f))
        exit_predicates(got)
        self.prov["pieces"] = [
            x.decl.name for x in got if x.decl.name != self.name and not is_helper(x)
        ]
        for fd in got:
            simplify_exits(fd)
        self.prov["gotos"] = goto_edges(got)
        left = Counter(map(tuple, self.prov["gotos"]))
        for e in structured:
            if left[tuple(e)]:
                left[tuple(e)] -= 1
            else:
                self.prov["reduced"].append(e)
        pieces = set(self.prov["pieces"])
        for fd in got:
            if self.mod.result_types:
                fd.body.block_items = prune_projections(fd.body.block_items, self.mod.result_types)
            zeroed(fd.body.block_items)
            conditionals(fd, self.mod.outer)
            join_tail_calls(fd, pieces)
        if not self.f.private:
            got[-1].body.block_items[:0] = self.mod.guards.get(self.name, [])
        tag = self.mod.marks.add
        for fd in got:
            cn.prov(fd).rec, cn.prov(fd.body).rec = tag(("tag", "frame")), tag(("tag", "frame"))
        return [*prototypes(got), *got]


def element(name, a):
    """``name[(uint16_t)(a - name_ORG)]``; of a block array ``Bb``, ``Bb[Bb_IX(a)]``: where
    each state's header places address ``a``."""
    if name[0] == "B":
        return cn.index(name, cn.call(f"{name}_IX", a))
    return cn.index(name, cn.cast("uint16_t", cn.binop("-", a, cn.ident(name + "_ORG"))))
