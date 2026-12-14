"""Table extents from certified run facts (docs/extents.md).

Each indexed absolute access with one base reads or writes a table; a table ends where the facts
prove the next object starts (an index family's next array, a contradicting use, code, a loop
bound), else at the bytes its accesses reach. An access past its table's extent overruns it."""

from __future__ import annotations

import collections
from dataclasses import dataclass, field

from cloudchaymber import masks, ranges
from cloudchaymber.flow import memory, semantics
from cloudchaymber.flow.graph import Graph, UnionFind, branch_target
from cloudchaymber.flow.lattice import Bits, Tags
from cloudchaymber.flow.solve import solve

__all__ = ["Layout", "Overrun", "Program", "layout", "KINDS", "PROOFS", "ENTRIES"]

#: Indexed absolute and zero-page modes.
INDEXED = frozenset({"absx", "absy", "zpx", "zpy"})
REGS = ("A", "X", "Y")
FLAGS = ("N", "Z", "C")
#: Locations that hold no data value.
NONVALUE = frozenset({"N", "Z", "C", "V", "D", "I", "B", "SP", "PC"})
DERIVED = semantics.DERIVED
ZFLAG = next(o for o, n in semantics.REGISTERS.items() if n == "Z")
#: The kinds of the sink tags that are no device register: address bytes, index, code.
KINDS = {"alo": "lo", "ahi": "hi", "index": "index", "opcode": "opcode", "branch": "branch"}
#: The proof kinds of an extent's end, in report order: the next table's start or a pointer's
#: base, an index family's domain, the code's index ranges, the value flow, an executed byte,
#: another table's stored byte, a volatile byte.
PROOFS = ("anchor", "parallel", "range", "flow", "executed", "written", "volatile", "none")
#: The proof kinds of an extent's start: the lowest base, the code's least index above it, past
#: executed bytes, past the bytes a lower table claims.
BEGINS = ("base", "range", "executed", "claimed")
#: The fewest instructions of a basic block whose copies share their sites' value flow.
COPY = 4
#: The kinds of an overrun entry, the byte past its table a site's proven index reaches: song
#: data, unchanging code (executed, never written), a variable (play writes it), a
#: self-modified code byte (executed and written), a volatile or stack byte (a diagnostic).
ENTRIES = ("data", "code", "variable", "smc", "volatile")


def kind(tag):
    """The kind of sink ``tag``: an address byte, index or code tag's own, a device register's
    by its name's word half (``_LO``, ``_HI``), else a control value."""
    if tag in KINDS:
        return KINDS[tag]
    return "lo" if tag.endswith("_LO") else "hi" if tag.endswith("_HI") else "ctl"


bits = Bits.members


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
        """Give each node the tags reachable from it, from ``tagged`` ``{node: {tag: pc}}``: a
        backward :class:`.flow.lattice.Tags` solve, each tag's least instruction kept."""
        nodes = dict.fromkeys([*self.succ, *(b for bs in self.succ.values() for b in bs)])
        nodes.update(dict.fromkeys(tagged))
        back = Graph(nodes, self.succ, ()).reversed()
        init = {n: dict(ts) for n, ts in tagged.items()}
        tags = solve(back, Tags, lambda n, s: [(None, s)], init, order="lifo").IN
        self.tagwhy = tags
        self.tags = {n: set(ts) for n, ts in tags.items()}


