"""Table extents from certified run facts (docs/extents.md).

Each indexed absolute access with one base reads or writes a table; a table ends where the facts
prove the next object starts (an index family's next array, a contradicting use, code, a loop
bound), else at the bytes its accesses reach. An access past its table's extent overruns it."""

from __future__ import annotations

import collections
from dataclasses import dataclass, field

from jennings import isa
from jennings.dataflow import flow

from . import masks

__all__ = ["Layout", "Overrun", "Program", "layout", "KINDS", "PROOFS"]

#: Indexed absolute and zero-page modes.
INDEXED = frozenset({"absx", "absy", "zpx", "zpy"})
REGS = ("A", "X", "Y")
FLAGS = ("N", "Z", "C")
#: Locations that hold no data value.
NONVALUE = frozenset({"N", "Z", "C", "V", "D", "I", "B", "SP", "PC"})
#: Operations whose result is a new value, not a copy of an input's.
DERIVED = frozenset(
    {"AND", "ORA", "EOR", "ASL", "LSR", "ROL", "ROR", "BIT"}
    | {"ANC", "ALR", "ARR", "SBX", "SLO", "SRE", "RLA", "RRA"}
)
COMPARE = frozenset({"CMP", "CPX", "CPY", "DCP"})
#: Operations a loop induction steps by.
STEPS = frozenset({"INX", "INY", "DEX", "DEY", "TAX", "TAY", "TXA", "TYA", "ADC", "SBC"})
EXITS = frozenset({"RTS", "RTI", "BRK"})
LOAD0, STORE0 = 0x10000, 0x20000
#: The kinds of the sink tags that are no device register: address bytes, index, code.
KINDS = {"alo": "lo", "ahi": "hi", "index": "index", "opcode": "opcode", "branch": "branch"}
#: The proof kinds of an extent, in report order.
PROOFS = ("parallel", "type", "code", "store", "loop", "guard", "none")


def kind(tag):
    """The kind of sink ``tag``: an address byte, index or code tag's own, a device register's
    by its name's word half (``_LO``, ``_HI``), else a control value."""
    if tag in KINDS:
        return KINDS[tag]
    return "lo" if tag.endswith("_LO") else "hi" if tag.endswith("_HI") else "ctl"


def bits(b):
    """The positions of the set bits of ``b``."""
    out = []
    while b:
        low = b & -b
        out.append(low.bit_length() - 1)
        b ^= low
    return out


def label(pc, store):
    """An access's name: R or W and its instruction."""
    return f"{'W' if store else 'R'}${pc:04X}"


def gcd_stride(ixs):
    """The gcd of the gaps between index values ``ixs`` (1 for one value)."""
    ixs, g = sorted(ixs), 0
    for a, b in zip(ixs, ixs[1:]):
        x, y = g, b - a
        while y:
            x, y = y, x % y
        g = x
    return g or 1


class Flow:
    """Directed value flow between nodes; a node's type is the set of sink tags reachable from
    it (:meth:`types`), each with one instruction tagging it."""

    def __init__(self):
        self.succ = collections.defaultdict(set)
        self.tags, self.tagwhy = {}, {}

    def edge(self, a, b):
        """Value flows from ``a`` to ``b``."""
        if a != b:
            self.succ[a].add(b)

    def types(self, tagged):
        """Give each node the tags reachable from it, from ``tagged`` ``{node: {tag: pc}}``."""
        pred = collections.defaultdict(set)
        for a, bs in self.succ.items():
            for b in bs:
                pred[b].add(a)
        tags = collections.defaultdict(dict)
        for n, ts in tagged.items():
            tags[n].update(ts)
        work = list(tagged)
        while work:
            n = work.pop()
            for p in pred[n]:
                new = {t: w for t, w in tags[n].items() if t not in tags[p]}
                if new:
                    tags[p].update(new)
                    work.append(p)
        self.tagwhy = tags
        self.tags = {n: set(ts) for n, ts in tags.items()}


