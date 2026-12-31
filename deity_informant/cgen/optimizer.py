"""Whole-module analysis and signature pruning for lifted SSA."""

from __future__ import annotations

from collections import Counter

import numpy as np
from deity_informant_analysis import masks
from deity_informant_analysis.flow import semantics
from deity_informant_6502.isa import pointer_bytes

from ..call_layout import BYTE_MAX, REGS, RETURNS, STACK
from .access import AccessFacts
from . import (
    arithmetic,
    flags,
    llvmopt,
    marks,
    mlir,
    records,
    regions,
    unused,
)
from .func import Found, Func, held_runs, indexed_base, is_write


def loaded_register(op):
    """The register-file index (``A`` 0, ``X`` 1, ``Y`` 2) opcode ``op`` loads the byte it
    reads from memory into (``LAX``: ``X``), from its deity_informant_6502 role; None for another.
    """
    r = semantics.role(op)
    name = "X" if r.value == "lax" else r.arg if r.value == "load" else None
    return REGS[name.lower()] if r.loads and name else None


def met(runs, iv):
    """The parts of ``runs`` (``[(lo, hi)]``, ``hi`` exclusive) in interval ``iv`` (inclusive)."""
    return [(max(a, iv[0]), min(b, iv[1] + 1)) for a, b in runs if a <= iv[1] and iv[0] < b]


def _copies(items, pcs):
    """Provenance ``items`` (addresses, or lists of them) of a function, with each copy's
    instructions for those ``pcs`` (``{pc: [pc per copy]}``) maps: the rows of the instances
    inlined into it may differ in length, and an item has the copies all its rows have."""

    def at(x, k):
        if isinstance(x, list):
            got = [at(y, k) for y in x]
            return None if None in got else got
        row = pcs.get(x)
        if row is None:
            return x
        return (row[k] or None) if k < len(row) else None

    out = []
    for k in range(max(map(len, pcs.values()), default=0)):
        out += [y for y in (at(x, k) for x in items) if y is not None and y not in out]
    return out if pcs else list(items)


#: What a translation with volatile reads is claimed to do.
READS_CLAIM = (
    "the same volatile reads and writes in order where each read answers the same value, "
    "not the same values as the original's reads get on a machine"
)


class CopyRows(dict):
    """Per lifted function, ``{pc: the pcs of its copies}``: an instance inlined into another
    function keeps its copies there, so each function's rows hold every function's."""

    def __init__(self, rows):
        shared = {q: pcs for own in rows.values() for q, pcs in own.items()}
        super().__init__({name: {**shared, **own} for name, own in rows.items()})
        self.shared = shared

    def get(self, key, default=None):
        """The rows of function ``key``: every function's where it has none of its own."""
        return super().get(key, self.shared if default is not None else default)