class Program:  # pylint: disable=too-many-instance-attributes
    """The certified runs as a dataflow problem: each executed instruction's forms and their
    dependences (:func:`.flow.semantics.instance`), its graph (``graph``), and reaching
    definitions over the executed edges, an exit reaching each entry through memory."""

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
        self.graph = Graph.of_facts(self)
        self.exits = self.graph.exits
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
        loads = [self.loc(pc, i, at) for i, s, at in acc if not s]
        stores = [(i, at) for i, s, at in acc if s]
        at = [self.loc(pc, i, a) for i, a in stores]
        forms = []
        for op in sorted(self.f.fetches.get(pc, ())) or [self.mem[pc]]:
            r = semantics.role(op)
            operands = {k: pc + k for k in range(1, r.len) if pc + k in self.stored}
            defs, adr = semantics.instance(op, loads, at, operands)
            forms.append(
                {
                    "op": op,
                    "mn": r.mn,
                    "mode": r.mode,
                    "len": r.len,
                    "defs": defs,
                    "addrs": [(ins, ptr) for _, _, ins, ptr in adr],
                    "operands": operands,
                    "stores": stores,
                }
            )
        return forms

    def _reaching(self):  # pylint: disable=too-many-locals,too-many-branches
        """Reaching definitions as bitsets: ``ids`` ``{(pc, loc): id}``, ``defs`` ``[(pc, loc)]``
        (``pc`` None at an entry), ``IN`` per instruction: a plain solve, then one whose zero
        edges (:meth:`_zeroed`) are those the plain solve's definitions confirm."""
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

        graph = Graph(self.insn, succ, self.entries)

        def flow(zeros):
            def edge(pc, _, q, add, _pre):
                if pc in self.exits and q in heads:
                    add &= memmask
                for r, lit in zeros.get((pc, q), ()):
                    add = (add & ~self.bylock[r]) | lit
                return add

            return solve(
                graph,
                Bits,
                lambda q, i: [(None, gen[q] | (i & ~kill[q]))],
                {h: entry for h in heads},
                refine=edge,
            ).IN

        IN = flow({})
        zeros = self._zeroed(zero, IN)
        if zeros:
            IN = flow(zeros)
        self.IN = IN

    def _zeroed(self, zero, IN):
        """``{(branch, target): [(reg, literal)]}``: the edges of :meth:`_zero_edges` where the
        definitions ``IN`` gives the branch say the register is zero, every one of its reaching
        definitions setting Z from it and Z's reaching definitions the same instructions'."""
        out = {}
        for (pc, q), regs in zero.items():
            pre = IN.get(pc, 0)
            zd = pre & self.bylock["Z"]
            at = {self.defs[d][0] for d in bits(zd)}
            for r, (zd_r, lit) in regs:
                rd = pre & self.bylock[r]
                if rd and rd & ~zd_r == 0 and {self.defs[d][0] for d in bits(rd)} == at:
                    out.setdefault((pc, q), []).append((r, lit))
        return out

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
            ctrl = semantics.role(forms[0]["op"]).ctrl
            if ctrl[:2] != ("br", ZFLAG) or len(forms) > 1:
                continue
            taken = branch_target(pc, self.mem[(pc + 1) & 0xFFFF])
            q = taken if ctrl[2] else pc + 2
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
        d
        for d, (v, _) in deps.items()
        if semantics.role(v["op"]).value in ("step", "move", "arith")
        and v["mode"] in ("impl", "imm", "acc")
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
                if semantics.role(w["op"]).compares and w["mode"] != "imm":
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


@dataclass
class Overrun:  # pylint: disable=too-many-instance-attributes
    """An access past its object's extent ``[start, end)``: its instruction, kind, base, the
    addresses the runs access past it, and ``reach`` past the last byte its proven index
    reaches."""

    pc: int
    store: bool
    base: int
    past: list
    reach: int
    start: int
    end: int

    def json(self):
        """JSON-ready record."""
        return {
            "pc": self.pc,
            "store": self.store,
            "base": self.base,
            "past": [self.past[0], self.past[-1], len(self.past)],
            "reach": self.reach - 1,
            "extent": [self.start, self.end - 1],
        }


@dataclass
class Table:  # pylint: disable=too-many-instance-attributes
    """Indexed sites whose bases lie a field apart within one stride: from ``start`` (``begin``
    its proof) to ``end`` (``proof`` its proof), ``reach`` past the last byte the runs access."""

    base: int
    stride: int
    sites: list
    at: dict
    fields: list
    start: int
    reach: int
    end: int | None = None
    proof: dict | None = None
    begin: dict | None = None
    ftags: dict = field(default_factory=dict)
    fstored: dict = field(default_factory=dict)


def copies(P, keys):
    """``{key: [key]}``: the sites ``keys`` (``(pc, store)``) whose instructions are copies, at
    one place of straight runs (:meth:`.flow.graph.Graph.block`) of the same opcodes (of at
    least :data:`COPY` instructions) and one store kind, each with every copy of it."""
    sig = collections.defaultdict(list)
    for k in keys:
        pc = k[0]
        block = P.graph.block(pc)
        if len(block) >= COPY and pc in block:
            ops = tuple(P.mem[a] for a in block)
            sig[(ops, block.index(pc), k[1])].append(k)
    return {k: ks for ks in sig.values() if len(ks) > 1 for k in ks}