class Program:  # pylint: disable=too-many-instance-attributes
    """The certified runs as a dataflow problem: each executed instruction's forms and their
    dependences (jennings ``flow``), and reaching definitions over the executed edges, an exit
    reaching each entry through memory."""

    def __init__(self, facts, images, entries, volatile=(), names=None):
        self.f, self.mem = facts, bytes(images[0])
        self.memories = [bytes(m) for m in images]
        self.entries = sorted(set(entries) & set(facts.executed))
        self.volatile = [tuple(r) for r in volatile]
        self.names = names
        self.stored = set()
        for (_, s), at in facts.accesses.items():
            if s:
                self.stored.update(at)
        slots = collections.defaultdict(list)
        for (pc, store, i), at in facts.slots.items():
            slots[pc].append((i, store, frozenset(at)))
        self.slots = {pc: sorted(v) for pc, v in slots.items()}
        self.code, self.insn = set(), {}
        for pc in sorted(facts.executed):
            self.insn[pc] = self._decode(pc)
            for v in self.insn[pc]:
                self.code.update(range(pc, pc + v["len"]))
        self.fixed = {a for a in self.code if a in facts.executed or a not in self.stored}
        self.succ = collections.defaultdict(set)
        for a, b in facts.edges:
            self.succ[a].add(b)
        self.exits = {
            pc for pc, v in self.insn.items() if not self.succ[pc] and v[0]["mn"] in EXITS
        }
        self._reaching()

    def device(self, a):
        """Whether address ``a`` is volatile."""
        return masks.within(a, self.volatile)

    @staticmethod
    def stack(a):
        """Whether address ``a`` is on the stack page."""
        return 0x100 <= a < 0x200

    def tag(self, addrs):
        """The device register named at every one of ``addrs``, None where they name not one."""
        if self.names is None or not addrs or not all(self.device(a) for a in addrs):
            return None
        got = {getattr(self.names(a), "name", None) for a in addrs}
        return got.pop() if len(got) == 1 and None not in got else None

    def accesses(self, pc):
        """``[(i, store, addresses)]`` of the data accesses of ``pc`` in order."""
        if pc in self.slots:
            return self.slots[pc]
        out = []
        for store in (False, True):
            at = self.f.accesses.get((pc, store))
            if at:
                out.append((len(out), store, frozenset(at)))
        return out

    def loc(self, pc, i, at):
        """The location of access ``i`` of ``pc`` reaching ``at``."""
        if all(self.device(a) for a in at):
            return ("dev", pc, i)
        if all(self.stack(a) for a in at):
            return "STK"
        if len(at) == 1:
            return next(iter(at))
        return ("s", pc, i)

    def _decode(self, pc):
        """The forms of the instruction at ``pc``, one per opcode its fetches held."""
        acc = self.accesses(pc)
        loads = [(i, at) for i, s, at in acc if not s]
        stores = [(i, at) for i, s, at in acc if s]

        def loc(x):
            if isinstance(x, int) and x >= STORE0:
                return self.loc(pc, *stores[x - STORE0])
            if isinstance(x, int) and x >= LOAD0:
                return self.loc(pc, *loads[x - LOAD0])
            return x

        forms = []
        for op in sorted(self.f.fetches.get(pc, ())) or [self.mem[pc]]:
            mn, mode = isa.OPCODES[op]
            n = isa.MODE_LEN[mode]
            image = bytearray(self.mem)
            image[pc] = op
            operands = {k: pc + k for k in range(1, n) if pc + k in self.stored}
            adr = []
            out = flow(
                bytes(image),
                pc,
                [LOAD0 + k for k in range(len(loads))],
                [STORE0 + k for k in range(len(stores))],
                operands,
                adr,
                addressed=False,
            )
            addrs = []
            for _, _, ins in adr:
                ptr = sorted(x for x in ins if isinstance(x, int) and LOAD0 <= x < STORE0)
                addrs.append(({loc(x) for x in ins}, [loc(x) for x in ptr]))
            defs = {loc(o): {loc(x) for x in ins} for o, ins in out.items()}
            forms.append(
                {
                    "mn": mn,
                    "mode": mode,
                    "len": n,
                    "defs": defs,
                    "addrs": addrs,
                    "operands": operands,
                    "stores": stores,
                }
            )
        return forms

    def _reaching(self):  # pylint: disable=too-many-locals,too-many-branches
        """Reaching definitions as bitsets: ``ids`` ``{(pc, loc): id}``, ``defs`` ``[(pc, loc)]``
        (``pc`` None at an entry), ``IN`` per instruction."""
        self.ids, self.defs = {}, []
        self.bylock = collections.defaultdict(int)

        def tracked(loc):
            return loc in REGS or loc in FLAGS or loc == "STK" or isinstance(loc, int)

        def did(pc, loc):
            if (pc, loc) not in self.ids:
                self.ids[(pc, loc)] = len(self.defs)
                self.defs.append((pc, loc))
                self.bylock[loc] |= 1 << self.ids[(pc, loc)]
            return self.ids[(pc, loc)]

        gen, kill, locs = {}, {}, set()
        for pc, forms in self.insn.items():
            gen[pc] = 0
            for v in forms:
                for loc, ins in v["defs"].items():
                    locs.update(x for x in ins if tracked(x))
                    if tracked(loc):
                        gen[pc] |= 1 << did(pc, loc)
                for ins, _ in v["addrs"]:
                    locs.update(x for x in ins if tracked(x))
                locs.update(v["operands"].values())
            locs.update((pc, pc + 1))
        entry = 0
        for loc in sorted(locs, key=str):
            entry |= 1 << did(None, loc)
        zero = self._zero_edges(did)
        memmask = 0
        for loc, b in self.bylock.items():
            if isinstance(loc, int) or loc == "STK":
                memmask |= b
        for pc, forms in self.insn.items():
            kill[pc] = 0
            for loc in forms[0]["defs"]:
                if tracked(loc) and all(loc in v["defs"] for v in forms):
                    kill[pc] |= self.bylock[loc]
        heads = set(self.entries)
        succ = {
            pc: [
                q for q in self.succ[pc] | (heads if pc in self.exits else set()) if q in self.insn
            ]
            for pc in self.insn
        }
        pred = collections.defaultdict(list)
        for pc, qs in succ.items():
            for q in qs:
                pred[q].append(pc)
        order, seen = [], set(heads)
        for h in self.entries:
            stack = [(h, iter(succ.get(h, ())))]
            while stack:
                pc, it = stack[-1]
                q = next(it, None)
                if q is None:
                    order.append(pc)
                    stack.pop()
                elif q not in seen:
                    seen.add(q)
                    stack.append((q, iter(succ[q])))
        order = order[::-1] + [pc for pc in self.insn if pc not in seen]
        self.IN = collections.defaultdict(int)
        out = {pc: 0 for pc in self.insn}
        changed = True
        while changed:
            changed = False
            for q in order:
                i = entry if q in heads else 0
                for pc in pred[q]:
                    add = out[pc] & memmask if pc in self.exits and q in heads else out[pc]
                    for r, (zd_r, lit) in zero.get((pc, q), ()):
                        rd = self.IN[pc] & self.bylock[r]
                        zd = self.IN[pc] & self.bylock["Z"]
                        same = {self.defs[d][0] for d in bits(rd)} == {
                            self.defs[d][0] for d in bits(zd)
                        }
                        if rd and rd & ~zd_r == 0 and same:
                            add = (add & ~self.bylock[r]) | lit
                    i |= add
                self.IN[q] = i
                o = gen[q] | (i & ~kill[q])
                if o != out[q]:
                    out[q], changed = o, True

    def _zero_edges(self, did):
        """``{(branch, target): [(reg, (defs, literal))]}``: the edges a branch takes where a
        register is zero, its Z set by every instruction defining it in its own flow."""
        out = collections.defaultdict(list)
        zdefs = {}
        for r in REGS:
            zdefs[r] = 0
            for w, fs in self.insn.items():
                if (
                    len(fs) == 1
                    and r in fs[0]["defs"]
                    and fs[0]["defs"].get("Z") == fs[0]["defs"][r]
                ):
                    zdefs[r] |= 1 << self.ids[(w, r)]
        for pc, forms in self.insn.items():
            v = forms[0]
            if v["mn"] not in ("BEQ", "BNE") or len(forms) > 1:
                continue
            off = self.mem[(pc + 1) & 0xFFFF]
            taken = (pc + 2 + (off - 256 if off > 127 else off)) & 0xFFFF
            q = taken if v["mn"] == "BEQ" else pc + 2
            for r in REGS:
                out[(pc, q)].append((r, (zdefs[r], 1 << did(("zero", pc), r))))
        return out

    def reach(self, pc, loc):
        """The ids of the definitions of location ``loc`` reaching ``pc``."""
        return bits(self.IN[pc] & self.bylock.get(loc, 0))

    def index_defs(self, pc):
        """The definitions of the index register of the indexed instruction at ``pc``."""
        mode = self.insn[pc][0]["mode"]
        return frozenset(self.reach(pc, "X" if mode in ("absx", "zpx") else "Y"))

    def sources(self, pc, loc):
        """The nodes whose value location ``loc`` holds at ``pc``, but literals (an unpatched
        immediate load's or an entry register's value, a fresh type at each use)."""
        if isinstance(loc, tuple):
            return [] if loc[0] == "dev" else [loc]
        if loc in REGS or loc == "STK" or isinstance(loc, int):
            return [d for d in self.reach(pc, loc) if not self.literal(d)]
        return []

    def literal(self, d):
        """Whether definition ``d`` is a literal."""
        q, loc = self.defs[d]
        if q is None or isinstance(q, tuple):
            return loc in REGS
        return loc in REGS and self.immediate(q)

    def immediate(self, q):
        """Whether the instruction at ``q`` takes an immediate no store writes."""
        return self.insn[q][0]["mode"] == "imm" and q + 1 not in self.stored