class Module:  # pylint: disable=too-many-instance-attributes
    """The functions of the optimized module and the memory they share."""

    #: The facts the intervals read besides the operations: setting one forgets them.
    FACTS = frozenset(
        "mem sites free folded after scope sets regs reach proven bounded addr_sets data "
        "copy_pcs fixed lifted regfile symbols by_name".split()
    )

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name in Module.FACTS:
            self.forget()

    def forget(self):
        """Drop every interval found (the functions' and their results'): each is found
        again from the operations and facts as they are."""
        self.results_ivs = {}
        for f in self.__dict__.get("funcs", ()):
            f.forget()

    def __init__(self, top, mem):
        self.results_ivs = {}
        self.found = Found()
        self.mem = mem
        self.addr_sets, self.data = {}, {}
        self.funcs = []
        self.marks = marks.Marks()
        self.sites, self.lifted = {}, {}
        self.copy_pcs, self.sets, self.kpos = {}, {}, None
        self.served = {}
        self.records = None
        self.idioms = Counter()
        self.prefix = ()
        self.proof = None
        self.path_accesses = {}
        self.paths = None
        self.access = AccessFacts(mem.image)
        self.init_stored, self.free = np.zeros(0x10000, dtype=bool), None
        self.read_pcs, self.dropped_reads = set(), set()
        self.allocations = {}
        self.padding = {}
        self.slices = {}
        self.strides, self.indices, self.windows, self.scalars = {}, {}, {}, {}
        self.window_origins = {}
        self.table_accesses = {}
        self.below = None
        self.extents = None
        self.ext_seen = set()
        self.clamps, self.overrun_sites = {}, None
        self.fields = {}
        self.smc_operands: dict
        self.group_state: tuple = ()
        self.storage: dict
        self.intervals: dict
        self.backing_intervals: dict
        self.scalar_writes: dict
        self.mixed: dict
        self.instruction_cells: np.ndarray
        self.operand_cells = np.zeros(0x10000, dtype=bool)
        self.live = np.zeros(0x10000, dtype=bool)
        self.starts, self.locate = np.frombuffer(bytes(mem.image), np.uint8)[None], lambda a: None
        self.regs, self.regfile = {}, []
        self.bounded, self.cells = {}, None
        self.opcodes = {}

        self.fixed = mem.code
        none = np.zeros(0x10000, dtype=bool)
        self.folded = (none, mem.image, none)
        self.symbols = []
        self.load(top)

    def load(self, top):
        """Take the functions of module ``top``."""
        self.top = top
        self.funcs = [
            Func(o, self)
            for o in top.regions[0][0].ops
            if o.name == "func.func" and o.regions[0] and o.regions[0][0].ops
        ]
        self.by_name = {f.name: f for f in self.funcs}
        self.write_spans = None

    def calls(self):
        """Find each lifted function's call sites (:attr:`sites`) and a copy's instance index
        (:meth:`Func.instance`)."""
        self.sites = {f.name: [] for f in self.funcs}
        self.records = records.Records(self)
        for f in self.funcs:
            for o in f.walk():
                if o.name == "func.call" and o.prop("callee")[1:] in self.sites:
                    self.sites[o.prop("callee")[1:]].append((f, o))
        for f in self.funcs:
            if self.kpos in f.takes and self.lifted.get(f.name, (0, ()))[1]:
                f.instance(f.takes.index(self.kpos))

    def combine(self, prefix):
        """Take the functions after LLVM's passes, its tools run under ``prefix``, the results
        they forward read as the arguments first (:meth:`forward`)."""
        self.prefix = prefix
        self.read_pcs = set(self.io_reads())
        self.forward()
        self.calls()
        for f in self.funcs:
            f.fold_known_addresses()
            flags.settle(f)
        self.optimize()

    def optimize(self, **kw):
        """Replace the functions by LLVM's of them (:func:`llvmopt.combined`), the intervals of
        loads of opcode cells (:meth:`Func.code_iv`) and the loads of what no store reaches
        stated."""
        ivs = {
            f.name: [f.code_iv(o) for o in f.walk() if o.name == "memref.load"] for f in self.funcs
        }
        accesses = [
            (f, o, *f.addr_iv(o)) for f in self.funcs for o in f.walk() if self.is_access(o)
        ]
        written = np.zeros(0x10000, dtype=bool)
        for _, o, lo, hi in accesses:
            written[lo : hi + 1] |= is_write(o)
        device = {f.name: [] for f in self.funcs}
        for f, o, lo, hi in accesses:
            fixed = o.name == "memref.load" and not written[lo : hi + 1].any()
            bounded = is_write(o) and (self.run_of(f, o) is not None or self.overruns(f, o))
            if o.name == "func.call":
                apart = self.mem.io[lo : hi + 1].all()
            else:
                apart = bounded or self.mem.vol[lo : hi + 1].any()
            tag = ".d" if apart else ".s" if fixed else ""
            targets, single = (
                self.loop_targets(f, o, lo, hi, bounded) if kw.get("view") else ((), None)
            )
            device[f.name].append((tag, lo, hi, targets, single))
        text = mlir.generic(self.top)
        self.load(mlir.parse(llvmopt.combined(text, self.prefix, ivs, device, **kw)))

    @staticmethod
    def is_access(o):
        """Whether ``o`` is an access of memory or an I/O call."""
        return o.name in ("memref.load", "memref.store") or (
            o.name == "func.call" and o.prop("callee") in ("@io_read", "@io_write")
        )

    def loop_targets(self, f, o, lo, hi, bounded):
        """Exact store targets and a single unconditional RAM address over all copies."""
        if self.paths is None or o.pc is None:
            return (), None
        store = is_write(o)
        pcs = self.copies_of(f.name, o.pc)
        # An indirect load can fetch its pointer and its data under the same PC.
        if not store and (
            o.name == "func.call" or any(not self.modes(q) <= {"zp", "abs"} for q in pcs)
        ):
            return (), None
        targets = set().union(*(self.path_accesses.get((q, store), ()) for q in pcs))
        single = None
        if len(targets) == 1 and not bounded and o.name != "func.call":
            a = next(iter(targets))
            if lo <= a <= hi and not self.mem.vol[a]:
                single = a
        return sorted(targets) if store else (), single

    def copies_of(self, name, pc):
        """The instruction PCs of every copy of instruction ``pc`` of function ``name``."""
        return [q for q in self.copy_pcs.get(name, {}).get(pc, [pc]) if q is not None]

    def addr_set(self, f, o, calls=True):
        """The address set of access ``o`` of function ``f`` (a load's, else a write's,
        :func:`is_write`) over every copy's instruction, each met with the interval of the
        address there (:meth:`copy_ivs`); empty for an I/O call unless ``calls``, or where a
        copy that takes an address has none."""
        if not calls and o.name == "func.call":
            return []
        sets, out = self.fx(f.name).addr_sets, []
        for q, iv in self.copy_ivs(f, o):
            k = q, is_write(o)
            runs = sets.get(k) or self.fixed_run(k)
            own = met(runs, iv)
            if not own and (runs or self.path_accesses.get(k)):
                return []
            out += own
        return regions.union(out)

    def copy_ivs(self, f, o):
        """``[(pc, (lo, hi))]``: every copy's instruction of access ``o`` of function ``f`` and
        the interval of the address there (over every index, where one instruction serves the
        function's indices). What the lift finds of an instruction is of its
        data access: an interval apart from it is that of an operand byte ``o`` reads."""
        pcs = self.copy_pcs.get(f.name, {}).get(o.pc, [o.pc])
        per = f.kivs(f.address(o)) or ()
        if len(per) != len(pcs):
            per = [f.addr_iv(o)] * len(pcs)
        return [(q, iv) for q, iv in zip(pcs, per) if q is not None]

    def fixed_run(self, key):
        """The run of the one address the paths give access ``key`` (``(pc, store)``), as an
        index the code fixes at one copy does; empty where they give none or several."""
        at = self.path_accesses.get(key, ())
        return [(a, a + 1) for a in at] if len(at) == 1 else []

    def io_set(self, f, o):
        """The ascending addresses I/O call ``o`` of function ``f`` may take: the lift's
        address sets of every copy's instruction, which the code alone decides, not which runs
        the facts hold; None where it gives one none."""
        lo, hi = f.addr_iv(o)
        sets = [self.addr_sets.get((q, is_write(o))) for q in self.copies_of(f.name, o.pc)]
        if not all(sets):
            return None
        got = {a for runs in sets for a0, a1 in runs for a in range(max(a0, lo), min(a1, hi + 1))}
        return sorted(got) or None

    def io_memory(self, f, o):
        """The addresses outside the volatile ranges I/O call ``o`` of function ``f`` may take,
        none where its interval or its address set (:meth:`io_set`) lies in them; None where
        neither bounds them, or ``o`` is no I/O call."""
        if o.name != "func.call":
            return None
        ivs = f.kivs(f.address(o)) or [f.addr_iv(o)]
        at = [] if all(self.mem.is_volatile(a, b) for a, b in ivs) else self.io_set(f, o)
        return None if at is None else [a for a in at if not self.mem.io[a]]

    def proven_set(self, f, o):
        """The ascending addresses load or store ``o`` of function ``f`` takes over every run,
        where the proven facts (:attr:`proof`) give them (:meth:`certified`); None for an I/O
        call, which prints by its address set (:meth:`io_set`)."""
        return self.certified(f, o) if o.name in ("memref.load", "memref.store") else None

    def idle(self, f, o):
        """Whether the proven facts have no run take access ``o`` of function ``f``."""
        if self.proof is None:
            return False
        return not any(self.proof.ran(q) for q in self.copies_of(f.name, o.pc))

    def certified(self, f, o):
        """The ascending addresses access or I/O call ``o`` of function ``f``, its value used
        (:meth:`discarded`), takes over every run, where the proven facts give them: its
        instructions' accesses of its kind, each copy's met with the interval of the address
        there (:meth:`copy_ivs`); None where none of them runs or takes one."""
        if self.proof is None or self.discarded(f, o):
            return None
        pcs = self.copies_of(f.name, o.pc)
        if not any(self.proof.ran(q) for q in pcs):
            return None
        ivs, store = self.copy_ivs(f, o), is_write(o)
        got = sorted(a for q, (lo, hi) in ivs for a in self.own_accesses(q, store) if lo <= a <= hi)
        if not any((q, store) in self.proof.accesses for q in pcs):
            # The facts record no read of a jump's pointer: its address set holds it.
            runs = ((*r, *iv) for q, iv in ivs for r in self.addr_sets.get((q, store), ()))
            got = sorted({a for x, y, lo, hi in runs for a in range(max(x, lo), min(y, hi + 1))})
        ext = self.site_extent(f, o)
        if ext is not None and got:
            start, end, _ = ext
            cells = self.cells if self.cells is not None else np.zeros(0x10000, dtype=bool)
            got = [a for a in got if start <= a < end or not (store or cells[a])]
        return got or None

    @staticmethod
    def discarded(f, o):
        """Whether ``o`` of function ``f`` is an I/O read whose value nothing uses: a
        throw-away read, no data access of its instruction."""
        return o.name == "func.call" and not is_write(o) and not f.uses.get(o.res[0])

    def modes(self, pc):
        """The addressing modes of the instruction at ``pc``: those of the opcodes the lift gives
        it (:attr:`forms`), which start states of unlike code tell apart, else its one."""
        return self.access.modes(pc)

    def clamped(self, f, o):
        """Whether indexed access ``o`` of function ``f`` (:func:`indexed_base`) is made in its
        table object's extent (:meth:`site_extent`): a read past it reads its view's overrun
        entries, a store past it is none. DI memory adapter's layout decides it: some copy of its
        instruction is an overrun (``Layout.overruns``), its certified runs taking bytes outside
        the ones it indexes."""
        if indexed_base(f, o) is None or self.extents is None or not self.extents.objects:
            return False
        out = self.overruns(f, o)
        if o.pc is not None:
            self.clamps[(o.pc, is_write(o))] = out
        return out

    def overruns(self, f, o):
        """Whether some copy of the instruction of access ``o`` of function ``f`` is an overrun
        (``Layout.overruns``)."""
        if self.extents is None or not self.extents.objects:
            return False
        if self.overrun_sites is None:
            self.overrun_sites = {(r.pc, r.store) for r in self.extents.overruns()}
        return any((q, is_write(o)) in self.overrun_sites for q in self.copies_of(f.name, o.pc))

    def site_extent(self, f, o):
        """``(origin, end, reach)`` of the table object
        (:mod:`deity_informant.memory_adapter.extents`) every
        copy of clamped access ``o`` of function ``f`` (:meth:`clamped`) that ran indexes at
        its fixed operand: from its base, or its start above it, to its end (exclusive);
        ``reach`` past the last byte its proven index reaches, its overrun entries from the
        end; None where it is not clamped or has no one object."""
        if not self.clamped(f, o):
            return None
        store = is_write(o)
        pcs = self.copies_of(f.name, o.pc)
        self.ext_seen.update((q, store) for q in pcs)
        got = {self.extents.extent(q, store) for q in pcs if self.proof.ran(q)}
        if len(got) != 1 or None in got or any(self.extents.patched(q) for q in pcs):
            return None
        start, end, _, reach, base = got.pop()
        got = [self.extents.extent(q, store)[3] for q in pcs if self.proof.ran(q)]
        return max(start, base), end, max(got + [reach])

    def own_accesses(self, pc, store):
        """The addresses the proven facts give instruction ``pc``'s data access of its kind: an
        indirect load's last slot (:attr:`.facts.Facts.slots`), apart from its pointer's bytes,
        where the facts have its slots and it is one in every form (:meth:`modes`); else all its
        accesses of the kind, an indirect store's loads being its pointer's bytes alone."""
        return self.access.data(self.proof, pc, store)

    def run_reads(self, f, o):
        """The addresses the proven runs read as the data of load ``o``'s instruction, at every
        copy."""
        pcs = self.copies_of(f.name, o.pc)
        return sorted(set().union(*(self.own_accesses(q, False) for q in pcs)))

    def block(self, f, o):
        """The runs ``[(lo, hi)]`` (``hi`` exclusive) of the data block access ``o`` of function
        ``f`` may reach (one the runs keep in it at every copy: its runs inside the
        interval of its address there, :meth:`copy_ivs`), else None: an indexed access
        (:func:`indexed_base`) reaches its view, no block."""
        if o.name not in ("memref.load", "memref.store") or indexed_base(f, o) is not None:
            return None
        data, runs, fixed = self.fx(f.name).data, [], []
        for q, iv in self.copy_ivs(f, o):
            k = q, is_write(o)
            own = met(data.get(k, ()), iv)
            if not own and k in data:
                return None
            if k not in data and self.path_accesses.get(k):
                fixed.append(self.fixed_run(k))
            runs += own
        runs = regions.union(runs)
        inside = all(at and any(lo <= at[0][0] < hi for lo, hi in runs) for at in fixed)
        return runs if runs and inside else None

    def fx(self, _name):
        """The facts of the lift function ``name`` comes from: ``sets``, ``regs``, ``reach``,
        ``proven``, ``bounded`` and ``addr_sets``."""
        return self

    def unread_stores(self):
        """Drop the stores no load reads back: every byte they may write (the
        records of one that steps through them, :meth:`records.Records.access`) lies
        outside the constant bytes of the code span (a store there is a code check), the
        addresses any load of the module may read, over every call, and the caller's
        (:attr:`live`). A load of an instruction's data reads what the proven runs read there
        (:meth:`run_reads`), a table's overruns included, one no run takes its data block's
        runs (:meth:`block`), any other its interval. What they
        hold is never observed: a return address a callee pulls into a pointer whose reads are
        forwarded, a vector the lift resolved its transfers through, the operand cells of a
        computed jump that switches on its index."""
        read = self.live.copy()
        stores = []
        for f in self.funcs:
            for o, (lo, hi), per in f.accesses():
                if o.name == "func.call" and o.prop("callee") == "@io_read":
                    ram = self.io_memory(f, o)
                    if ram is None:
                        read[lo : hi + 1] = True
                    elif ram:
                        read[ram] = True
                elif o.name == "memref.load":
                    got = [] if self.proof is None else self.run_reads(f, o)
                    if any(lo <= a <= hi for a in got):
                        read[got] = True
                    else:
                        blk = [(a, b - 1) for a, b in self.block(f, o) or ()]
                        masks.mask(blk or per or [(lo, hi)], True, out=read)
                elif o.name == "memref.store":
                    step = None if per else self.records.access(f, o)
                    stores.append((f, o, [(a, a) for a in step[0]] if step else per or [(lo, hi)]))
        lo, hi = self.mem.code_span
        read[lo:hi] |= True if self.cells is None else ~self.cells[lo:hi]
        gone = {id(o) for _, o, ivs in stores if not any(read[x : y + 1].any() for x, y in ivs)}
        for f in self.funcs if gone else ():
            for b in f.blocks:
                b.ops = [o for o in b.ops if id(o) not in gone]
            f.reindex()
        return bool(gone)

    def simplify(self):
        """Expose paired bytes to LLVM and restore ordinary arithmetic afterwards."""
        for f in self.funcs:
            arithmetic.hide(f)
        self.idioms["store"] += self.stores()
        self.optimize(pure=arithmetic.CALLS)
        self.idioms["store"] -= self.stores()
        ops = self.top.regions[0][0].ops
        ops[:] = [o for o in ops if o.prop("sym_name") not in arithmetic.CALLS]
        for f in self.funcs:
            arithmetic.show(f)

    def drop_unused(self):
        """Keep of the functions what something observable needs (:func:`unused.drop`): an
        entry's caller takes no register, and an I/O read is made for its value unless it may
        meet a read-sensitive address."""

        def discarded(f, o):
            return o.prop("callee") == "@io_read" and not self.mem.sensitive_in(*f.iv(o.args[0]))

        for f in self.funcs:
            if not f.private:
                f.yields()
        made, again = self.io_reads(), True
        while again:
            top, kept = unused.drop(self.funcs, self.top, self.prefix, discarded)
            self.load(top)
            for f in self.funcs:
                takes, gives, f.ktabs = kept[f.name]
                if f.private:
                    f.takes, f.gives = takes, gives
            self.calls()
            again = unused.uncall(self.funcs, discarded)
            again |= self.forward()
        self.dropped_reads |= (made - self.io_reads()).keys()

    def io_reads(self):
        """How many I/O reads the functions make for each instruction, a copy's its own; for
        None those of no one instruction."""
        return Counter(
            pc
            for f in self.funcs
            for o in f.walk()
            if o.name == "func.call" and o.prop("callee") == "@io_read"
            for pc in self.copies_of(f.name, o.pc) or [None]
        )

    def reads(self):
        """Distinguish fully dropped I/O reads from partial or unattributed drops."""
        kept = self.io_reads().keys()
        unsure = kept & self.dropped_reads
        if None in self.dropped_reads:
            unsure |= self.read_pcs - kept - self.dropped_reads
        out = {
            "dropped": sorted(self.dropped_reads - unsure - {None}),
            "unsure": sorted(unsure - {None}),
        }
        if self.read_pcs:
            out["claim"] = READS_CLAIM
        return out

    def stores(self):
        """The number of stores the functions make."""
        return sum(o.name == "memref.store" for f in self.funcs for o in f.walk())

    def prune(self):
        """Read the words of the functions' bytes and the tables over their copies, and keep
        what something observable needs, over the whole module. The bytes no store writes
        (:meth:`unwritten`) are found first."""
        for f in self.funcs:
            arithmetic.recover(f)
        self.simplify()
        self.unwritten()
        self.calls()
        for f in self.funcs:
            f.kfold()
        self.drop_unused()
        self.unwritten()
        while self.unread_stores():
            self.drop_unused()
            self.unwritten()

    def forward(self):
        """Read each result a lifted function returns unchanged from a parameter (on every
        reachable return, through block arguments and the calls that forward theirs) as the argument
        its call passes. Also fold duplicate and constant results. Return whether
        any use changed so dead-value elimination can trim signatures."""
        columns = {f: f.return_columns() for f in self.funcs if f.private}
        through = {f.name: {} for f in columns}
        changed = True
        while changed:
            changed = False
            for f, results in columns.items():
                params = [a for a, _ in f.blocks[0].args]
                have = through[f.name]
                for j, values in enumerate(results):
                    if j in have:
                        continue
                    ps = {f.param_of(v, through, set()) for v in values}
                    p = ps.pop() if len(ps) == 1 else None
                    if p is not None and f.types[params[p]] == f.types[values[0]]:
                        have[j] = p
                        changed = True
        return unused.forward(self.funcs, through, columns)

    def reg_iv(self, name, pcs, j):
        """The hull of the values register-file position ``j`` (``A``, ``X`` or ``Y``) holds at
        every instruction start of ``pcs`` on every run of function ``name``'s lift
        (:attr:`regs`), or None."""
        r = self.regfile[j] if j < len(self.regfile) else None
        regs = self.fx(name).regs
        sets = [regs.get(pc) for pc in pcs] if r in (0, 1, 2) else [None]
        if not sets or None in sets or not all(x[r] for x in sets):
            return None
        return min(x[r][0] for x in sets), max(x[r][-1] for x in sets)

    def loaded_iv(self, f, o):
        """The interval of the byte load ``o`` of function ``f`` reads where its instruction
        (every copy's, constant code) loads it into a register (``LDA``, ``LDX``, ``LDY``,
        ``LAX``): that register's values at the next instruction start (:meth:`reg_iv`), else
        None. A byte of the instruction's data address (:meth:`fetches_address`) is no such
        load."""
        pcs = self.copies_of(f.name, o.pc)
        ops = {self.mem.image[q] for q in pcs}
        if len(ops) != 1 or not all(self.fixed[q] for q in pcs):
            return None
        op = ops.pop()
        r, n = loaded_register(op), semantics.role(op).len
        if r not in self.regfile or self.fetches_address(f, o, pcs, n):
            return None
        return self.reg_iv(f.name, [(q + n) & 0xFFFF for q in pcs], self.regfile.index(r))

    def fetches_address(self, f, o, pcs, n):
        """Whether byte load ``o`` of the ``n``-byte instructions ``pcs`` reads a byte of
        their data address instead of the data: an operand byte (a patched one), or a pointer's
        byte of an indirect mode."""
        lo, hi = f.iv(f.address(o))
        indirect = pointer_bytes(self.mem.image, min(pcs)) is not None
        return indirect and hi <= BYTE_MAX or min(pcs) < lo and hi < max(pcs) + n

    def entry_iv(self, name, j):
        """The interval of register-file position ``j`` at the entry of lifted function
        ``name`` (every copy's; a dispatch function's, at every ``JSR`` it serves), from the
        lift's register sets, or None."""
        pc, copies = self.lifted.get(name, (None, ()))
        return None if pc is None else self.reg_iv(name, self.served.get(name) or [pc, *copies], j)

    def result_iv(self, name, j):
        """The interval of result ``j`` of lifted function ``name``: the hull of what each of
        its returns gives, the lift's register set where it returns at an ``RTS``, else the
        returned value's interval."""
        f = self.by_name.get(name)
        if f is None or not f.private:
            return None
        key = (name, j)
        if key in self.results_ivs:
            return self.results_ivs[key]
        self.results_ivs[key] = None
        out = []
        for o in (o for o in f.walk() if o.name == "func.return"):
            pcs = self.copies_of(name, o.pc)
            rts = pcs and all(self.fixed[q] and self.mem.image[q] in RETURNS for q in pcs)
            r = self.reg_iv(name, pcs, f.gives[j]) if rts else None
            d = f.defs.get(o.args[j])
            out.append(r if r or d is not None and d.name == "ub.poison" else f.iv0(o.args[j]))
        out = [r for r in out if r is not None]
        r = (min(lo for lo, _ in out), max(hi for _, hi in out)) if out else None
        return self.found.keep(self.results_ivs, key, r)

    def run_of(self, f, o):
        """The run ``(lo, hi)`` (inclusive) of data bytes store ``o`` of function ``f`` writes
        when the lift bounds it to the array holding its base (every copy's), else None."""
        pcs = self.copies_of(f.name, o.pc)
        runs = [self.fx(f.name).bounded.get(q) for q in pcs]
        if o.name != "memref.store" or not runs or None in runs:
            return None
        return min(r[0] for r in runs), max(r[1] for r in runs) - 1

    def reach_of(self, f, o, hulls="reach"):
        """The lift's address hull of pointer load ``o`` of function ``f`` and its base's,
        over every copy's instruction (from ``hulls`` of its lift, :attr:`reach` or :attr:`proven`),
        or None (as where a copy's lies apart from the address there, :meth:`copy_ivs`)."""
        reach = getattr(self.fx(f.name), hulls)
        at = [(reach.get(q), iv) for q, iv in self.copy_ivs(f, o) if q]
        if not at or any(h is None or h[0] > hi or lo > h[1] for h, (lo, hi) in at):
            return None
        hulls = [h for h, _ in at]
        return tuple(m(h[i] for h in hulls) for i, m in enumerate((min, max, min, max)))

    def extent(self, f, o, iv, per, proven=False):
        """``(kind, (lo, hi), runs)``: the bytes access ``o`` of function ``f`` (address
        interval ``iv``, per copy ``per``) may touch as the lift bounds it, its interval met
        with every bound of it, and by what they are known, the first that holds: an ``io``
        call's outside the volatile ranges; its data ``block``'s; its ``copies``' own; a
        ``span`` narrower than :data:`regions.BOUNDED`; the address ``set`` of its
        instruction; a load's ``pointer``, by that set, else its hull (none where only the
        certified runs bound it); the ``array`` a store is bounded to; ``any``. A load's set
        counts where it lies in the loaded program, reaches code or no run takes it: else its
        pointer's run holds it. The array a store is bounded to and a pointer's hull are where
        the lift expects it, which it may leave: only the other bounds are ``proven``."""
        at = self.io_memory(f, o)
        if at is not None:
            return "io", iv, held_runs(at)
        if blk := self.block(f, o):
            return "block", iv, [(a, b - 1) for a, b in blk]
        (lo, hi), load = iv, o.name == "memref.load"
        run = None if proven else self.run_of(f, o)
        if run is not None:
            lo, hi = max(lo, run[0]), min(hi, run[1])
        lo, hi = iv = f.proven_iv(o) or (lo, hi)
        if per and all(y - x < regions.BOUNDED for x, y in per):
            own = [(max(x, lo), min(y, hi)) for x, y in per]
            return "copies", iv, [(x, y) for x, y in own if x <= y] if proven else per
        if hi - lo < regions.BOUNDED:
            return "span", iv, [iv]
        aset, (a0, a1) = self.addr_set(f, o, calls=False), self.mem.loaded
        runs = [(a, b - 1) for a, b in aset]
        inside = all(a0 <= a < b <= a1 for a, b in aset)
        code = any(self.mem.code[a:b].any() for a, b in aset)
        if aset and (o.name == "memref.store" or inside or code or self.idle(f, o)):
            return "set", iv, runs
        hull = self.reach_of(f, o, "proven" if proven else "reach") if load else None
        if hull is not None or load and self.proven_set(f, o):
            return "pointer", iv, runs or ([] if hull is None else [hull[:2]])
        return ("any", iv, [(0, 0xFFFF)]) if run is None else ("array", iv, [iv])

    def known(self, name, a):
        """The value byte ``a`` holds whenever function ``name`` runs, or None: for the other
        entries' lift (:attr:`after`) one init leaves constant (:attr:`folded`), else a
        constant byte's (code, or a table the lift read as constant) or the entry value of a
        machine byte outside ``loaded`` no store may write (:meth:`unwritten`); not a volatile
        one."""
        if self.mem.vol[a]:
            return None
        if self.folded[0][a]:
            return self.folded[1][a]
        free = self.free is not None and self.free[a] and not self.mem.moves(a)
        return self.mem.image[a] if self.mem.constant[a] or free else None

    def unwritten(self):
        """The bytes no store of any function may write (:meth:`stored`), no store with an
        address set (``Memory.written``) or init (:attr:`init_stored`) writes, outside the
        stack page and the volatile ranges; None when a store of unknown address may write any
        byte. While they are found no byte is known unwritten, and the functions' intervals
        are found again after."""
        self.free = None
        may = self.stored()
        if may is not None:
            may |= self.mem.vol | self.init_stored
            masks.mask([(STACK.start, STACK.stop), *self.mem.written], out=may)
        self.free = None if may is None else ~may
        return self.free

    def stored(self):
        """The bytes some store of any function may write (:meth:`extent`); None when one of
        unknown address may write any byte."""
        may = np.zeros(0x10000, dtype=bool)
        for f in self.funcs:
            for o, iv, per in f.accesses():
                if is_write(o):
                    kind, _, runs = self.extent(f, o, iv, per)
                    if kind == "any":
                        return None
                    masks.mask(runs, True, out=may)
        return may