class Layout:  # pylint: disable=too-many-instance-attributes
    """The tables, objects, block operations and overruns of the certified runs ``P``."""

    def __init__(self, P, code):
        self.P = P
        self._sites()
        self.code_ranges(code)
        self.tables, self.starts, self.owner = [], [], {}
        self.flow = Flow()
        for (_, store), st in self.site.items():
            if store:
                self.flow.edge(st["node"], ("F", st["base"]))
            else:
                self.flow.edge(("F", st["base"]), st["node"])
        classes(P, self.flow)
        self.tags, self.tagwhy = self.flow.tags, self.flow.tagwhy
        self.loops = inductions(P)
        self.flowed = ranges.index_ranges(ranges.of_facts(P))
        self.copies = copies(P, self.site)
        self.joined, self.disagree = {}, []
        self._tables()
        self._claims()
        self._start()
        self._families()
        self._claimed()
        self._families()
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

    def values(self, k, flow=False):
        """The index values site ``k`` may take, ascending, with the runs': the code's range
        (:meth:`code_ranges`), or with ``flow`` the value flow's over every copy of its
        instruction (:func:`copies`); every byte where the code gives none."""
        got = set(self.site[k]["ix"])
        for q in self.copies.get(k, [k]) if flow else [k]:
            r = (self.flowed.get(q[0]) if flow else None) or self.code.get(q[0])
            got |= set(range(256)) if r is None or not r.values else set(r.values)
            got |= self.site[q]["ix"]
        return sorted(got)

    def _start(self):
        """Start each table at the least byte its sites' code ranges reach from their bases
        (``base``, or ``range`` above the lowest base), past executed bytes below its first
        access (``executed``)."""
        P = self.P
        for t in self.tables:
            low = {k: self.site[k]["base"] + self.values(k)[0] for k in t.sites}
            k = min(low, key=low.get)
            s, first = low[k], min(min(a) for a in t.at.values())
            kind_ = "base" if s == t.base else "range"
            why = f"{label(*k)} indexes from ${s:04X}"
            while s < first and s in P.fixed:
                s, kind_ = s + 1, "executed"
                why = f"${s - 1:04X} is an executed opcode or constant operand"
            t.start, t.begin = s, {"kind": kind_, "at": s, "detail": why}
        self._order()

    def _families(self):
        """``fams``: per index family of arrays at two or more starts, its arrays' tables in
        start order and the shortest gap between the bases of consecutive arrays no other
        table starts between (None: none), the entries each array holds; ``partner`` per
        table the tables another array of one of its families holds, ``same`` those an array
        holding it holds; ``spans`` the starts of the one-byte-stride families' arrays."""
        fams = [(self.arrays(rng, ks), ks) for _, rng, ks in self.families()]
        uf, items = UnionFind(), {}

        def find(b):
            return uf.find(b)[0]

        for arrs, _ in fams:
            for a in arrs:
                for b in a[1]:
                    items[b] = uf.union(a[1][0], b)
        start = collections.defaultdict(lambda: 1 << 17)
        for b in items:
            for k in self.bybase[b]:
                if k not in self.block:
                    start[find(b)] = min(start[find(b)], self.tables[self.owner[k]].start)
        self.fams, self.partner, self.spans = [], collections.defaultdict(set), []
        self.same = collections.defaultdict(set)
        for arrs, ks in fams:
            roots = sorted({find(a[1][0]) for a in arrs}, key=lambda r: start[r])
            tabs = [{self.owner[k] for k in ks if find(self.site[k]["base"]) == r} for r in roots]
            for ts in tabs:
                for j in ts:
                    self.same[j] |= ts
            if len(roots) < 2:
                continue
            starts = [start[r] for r in roots]
            mine = {self.tables[j].start for ts in tabs for j in ts}
            others = sorted(set(self.starts) - mine)
            gaps = [
                y - x
                for (a, x), (b, y) in zip(zip(starts, roots), zip(starts[1:], roots[1:]))
                if not any(a < s < b for s in others) and b > a and y > x
            ]
            self.fams.append({"starts": starts, "tables": tabs, "gap": min(gaps, default=None)})
            for i, ts in enumerate(tabs):
                for j in ts:
                    self.partner[j] |= {x for o, us in enumerate(tabs) if o != i for x in us} - {j}
            if all(self.tables[self.owner[k]].stride == 1 for k in ks):
                self.spans.append((sorted(set(starts)), ks))

    def _reaches(self):
        """The ``(lo, hi, table, why)`` byte ranges each table claims at the starts so far:
        its index families' domains from its array's start and its sites' value flow inside
        them."""
        dom = collections.defaultdict(lambda: 0x10000)
        claims = []
        for fam in self.fams:
            for ts in fam["tables"] if fam["gap"] else ():
                s = min(self.tables[j].start for j in ts)
                for j in ts:
                    dom[j] = min(dom[j], s + fam["gap"])
                    claims.append((s, s + fam["gap"], j, "its index family's domain ends"))
        for j, t in enumerate(self.tables):
            for k in t.sites:
                v = self.values(k, flow=True)
                if len(v) < 256:
                    b = self.site[k]["base"]
                    claims.append(
                        (b + v[0], min(b + v[-1] + 1, dom[j]), j, f"{label(*k)} reads to")
                    )
        return claims

    def _claimed(self):
        """Move a table's start up past the bytes a lower table claims (:meth:`_reaches`)
        where its own sites' value flow reads none of them (``claimed``), but a start the
        code gives above its base; its families' other arrays above it move as many entries
        where theirs read none either."""
        own = {
            j: min(self.site[k]["base"] + self.values(k, flow=True)[0] for k in t.sites)
            for j, t in enumerate(self.tables)
        }
        changed = True
        while changed:
            changed = False
            claims = self._reaches()
            for u, t in enumerate(self.tables):
                if own[u] <= t.start or t.begin["kind"] == "range":
                    continue
                got = max(
                    (
                        (hi, j, why)
                        for lo, hi, j, why in claims
                        if j != u
                        and j not in self.same[u]
                        and self.tables[j].start < t.start
                        and lo <= t.start < hi
                    ),
                    default=None,
                    key=lambda c: c[0],
                )
                if got is None:
                    continue
                hi, j, why = got
                new = min(hi, own[u])
                d = new - t.start
                t.start = new
                t.begin = {
                    "kind": "claimed",
                    "at": new,
                    "detail": f"the table at ${self.tables[j].start:04X}: {why} ${hi - 1:04X}",
                }
                for i in self.partner[u] - self.same[u]:
                    ti = self.tables[i]
                    if ti.start > new and ti.begin["kind"] != "range" and own[i] >= ti.start + d:
                        ti.start += d
                        ti.begin = {**t.begin, "at": ti.start}
                changed = True
        self._order()

    def _cuts(self):
        """``(cuts, written)``: the sorted ``(address, kind, detail)`` no table runs across, a
        volatile byte, the stack page or a pointer's base; ``written`` per address the tables
        an indexed store of which writes it."""
        P, out = self.P, []
        for lo, _ in sorted(P.volatile):
            out.append((lo, "volatile", f"${lo:04X} is volatile"))
        out.append((0x100, "volatile", "$0100 is the stack page"))
        out.append((0x10000, "range", "the end of memory"))
        for (pc, _, _), pairs in P.f.bases.items():
            if pc in P.insn and P.insn[pc][0]["mode"] in ("indy", "indx"):
                out += [(b, "anchor", f"{label(pc, False)} points at ${b:04X}") for b, _ in pairs]
        written = collections.defaultdict(set)
        for j, t in enumerate(self.tables):
            for k in t.sites:
                if k[1]:
                    for a in t.at[k]:
                        written[a].add(j)
        return sorted(out), written

    def _merge(self, cuts, written):
        """``groups``: the tables of each object, a table holding each table starting at its
        start, or inside the bytes its sites' value flow reaches before a cut (but, unless an
        array of its own holds it, a table the code starts above its base, or an array of an
        index family whose starts nothing lies between that the flow does not read through
        into a further table), unless the two share an index family as other arrays; a table
        it does not hold cuts the bytes it reaches, so an object's tables are consecutive."""
        n = len(self.tables)
        uf = UnionFind()
        members = {j: {j} for j in range(n)}

        self.joined = {}
        clean = set()
        for fam in self.fams:
            if fam["gap"]:
                clean.update(j for ts in fam["tables"] for j in ts)
        for j in sorted(range(n), key=lambda j: self.tables[j].start):
            t = self.tables[j]
            reach, why = t.start + 1, None
            for k in t.sites:
                v = self.values(k, flow=True)
                b = self.site[k]["base"]
                if len(v) < 256 and b + v[-1] + 1 > reach:
                    reach, why = b + v[-1] + 1, k
            reach = min([reach] + [c for c, _, _ in cuts if c > t.start])
            if t.stride == 1:
                reach = next((a for a in range(t.start + 1, reach) if a in self.P.fixed), reach)
            reach = min(
                [reach]
                + [self.tables[i].start for i in self.partner[j] if self.tables[i].start > t.start]
            )
            anchored = (
                clean | {u for u, tu in enumerate(self.tables) if tu.begin["kind"] == "range"}
            ) - self.same[j]
            if not any(k[1] for k in t.sites):
                reach = min([reach] + [a for a, w in written.items() if t.start < a and w - {j}])
            for u in sorted(range(n), key=lambda u: self.tables[u].start):
                tu = self.tables[u]
                same = tu.start == t.start
                inside = t.start < tu.start < reach
                a, b = uf.find(j)[0], uf.find(u)[0]
                if a == b or not (same or inside):
                    continue
                held = any(tu.start < x.start < reach for x in self.tables)
                if (inside and u in anchored and not (u in clean and held)) or any(
                    x in self.partner[y] for x in members[a] for y in members[b]
                ):
                    if inside:
                        reach = tu.start
                    continue
                uf.union(a, b)
                members[a] |= members.pop(b)
                if inside and why is not None:
                    self.joined[u] = {
                        "kind": "flow",
                        "at": tu.start,
                        "detail": f"{label(*why)} reads across ${tu.start:04X}",
                    }
        return sorted(
            (sorted(ms, key=lambda j: self.tables[j].start) for ms in members.values()),
            key=lambda ms: self.tables[ms[0]].start,
        )

    def _bound(self, s, st, sites, flow):
        """``(end, open)``: the end of the bytes ``sites`` of a table starting at ``s`` of
        ``st``-byte records reach by their code ranges (or with ``flow`` their value flow),
        whole records for ``st`` above one, from the sites the code bounds where any is
        (records share their index); ``open`` where the code bounds some site's index on
        neither side."""
        tops, bounded, open_ = [], [], False
        for k in sites:
            b, v = self.site[k]["base"], self.values(k, flow)
            open_ |= len(self.values(k)) == 256
            tops.append(b + v[-1])
            if len(v) < 256:
                bounded.append(b + v[-1])
        if st == 1:
            return min(max(tops) + 1, 0x10000), open_
        r = (max(bounded or tops) - s) // st
        return min(s + (r + 1) * st, 0x10000), open_

    def _own_end(self, ms, cuts, written, starts):  # pylint: disable=too-many-locals
        """``(end, proof)``: where the object of tables ``ms`` ends but for its index families:
        the first of the next object's start or a pointer's base (``anchor``), a volatile
        byte, an executed byte or (where its sites store none) another table's stored byte at
        one of its fields or past its last record's last field, and its sites' code ranges
        (``range``, whole records); else, where that ends it or the code bounds some site's
        index on neither side, their value flow (``flow``)."""
        P = self.P
        s = min(self.tables[j].start for j in ms)
        st = {self.tables[j].stride for j in ms}
        st = st.pop() if len(st) == 1 else 1
        sites = [k for j in ms for k in self.tables[j].sites]
        fields = {(self.site[k]["base"] - s) % st for k in sites}
        out = [next((c for c in cuts if c[0] > s), (0x10000, "range", "the end of memory"))]
        nxt = next((x for x in starts if x > s), None)
        if nxt is not None:
            out.append((nxt, "anchor", f"the next table starts at ${nxt:04X}"))
        code, open_ = self._bound(s, st, sites, False)
        out.append((code, "range", "its sites' code index ranges end"))
        tail = code - st + max(fields) + 1
        limit = min(out)[0]
        stores = any(k[1] for k in sites)
        mine = set(ms)
        for a in range(s + 1, limit + 1):
            if a >= tail or (a - s) % st in fields:
                hit = None
                if a in P.fixed:
                    hit = ("executed", f"${a:04X} is an executed opcode or constant operand")
                elif not stores and written.get(a, set()) - mine:
                    hit = ("written", f"${a:04X} is a store of another table")
                if hit is not None:
                    at = min(a, max(tail, s + 1))
                    out.append((at, hit[0], hit[1] + (" past its last field" if at < a else "")))
                    break
        end, kind_, why = min(out, key=lambda c: (c[0], c[1] == "range"))
        reach, _ = self._bound(s, st, sites, True)
        if (open_ or kind_ == "range") and reach < end:
            return reach, {"kind": "flow", "at": reach, "detail": "its sites' value flow ends"}
        return end, {"kind": kind_, "at": end, "detail": why}

    def _objects(self):
        """``objects``: the groups of tables (:meth:`_merge`) in address order, each ending at
        the last of its tables' ends: its own (:meth:`_own_end`), or earlier where an index
        family's domain ends it (``parallel``), with its overruns."""
        cuts, written = self._cuts()
        groups = self._merge(cuts, written)
        firsts = sorted(min(self.tables[j].start for j in ms) for ms in groups)
        own = {}
        for ms in groups:
            end, proof = self._own_end(ms, cuts, written, firsts)
            for j in ms:
                own[j] = (end, proof)
        dom = {}
        for fam in self.fams:
            if any(self.tables[j].stride > 1 for ts in fam["tables"] for j in ts):
                continue
            lens = [own[j][0] - s for s, ts in zip(fam["starts"], fam["tables"]) for j in ts]
            n = min(lens + ([fam["gap"]] if fam["gap"] else []))
            for s, ts in zip(fam["starts"], fam["tables"]):
                for j in ts:
                    if j not in dom or s + n > dom[j][0]:
                        dom[j] = (s + n, n)
        self.objects = []
        for ms in groups:
            for j in ms:
                t = self.tables[j]
                t.end, t.proof = own[j]
                if j in dom and dom[j][0] < t.end:
                    t.end = dom[j][0]
                    t.proof = {
                        "kind": "parallel",
                        "at": t.end,
                        "detail": f"array ${t.start:04X} shares its index family's domain of "
                        f"{dom[j][1]} entries",
                    }
            last = max(ms, key=lambda j, f=ms[0]: (self.tables[j].end, j == f))
            o = {
                "start": min(self.tables[j].start for j in ms),
                "tables": ms,
                "reach": max(self.tables[j].reach for j in ms),
                "end": self.tables[last].end,
                "proof": self.tables[last].proof,
                "begin": self.tables[ms[0]].begin,
                "joined": [self.joined[j] for j in ms if j in self.joined],
            }
            o["overruns"] = self._overruns(o)
            self.objects.append(o)
        self.of_site = {
            k: n
            for n, o in enumerate(self.objects)
            for j in o["tables"]
            for k in self.tables[j].sites
        }
        self._disagreements()

    def _disagreements(self):
        """``disagree``: the sites whose code range ends past their table, as far as the code
        lets them read: a diagnostic of where the facts, not the code, end it."""
        self.disagree = []
        for t in self.tables:
            for k in sorted(t.sites):
                v = self.values(k)
                at = self.site[k]["base"] + v[-1] + 1
                if len(v) < 256 and at > t.end:
                    r = self.code.get(k[0])
                    self.disagree.append(
                        {
                            "site": label(*k),
                            "end": t.end,
                            "proof": t.proof["kind"],
                            "guard": at,
                            "detail": f"{label(*k)}: {'; '.join(r.why) if r else ''}",
                        }
                    )

    def _types(self):
        """``types``: record types stored as structs of arrays: an index family's arrays with
        no other table between them are fields of one type, and families sharing an array one
        type (no other object starting between); ``words`` the low and high byte fields of
        one value of the same records."""
        uf, items = UnionFind(), {}
        domain, objs = {}, [o["start"] for o in self.objects]
        for starts, _ in self.spans:
            n = min(b - a for a, b in zip(starts, starts[1:]))
            for s0, s1 in zip(starts, starts[1:]):
                if not any(s0 < s < s1 for s in objs):
                    uf.union(s0, s1)
                    items.update(dict.fromkeys((s0, s1)))
                    domain[s0] = min(domain.get(s0, n), n)
                    domain[s1] = min(domain.get(s1, n), n)
        groups = collections.defaultdict(list)
        for s in items:
            groups[uf.find(s)[0]].append(s)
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

    def view(self, k, o):
        """``(start, end)`` of the bytes site ``k`` of object ``o`` indexes: the object's, its
        table's end where an index family's domain ends the table first."""
        t = self.tables[self.owner[k]]
        return o["start"], min(o["end"], t.end if t.end is not None else o["end"])

    def reach(self, k):
        """Past the last byte site ``k`` may access: its base plus the greatest index its
        proven ranges give, the code's or, where less, the value flow's over its copies (song
        data, :meth:`values`)."""
        return self.site[k]["base"] + min(self.values(k)[-1], self.values(k, flow=True)[-1]) + 1

    def kind(self, a):
        """The :data:`ENTRIES` kind of byte ``a`` by the run facts: volatile (or the stack
        page), self-modified code (executed and written), a variable (written), unchanging
        code (executed), else data."""
        P = self.P
        if P.device(a) or P.stack(a):
            return "volatile"
        w, x = a in P.stored, a in P.code
        return "smc" if w and x else "variable" if w else "code" if x else "data"

    def entries(self, o):
        """``[[lo, hi, kind]]`` (``hi`` inclusive): object ``o``'s overrun entries, from its
        end to the furthest byte its read sites' proven ranges reach (:meth:`reach`; a store
        outside it does nothing), in runs of one :data:`ENTRIES` kind."""
        ks = [
            k for j in o["tables"] for k in self.tables[j].sites if not k[1] and k not in self.block
        ]
        top = min(max((self.reach(k) for k in ks), default=0), 0x10000)
        out = []
        for a in range(o["end"], top):
            kind_ = self.kind(a)
            if out and out[-1][2] == kind_:
                out[-1][1] = a
            else:
                out.append([a, a, kind_])
        return out

    def _overruns(self, o):
        """The accesses of object ``o``'s tables outside the bytes each indexes."""
        out = []
        for j in o["tables"]:
            t = self.tables[j]
            for k in t.sites:
                start, end = self.view(k, o)
                past = sorted(a for a in t.at[k] if not start <= a < end)
                if past:
                    b = self.site[k]["base"]
                    reach = max(self.reach(k), past[-1] + 1)
                    out.append(Overrun(k[0], k[1], b, past, reach, start, end))
        o["entries"] = self.entries(o)
        return out

    def overruns(self):
        """Every overrun, by instruction."""
        return sorted(
            (r for o in self.objects for r in o["overruns"]), key=lambda r: (r.pc, r.store)
        )

    def extent(self, pc, store):
        """``(start, end, stride, reach, base)`` of the bytes site ``(pc, store)`` indexes
        (:meth:`view`; ``end`` exclusive, ``reach`` past the last byte it may access and at
        least ``end``, :meth:`reach`), None where it is no site of an object."""
        k = (pc, store)
        n = self.of_site.get(k)
        if n is None:
            return None
        o = self.objects[n]
        start, end = self.view(k, o)
        return (
            start,
            end,
            self.tables[self.owner[k]].stride,
            max(end, self.reach(k)),
            self.site[k]["base"],
        )

    def patched(self, pc):
        """Whether a store of the runs may write an operand byte of the instruction at ``pc``."""
        n = max(v["len"] for v in self.P.insn[pc]) if pc in self.P.insn else 1
        return any(pc + k in self.P.stored for k in range(1, n))

    def code_ranges(self, got):
        """Take ``got``, the lift's index ranges (:func:`ranges.index_ranges`), the one code
        range of each instruction: ``code`` them, ``index`` each site's, ``contradicted`` the
        sites a run's index lies outside of (:func:`.flow.memory.check`)."""
        self.code = dict(got)
        self.index = {k: got[k[0]] for k in sorted(self.site) if k[0] in got}
        observed = {k: s["ix"] for k, s in self.site.items()}
        self.contradicted = [
            {"site": label(*k), "outside": out} for k, out in memory.check(got, observed)
        ]

    def range_counts(self):
        """``ranged``: the sites whose code limits their index; ``contradicted``: those a
        run's index lies outside of (:meth:`code_ranges`)."""
        return {
            "ranged": sum(r.bounded for r in self.index.values()),
            "contradicted": len(self.contradicted),
        }

    def range_json(self):
        """Per site its code's index range (:class:`ranges.Range`), and the contradictions."""
        return [
            {"site": label(*k), "pc": k[0], "store": k[1], **r.json()}
            for k, r in sorted(self.index.items())
        ]

    def counts(self):
        """``{proof kind: objects}`` of their ends, ``begin_<kind>`` of their starts and
        ``joined`` the tables the value flow joins to another's object, with ``overruns``,
        ``blocks`` and the index ranges'."""
        out = dict.fromkeys(PROOFS, 0) | {f"begin_{b}": 0 for b in BEGINS}
        for o in self.objects:
            out[o["proof"]["kind"]] += 1
            if o.get("begin"):
                out[f"begin_{o['begin']['kind']}"] += 1
        out["joined"] = sum(len(o.get("joined", ())) for o in self.objects)
        out["overruns"] = len(self.overruns())
        out |= self.entry_counts()
        out["blocks"] = len(self.block)
        out["disagreements"] = len(self.disagree)
        return out | self.range_counts()

    def entry_counts(self):
        """``entries_<kind>``: the overrun entries of each :data:`ENTRIES` kind, and
        ``volatile_entries`` the objects some of whose entries are volatile (a diagnostic)."""
        out = {f"entries_{k}": 0 for k in ENTRIES}
        for o in self.objects:
            for lo, hi, k in o.get("entries", ()):
                out[f"entries_{k}"] += hi - lo + 1
        out["volatile_entries"] = len(self.volatile_entries())
        return out

    def volatile_entries(self):
        """The objects whose overrun entries hold a volatile or stack byte: a site's proven
        index reaching I/O is likely a wrong fact (``{"start", "end", "entries"}``)."""
        return [
            {
                "start": o["start"],
                "end": o["end"],
                "entries": [e for e in o["entries"] if e[2] == "volatile"],
            }
            for o in self.objects
            if any(e[2] == "volatile" for e in o.get("entries", ()))
        ]

    def json(self):
        """The layout as JSON-ready data: objects with their proofs, overruns and overrun
        entries, blocks."""
        objs = []
        for o in self.objects:
            tables = [
                {
                    "base": self.tables[j].base,
                    "start": self.tables[j].start,
                    "end": self.tables[j].end,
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
                    "begin": o.get("begin"),
                    "joined": o.get("joined", []),
                    "tables": tables,
                    "overruns": [r.json() for r in o["overruns"]],
                    "entries": o.get("entries", []),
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
            "volatile_entries": self.volatile_entries(),
            "ranges": self.range_json(),
            "contradicted": self.contradicted,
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


def layout(facts, images, entries, volatile, names, code):
    """The :class:`Layout` of run ``facts`` of ``entries`` from the start ``images``,
    ``volatile`` the device ranges, ``names`` the device register at an address and ``code``
    the lift's index ranges (:func:`ranges.index_ranges`)."""
    return Layout(Program(facts, images, entries, volatile, names), code)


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
    def __init__(self, P, decl, code):
        self.P, self.decl = P, decl
        self._sites()
        self.code_ranges(code)
        self.loops, self.disagree, self.types, self.spans, self.diagnostics = {}, [], [], [], []
        self.flowed = ranges.index_ranges(ranges.of_facts(P))
        self.copies = copies(P, self.site)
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

    def counts(self):
        """``{proof kind: objects}`` (all ``declared``), with ``overruns``, ``blocks`` and
        ``diagnostics``."""
        return (
            {
                **dict.fromkeys(PROOFS, 0),
                "declared": len(self.objects),
                "overruns": len(self.overruns()),
                "blocks": len(self.block),
                "disagreements": 0,
                "diagnostics": len(self.diagnostics),
            }
            | self.entry_counts()
            | self.range_counts()
        )

    def json(self):
        """:meth:`Layout.json` with each object's name and the ``diagnostics``."""
        out = super().json()
        for o, s in zip(out["objects"], self.homes):
            if s.name is not None:
                o["name"] = s.name
        out["diagnostics"] = self.diagnostics
        return out


def declared(facts, images, entries, volatile, names, code, tables):
    """The :class:`Declared` layout of run ``facts`` (as :func:`layout`, ``code`` the lift's
    index ranges) over ``tables``, a :class:`Declaration` or its JSON form."""
    decl = tables if isinstance(tables, Declaration) else Declaration.from_json(tables)
    return Declared(Program(facts, images, entries, volatile, names), decl, code)