def classes(P, graph):  # pylint: disable=too-many-branches
    """Fill ``graph`` with the value flow of the certified runs ``P`` and type its nodes by
    the sinks they reach: device registers, address bytes, indexes, opcodes, branch offsets."""
    tagged = collections.defaultdict(dict)

    def tag(nodes, t, pc):
        for n in nodes:
            tagged[n].setdefault(t, pc)

    for pc, forms in P.insn.items():
        for v in forms:
            mn = v["mn"]
            for o, ins in v["defs"].items():
                if o in NONVALUE:
                    continue
                me = P.ids.get((pc, o), o)
                srcs = () if mn in DERIVED else [x for x in ins if x not in NONVALUE]
                for s in (s for x in srcs for s in P.sources(pc, x)):
                    graph.edge(s, me)
                if isinstance(o, tuple) and o[0] == "dev":
                    t = P.tag(next(at for i, at in v["stores"] if ("dev", pc, i) == o))
                else:
                    t = P.tag({o}) if isinstance(o, int) else None
                if t:
                    tag([me], t, pc)
            for ins, ptr in v["addrs"]:
                for r in ("X", "Y"):
                    if r in ins:
                        tag(P.reach(pc, r), "index", pc)
                if v["mode"] in ("indy", "indx", "ind"):
                    for k, loc in enumerate(ptr[:2]):
                        tag(P.sources(pc, loc), "alo" if k == 0 else "ahi", pc)
                for off, loc in v["operands"].items():
                    if loc in ins:
                        tag(P.reach(pc, loc), "alo" if off == 1 else "ahi", pc)
            if mn in ("JMP", "JSR"):
                for off, loc in v["operands"].items():
                    tag(P.reach(pc, loc), "alo" if off == 1 else "ahi", pc)
        for i, store, at in P.accesses(pc):
            if store and P.loc(pc, i, at) == ("s", pc, i):
                for a in at:
                    if (None, a) in P.ids:
                        graph.edge(("s", pc, i), P.ids[(None, a)])
        if pc in P.stored:
            tag(P.reach(pc, pc), "opcode", pc)
        if forms[0]["mode"] == "rel" and pc + 1 in P.stored:
            tag(P.reach(pc, pc + 1), "branch", pc)
    graph.types(tagged)


def inductions(P):  # pylint: disable=too-many-locals
    """``{(pc, store): (lo, hi)}``: indexed accesses whose index is a loop induction the code
    bounds (stepped by constants around a cycle from immediates, its exit tested on it), with
    the facts' index range."""
    deps = {}
    for pc, forms in P.insn.items():
        v = forms[0]
        for o, ins in v["defs"].items():
            if o in REGS:
                deps[P.ids[(pc, o)]] = (v, [s for x in ins if x in REGS for s in P.reach(pc, x)])
    step = {
        d for d, (v, _) in deps.items() if v["mn"] in STEPS and v["mode"] in ("impl", "imm", "acc")
    }

    def ring(d):
        seen, todo, cyc = {d}, [d], False
        while todo:
            for s in deps.get(todo.pop(), (None, []))[1]:
                cyc |= s == d
                if s in step and s not in seen:
                    seen.add(s)
                    todo.append(s)
        return seen, cyc

    def imm(d):
        pc = P.defs[d][0]
        return pc is not None and not isinstance(pc, tuple) and P.insn[pc][0]["mode"] == "imm"

    rings = {d: ring(d) for d in step}
    ind = {d for d, (_, cyc) in rings.items() if cyc}

    def started(d):
        return all(s in step or imm(s) for x in rings[d][0] for s in deps.get(x, (None, []))[1])

    tests = []
    for pc, forms in P.insn.items():
        if forms[0]["mode"] != "rel":
            continue
        for fl in FLAGS:
            for s in P.reach(pc, fl):
                q = P.defs[s][0]
                if q is None or isinstance(q, tuple):
                    continue
                w = P.insn[q][0]
                if w["mn"] in COMPARE and w["mode"] != "imm":
                    continue
                own = {P.ids.get((q, r)) for r in REGS}
                tests.append(
                    own | {x for r in REGS if r in w["defs"].get(fl, ()) for x in P.reach(q, r)}
                )
    bounded = {d for d in ind if started(d) and any(t & rings[d][0] for t in tests)}
    out = {}
    for (pc, store, _), pairs in P.f.bases.items():
        if pc not in P.insn or P.insn[pc][0]["mode"] not in INDEXED:
            continue
        ds = P.index_defs(pc)
        if any(d in bounded for d in ds) and all(d in bounded or imm(d) for d in ds):
            ix = [x for _, x in pairs]
            lo, hi = out.get((pc, store), (min(ix), max(ix)))
            out[(pc, store)] = (min(lo, *ix), max(hi, *ix))
    return out


def _cut(succ, sources, drop, target):
    """Whether no path of ``succ`` from ``sources`` reaches ``target`` without edge ``drop``."""
    seen, todo = set(sources), list(sources)
    while todo:
        a = todo.pop()
        if a == target:
            return False
        for b in succ.get(a, ()):
            if (a, b) != drop and b not in seen:
                seen.add(b)
                todo.append(b)
    return True


def _mask(P, pc, r, scale=1, depth=8):
    """The greatest value location ``r`` may hold at ``pc`` by what defines it: an ``AND``
    with an immediate, shifted left by ``ASL``, moved by transfers; None where none limits it."""
    ds = P.reach(pc, r)
    if not ds or depth == 0:
        return None
    got = []
    for d in ds:
        q, _ = P.defs[d]
        if q is None or isinstance(q, tuple):
            return None
        v = P.insn[q][0]
        if v["mn"] == "AND" and P.immediate(q):
            got.append(P.mem[q + 1] * scale)
        elif v["mn"] == "ASL" and v["mode"] == "acc":
            got.append(_mask(P, q, "A", scale * 2, depth - 1))
        elif v["mn"] in ("TAX", "TAY"):
            got.append(_mask(P, q, "A", scale, depth - 1))
        elif v["mn"] in ("TXA", "TYA"):
            got.append(_mask(P, q, v["mn"][1], scale, depth - 1))
        else:
            return None
    return None if None in got else min(max(got), 0xFF)


def guards(P):
    """``{(pc, store): (count, why)}``: indexed accesses whose index the code limits to
    ``count`` values: an ``AND`` mask on every definition, or a compare with an immediate whose
    lower branch every path from the index's definitions to the access takes."""
    tests = collections.defaultdict(list)
    for c, forms in P.insn.items():
        v = forms[0]
        if v["mn"] in ("CPX", "CPY") and P.immediate(c):
            r = v["mn"][2]
            for b in P.succ.get(c, ()):
                w = P.insn.get(b, [{}])[0]
                if w.get("mn") in ("BCS", "BCC") and set(P.reach(b, "C")) == {P.ids.get((c, "C"))}:
                    taken = {t for t in P.succ.get(b, ()) if t != b + 2}
                    low = b + 2 if w["mn"] == "BCS" else next(iter(taken), None)
                    if low is not None:
                        tests[r].append((c, b, low, P.mem[c + 1]))
    out = {}
    for (pc, store, _), _ in P.f.bases.items():
        if pc not in P.insn or P.insn[pc][0]["mode"] not in INDEXED:
            continue
        r = "X" if P.insn[pc][0]["mode"] in ("absx", "zpx") else "Y"
        m = _mask(P, pc, r)
        best = (m + 1, f"{label(pc, store)} indexes by a value masked to ${m:02X}") if m else None
        ds = P.reach(pc, r)
        for c, b, low, n in tests[r]:
            if ds and P.reach(c, r) == ds and (best is None or n < best[0]):
                froms = [P.defs[d][0] for d in ds]
                if any(q is None or isinstance(q, tuple) for q in froms):
                    continue
                if _cut(P.succ, [*P.entries, *froms], (b, low), pc):
                    best = (
                        n,
                        f"${c:04X} compares {r} with #${n:02X}, ${b:04X} guards {label(pc, store)}",
                    )
        if best is not None:
            out[(pc, store)] = best
    return out


@dataclass
class Overrun:  # pylint: disable=too-many-instance-attributes
    """An access past its object's extent ``[start, end)``: its instruction, kind, base, the
    addresses past it and the last valid entry a read takes in their place."""

    pc: int
    store: bool
    base: int
    past: list
    last: int
    start: int
    end: int

    def json(self):
        """JSON-ready record."""
        return {
            "pc": self.pc,
            "store": self.store,
            "base": self.base,
            "past": [self.past[0], self.past[-1], len(self.past)],
            "last": self.last,
            "extent": [self.start, self.end - 1],
        }


@dataclass
class Table:  # pylint: disable=too-many-instance-attributes
    """Indexed sites whose bases lie a field apart within one stride."""

    base: int
    stride: int
    sites: list
    at: dict
    fields: list
    start: int
    reach: int
    end: int | None = None
    proof: dict | None = None
    ftags: dict = field(default_factory=dict)
    fstored: dict = field(default_factory=dict)

    def bound(self, end, proof):
        """End the table at ``end`` with ``proof`` where that ends it earlier."""
        if self.start < end < (self.end if self.end is not None else self.reach + 1):
            self.end, self.proof = end, proof


class Layout:  # pylint: disable=too-many-instance-attributes
    """The tables, objects, block operations and overruns of the certified runs ``P``."""

    def __init__(self, P):
        self.P = P
        self.tables, self.starts, self.owner = [], [], {}
        self._sites()
        self.flow = Flow()
        for (_, store), st in self.site.items():
            if store:
                self.flow.edge(st["node"], ("F", st["base"]))
            else:
                self.flow.edge(("F", st["base"]), st["node"])
        classes(P, self.flow)
        self.tags, self.tagwhy = self.flow.tags, self.flow.tagwhy
        self.loops = inductions(P)
        self._tables()
        self._claims()
        self._parallel()
        self._based()
        for j in range(len(self.tables)):
            self._end(j)
        self._guarded()
        self._objects()
        self._types()

    def _sites(self):
        """``site`` ``{(pc, store): {base, ix, node}}``: indexed absolute accesses with one
        base; ``bybase`` the sites of each base."""
        P, bases = self.P, collections.defaultdict(set)
        for (pc, _, _), pairs in P.f.bases.items():
            bases[pc].update(b for b, _ in pairs)
        self.site = {}
        for (pc, store, i), pairs in sorted(P.f.bases.items()):
            if pc not in P.insn:
                continue
            b, *more = sorted(bases[pc])
            if P.insn[pc][0]["mode"] in INDEXED and not more and not P.device(b) and not P.stack(b):
                s = self.site.setdefault(
                    (pc, store), {"base": b, "ix": set(), "node": ("s", pc, i)}
                )
                s["ix"].update(x for _, x in pairs)
        self.bybase = collections.defaultdict(list)
        for k, s in self.site.items():
            self.bybase[s["base"]].append(k)

    def _tables(self):
        """``tables`` of the sites; ``block`` the loop-bounded dense sweeps across another
        table's start, grouped apart."""
        self.block = set()
        self._group()
        for k in self.loops:
            if k in self.site:
                at = sorted(self.tables[self.owner[k]].at[k])
                if at[-1] - at[0] + 1 == len(at) and any(at[0] < s <= at[-1] for s in self.starts):
                    self.block.add(k)
        if self.block:
            self._group()

    def _group(self):
        """``tables`` of the sites but block operations, by start: bases a field apart within
        one stride."""
        groups = []
        bybase = {b: [k for k in ks if k not in self.block] for b, ks in self.bybase.items()}
        bybase = {b: ks for b, ks in bybase.items() if ks}
        for b in sorted(bybase):
            st = gcd_stride(set().union(*(self.site[k]["ix"] for k in bybase[b])))
            g = groups[-1] if groups else {"bases": [b], "stride": 0}
            if groups and st == g["stride"] > 1 and b - g["bases"][0] < st:
                g["bases"].append(b)
            else:
                groups.append({"bases": [b], "stride": st})
        self.tables = []
        for g in groups:
            ks = [k for b in g["bases"] for k in bybase[b]]
            at = {k: {self.site[k]["base"] + x for x in self.site[k]["ix"]} for k in ks}
            self.tables.append(
                Table(
                    base=g["bases"][0],
                    stride=g["stride"],
                    sites=ks,
                    at=at,
                    fields=[b - g["bases"][0] for b in g["bases"]],
                    start=min(min(a) for a in at.values()),
                    reach=max(max(a) for a in at.values()) + 1,
                )
            )
        self._order()

    def _order(self):
        """Sort the tables by start; ``starts`` and ``owner`` (each site's table)."""
        self.tables.sort(key=lambda t: t.start)
        self.starts = sorted({t.start for t in self.tables})
        self.owner = {k: j for j, t in enumerate(self.tables) for k in t.sites}

    def _claims(self):
        """``claims`` ``{address: [claim]}``: every access's value class there, but block
        operations'."""
        P = self.P
        self.claims = collections.defaultdict(list)
        for pc, forms in P.insn.items():
            mode = forms[0]["mode"]
            for i, store, at in P.accesses(pc):
                k = (pc, store)
                if k in self.block or all(P.device(a) or P.stack(a) for a in at):
                    continue
                loc = P.loc(pc, i, at)
                if k in self.site:
                    nodes = [self.site[k]["node"]]
                elif store:
                    nodes = [P.ids.get((pc, loc), loc)]
                else:
                    nodes = [
                        P.ids[(pc, o)]
                        for v in forms
                        for o, ins in v["defs"].items()
                        if loc in ins
                        and o not in NONVALUE
                        and (pc, o) in P.ids
                        and v["mn"] not in DERIVED
                    ]
                if not nodes:
                    continue
                c = {
                    "pc": pc,
                    "store": store,
                    "site": k,
                    "indexed": mode in INDEXED or mode in ("indy", "indx"),
                    "tags": set().union(*(self.tags.get(n, set()) for n in nodes)),
                    "why": {t: w for n in nodes for t, w in self.tagwhy.get(n, {}).items()},
                }
                for a in at:
                    self.claims[a].append(c)
        self.code_ends = {a + 1 for a in P.fixed if a + 1 not in P.fixed}

    def _based(self):
        """Start each table at its base where every byte from the base to its lowest access is
        data only tables starting lower pass through."""
        P = self.P
        for j, t in enumerate(self.tables):
            b = t.base

            def through(c, lo, b=b):
                j = self.owner.get(c["site"])
                return (
                    j is not None
                    and self.tables[j].start < b
                    and max(self.tables[j].at[c["site"]]) >= lo
                )

            if (
                j not in self.parallel
                and b < t.start
                and all(
                    a not in P.fixed and all(through(c, t.start) for c in self.claims.get(a, ()))
                    for a in range(b, t.start)
                )
            ):
                t.start = b
        self._order()
        self.cuts = sorted(set(self.starts) | self.code_ends)

    def families(self):
        """``[(defs, {base: (lo, hi)}, [site])]``: index families of two or more bases, the
        sites but block operations sharing their index register's definitions."""
        fam = collections.defaultdict(list)
        for k in self.site:
            ds = self.P.index_defs(k[0])
            if ds and k not in self.block:
                fam[ds].append(k)
        out = []
        for ds, ks in sorted(fam.items(), key=lambda x: sorted(x[1])):
            rng = {}
            for k in ks:
                ix = self.site[k]["ix"]
                lo, hi = rng.get(self.site[k]["base"], (min(ix), max(ix)))
                rng[self.site[k]["base"]] = (min(lo, *ix), max(hi, *ix))
            if len(rng) > 1:
                out.append((ds, dict(sorted(rng.items())), ks))
        return out

    def arrays(self, rng, ks):
        """``[[first base, [bases], lo, hi, index lo, index hi]]`` of one family's bases ``rng``
        (``lo``/``hi`` from the first base): bases a stride or less apart one array, and bases
        whose index values are disjoint from its own."""
        stride = max(self.tables[self.owner[k]].stride for k in ks)
        out = []
        for b, (lo, hi) in rng.items():
            a = out[-1] if out else [b, [b - stride - 1], lo, hi, lo, hi]
            if out and (b - a[1][-1] <= stride or hi < a[4] or a[5] < lo):
                a[1].append(b)
                a[2], a[3] = min(a[2], lo + b - a[0]), max(a[3], hi + b - a[0])
                a[4], a[5] = min(a[4], lo), max(a[5], hi)
            else:
                out.append([b, [b], lo, hi, lo, hi])
        return out

    def _parallel(self):
        """End each array of an index family at the next array's start; the last, one index
        domain with them, at the length the others give, where no next array ends it."""
        first = {b: b + min(min(self.site[k]["ix"]) for k in ks) for b, ks in self.bybase.items()}
        fams = [(self.arrays(rng, ks), ks) for _, rng, ks in self.families()]
        root = {}

        def find(b):
            while root.setdefault(b, b) != b:
                b = root[b]
            return b

        for arrs, _ in fams:
            for a in arrs:
                for b in a[1]:
                    root[find(b)] = find(a[1][0])
        start = collections.defaultdict(lambda: 1 << 17)
        for b in list(root):
            start[find(b)] = min(start[find(b)], first[b])
        gap, domain = {}, {}
        for arrs, ks in fams:
            spans = sorted({(start[find(a[1][0])], find(a[1][0])) for a in arrs})
            if len(spans) < 2:
                continue
            ends = [(s, nxt[0], r) for (s, r), nxt in zip(spans, spans[1:])]
            n = min(e - s for s, e, _ in ends)
            reach = collections.defaultdict(int)
            for k in ks:
                at = self.tables[self.owner[k]].at[k]
                reach[find(self.site[k]["base"])] = max(reach[find(self.site[k]["base"])], *at)
            ends = [
                (s, e, r) if reach[r] >= s + n or e == s + n else (s, s + n, None)
                for (s, e, r) in ends
            ]
            ends.append((spans[-1][0], spans[-1][0] + n, None))
            for (s, r), (_, end, nxt) in zip(spans, ends):
                if nxt is not None:
                    why = f"array ${s:04X} ends at its index family's next array ${end:04X}"
                else:
                    why = f"array ${s:04X} shares its index family's domain of {n} entries"
                into = gap if nxt is not None else domain
                for j in {self.owner[k] for k in ks if find(self.site[k]["base"]) == r}:
                    if j not in into or end < into[j]["at"]:
                        into[j] = {"kind": "parallel", "at": end, "detail": why}
        for j, proof in {**domain, **gap}.items():
            self.tables[j].bound(proof["at"], proof)
        self.parallel = set(gap) | set(domain)
        self.spans = [
            (sorted({start[find(a[1][0])] for a in arrs}), ks)
            for arrs, ks in fams
            if len({find(a[1][0]) for a in arrs}) > 1
            and all(self.tables[self.owner[k]].stride == 1 for k in ks)
        ]

    def _end(self, j):
        """End table ``j`` at the atom start of its first contradiction past its start."""
        t, P = self.tables[j], self.P
        b0, st = t.base, t.stride
        roots = collections.defaultdict(set)
        for k in t.sites:
            o = (self.site[k]["base"] - b0) % st
            roots[o].add(("F", self.site[k]["base"]))
            t.fstored[o] = t.fstored.get(o, False) or k[1]
        t.ftags = {
            o: set().union(*(self.tags.get(r, set()) for r in rs)) for o, rs in roots.items()
        }
        stop = t.end if t.end is not None else t.reach
        for a in range(t.start, stop):
            o = (a - b0) % st
            if o not in roots:
                continue
            why = (
                {
                    "kind": "code",
                    "at": a,
                    "detail": f"${a:04X} is an executed opcode or constant operand",
                }
                if a in P.fixed
                else self._contradiction(t, j, a, o)
            )
            if why:
                cut = max((c for c in self.cuts if t.start < c <= a), default=None)
                end = (
                    cut
                    if cut is not None
                    else max(t.start + ((a - t.start) // st) * st, t.start + 1)
                )
                t.bound(end, why)
                return

    def _contradiction(self, t, j, a, o):
        """The first claim on address ``a`` contradicting field ``o`` of table ``t`` (index
        ``j``), None if none."""
        mine = t.ftags[o]
        for c in self.claims.get(a, ()):
            ct = self.owner.get(c["site"])
            if ct == j or (ct is not None and self.tables[ct].start <= t.start):
                continue
            km, kt = {kind(x) for x in mine}, {kind(x) for x in c["tags"]}
            if len(km) == 1 and len(kt) == 1 and km != kt:
                th = sorted(c["tags"])[0]
                return {
                    "kind": "type",
                    "at": a,
                    "detail": f"{label(c['pc'], c['store'])} takes ${a:04X} as {th} (at "
                    f"${c['why'][th]:04X}), field {o} is {'/'.join(sorted(mine))}",
                }
            if c["store"] and c["indexed"] and ct is not None and not t.fstored[o]:
                return {
                    "kind": "store",
                    "at": a,
                    "detail": f"{label(c['pc'], c['store'])} stores ${a:04X}, "
                    f"field {o} is never stored",
                }
        return None

    def _guarded(self):
        """End each table no other proof ends, every site of which the code limits
        (:func:`guards`), at the last guarded entry where its sites reach it; ``disagree`` the
        guarded sites of tables another proof ends elsewhere, a diagnostic."""
        bounds = guards(self.P)
        self.disagree = []
        for t in self.tables:
            for k in sorted(t.sites):
                if k in bounds and t.end is not None:
                    at = self.site[k]["base"] + bounds[k][0]
                    if at != t.end:
                        self.disagree.append(
                            {
                                "site": label(*k),
                                "end": t.end,
                                "proof": t.proof["kind"],
                                "guard": at,
                                "detail": bounds[k][1],
                            }
                        )
            got = [bounds.get(k) for k in t.sites]
            if t.end is not None or None in got:
                continue
            end = max(self.site[k]["base"] + g[0] for k, g in zip(t.sites, got))
            if end == t.reach:
                detail = "; ".join(sorted({g[1] for g in got}))
                t.end, t.proof = end, {"kind": "guard", "at": end, "detail": detail}

    def _objects(self):
        """``objects``: tables in address order, each absorbing the tables starting inside its
        extent, with their overruns."""
        self.objects = []
        for j, t in enumerate(self.tables):
            o = self.objects[-1] if self.objects else {"end": None, "reach": t.start}
            if t.start < (o["end"] if o["end"] is not None else o["reach"]):
                o["tables"].append(j)
                o["reach"] = max(o["reach"], t.reach)
                if t.end is not None and (o["end"] is None or t.end < o["end"]):
                    o["end"], o["proof"] = t.end, t.proof
            else:
                self.objects.append(
                    {
                        "start": t.start,
                        "tables": [j],
                        "reach": t.reach,
                        "end": t.end,
                        "proof": t.proof,
                    }
                )
        for o in self.objects:
            if o["end"] is None:
                o["end"] = o["reach"]
            self._loop_end(o)
            o["proof"] = o["proof"] or {
                "kind": "none",
                "at": o["end"],
                "detail": "the bytes its accesses reach",
            }
            o["overruns"] = self._overruns(o)
        self.of_site = {
            k: n
            for n, o in enumerate(self.objects)
            for j in o["tables"]
            for k in self.tables[j].sites
        }

    def _types(self):
        """``types``: record types stored as structs of arrays: an index family's arrays with
        no other table between them are fields of one type, and families sharing an array one
        type (no other object starting between); ``words`` the low and high byte fields of
        one value of the same records."""
        root = {}

        def find(a):
            while root.setdefault(a, a) != a:
                a = root[a]
            return a

        domain, objs = {}, [o["start"] for o in self.objects]
        for starts, _ in self.spans:
            n = min(b - a for a, b in zip(starts, starts[1:]))
            for s0, s1 in zip(starts, starts[1:]):
                if not any(s0 < s < s1 for s in objs):
                    root[find(s1)] = find(s0)
                    domain[s0] = min(domain.get(s0, n), n)
                    domain[s1] = min(domain.get(s1, n), n)
        groups = collections.defaultdict(list)
        for s in root:
            groups[find(s)].append(s)
        self.types = []
        for fields in sorted(sorted(g) for g in groups.values() if len(g) > 1):
            out = []
            for s, nxt in zip(fields, [*fields[1:], None]):
                o = next(o for o in self.objects if o["start"] <= s < o["end"])
                end = o["end"] if nxt is None else min(nxt, o["end"])
                tags = self._field_tags(s, end)
                out.append({"start": s, "end": end, "tags": sorted(tags), "sinks": tags})
            n = min(min(domain[f["start"]] for f in out), max(f["end"] - f["start"] for f in out))
            unequal = [f["start"] for f in out if f["end"] - f["start"] != n]
            self.types.append(
                {"fields": out, "records": n, "words": words(out), "unequal": unequal}
            )

    def _field_tags(self, start, end):
        """``{tag: {sink}}``: the value tags of the indexed sites' accesses in ``[start, end)``,
        each with the instructions taking the values so."""
        out = collections.defaultdict(set)
        for a in range(start, end):
            for c in self.claims.get(a, ()):
                if c["site"] in self.site:
                    for t in c["tags"]:
                        out[t].add(c["why"].get(t))
        return out

    def _loop_end(self, o):
        """End object ``o`` past a loop-bounded site's last record where another site of its
        base indexes further."""
        for j in o["tables"]:
            for k in self.tables[j].sites:
                if k not in self.loops:
                    continue
                b, (lo, hi) = self.site[k]["base"], self.loops[k]
                past = [k2 for k2 in self.bybase[b] if max(self.site[k2]["ix"]) > hi]
                if b + lo == o["start"] and past and b + hi + 1 < o["end"]:
                    o["end"] = b + hi + 1
                    o["proof"] = {
                        "kind": "loop",
                        "at": b + hi + 1,
                        "detail": f"{label(*k)} loops its index over {lo}..{hi} from ${b:04X}",
                    }

    def last(self, k, o):
        """The last valid entry of site ``k`` in object ``o``: the same field of its last
        record."""
        st = self.tables[self.owner[k]].stride
        b = self.site[k]["base"] + min(self.site[k]["ix"]) % st
        last = b + ((o["end"] - 1 - b) // st) * st
        return last if last >= o["start"] else o["end"] - 1

    def _overruns(self, o):
        """The accesses of object ``o``'s tables past its end."""
        out = []
        for j in o["tables"]:
            t = self.tables[j]
            for k in t.sites:
                past = sorted(a for a in t.at[k] if a >= o["end"])
                if past:
                    b = self.site[k]["base"]
                    out.append(Overrun(k[0], k[1], b, past, self.last(k, o), o["start"], o["end"]))
        return out

    def overruns(self):
        """Every overrun, by instruction."""
        return sorted(
            (r for o in self.objects for r in o["overruns"]), key=lambda r: (r.pc, r.store)
        )

    def extent(self, pc, store):
        """``(start, end, stride, last, base)`` of the object site ``(pc, store)`` indexes
        (``end`` exclusive, ``last`` its last valid entry), None where it is no site of one."""
        k = (pc, store)
        n = self.of_site.get(k)
        if n is None:
            return None
        o = self.objects[n]
        return (
            o["start"],
            o["end"],
            self.tables[self.owner[k]].stride,
            self.last(k, o),
            self.site[k]["base"],
        )

    def patched(self, pc):
        """Whether a store of the runs may write an operand byte of the instruction at ``pc``."""
        n = max(v["len"] for v in self.P.insn[pc]) if pc in self.P.insn else 1
        return any(pc + k in self.P.stored for k in range(1, n))

    def counts(self):
        """``{proof kind: objects}``, with ``overruns`` and ``blocks``."""
        out = dict.fromkeys(PROOFS, 0)
        for o in self.objects:
            out[o["proof"]["kind"]] += 1
        out["overruns"] = len(self.overruns())
        out["blocks"] = len(self.block)
        out["disagreements"] = len(self.disagree)
        return out

    def json(self):
        """The layout as JSON-ready data: objects with their proofs and overruns, blocks."""
        objs = []
        for o in self.objects:
            tables = [
                {
                    "base": self.tables[j].base,
                    "stride": self.tables[j].stride,
                    "fields": self.tables[j].fields,
                    "sites": [label(*k) for k in sorted(self.tables[j].sites)],
                }
                for j in o["tables"]
            ]
            objs.append(
                {
                    "start": o["start"],
                    "end": o["end"],
                    "proof": o["proof"],
                    "tables": tables,
                    "overruns": [r.json() for r in o["overruns"]],
                }
            )
        blocks = []
        for k in sorted(self.block):
            at = sorted(self.site[k]["base"] + x for x in self.site[k]["ix"])
            blocks.append({"pc": k[0], "store": k[1], "first": at[0], "last": at[-1]})
        types = [
            {
                "fields": [[f["start"], f["end"] - 1, f["tags"]] for f in t["fields"]],
                "records": t["records"],
                "words": t["words"],
                "unequal": t["unequal"],
            }
            for t in self.types
        ]
        return {
            "objects": objs,
            "blocks": blocks,
            "types": types,
            "disagreements": self.disagree,
            "counts": self.counts(),
        }


def stem(tag):
    """``(stem, half)`` of a word half's tag (``0`` low, ``1`` high), else None."""
    if tag in ("alo", "ahi"):
        return "address", int(tag == "ahi")
    for half, suffix in enumerate(("_LO", "_HI")):
        if tag.endswith(suffix):
            return tag[: -len(suffix)], half
    return None


def _halves(f):
    """``{(stem, half)}`` of field ``f``'s tags; an address half with each instruction taking
    it, so only the bytes of one pointer or operand pair."""
    out = set()
    for t in f["tags"]:
        h = stem(t)
        if h is not None and h[0] == "address":
            out |= {(("address", q), h[1]) for q in f.get("sinks", {}).get(t, {None})}
        elif h is not None:
            out.add(h)
    return out


def words(fields):
    """``[[low start, high start]]``: field pairs of a type, one taken as the low half of the
    values the other is the high half of at the same sink and never as their high half; pairs
    of fields taken as one half only first, then the nearest, each field in one pair."""
    halves = [_halves(f) for f in fields]
    cands = []
    for i, h in enumerate(halves):
        lows = {x for x, half in h if not half and (x, 1) not in h}
        for j, g in enumerate(halves):
            if j != i and any((x, 1) in g for x in lows):
                cands.append((any((x, 0) in g for x in lows), abs(j - i), i, j))
    out, used = [], set()
    for _, _, i, j in sorted(cands):
        if i not in used and j not in used:
            used |= {i, j}
            out.append([fields[i]["start"], fields[j]["start"]])
    return sorted(out)


def layout(facts, images, entries, volatile=(), names=None):
    """The :class:`Layout` of run ``facts`` of ``entries`` from the start ``images``,
    ``volatile`` the device ranges and ``names`` the device register at an address."""
    return Layout(Program(facts, images, entries, volatile, names))


#: ``cgen.translate``'s ``tables`` for no table detection: the lift uses no extent objects.
NONE = "none"


@dataclass(frozen=True)
class Span:
    """A declared table or view: ``[start, end)`` of ``stride``-byte records, its fields
    ``((offset, name), ...)`` and its views (spans inside it, each its own extent)."""

    start: int
    end: int
    stride: int = 1
    name: str | None = None
    fields: tuple = ()
    views: tuple = ()

    @classmethod
    def from_json(cls, d, stride=None):
        """The span of JSON record ``d``; ``stride`` the default (a view's: its table's)."""
        s = cls(
            start=int(d["start"]),
            end=int(d["end"]),
            stride=int(d.get("stride", stride or 1)),
            name=d.get("name"),
            fields=tuple((int(f["offset"]), f.get("name")) for f in d.get("fields", ())),
        )
        if not 0 <= s.start < s.end <= 0x10000 or s.stride < 1:
            raise ValueError(f"declared table {d}: needs 0 <= start < end <= $10000, stride >= 1")
        views = tuple(cls.from_json(v, s.stride) for v in d.get("views", ()))
        for v in views:
            if not s.start <= v.start < v.end <= s.end:
                raise ValueError(f"view ${v.start:04X}..${v.end - 1:04X} outside its table")
        return cls(**{**vars(s), "views": views})

    def json(self):
        """JSON-ready record."""
        out = {"start": self.start, "end": self.end, "stride": self.stride}
        if self.name is not None:
            out["name"] = self.name
        if self.fields:
            out["fields"] = [{"offset": o, "name": n} for o, n in self.fields]
        if self.views:
            out["views"] = [v.json() for v in self.views]
        return out


@dataclass
class Declaration:
    """An externally given table layout: ``tables`` (:class:`Span`), ``blocks`` ``[(start,
    end)]`` (a site inside one but in no one table is a block operation), and ``overruns`` ``{(pc,
    store): table start}`` the sites declared to overrun that table (None: none declared)."""

    tables: list
    blocks: list = field(default_factory=list)
    overruns: dict | None = None

    @classmethod
    def from_json(cls, d):
        """The declaration of its JSON form (docs/extents.md, *Declared tables*)."""
        over = d.get("overruns")
        return cls(
            tables=sorted((Span.from_json(t) for t in d.get("tables", ())), key=lambda t: t.start),
            blocks=sorted((int(b["start"]), int(b["end"])) for b in d.get("blocks", ())),
            overruns=(
                None
                if over is None
                else {(int(r["pc"]), bool(r["store"])): int(r["table"]) for r in over}
            ),
        )

    def json(self):
        """The JSON form."""
        out = {
            "tables": [t.json() for t in self.tables],
            "blocks": [{"start": a, "end": b} for a, b in self.blocks],
        }
        if self.overruns is not None:
            out["overruns"] = [
                {"pc": pc, "store": store, "table": t}
                for (pc, store), t in sorted(self.overruns.items())
            ]
        return out

    def spans(self):
        """Every table and view, tables first by start."""
        return [*self.tables, *(v for t in self.tables for v in t.views)]


def declaration(lay):
    """The :class:`Declaration` of layout ``lay``: each object a table of its first table's
    stride, its overrunning sites declared, its block operations' ranges blocks."""
    blocks = sorted(
        {
            (s["base"] + min(s["ix"]), s["base"] + max(s["ix"]) + 1)
            for s in (lay.site[k] for k in lay.block)
        }
    )
    return Declaration(
        tables=[Span(o["start"], o["end"], lay.tables[o["tables"][0]].stride) for o in lay.objects],
        blocks=blocks,
        overruns={(r.pc, r.store): r.start for r in lay.overruns()},
    )


class Declared(Layout):
    """The :class:`Layout` of the certified runs ``P`` over the declared tables ``decl``
    (:class:`Declaration`): each site in the table holding its lowest access (else its base),
    in the narrowest view of it holding its base (else that access); its accesses past the
    table's end its overruns; ``diagnostics`` the sites and declarations the facts contradict."""

    # pylint: disable=super-init-not-called
    def __init__(self, P, decl):
        self.P, self.decl = P, decl
        self._sites()
        self.loops, self.disagree, self.types, self.spans, self.diagnostics = {}, [], [], [], []
        self.block = {k for k in self.site if self._sweeps(self.addresses(k))}
        homes = collections.defaultdict(list)
        for k in sorted(self.site):
            if k not in self.block:
                home = self._home(k)
                if home is not None:
                    homes[home].append(k)
        self.homes = sorted(homes, key=lambda s: (s.start, -s.end))
        self.tables = []
        for s in self.homes:
            ks = homes[s]
            at = {k: set(self.addresses(k)) for k in ks}
            self.tables.append(
                Table(
                    base=s.start,
                    stride=s.stride,
                    sites=ks,
                    at=at,
                    fields=[o for o, _ in s.fields],
                    start=s.start,
                    reach=max(max(a) for a in at.values()) + 1,
                    end=s.end,
                    proof={
                        "kind": "declared",
                        "at": s.end,
                        "detail": f"declared {s.name or 'table'} ${s.start:04X}..${s.end - 1:04X}",
                    },
                )
            )
        self._order()
        self.objects = []
        for j, t in enumerate(self.tables):
            o = {"start": t.start, "end": t.end, "tables": [j], "reach": t.reach}
            o["proof"] = t.proof
            o["overruns"] = self._overruns(o)
            self.objects.append(o)
        self.of_site = {k: j for j, t in enumerate(self.tables) for k in t.sites}
        self._declared_overruns()

    def addresses(self, k):
        """The sorted addresses site ``k`` accesses."""
        s = self.site[k]
        return sorted(s["base"] + x for x in s["ix"])

    def _sweeps(self, at):
        """Whether accesses ``at`` lie in a declared block and in no one declared table."""
        return any(a <= at[0] and at[-1] < b for a, b in self.decl.blocks) and not any(
            t.start <= at[0] and at[-1] < t.end for t in self.decl.tables
        )

    def _diagnose(self, kind_, k, detail):
        self.diagnostics.append({"kind": kind_, "site": label(*k), "detail": detail})

    def _span_at(self, a):
        """The declared table holding address ``a``, None if none."""
        return next((t for t in self.decl.tables if t.start <= a < t.end), None)

    def _home(self, k):
        """The declared table or view site ``k`` indexes, None (a diagnostic) where none
        holds it: a declared overrun's table where the site's accesses start in it and pass
        its end."""
        at, base = self.addresses(k), self.site[k]["base"]
        want = None if self.decl.overruns is None else self.decl.overruns.get(k)
        got = [s for s in self.decl.spans() if s.start == want]
        if got and got[0].start <= at[0] < got[0].end <= at[-1]:
            return got[0]
        table = self._span_at(at[0]) or self._span_at(base)
        if table is None:
            self._diagnose(
                "unplaced", k, f"base ${base:04X} and ${at[0]:04X} lie in no declared table"
            )
            return None
        p = base if table.start <= base < table.end else at[0]
        held = [v for v in table.views if v.start <= p < v.end]
        return min(held, key=lambda v: v.end - v.start, default=table)

    def _declared_overruns(self):
        """Diagnose each declared overrun the facts contradict (no site, a block operation,
        no access past its table) and, where overruns are declared, each undeclared one."""
        if self.decl.overruns is None:
            return
        over = {(r.pc, r.store): r for r in self.overruns()}
        for k, t in sorted(self.decl.overruns.items()):
            if k not in self.site:
                why = "no indexed site of the run facts"
            elif k in self.block:
                why = "a block operation"
            elif all(s.start != t for s in self.decl.spans()):
                why = f"declared table ${t:04X} is no table"
            elif k not in over:
                why = f"no access past its table (declared ${t:04X})"
            elif over[k].start != t:
                why = f"overruns ${over[k].start:04X}, not the declared ${t:04X}"
            else:
                continue
            self._diagnose("contradicted", k, why)
        for k in sorted(set(over) - set(self.decl.overruns)):
            r = over[k]
            self._diagnose("undeclared", k, f"accesses past ${r.start:04X}..${r.end - 1:04X}")

    def last(self, k, o):
        """The same field as site ``k``'s lowest access of the last record of ``o`` holding
        it."""
        t = self.tables[self.owner[k]]
        f = (min(t.at[k]) - o["start"]) % t.stride
        n = -(-(o["end"] - o["start"] - f) // t.stride)
        return o["start"] + (n - 1) * t.stride + f if n > 0 else o["end"] - 1

    def counts(self):
        """``{proof kind: objects}`` (all ``declared``), with ``overruns``, ``blocks`` and
        ``diagnostics``."""
        return {
            **dict.fromkeys(PROOFS, 0),
            "declared": len(self.objects),
            "overruns": len(self.overruns()),
            "blocks": len(self.block),
            "disagreements": 0,
            "diagnostics": len(self.diagnostics),
        }

    def json(self):
        """:meth:`Layout.json` with each object's name and the ``diagnostics``."""
        out = super().json()
        for o, s in zip(out["objects"], self.homes):
            if s.name is not None:
                o["name"] = s.name
        out["diagnostics"] = self.diagnostics
        return out


def declared(facts, images, entries, volatile, names, tables):
    """The :class:`Declared` layout of run ``facts`` (as :func:`layout`) over ``tables``, a
    :class:`Declaration` or its JSON form."""
    decl = tables if isinstance(tables, Declaration) else Declaration.from_json(tables)
    return Declared(Program(facts, images, entries, volatile, names), decl)
