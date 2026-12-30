"""The functions of the optimized MLIR module and the memory they share, printed as compact C99."""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from dataclasses import replace

import numpy as np
from cloudchaymber import masks
from cloudchaymber.flow import memory, semantics
from cloudchaymber.isa import OPCODES as OPS
from darc_cyty.cells import Cells, INDEXED, POINTER, UNKNOWN, WHY, cells as decide_cells, classify
from pycparser import c_ast
from wayward_eagle.c import stmt as cs, unique_helpers
from wayward_eagle.c.reduce import declarators

from .access import AccessFacts
from . import (
    arithmetic,
    cnodes as cn,
    flags,
    llvmopt,
    lookaside,
    marks,
    mlir,
    playloop,
    viewplan,
    records,
    regions,
    relocated,
    selection,
    rows as table_rows,
    unused,
    updates,
    uses,
)
from .cfunc import CFunc, element
from .exprs import CTYPE, compare, enum_names, lit, named
from .func import Found, Func, held_runs, indexed_base, is_write, site_pc
from .mlir import WIDTH
from .promotion import expressible, one_place, patched_kept, read_in_c, spacing
from .statements import fold, signed_words
from .structure import new_ids


def loaded_register(op):
    """The register-file index (``A`` 0, ``X`` 1, ``Y`` 2) opcode ``op`` loads the byte it
    reads from memory into (``LAX``: ``X``), from its cloudchaymber role; None for another."""
    r = semantics.role(op)
    name = "X" if r.value == "lax" else r.arg if r.value == "load" else None
    return "AXY".index(name) if r.loads and name in ("A", "X", "Y") else None


def met(runs, iv):
    """The parts of ``runs`` (``[(lo, hi)]``, ``hi`` exclusive) in interval ``iv`` (inclusive)."""
    return [(max(a, iv[0]), min(b, iv[1] + 1)) for a, b in runs if a <= iv[1] and iv[0] < b]


def view_anchor(c, org, n):
    """Where a view of base ``c`` starts in the span of ``n`` bytes at ``org``: at ``c`` where
    the span holds it, at ``org`` where ``c`` lies below it and a byte index reaches it, else
    None."""
    if org <= c < org + n:
        return c
    return org if c < org <= c + 0xFF else None


def span_of(mem, k):
    """``(origin, length)`` of region ``k``, or of held span ``j`` where ``k`` is
    ``("held", j)``."""
    if isinstance(k, tuple):
        lo, hi = mem.held[k[1]]
        return lo, hi - lo
    return mem.regions[k]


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


#: The host functions every ``.c`` declares (``cgen.rendering.PROLOGUE``): name, result, parameters.
RUNTIME_PROTOS = (
    ("io_read", "uint8_t", [("a", "uint16_t")]),
    ("io_write", "void", [("a", "uint16_t"), ("v", "uint8_t")]),
    ("trap", "void", [("k", "uint16_t")]),
)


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
        #: The readers and writers of data blocks of several regions, by kind and places.
        self.block_fns = {}
        self.funcs, self.mains = [], {}
        self.result_types = {}
        self.marks = marks.Marks()
        self.order, self.edges, self.ids, self.entries = [], {}, new_ids(), []
        self.sites, self.made, self.lifted, self.prov = {}, Counter(), {}, {}
        self.copy_pcs, self.sets, self.kpos, self.tables = {}, {}, None, {}
        #: Per dispatch function, the ``JSR``s it serves.
        self.served = {}
        self.compact = False
        #: The records arguments count (:mod:`.records`), found again with the call sites.
        self.records = None
        #: How many of each arithmetic idiom were read as one operation (:mod:`.arithmetic`).
        self.idioms = Counter()
        #: What a call of the one entry does to each state byte (:func:`playloop.steps`).
        self.calls_do, self.elements_do = {}, {}
        self.prefix = ()
        #: The arrays that are words' halves, ``{low: high}`` (:meth:`word_arrays`).
        self.words = {}
        #: The proven facts of every run (:class:`.facts.Facts`), or None.
        self.proof = None
        self.path_accesses = {}
        #: How the program uses RAM below its devices (:class:`..underlay.Below`), or None.
        self.below = None
        #: The facts of every code path (the runs' and the synthetic ones'), or None.
        self.paths = None
        #: Per instruction and kind, the index of its last slot in the proven facts.
        self.access = AccessFacts(mem.image)
        #: The register named at an address (``devices.Model.names``), or None, and the
        #: names the ``.c`` prints (``devices.Named`` by name).
        self.names, self.hw_names = None, {}
        self.banks = ()
        #: ``reduce_function``'s ``outer``: the file-scope declarators (:meth:`file_scope`).
        self.outer = None
        self.shared = set()
        #: The functions the cognitive-complexity reduction cut from the printed ones.
        self.pieces = set()
        #: The bytes init stores (``starts.Starts.mask``), and those no store may write
        #: (:meth:`unwritten`, None until found or when a store of unknown address may).
        self.init_stored, self.free = np.zeros(0x10000, dtype=bool), None
        self.reach, self.proven, self.konsts = {}, {}, {}
        #: What the finished C names (:class:`uses.Uses`), once :meth:`functions` made it.
        self.uses = uses.Uses()
        #: Per block array its objects (:meth:`block_objects`); per reader site its instructions.
        self.block_objs, self.object_pcs = {}, {}
        self.relocations, self.bindings, self.displacements = [], {}, {}
        #: Per block object the loads reading it, ``[(function, op)]``.
        self.readers = defaultdict(list)
        #: Print each block object's reads as its ``Ob_j_AT(X, K)`` (``translate(placed=)``).
        self.placing = False
        #: The table extents of the run facts (:mod:`darc_cyty.extents`); per object
        #: origin its length with its overrun entries, and its ordinary entries' where it has
        #: overrun entries; per ``(pc, store)`` printed in an extent object, where it overruns
        #: ``(start, end, lo, hi, reach)``: the object, its hull, past its proven reach.
        self.extents, self.ext_len, self.ext_end, self.ext_sites = None, {}, {}, {}
        #: Per view a mirror assign writes, ``(func, load, region)`` of a read naming it, and
        #: per instruction a lifted load of it (:meth:`mirror_load`).
        self.mirror_reads, self.loads = {}, None
        #: The views mirror assigns write, and the stores of a promoted cell no mirror
        #: assign could follow (:meth:`CFunc.cell_offset`).
        self.mirrored, self.unmirrored = set(), set()
        #: Per store printed with a darc-cyty mirror, the mirror and the view written, or
        #: None where none holds it.
        self.mirror_made = {}
        #: The ``(pc, store)`` of every access :meth:`site_extent` was asked about.
        self.ext_seen = set()
        #: Per indexed access asked about (:meth:`clamped`) whether it is clamped.
        self.clamps, self.contra, self.overrun_sites = {}, None, None
        #: The promoted cells an access may find by address (:meth:`mapped`).
        self.frame = set()
        self.var_at = []
        self.offsets, self.insn = {}, np.zeros(0x10000, dtype=bool)
        #: The bytes the caller reads between calls: no store of them is unread.
        self.live = np.zeros(0x10000, dtype=bool)
        #: Per base address of state data the code indexes from, ``(name, region, pcs)``.
        self.dobjs = {}
        self.access_aliases = {}
        #: Per array the ``.c`` indexes from its origin, the sites reading it so; the arrays
        #: it names otherwise, whose every byte a state holds.
        self.view_pcs, self.whole_views = {}, set()
        self.stack_sites = set()
        #: Per array or object a site of no instruction names (operations the lift fused),
        #: the last byte such a site may reach.
        self.view_ends, self.view_operands = {}, {}
        self.read_only = None
        #: Per indexed base whether a store takes it (:meth:`view_bases`); where the views the
        #: stores take start; the views written.
        self.ix_bases, self.store_anchors, self.arrays = None, defaultdict(set), set()
        self.neighbors, self.shared_views = set(), {}
        #: Per name made of a view's (its stores' end), the view's anchor and what follows its name.
        self.ends = {}
        self.field_reasons, self.signed_words = {}, []
        self.field_names = {}
        self.scalar_names, self.element_cells = {}, {}
        self.view_plans, self.view_stores = {}, defaultdict(list)
        self.scalar_roles, self.field_roles, self.access_roles = {}, {}, {}
        #: The bytes of memory at each start state; the address a layout names a table at.
        self.starts, self.locate = np.frombuffer(bytes(mem.image), np.uint8)[None], lambda a: None
        #: The accesses to rows' fields (:mod:`rows`), at a byte offset and at a pointer; per
        #: base its stride; per name printed its base and stride; per object its row's length.
        self.rows, self.pointed, self.strides = {}, {}, {}
        self.row_names, self.row_widths = {}, {}
        #: The parameters that are numbers of records, by place (:meth:`records.Records.info`).
        self.counts = {}
        self.regs, self.regfile = {}, []
        self.bounded, self.cells, self.state = {}, None, Cells()
        #: The cell decisions of darc-cyty (:func:`darc_cyty.cells.cells`), or None.
        self.decided = None
        self.external = {}
        self.storage_policy = "isolated"
        #: The layout's named values (:class:`enums.Enums`), or None.
        self.enums = None
        #: Per opcode cell whose values the lift bounds, its values, ascending.
        self.opcodes = {}
        self.operands = np.zeros(0x10000, dtype=bool)
        #: Per instruction start whose opcode is no constant byte, the opcodes lifted at it.

        #: Per entry name, the C lines that start it (the host's check of its arguments).
        self.guards = {}
        #: The instruction bytes each lift decodes as constant (opcodes intervals are read by).
        self.fixed = mem.code
        #: ``(mask, image, operands)``: the bytes init leaves constant (``Program.fixed``),
        #: the values it leaves in them, and those of them in the instructions planned.
        none = np.zeros(0x10000, dtype=bool)
        self.folded = (none, mem.image, none)
        #: ``[(pc, value)]``: the constants of the tests of the instructions at ``pc`` the
        #: ``.h`` names, from bytes init leaves constant (``@G``'s elements).
        self.symbols = []
        self.load(top)
        #: The instructions the I/O reads are lifted from, and those of the reads
        #: :meth:`drop_unused` drops.
        self.read_pcs, self.dropped_reads = None, set()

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

    def reads_device(self, f, o):
        """Whether a run of the proven facts takes I/O call ``o`` of function ``f`` to a
        device's address."""
        got = self.certified(f, o) if o.name == "func.call" else None
        return bool(got) and bool(self.mem.io[got].any())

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

    def fixed_address(self, f, o):
        """The one address load or store ``o`` of function ``f`` takes over every certified run
        where every copy's instruction names it by self-modified operand bytes, no index
        added; None where the runs take several or none, or a synthetic run takes another."""
        if self.proof is None or o.name not in ("memref.load", "memref.store"):
            return None
        pcs, store = self.copies_of(f.name, o.pc), is_write(o)
        if not pcs or not all(self.patched_direct(q) for q in pcs):
            return None
        paths = set().union(*(self.path_accesses.get((q, store), ()) for q in pcs))
        if len(paths) != 1 or not any(self.proof.accesses.get((q, store)) for q in pcs):
            return None
        lo, hi = f.addr_iv(o)
        a = paths.pop()
        return a if lo <= a <= hi else None

    def patched_direct(self, pc):
        """Whether the instruction at ``pc`` takes its address from its operand alone in every
        form (:meth:`modes`), a byte of it a cell."""
        operand = {"zp": (1,), "abs": (1, 2)}
        at = [[(pc + i) & 0xFFFF for i in operand.get(m, ())] for m in self.modes(pc)]
        return all(x and self.cells[x].any() for x in at)  # pylint: disable=unsubscriptable-object

    def modes(self, pc):
        """The addressing modes of the instruction at ``pc``: those of the opcodes the lift gives
        it (:attr:`forms`), which start states of unlike code tell apart, else its one."""
        return self.access.modes(pc)

    def view_bases(self):
        """``{base: written}``: the constant base of every indexed access of the functions
        (an address that is a constant plus a byte the code computes), and whether a store
        takes one; the code alone decides them, whatever runs the facts hold. A store's view
        starts where its base lies in its own region (:attr:`store_anchors`), which another
        site may reach through a held span of another origin."""
        if self.ix_bases is None:
            self.ix_bases = {}
            for f in self.funcs:
                loads = set()
                for o, _, _ in f.accesses():
                    if id(o) in f.dropped or id(o) in f.promoted:
                        continue
                    c = indexed_base(f, o)
                    if c is not None:
                        self.ix_bases[c] = self.ix_bases.get(c, False) or is_write(o)
                        if is_write(o):
                            self.index_stores(f, o, c)
                        if not self.compact and not is_write(o):
                            loads.add((c, f.split(f.address(o))[1]))
                self.neighbors.update(c for c, w in loads if (c - 1, w) in loads)
        return self.ix_bases

    def index_stores(self, f, o, c):
        """Where views of base ``c`` start (:func:`view_anchor`) in the regions holding the
        addresses the runs give store ``o`` of function ``f``."""
        at = {a for q in self.copies_of(f.name, o.pc) for a in self.own_accesses(q, True)}
        anchors = set()
        for a in at:
            k = self.mem.owner[a]
            if k >= 0 and (anchor := view_anchor(c, *self.mem.regions[k])) is not None:
                self.store_anchors[anchor].add(a)
                anchors.add(anchor)
        for anchor in anchors:
            self.view_stores[anchor].append(viewplan.store(f, o, c))

    def contradicted(self):
        """The instructions whose index a run takes outside the code's range."""
        if self.contra is None:
            got = getattr(self.extents, "contradicted", None) or ()
            self.contra = {int(d["site"][2:], 16) for d in got}
        return self.contra

    def run_addrs(self, name, pc, lo, hi):
        """The sorted addresses from ``lo`` to ``hi`` (inclusive) the stores of every copy of
        instruction ``pc`` of function ``name`` take over the certified runs; None where no copy
        runs."""
        pcs = [q for q in self.copies_of(name, pc) if q is not None]
        if self.proof is None or not any(self.proof.ran(q) for q in pcs):
            return None
        return sorted({a for q in pcs for a in self.own_accesses(q, True) if lo <= a <= hi})

    def clamped(self, f, o):
        """Whether indexed access ``o`` of function ``f`` (:func:`indexed_base`) is made in its
        table object's extent (:meth:`site_extent`): a read past it reads its view's overrun
        entries, a store past it is none. darc-cyty's layout decides it: some copy of its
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

    def run_reach(self, f, o):
        """``(base, last)``: the bytes clamped access ``o`` of function ``f`` (:meth:`clamped`)
        takes over the certified runs, from its base to the highest address any copy of its
        instruction takes; None where it is not clamped."""
        if not self.clamped(f, o):
            return None
        c, store = indexed_base(f, o), is_write(o)
        at = [
            a
            for q in self.copies_of(f.name, o.pc)
            if q is not None
            for a in self.own_accesses(q, store)
        ]
        return c, max([c] + [a for a in at if a >= c])

    def site_extent(self, f, o):
        """``(origin, end, reach)`` of the table object (:mod:`darc_cyty.extents`) every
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

    def stack_view(self, f, o, k):
        """Use the byte index of a stack instruction addressing a dedicated page-one region."""
        if self.proof is None or self.mem.regions[k] != (0x100, 256):
            return
        a = f.address(o)
        if f.stack_byte(a) is None:
            return
        pcs = self.copies_of(f.name, o.pc)
        ops = {"PHA", "PHP", "JSR", "BRK"} if is_write(o) else {"PLA", "PLP", "RTS", "RTI"}
        if not pcs or any(q in self.opcodes or OPS[self.mem.image[q]][0] not in ops for q in pcs):
            return
        if 0x100 in self.dobjs and self.dobjs[0x100][:2] != ("machine_stack", k):
            return
        for x in f.defs[a].args:
            if (ext := f.defining(x, "arith.extui")) and f.types[ext.args[0]] == "i8":
                f.stack_indices[id(o)] = ext.args[0]
                self.stack_sites.update(pcs)
                self.dobjs.setdefault(0x100, ("machine_stack", k, set()))[2].update(pcs)
                self.ext_len[0x100] = 256
                self.arrays.add("machine_stack")
                return

    def view(self, f, o, k):
        """``(name, anchor, length)`` of the view access ``o`` of function ``f`` (an indexed
        access, :func:`indexed_base`) reads or writes in region (or held span) ``k``: at its
        base where ``k`` holds it, else at ``k``'s origin where the base lies below it and
        a byte index reaches it; where some store's base names it, what a call does to
        its first byte (:func:`playloop.kind`) and a number, else ``table<n>``, by first use;
        None for any other access. The code alone
        decides the views and their names: the run facts give their lengths in the ``.h``.
        Sites of one anchor share its view, in the held span where one of them lies in it: a
        region in a span is its slice."""
        c = indexed_base(f, o)
        org, n = span_of(self.mem, k)
        if c is None or self.proof is None:
            return None
        anchor = view_anchor(c, org, n)
        if anchor is None or self.mem.moves(org, True) != self.mem.moves(anchor):
            return None
        bases = self.view_bases()
        original = anchor
        while (
            anchor in self.neighbors
            and org < anchor
            and not bases[anchor]
            and self.mem.moves(anchor - 1) == self.mem.moves(anchor)
            and not any(st and view_anchor(b, org, n) == anchor - 1 for b, st in bases.items())
        ):
            anchor -= 1
        if anchor != original:
            self.shared_views[original] = anchor
        if anchor not in self.dobjs:
            written = anchor in self.store_anchors or any(
                st and view_anchor(b, org, n) == anchor for b, st in bases.items()
            )
            if written:
                kind = self.array_kind(anchor)
                name = f"{kind}{sum(x.rstrip('0123456789') == kind for x in self.arrays)}"
                self.arrays.add(name)
            else:
                name = f"table{len(self.dobjs) - len(self.arrays)}"
            self.dobjs[anchor] = (name, k, set())
        name, at, pcs = self.dobjs[anchor]
        if isinstance(k, tuple) and not isinstance(at, tuple):
            self.dobjs[anchor] = name, k, pcs
        pcs.update(self.copies_of(f.name, o.pc))
        ext = self.site_extent(f, o)
        if ext is not None:
            reach = ext[1] if is_write(o) else ext[2]
            self.ext_len[anchor] = max(self.ext_len.get(anchor, 0), reach - anchor)
            self.ext_end[anchor] = max(self.ext_end.get(anchor, 0), ext[1] - anchor)
        return name, anchor, org + n - anchor

    def view_access(self, f, o, sub, view):
        """``(sub, guard)``: offset ``sub`` of access ``o`` of function ``f`` into ``view``
        (:meth:`view`); where it is clamped (:meth:`clamped`) a store under the condition it
        lies in its object (None: every store made). The header bounds the writable prefix
        of the view, empty if the object ends before the view starts. A read is plain:
        its view holds its overrun entries, as far as its proven index reaches (an extent's
        ``reach``, else the code's)."""
        if not self.clamped(f, o):
            return sub, None
        name, anchor, _ = view
        c = indexed_base(f, o)
        store = is_write(o)
        pcs = self.copies_of(f.name, o.pc)
        ext = self.site_extent(f, o)
        raw = sorted(a for q in pcs for a in self.own_accesses(q, store))
        for q in pcs:
            self.ext_sites.setdefault((q, store), None)
        past = [] if ext is None else [a for a in raw if not ext[0] <= a < ext[1]]
        if past:
            for q in pcs:
                self.ext_sites[(q, store)] = (ext[0], ext[1], raw[0], raw[-1], ext[2])
        if not store:
            if ext is None:
                top = self.run_reach(f, o)[1]
                self.ext_len[anchor] = max(self.ext_len.get(anchor, 0), top + 1 - anchor)
            return sub, None
        suffix = "" if c == anchor else f"_{c - anchor:X}" if c > anchor else f"_M{anchor - c:X}"
        key = f"{name}_END{suffix}"
        end = self.run_reach(f, o)[1] + 1 if ext is None else ext[1]
        if end <= anchor:
            return sub, lit(0, 1)
        self.konsts.setdefault(key, end - anchor)
        self.ends[key] = anchor, key.removeprefix(name)
        return sub, compare("<", sub, named(key, 0, 0xFFFF, True))

    def extent_sites(self):
        """The stores of :attr:`ext_sites` that overrun, as ``info["overruns"]`` lists them:
        a store past its object writes nothing. A read past it reads its overrun entries, as
        the original does, so it is no rule."""
        out = {}
        for (pc, store), v in sorted(self.ext_sites.items()):
            if v is None or not store:
                continue
            start, end, lo, hi, _ = v
            site = out.setdefault(
                pc, {"pc": pc, "ok": [[start, end - 1]], "addr": [lo, hi], "extent": True}
            )
            site["addr"] = [min(lo, site["addr"][0]), max(hi, site["addr"][1])]
        return list(out.values())

    def indexed(self, pc):
        """Whether the runs execute the instruction at ``pc`` in an indexed absolute or
        zero-page mode."""
        forms = self.extents.P.insn.get(pc) if pc is not None else None
        return bool(forms) and any(v["mode"] in memory.INDEXED for v in forms)

    def mirror_load(self, pc):
        """``(func, op)`` of the lifted load of the instruction at ``pc`` (any copy's), or None."""
        if self.loads is None:
            self.loads = {}
            for f in self.funcs:
                live = (o for o, _, _ in f.accesses() if id(o) not in f.dropped)
                for o in (o for o in live if o.name == "memref.load"):
                    for q in self.copies_of(f.name, o.pc):
                        if q is not None:
                            self.loads.setdefault(q, (f, o))
        return self.loads.get(pc)

    def mirror_of(self, pcs):
        """darc-cyty's :class:`darc_cyty.cells.Mirror` of the store instructions ``pcs`` (one
        lifted store's copies), the nearest above where they differ; None where none has one."""
        if self.decided is None:
            return None
        got = [m for q in pcs if q is not None for m in self.decided.mirrors_of(q)]
        return max(got, key=lambda m: (m.base, -m.span[1]), default=None)

    def mirror_view(self, m, last):
        """``(name, anchor)`` of the view of darc-cyty mirror ``m``'s load in the region, else
        held span, holding it, its length holding ``last``, the last byte a mirror assign
        writes; written. None where none holds it, or the load is none of the lift's. The
        span's bytes from the first the load's certified runs read must be held."""
        got = self.mirror_load(m.load)
        if got is None:
            return None
        f, o = got
        lo, hi = m.first, m.span[1]
        k = self.mem.region(lo, hi)
        if k is None and (j := self.mem.held_span(lo, hi)) is not None:
            k = ("held", j)
        got = None if k is None else self.view(f, o, k)
        if got is None:
            return None
        name, anchor, _ = got
        self.mirrored.add(name)
        self.ext_len[anchor] = max(self.ext_len.get(anchor, 0), last + 1 - anchor)
        return name, anchor

    def extents_info(self):
        """``info["extents"]``: the table objects with their proofs, the overrunning sites
        (``overruns``), the sites the layout overruns that the ``.c`` makes outside an extent
        object (``unenforced``) or not at all (``unprinted``), the counts of each, and each
        store's darc-cyty mirror with the view the ``.c`` writes (``mirrors``)."""
        out = self.extents.json()
        made = {k for k, v in self.ext_sites.items() if v is not None}
        lost = [r for r in self.extents.overruns() if (r.pc, r.store) not in made]
        out["unenforced"] = [r.json() for r in lost if (r.pc, r.store) in self.ext_seen]
        out["unprinted"] = [r.json() for r in lost if (r.pc, r.store) not in self.ext_seen]
        out["clamps"] = [
            {"site": f"{'W' if st else 'R'}${pc:04X}", "clamped": v}
            for (pc, st), v in sorted(self.clamps.items())
        ]
        out["mirrors"] = [
            m.json() | {"store": pc, "view": view}
            for pc, (m, view) in sorted(self.mirror_made.items())
        ]
        out["counts"] = {
            **out["counts"],
            "clamped": sum(self.clamps.values()),
            "unclamped": len(self.clamps) - sum(self.clamps.values()),
            "enforced": len(made),
            "unenforced": len(out["unenforced"]),
            "unprinted": len(out["unprinted"]),
        }
        return out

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

    def run_indices(self, f, o, base):
        """The values the proven runs (for a copy none of them takes, the synthetic ones) index
        access ``o`` by, at every copy of its instruction, or
        an empty set where a copy that ran has none recorded: its addresses less its constant
        ``base``, which may hold the index and a pointer's high byte, the pointer's low byte
        then indexing it; the instruction's own index where the base is none (None)."""
        out, st = set(), is_write(o)
        for q in self.copies_of(f.name, o.pc) if self.proof is not None else ():
            facts = self.proof if self.proof.ran(q) or self.paths is None else self.paths
            got = (facts.bases or {}).get((q, st, self.access.last_slots(facts).get((q, st), -1)))
            if not got and facts.ran(q):
                return set()
            out |= {y if base is None else (b + y - base) & 0xFFFF for b, y in got or ()}
        return out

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
                if o.name == "memref.load":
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
        """Take the functions after LLVM's passes over their words, each of memory's two
        bytes one value to it (:func:`arithmetic.hide`), and find what a call of the one entry
        does to its state (:mod:`playloop`)."""
        entries = [f.name for f in self.funcs if not f.private]

        def view(low, table):
            if len(entries) == 1:
                found = playloop.analyse(
                    low,
                    entries[0],
                    table.reach,
                    self.prefix,
                    stores=table.stores,
                    fixed=table.fixed,
                )
                self.calls_do, self.elements_do = found

        for f in self.funcs:
            arithmetic.hide(f)
        self.idioms["store"] += self.stores()
        self.optimize(view=view, pure=arithmetic.CALLS)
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
        """``info["reads"]`` (docs/cgen.md, *Recorded reads*): the instructions whose I/O reads
        the ``.c`` drops, those it drops in some places alone, and what is claimed of the rest."""
        kept = self.io_reads().keys()
        some = kept & self.dropped_reads
        if None in self.dropped_reads:
            some |= self.read_pcs - kept - self.dropped_reads
        dropped = self.dropped_reads - some
        out = {k: sorted(v - {None}) for k, v in (("dropped", dropped), ("unsure", some))}
        return out | ({"claim": READS_CLAIM} if self.read_pcs else {})

    def stores(self):
        """The number of stores the functions make."""
        return sum(o.name == "memref.store" for f in self.funcs for o in f.walk())

    def prune(self):
        """Read the words of the functions' bytes and the tables over their copies, and keep
        what something observable needs, over the whole module. The bytes no store writes
        (:meth:`unwritten`) are found first."""
        for f in self.funcs:
            arithmetic.recover(f, compact=self.compact)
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
        indirect = OPS[self.mem.image[min(pcs)]][1] in ("indx", "indy")
        return indirect and hi < 0x100 or min(pcs) < lo and hi < max(pcs) + n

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
            rts = pcs and all(self.fixed[q] and self.mem.image[q] in (0x40, 0x60) for q in pcs)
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

    def touched(self, f, o, lo, hi, per, proven=True):
        """``([(lo, hi)], why)``: the addresses access ``o`` of function ``f`` (address interval
        ``(lo, hi)``, per copy ``per``) may touch, and the :data:`state.WHY` code of its kind:
        the proven ones where the facts give them (:meth:`certified`) and ``proven``; a
        clamped access with no extent its certified reach (:meth:`run_reach`); else its
        :meth:`extent`, none of memory for an I/O call that only takes volatile ones."""
        got = self.certified(f, o) if proven else None
        if got is not None:
            return held_runs(got), INDEXED if got[-1] - got[0] < regions.BOUNDED else POINTER
        reach = self.run_reach(f, o) if self.extents is not None else None
        if reach is not None and self.site_extent(f, o) is None:
            return [(max(lo, reach[0]), min(hi, reach[1]))], INDEXED
        kind, _, runs = self.extent(f, o, (lo, hi), per)
        if kind != "block" and (run := self.run_of(f, o)) is not None:
            return [(max(lo, run[0]), min(hi, run[1]))], INDEXED
        if kind == "any" or not runs and kind != "io":
            return [(0, 0xFFFF)], UNKNOWN
        return runs, INDEXED if kind in ("span", "array", "copies") else POINTER

    def mapped(self, f, o, runs, kind, patched):
        """Code cells that access ``o`` can reach through the indirect reader or writer.
        A pointer hull, unknown address or access to patched code needs lookup when
        all the cells it can hit lie within the code span. Return None otherwise."""
        hull = (
            kind == POINTER
            and o.name == "memref.load"
            and not self.addr_set(f, o)
            and self.reach_of(f, o) is not None
        )
        lo, hi = self.mem.code_span
        hit = np.flatnonzero(masks.mask(runs, True) & self.cells)
        if not hit.size or hit.min() < lo or hit.max() >= hi:
            return None
        if kind == INDEXED and is_write(o) and self.operands[hit].any() and self.certified(f, o):
            return hit
        if patched is not None and patched[hit].any():
            return hit
        if o.name == "func.call":
            return None
        if hull or kind == UNKNOWN:
            return hit
        if self.decided is None:
            return None
        operands = hit[self.operands[hit]]
        if operands.size and (kind == POINTER or (self.decided.why[operands] == POINTER).any()):
            return hit
        return None

    def field_load(self, f, o, lo, hi):
        """Dynamic index into an existing field for a byte-indexed load whose certified
        and synthetic reads all address that field. Keep the index even for one read."""
        if self.decided is None or self.proof is None or o.name != "memref.load":
            return None
        key = (o.pc, False)
        if not self.proof.accesses.get(key) or o.pc in self.copy_pcs.get(f.name, {}):
            return None
        index = f.byte_index(o)
        if index is None or self.clamped(f, o):
            return None
        base, w = index
        place = self.decided.at.get(base)
        if place is None or place[1] != 0 or lo < base:
            return None
        bases, _ = self.decided.structs[place[0]]
        addrs = [int(b) + place[2] for b in bases]
        steps = set(np.diff(addrs).tolist())
        stride = steps.pop() if len(steps) == 1 else 0
        if not 2 <= stride <= 255 or hi >= addrs[-1] + stride or addrs[-1] > 0xFFFF:
            return None
        paths = self.path_accesses.get(key)
        valid = paths and paths.issubset(addrs) and self.proof.accesses[key].issubset(paths)
        index = self.records.index(f, w, 0, stride, True) if valid else None
        return None if index is None else (addrs, index)

    def path_cells(self):
        """The mask of the cells an access reaches by its proven paths alone
        (:meth:`proven_cell`): the self-modified instruction bytes, with every element of a
        field one of them is in (the field is kept whole or not at all), and each scalar or field
        darc-cyty decides that a certified store takes past the end of the table it indexes,
        where a store to the table would be none (:meth:`view_access`)."""
        out, cells = self.insn & self.cells, self.decided
        if cells is None or self.extents is None:
            return out
        past = {a for r in self.extents.overruns() if r.store for a in r.past}
        for a in past.union(np.flatnonzero(out).tolist()) & cells.at.keys():
            place = cells.at[a]
            out[a if place is None else np.add(cells.structs[place[0]][0], place[2])] = True
        return out

    def proven_cell(self, f, o, per, held):
        """``(addresses, index)`` (:meth:`promote`'s ``found``) of access ``o`` of function ``f``
        whose instruction's data the proven paths take in cells of ``held`` (:meth:`path_cells`)
        darc-cyty decides one scalar or bytes of one field, though its own interval, its index's
        set or another copy's address reaches past them: the scalar, a copy's own element (a copy
        no path takes the access at has no other), the one element its interval holds, or the
        field by its record's number or a pointer table selector; else None."""
        if self.decided is None or o.name not in ("memref.load", "memref.store"):
            return None
        pcs, store, (lo, hi) = self.copies_of(f.name, o.pc), is_write(o), f.addr_iv(o)
        if not pcs or any(q <= a < q + 3 for q in pcs for a in (lo, hi)):
            return None
        paths = {a for q in pcs for a in self.path_accesses.get((q, store), ()) if lo <= a <= hi}
        at = self.decided.at
        if not paths or not held[list(paths)].all():
            return None
        if not paths <= at.keys():
            if per or not paths.isdisjoint(at) or not self.operands[list(paths)].all():
                return None
            if len(paths) == 1:
                return sorted(paths), None
            if (index := f.byte_index(o)) is None:
                return None
            return self.indexed_cells(f, sorted(paths), paths, index)
        if per:
            if any(x != y for x, y in per):
                return None
            some = min(paths)
            one = [x if x in paths else some for x, _ in per]
            whole = len(set(one)) == 1 or self.decided.field_of(one) is not None
            return (one, None) if paths == set(one) and whole else None
        place, index = at[min(paths)], f.byte_index(o)
        cells = [min(paths)]
        if place is not None:
            cells = [int(b) + place[2] for b in self.decided.structs[place[0]][0]]
        reached = {a for a in cells if lo <= a <= hi}
        if len(reached) == 1:
            return (sorted(reached), None) if paths == reached else None
        if index is None:
            selector = f.field_selector(o, cells) if place and paths <= set(cells) else None
            return (cells, selector) if selector else None
        return self.indexed_cells(f, cells, paths, index)

    def indexed_cells(self, f, cells, paths, index):
        """Elements of a field addressed by a byte index with a proven constant stride."""
        base, w = index
        cells = [a for a in cells if base <= a <= base + 0xFF]
        steps = set(np.diff(cells).tolist())
        if len(steps) != 1 or not paths <= set(cells):
            return None
        index = self.records.index(f, w, cells[0] - base, steps.pop(), True)
        return None if index is None else (cells, index)

    def promote(self):
        """Take darc-cyty's cell decisions (:func:`darc_cyty.cells.cells`, over the promotion
        candidates :meth:`objects`; without run facts its ``classify`` over the lift's own
        address sets) less the cells some lifted access cannot reach as a variable
        (:func:`expressible`), and mark each access of a cell (``f.promoted``): a
        scalar's address, or a field's struct, field and element (a value of the copy index)."""
        why, found, left = np.zeros(0x10000, dtype=np.int8), [], []
        seen = self.live.copy()
        indirect = np.zeros_like(seen)
        if self.decided is None and self.extents is not None and self.extents.objects is not None:
            self.decided = decide_cells(self.extents, self.objects())
        held = self.objects() if self.decided is None else self.decided.mask()
        patched = None if self.decided is None else self.insn & held
        taken = self.path_cells()
        extra = self.operands & ~held
        if self.decided is not None:
            held |= extra
        for f in self.funcs:
            for o, (lo, hi), per in f.accesses():
                if id(o) in f.dropped or o.name == "func.call" and self.mem.is_volatile(lo, hi):
                    continue
                if self.discarded(f, o):
                    continue
                if not per and lo != hi and (a := self.fixed_address(f, o)) is not None:
                    lo = hi = a
                one = [x for x, y in per if x == y] if per else [lo] if lo == hi else []
                if o.name != "func.call" and one and len(one) == len(per or one):
                    if held[one].all():
                        found.append((f, o, one, None))
                        continue
                step = None if per or o.name == "func.call" else self.records.access(f, o)
                if not self.compact and step is None and not per:
                    step = self.field_load(f, o, lo, hi)
                if step is not None and held[step[0]].all():
                    found.append((f, o, step[0], step[1]))
                    continue
                if (sure := self.proven_cell(f, o, per, taken)) is not None:
                    found.append((f, o, *sure))
                    continue
                if step is None:
                    runs, kind = self.touched(f, o, lo, hi, per)
                else:
                    runs, kind = [(a, a) for a in step[0]], INDEXED
                if not is_write(o):
                    masks.mask(runs, True, out=seen)
                mapped = self.mapped(f, o, runs, kind, patched)
                if mapped is not None:
                    indirect[mapped] = True
                    f.aware.add(id(o))
                    continue
                if step is not None:
                    left.append((f, step[1]))
                for x, y in runs:
                    sel = why[x : y + 1]
                    sel[sel == 0] = kind
        decided = self.decided
        if decided is None:
            decided = Cells(*classify(held, [a for _, _, a, _ in found], why))
        elif extra.any():
            groups = [a for _, _, a, _ in found if extra[a].any()]
            groups.extend([a] for a in np.flatnonzero(extra))
            scalars, structs, _ = classify(extra, groups, why)
            decided = replace(
                decided,
                scalars=sorted([*decided.scalars, *scalars]),
                structs=[*decided.structs, *structs],
            )
        if self.decided is not None:
            found = list(self.direct_accesses(decided, found, seen, indirect, patched))
        st = expressible(decided, found, why)
        while gone := self.offset_fields(st, found, left) - set(np.flatnonzero(taken).tolist()):
            why[list(gone)] = INDEXED
            st = expressible(st, found, why)
        self.state = st = read_in_c(st, found, seen)
        if self.decided is not None:
            patched_kept(self.decided, st, self.insn & self.cells)
        for a, place in decided.at.items():
            if place is not None and a not in st.at:
                self.field_reasons[int(a)] = (
                    "unread" if a in st.unread else WHY[why[a]] or "field excluded"
                )
        for a in self.external.keys() - st.at.keys():
            code = why[a] or (decided.why[a] if self.decided is None else self.decided.why[a])
            if code:
                self.external[a] = WHY[code]
            elif a in st.unread:
                self.external[a] = "unread"
        self.var_at = [a for a in sorted(st.at) if indirect[a]]
        made, gone, by = {}, set(st.unread), defaultdict(set)
        for f, o, one, v in found:
            if len(set(one)) == 1 and one[0] in st.at:
                p = st.at[one[0]]
                f.promoted[id(o)] = ("s", one[0]) if p is None else ("v", p[0], p[2], p[1])
                continue
            place = st.field_of(one) if len(set(one)) > 1 else None
            if place is None:
                if gone.issuperset(one):
                    f.dropped.add(id(o))
                continue
            s, d, els = place
            first, gap = int(els[0]), None if v is None else spacing(els, v[3])
            key = (f.name, tuple(els.tolist())) if v is None else (f.name, v, first, gap)
            if key in made:
                e = made[key]
            elif v is not None:
                e = self.records.number(f, v, first, gap)
            elif (els == f.kvals).all():
                e = f.kparam
            else:
                new, offs = {}, tuple(els.tolist())
                pre = f"%q{len(f.defs)}."
                e = f.kop(new, "arith.kfam", [f.kparam], "i8", o.pc, offs=offs, prefix=pre)
                f.prepend(new)
            made[key] = e
            f.promoted[id(o)] = ("v", s, d, e)
            if v is not None and (arg := self.records.argument(f, v)) is not None:
                by[f"V{s}_f{d:02X}"].add((f.name, arg))
        if self.records.numbers:
            self.numbered(by)

    def direct_accesses(self, decided, found, seen, indirect, patched):
        """Route mixed accesses to promoted instruction bytes through their address lookup."""
        for entry in found:
            f, o, one, v = entry
            if len(one) > 1 and self.insn[one].any() and not one_place(decided, one, v):
                targets = set(one)
                hit = self.mapped(f, o, held_runs(sorted(targets)), INDEXED, patched)
                if hit is not None and targets <= decided.at.keys() and targets.issubset(hit):
                    indirect[hit] = True
                    f.aware.add(id(o))
                    if o.name == "memref.load":
                        seen[hit] = True
                    continue
            yield entry

    def offset_fields(self, st, found, left):
        """The addresses of the fields of ``st`` whose records' offset serves more accesses of
        bytes (``left``: ``(func, index)`` each) than it has fields of those ``found``: a
        routine taking them by number would be passed the offset too."""
        fields, offsets = defaultdict(set), Counter(self.records.offset(*x) for x in left)
        for f, _, one, v in found:
            if (at := self.records.offset(f, v)) is not None and st.field_of(one) is not None:
                fields[at].add(tuple(one))
        return {a for at, x in fields.items() if offsets[at] > len(x) for one in x for a in one}

    def numbered(self, by):
        """Take the accesses of records by their numbers alone (:mod:`records`), a chip's
        registers with them, and drop the offsets nothing else needs; ``by``: the arguments
        each field's records go by."""
        for f in self.funcs:
            for o in [o for o in f.walk() if self.is_access(o)]:
                if o.name == "func.call":
                    self.records.register(f, o, self.names)
                elif isinstance(e := f.promoted.get(id(o), (0,))[-1], str):
                    f.at_number(o, e)
            for b in f.blocks:
                b.ops = [o for o in b.ops if o.name != "memref.store" or id(o) not in f.dropped]
        kept = unused.marked(self.funcs)
        self.counts, self.field_names = self.records.info(), self.records.families(by)
        self.drop_unused()
        for f in self.funcs:
            for o, (promoted, dropped, aware) in unused.unmarked(f, kept):
                if promoted is not None:
                    by = isinstance(promoted[-1], str)
                    f.promoted[id(o)] = (*promoted[:-1], f.address(o)) if by else promoted
                f.dropped |= {id(o)} if dropped else set()
                f.aware |= {id(o)} if aware else set()

    def objects(self):
        """The promotion candidates: the code cells and the other variable bytes of the code
        span (:attr:`cells`), and the data bytes outside it (not volatile, the stack page or a
        table) written at a fixed address in certified code or reached at a stride of at least 2
        for each value of its index
        (:meth:`records.Records.access`): records of objects;
        with the proven facts, those an instance's access reaches one per copy
        (:meth:`copy_bytes`)."""
        out, (lo, hi) = self.cells.copy(), self.mem.code_span
        packed = (
            {x for a, b in self.mem.pairs.items() if b == a + 1 for x in (a, b)}
            if self.compact or self.storage_policy != "separate"
            else set()
        )
        writable = (
            {a for (_, store), at in self.proof.accesses.items() if store for a in at}
            if self.proof is not None
            else set()
        )
        port = self.below.port if self.below is not None else None
        shared = selection.shared_storage(self, writable)
        for f in self.funcs:
            for o, (start, end), per in f.accesses():
                if start == end and not lo <= start < hi and start in writable:
                    a = int(start)
                    if 0x100 <= a < 0x200:
                        self.external[a] = "stack"
                    elif self.mem.vol[a]:
                        self.external[a] = "volatile"
                    elif port and a in (port.dir, port.data):
                        self.external[a] = "bank port"
                    elif self.below is not None and self.below.ram[a]:
                        self.external[a] = "banked RAM"
                    elif a in packed:
                        self.external[a] = "contiguous pointer"
                    elif self.mem.constant[a]:
                        self.external[a] = "table"
                    elif a in shared:
                        self.external[a] = "shared storage"
                    elif o.name != "func.call" and id(o) not in f.dropped:
                        self.external[a] = "no independent storage"
                        out[a] = True
                if o.name == "func.call" or id(o) in f.dropped:
                    continue
                if per:
                    addrs = np.array(self.copy_bytes(per), dtype=np.int64)
                else:
                    step = self.records.access(f, o)
                    addrs = np.array(sorted(set(step[0])) if step else [], dtype=np.int64)
                    if len(addrs) < 2 or np.diff(addrs).min() < 2:
                        continue
                addrs = addrs[(addrs < lo) | (addrs >= hi)]
                keep = ~self.mem.vol[addrs] & ~self.mem.constant[addrs]
                keep &= (addrs < 0x100) | (addrs >= 0x200)
                out[addrs[keep]] = True
        return out

    def copy_bytes(self, per):
        """The ascending addresses of an instance's access at one byte per copy (``per`` its
        copies' intervals) where the proven facts (:attr:`proof`) are given and the copies
        reach at least two, else none: each copy's own byte of data, a field over the
        copies."""
        if self.proof is None or any(x != y for x, y in per):
            return []
        addrs = sorted({x for x, _ in per})
        return addrs if len(addrs) > 1 else []

    def array_kind(self, anchor):
        """Prefer the indexed update, including both halves of a word."""
        if anchor not in self.view_plans:
            self.view_plans[anchor] = selection.single(self, anchor)
        plan = self.view_plans[anchor]
        return plan["choices"][plan["rule"]]

    def plan_names(self):
        """Name certified state from the same role evidence used by the inventory."""
        self.scalar_roles = playloop.scalar_roles(self)
        self.field_roles = playloop.field_roles(self)
        self.access_roles = playloop.access_roles(self)
        selection.state(self)
        if self.proof is None:
            return
        self.element_cells = {a: cell for pair, cell in self.elements_do.items() for a in pair}
        self.view_bases()
        self.view_plans = selection.select(self)
        selection.verify(self.view_plans)
        counts = Counter()

        def allocate(kind, suffix):
            stem = f"{kind}_{suffix}"
            counts[stem] += 1
            return f"{stem}{counts[stem]-1}"

        for a in sorted(self.state.scalars):
            if a in self.frame:
                continue
            if a in self.opcodes:
                self.scalar_names[a] = allocate("opcode", "state")
                continue
            role = selection.role(self, a)
            if role:
                self.scalar_names[a] = allocate(role, "state")
        for i, (bases, offsets) in enumerate(self.state.structs):
            for offset in offsets:
                a = (int(bases[0]) + offset) & 65535
                role = selection.role(self, a, field=True)
                key = f"V{i}_f{offset:02X}"
                if role and key not in self.field_names:
                    self.field_names[key] = allocate(role, "field")

    def var_name(self, a):
        """A semantic state name when known, otherwise a relocation-stable identifier."""
        return self.scalar_names.get(a) or self.address_name(a)

    def address_name(self, a):
        """The name of scalar ``a``: by its offset from the code span's origin (or the loaded
        image's, else its address), so relocating the program keeps it."""
        lo, hi = self.mem.code_span
        if lo <= a < hi:
            return f"S_{a - lo:X}"
        if self.mem.loaded[0] <= a < self.mem.loaded[1]:
            return f"S_I{a - self.mem.loaded[0]:X}"
        return f"S_A{a:04X}"

    def var_lvalues(self):
        """``[(offset, lvalue)]`` of the cells :attr:`var_at` holds, by offset from the code
        span's origin as the ``.c`` names it: the span may have grown since they were found."""
        lo, hi = self.mem.code_span
        if not all(lo <= a < hi for a in self.var_at):
            raise ValueError("a promoted cell left the code span")
        return [(a - lo, self.var_ref(a)) for a in self.var_at]

    def field_name(self, s, d):
        """Name of field at offset d in record family s."""
        name = f"V{s}_f{d:02X}"
        return self.field_names.get(name, name)

    def var_ref(self, a):
        """The C lvalue of promoted cell ``a``, or None."""
        if a not in self.state.at:
            return None
        p = self.state.at[a]
        return self.var_name(a) if p is None else f"{self.field_name(p[0], p[2])}[{p[1]}]"

    def enum_of(self, a):
        """``{value: name}`` (:func:`enum_names`) of opcode cell ``a`` when promoted to a
        scalar and the lift bounds its values (:attr:`opcodes`), else None."""
        if a is None or a not in self.opcodes or self.state.at.get(a, 0) is not None:
            return None
        return enum_names(self.var_name(a), self.opcodes[a])

    def state_c(self, plan=None):
        """The ``.c``'s definitions of the promoted state, initialized from the ``.h``: each
        field of a struct is an array over its copies; an opcode cell's states are named."""
        out = []
        for names in filter(None, map(self.enum_of, self.state.scalars)):
            vals = [c_ast.Enumerator(n, cn.const(v)) for v, n in names.items()]
            out.append(
                c_ast.Decl(
                    None,
                    [],
                    None,
                    [],
                    [],
                    c_ast.Enum(None, c_ast.EnumeratorList(vals), None),
                    None,
                    None,
                )
            )
        out += [
            cn.decl(n, "uint8_t", cn.ident(n + "_INIT"))
            for n in map(
                self.var_name, (a for a in self.state.scalars if not plan or a not in self.frame)
            )
        ]
        if plan and plan.backing:
            return [*out, plan.definition()]
        for s, (bases, fields) in enumerate(self.state.structs):
            out += [
                cn.decl(
                    self.field_name(s, d),
                    "uint8_t",
                    cn.inits(f"{self.field_name(s,d)}_INIT"),
                    dim=cn.const(len(bases)),
                )
                for d in fields
            ]
        return out

    def state_h(self, plan, img):
        """The ``.h``'s initial values of the promoted state."""
        out = [
            f"#define {self.var_name(a)}_INIT 0x{img[a]:02X}"
            for a in self.state.scalars
            if a not in self.frame
        ]
        if self.frame:
            out.append("struct cgen_scratch {")
            out.extend(f"uint8_t {self.var_name(a)};" for a in sorted(self.frame))
            out.append("};")
        out.extend(plan.header(img))
        return out

    def certified_reads(self):
        """The runs ``(lo, hi)`` of the bytes the certified runs' loads read: each holds a value
        whether or not a store writes it."""
        if self.proof is None:
            return []
        read = (a for (_, w), at in self.proof.accesses.items() if not w for a in at)
        return held_runs(sorted(set(read)))

    def partition(self):
        """Partition memory by the accesses of every function but those of promoted cells
        (:meth:`promote`): a pointer load of unknown address whose hull the lift bounds reads
        the run :meth:`Memory.pointer_run` gives, unchecked where the hull the lift proves
        lies in it (``f.sure``)."""
        if self.cells is not None:
            self.promote()
        ranges, stores, unknown, joined, ptrs, writes = [], set(), False, [], [], []
        bound, across, (a0, a1) = [], [], self.mem.loaded
        for f in self.funcs:
            f.wide, f.sure = {}, set()
            for o, (lo, hi), per in f.accesses():
                if id(o) in f.dropped or id(o) in f.promoted or self.discarded(f, o):
                    continue
                kind, (lo, hi), runs = self.extent(f, o, (lo, hi), per)
                store, write = o.name == "memref.store", is_write(o)
                seen = None if kind in ("io", "block") else self.proven_set(f, o)
                if seen and write and seen[-1] - seen[0] < regions.BOUNDED:
                    across.append((seen[0], seen[-1]))
                # One array holds a clamped read's extent and overrun entries, as its view does.
                site = None if write else self.site_extent(f, o)
                if site is not None and site[2] > site[1]:
                    joined.append((site[0], site[2] - 1))
                    if self.below is not None and o.name == "memref.load":
                        # It has the RAM below a device, at the bytes no run takes too.
                        self.mem.vol[site[0] : site[2]] = False
                # An address the proven facts give it past its interval is touched and held too.
                if seen and (seen[0] < lo or seen[-1] > hi):
                    ranges.extend(held_runs(seen))
                    joined.extend(held_runs(seen))
                if kind == "pointer":
                    ptrs.append((f, o, self.reach_of(f, o), (lo, hi)))
                    continue
                if kind == "array":
                    bound.append((lo, hi))
                    continue
                if kind == "any":
                    ranges.append((lo, hi))
                    unknown |= write
                    continue
                # Copies near each other touch one span, as one array.
                if near := kind == "copies" and hi - lo < regions.BOUNDED:
                    runs = [(lo, hi)]
                # A run as wide as an access of unknown address touches its bytes.
                step = regions.BOUNDED
                runs = [(x, min(x + step - 1, b)) for a, b in runs for x in range(a, b + 1, step)]
                ranges.extend(runs)
                if write and kind != "set":
                    writes.extend(runs)
                if store and kind in ("span", "copies"):
                    stores.update(x for x, y in runs if x == y)
                # One array holds the copies' bytes, and one span a set's in the loaded program,
                # as the image holds the bytes between.
                if near and len(set(per)) > 1 or kind == "copies" and not near:
                    joined.append((min(x for x, _ in runs), max(y for _, y in runs)))
                elif kind == "set" and a0 <= runs[0][0] and runs[-1][1] < a1:
                    joined.append((runs[0][0], runs[-1][1]))
        wide, program = [], masks.mask([self.mem.loaded, *self.mem.written])
        for f, o, hull, r in ptrs:
            sure = self.reach_of(f, o, "proven")
            run = None if hull is None else self.mem.pointer_run(hull)
            if sure is not None and self.mem.pointer_run(sure, True) is not None:
                run = sure[:2]
                f.sure.add(id(o))
            seen = self.proven_set(f, o)
            if seen:
                # One the facts give addresses reads their hull unchecked where the program
                # holds every byte of it, else those addresses.
                if run is None or not program[seen[0] : seen[-1] + 1].all():
                    joined.extend(held_runs(seen))
                    ranges.extend(held_runs(seen))
                    continue
                run = seen[0], seen[-1]
                f.sure.add(id(o))
            if run is None:
                ranges.append(r)
                continue
            f.wide[id(o)] = run
            wide.append(run)
        self.mem.partition(
            ranges,
            sorted(stores),
            unknown,
            joined + wide,
            wide + bound,
            writes + bound + self.certified_reads(),
            self.state.mask(),
            sorted({r for f in self.funcs for r in self.blocks(f)}),
            sorted({h for f in self.funcs for h in self.block_hulls(f)}),
            across,
        )

        self._share_held()

    def _share_held(self):
        """Resolve an unchanged, indirectly read scalar through its existing span."""
        candidates = set(self.var_at).intersection(self.state.scalars)
        for f in self.funcs:
            candidates.difference_update(p[1] for p in f.promoted.values() if p[0] == "s")
        if not candidates or (written := self.stored()) is None:
            return
        shared = {
            a
            for a in candidates
            if not written[a] and not self.live[a] and self.mem.holding(a, a) is not None
        }
        if shared:
            self.var_at = [a for a in self.var_at if a not in shared]
            self.state = replace(
                self.state,
                scalars=[a for a in self.state.scalars if a not in shared],
                unread=sorted(shared.union(self.state.unread)),
            )

    def block_hulls(self, f):
        """The hulls ``(lo, hi)`` (``hi`` exclusive) of the data blocks the loads of function
        ``f`` lie in that are arrays (:meth:`arrayed`): each held as one array
        (:meth:`regions.Memory.partition`)."""
        out = set()
        for o, _, _ in f.accesses():
            runs = self.block(f, o) if o.name == "memref.load" else None
            if runs and self.arrayed(runs):
                out.add((runs[0][0], runs[-1][1]))
        return out

    def arrayed(self, runs):
        """Whether an access of the data block runs ``runs`` indexes the array holding them: of
        several runs, or of one with the proven facts (each state's run packs it)."""
        return len(runs) > 1 or self.proof is not None

    def block_objects(self, b):
        """``(extents, at)`` of block array ``b`` with the proven facts: one object per stream
        (:meth:`Func.stream`), in the order of the functions and their accesses, so the code
        alone decides them; its extent the hull of its sites' proven addresses in the block
        (its first byte twice where they have none), and per site ``(function, op id)`` its
        object."""
        if b not in self.block_objs:
            lo, hi = self.mem.blocks[b]
            extents, at, streams = [], {}, {}
            sites = [
                (f, o)
                for f in (self.funcs if self.proof is not None else ())
                for o, _, _ in f.accesses()
                if (runs := self.block(f, o))
                and self.arrayed(runs)
                and self.mem.block_of(runs[0][0], runs[-1][1] - 1) == b
            ]
            moved = relocated.plan(self, (lo, hi), sites)
            for f, o in sites:
                if is_write(o) and id(o) not in moved:
                    continue
                key = (f.name, id(o))
                self.object_pcs[key] = self.copies_of(f.name, o.pc)
                stream = moved[id(o)][0] if id(o) in moved else f.stream(o) or key
                at[key] = j = streams.setdefault(stream, len(extents))
                if id(o) in moved:
                    self.bindings[b, j], self.displacements[id(o)] = moved[id(o)]
                if not is_write(o):
                    self.readers[b, j].append((f, o))
                if j == len(extents):
                    extents.append(None)
                got = [a for a in self.proven_set(f, o) or () if lo <= a < hi]
                if got:
                    had = extents[j] or (got[0], got[-1] + 1)
                    extents[j] = min(had[0], got[0]), max(had[1], got[-1] + 1)
            extents = [e or (lo, lo) for e in extents]
            self.block_objs[b] = (extents, at)
        return self.block_objs[b]

    def pointers_at(self, b, j):
        """The addresses the pointers to object ``j`` of block ``b`` are loaded from, an indexed
        load's its base and a field's its first element's; None among them for any other source."""
        out = set()
        for f, o in self.readers[b, j]:
            own, loads = f.origins(o)
            out |= {None} if own or not loads else set()
            for d in loads:
                kind, *at = f.promoted.get(id(d), ("",))
                c, rest = f.split(f.address(d))
                if kind == "v":
                    out.add((int(self.state.structs[at[0]][0][0]) + at[1]) & 0xFFFF)
                else:
                    out.add(at[0] if kind else c if rest is None else indexed_base(f, d))
        return out

    def object_of(self, b, f, o):
        """The object of block array ``b`` load ``o`` of function ``f`` reads directly, else
        None."""
        return self.block_objects(b)[1].get((f.name, id(o)))

    def object_sites(self, b, j):
        """The instruction PCs (every copy's) of the sites reading object ``j`` of block ``b``."""
        _, at = self.block_objects(b)
        return {q for key, k in at.items() if k == j for q in self.object_pcs[key]}

    def searched(self):
        """The block arrays an access finds bytes of by address (``Bb_IX``): read through
        their reader, or written."""
        return self.uses.readers | self.uses.written

    def one_run_blocks(self):
        """The block arrays the ``.c`` uses that no load's data block of several runs lies in:
        arrays only by the proven facts."""
        several = set()
        for f in self.funcs:
            for o, _, _ in f.accesses():
                runs = self.block(f, o) if o.name == "memref.load" else None
                if runs and len(runs) > 1:
                    several.add(self.mem.block_of(runs[0][0], runs[-1][1] - 1))
        return self.mem.blocks_used - several

    def blocks(self, f):
        """The runs of the data blocks the accesses of function ``f`` lie in."""
        return {tuple(r) for o, _, _ in f.accesses() for r in self.block(f, o) or ()}

    def holder(self, runs, store, several=None):
        """What holds every byte of ``runs`` (``[(lo, hi)]``) for a load or a ``store``:
        ``("region", k)``, ``("held", j)`` or, of several, ``(several, regions, spans)``; None
        where some byte is in none, or several do and ``several`` is None."""
        lo, hi = min(a for a, _ in runs), max(b for _, b in runs)
        if (k := self.mem.region(lo, hi)) is not None:
            return ("region", k)
        if not store and (j := self.mem.held_span(lo, hi)) is not None:
            return ("held", j)
        found = self.owners([(a, b + 1) for a, b in runs], not store)
        if found is None or len(found[0]) + len(found[1]) > 1:
            return found and several and (several, *found)
        return ("region", found[0][0]) if found[0] else ("held", found[1][0])

    def owners(self, runs, held, whole=True):
        """``(regions, held spans)`` the address ``runs`` (``[(lo, hi)]``, ``hi`` exclusive)
        lie in (spans only when ``held``: a load; with ``whole``, the one span holding them
        all where there is one), or None when some address is in none."""
        if not runs:
            return None
        mem = self.mem
        idx = np.concatenate([np.arange(lo, hi) for lo, hi in runs]) & 0xFFFF
        reg = mem.owner[idx]
        if not ((reg >= 0) | held & mem.constant[idx]).all():
            return None
        if whole and (j := mem.holding(idx.min(), idx.max())) is not None:
            return (), (j,)
        span = np.where(held & mem.constant[idx], mem.spans_at(idx), -1)
        if ((reg < 0) & (span < 0)).any():
            return None
        return tuple(int(k) for k in np.unique(reg[reg >= 0])), tuple(
            int(j) for j in np.unique(span[(reg < 0) & (span >= 0)])
        )

    def block_fn(self, kind, regs, spans):
        """The name of the ``kind`` (``rd``, ``wr``) function of the data block over the
        regions ``regs`` and held spans ``spans`` (an address in one of them): its element
        there, chosen by the address."""
        key = (kind, tuple(regs), tuple(spans))
        if key not in self.block_fns:
            self.block_fns[key] = f"{kind}B{sum(k[0] == kind for k in self.block_fns)}"
        return self.block_fns[key]

    def block_c(self):  # pylint: disable=too-many-locals
        """The definitions of the data blocks' readers and writers (:meth:`block_fn`)."""
        out, noinline = [], ("noinline",)
        for (kind, regs, spans), name in sorted(self.block_fns.items(), key=lambda kv: kv[1]):
            names = [f"R{k}" for k in regs] + [f"C{j}" for j in spans]
            self.choices(regs, spans, cn.ident("a"))
            ptr = "const uint8_t *const" if kind == "rd" else "uint8_t *const"
            out += [
                cn.decl(
                    f"{name}_org",
                    "const uint16_t",
                    cn.inits(*(x + "_ORG" for x in names)),
                    ("static",),
                    dim=True,
                ),
                cn.decl(
                    f"{name}_len",
                    "const uint16_t",
                    cn.inits(*(x + "_LEN" for x in names)),
                    ("static",),
                    dim=True,
                ),
                cn.decl(f"{name}_at", ptr, cn.inits(*names), ("static",), dim=True),
            ]
            off = cn.cast(
                "uint16_t", cn.binop("-", cn.ident("a"), cn.index(f"{name}_org", cn.ident("i")))
            )
            more = cn.binop(
                "&&",
                cn.binop("<", cn.ident("i"), cn.const(len(names) - 1)),
                cn.binop(">=", off, cn.index(f"{name}_len", cn.ident("i"))),
            )
            find = [
                cn.decl("i", "uint16_t", cn.const(0)),
                c_ast.While(more, cs.braced([c_ast.UnaryOp("++", cn.ident("i"))])),
            ]
            el = cn.index(cn.index(f"{name}_at", cn.ident("i")), off)
            if kind == "rd":
                head = cn.function(name, "uint8_t", [("a", "uint16_t")], ("static",), noinline)
                out.append(cn.define(head, [*find, cn.ret(el)]))
            else:
                head = cn.function(
                    name, "void", [("a", "uint16_t"), ("v", "uint8_t")], ("static",), noinline
                )
                out.append(cn.define(head, [*find, cn.assign(el, cn.ident("v"))]))
        for b in sorted(self.uses.readers):
            head = cn.function(
                f"B{b}r", "uint8_t", [("p", "uint16_t"), ("y", "uint8_t")], ("static",), noinline
            )
            at = cn.binop("+", cn.ident("p"), cn.ident("y"))
            out.append(cn.define(head, [cn.ret(element(f"B{b}", at))]))
        return out

    def choices(self, regs, spans, addr, indexed=None, tests=None):
        """``[(test, element)]`` of address ``addr`` (an expression) in each of the regions
        ``regs`` and held ``spans`` its address set lies in: the last needs no test. With
        ``indexed`` (``(base, index)``, the address a 16-bit base plus an 8-bit index) the
        element is the base's place indexed, as the 6502's ``(zp),Y`` is; ``tests`` replace
        the address's tests."""
        names = [f"R{k}" for k in regs] + [f"C{j}" for j in spans]
        self.whole_views.update(names)
        out = []
        for n in names:
            org = cn.ident(n + "_ORG")
            off = cn.cast("uint16_t", cn.binop("-", addr, org))
            if indexed:
                el = cn.call("CGEN_IX", cn.ident(n), cn.binop("-", indexed[0], org), indexed[1])
            else:
                el = cn.index(n, off)
            out.append((cn.binop("<", off, cn.ident(n + "_LEN")), el))
        return out if tests is None else [(t, e) for t, (_, e) in zip(tests, out)]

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
            masks.mask([(0x100, 0x200), *self.mem.written], out=may)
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

    def symbol(self, j):
        """The ``.h`` name of symbol ``j`` (:attr:`symbols`): ``G_`` and the offset of its
        instruction as :meth:`var_name` gives it, numbered from its second."""
        pc, v = self.symbols[j]
        n = sum(q == pc for q, _ in self.symbols[:j])
        name = "G_" + self.address_name(pc)[2:] + (f"_{n}" if n else "")
        self.konsts[name] = v
        return name

    def konst(self, addr):
        """The ``.h`` name of the constant byte at ``addr``, relative to the origin it is
        placed by (so the ``.c`` holds neither its value nor its address), a byte of the image
        relative to it, a fixed machine address's ``MEM_K`` and the address; of a byte init
        leaves constant (:attr:`folded`) ``K_`` and the offset its variable would be named by
        (:meth:`var_name`)."""
        name, v, _ = self.konst_of(addr)
        self.konsts[name] = v
        return name

    def konst_of(self, addr, k="K"):
        """``(name, value, origin)`` :meth:`konst` gives the constant byte at ``addr``, its name
        marked ``k``; ``origin`` the symbol it is relative to, else None."""
        if self.folded[0][addr]:
            return f"{k}_" + self.address_name(addr)[2:], int(self.folded[1][addr]), None
        sym, off = self.mem.base(addr)
        if sym is None and self.mem.moves(addr):
            sym, off = "IMG_ORG", addr - self.mem.loaded[0]
        name = f"MEM_{k}{addr:04X}" if sym is None else f"{sym[:-4]}_{k}{off:X}"
        return name, int(self.mem.image[addr]), sym

    def konst_word(self, addr):
        """The ``.h`` name of the constant little-endian word whose bytes :meth:`konst` names at
        ``addr`` and ``addr + 1`` by one origin, marked ``W``; None where they have none."""
        if addr >= 0xFFFF:
            return None
        lo, hi = self.konst_of(addr, "W"), self.konst_of(addr + 1, "W")
        if self.folded[0][addr] != self.folded[0][addr + 1] or lo[2] != hi[2]:
            return None
        if lo[2] is not None and self.mem.base(addr)[0] != self.mem.base(addr + 1)[0]:
            return None
        self.konsts[lo[0]] = lo[1] | hi[1] << 8
        return lo[0]

    def base_object(self, k, base, pcs=(), iv=None):
        """``(name, origin, length)`` of the data object at 16-bit address ``base`` in
        region ``k`` (or held span ``j``, ``k`` ``("held", j)``; ``table<n>``, numbered by
        first use; ``pcs`` the sites reading it) where the base lies in it and moves with it
        and the entries store to no byte the access (``iv``) reaches."""
        org, n = span_of(self.mem, k)
        if not 0 <= base - org < n:
            return None
        if self.mem.moves(org, True) != self.mem.moves(base):
            return None
        if self.read_only is None:
            may = self.stored()
            self.read_only = np.zeros(0x10000, dtype=bool) if may is None else ~may
        lo, hi = iv or (org, org + n - 1)
        if not self.read_only[max(lo, org) : min(hi, org + n - 1) + 1].all():
            return None
        if base not in self.dobjs:
            self.dobjs[base] = (f"table{len(self.dobjs) - len(self.arrays)}", k, set())
        if self.dobjs[base][0] in self.arrays:
            return None
        k = self.dobjs[base][1]
        org, n = span_of(self.mem, k)
        self.dobjs[base][2].update(pcs)
        return self.dobjs[base][0], base, org + n - base

    def placed(self, addr, org):
        """Whether the distance of ``addr`` from a span's origin ``org`` below it is the
        layout's: a byte from one to the other is no instruction's, so where the program's
        data lies decides it."""
        return not self.insn[org : addr + 1].all()

    def offset(self, span, pc, addr, org):
        """The offset of ``addr`` in held span ``span`` (origin ``org``) as the access of the
        instruction at ``pc`` names it: by a ``.h`` name where the layout places it
        (:meth:`placed`), as where a state's tables lie is its data; else as a literal."""
        at = self.mem.base(pc)[1] if pc is not None else None
        if at is None or not self.placed(addr, org):
            return lit(addr - org, 16)
        if (span, addr) not in self.offsets:
            stem = f"{span}_AT{at:X}"
            n = sum(v.split("_")[:2] == stem.split("_") for v in self.offsets.values())
            self.offsets[span, addr] = stem + (f"_{n}" if n else "")
            self.konsts[self.offsets[span, addr]] = addr - org
        return named(self.offsets[span, addr], addr - org, addr - org, True)

    def table(self, width, vals):
        """The name of the constant table of ``vals`` (``width`` bits), named on first use."""
        key = (width, tuple(x if width == "ptr" else int(x) for x in vals))
        if key not in self.tables:
            self.tables[key] = f"K{len(self.tables)}"
        return self.tables[key]

    def pointers(self, place, addrs):
        """The name of the constant table of pointers to ``addrs`` in the region or held span
        ``place``, named on first use."""
        kind, j = place
        if kind == "held":
            name, org = f"C{j}", self.mem.held[j][0]
        else:
            name, org = f"R{j}", self.mem.regions[j][0]
        offs = [int(a) - org for a in addrs]
        self.whole_views.add(name)
        return self.table("ptr", [(name, d) for d in offs])

    def outputs(self, f):
        """C fields associated with the surviving register file positions."""
        registers = {
            0: "acc",
            1: "x",
            2: "y",
            3: "sp",
            8: "carry",
            9: "zero",
            13: "overflow",
            14: "negative",
        }
        return tuple(
            (registers.get(self.regfile[r], f"part{j}"), CTYPE[WIDTH[t]])
            for j, (r, t) in enumerate(zip(f.gives, f.results(), strict=True))
        )

    def ret_type(self, f):
        """SSA results mapped to void, a scalar, or a value record."""
        types = f.results()
        if len(types) < 2:
            return CTYPE[WIDTH[types[0]]] if types else "void"
        return self.result_types.setdefault(
            self.outputs(f), f"struct cgen_result{len(self.result_types)}"
        )

    def result_decls(self):
        """The value records visible in every translation unit."""
        for fields, tag in self.result_types.items():
            members = " ".join(f"{t} {name};" for name, t in fields)
            yield f"{tag} {{ {members} }};"

    def name_of(self, target, caller):
        """The name of C function ``target``, named on its first call."""
        if target.name is None:
            target.name = f"f{len(self.order) - len(self.entries) + 1}"
            self.order.append(target)
        self.edges.setdefault(id(caller), [])
        if target not in self.edges[id(caller)]:
            self.edges[id(caller)].append(target)
        return target.name

    def structure(self):
        """Structure each function whole; ``shared``: the instructions two or more functions
        hold."""
        held = Counter(pc for f in self.funcs for pc in {o.pc for b in f.blocks for o in b.ops})
        self.shared = {pc for pc, n in held.items() if pc and n > 1}
        for f in self.funcs:
            flags.bits(f)
            f.kpointers()
            f.mark_addresses()
            self.mains[f.name] = CFunc(f, f.graph(self.ids))
            self.mains[f.name].structure()

    def file_scope(self):
        """``{name: declarator}`` of the file-scope objects and runtime functions the
        functions may mention (``reduce_function``'s ``outer``): the promoted state and the
        host's I/O and ``trap``."""
        runtime = [cn.function(*proto) for proto in RUNTIME_PROTOS]
        return declarators(c_ast.FileAST([*self.state_c(), *runtime]))

    def functions(self):
        """The C text of every function: struct types and the prototypes recursion needs,
        then the definitions, callees first."""
        self.entries[:] = [self.mains[f.name] for f in self.funcs if not f.private]
        for c in self.entries:
            c.name = c.f.name
        self.order = list(self.entries)
        self.outer = self.file_scope()
        if not self.compact:
            self.rows, self.strides = table_rows.find(self)
            self.pointed = table_rows.pointed(self)
        defs, k = {}, 0
        while k < len(self.order):
            c = self.order[k]
            defs[id(c)] = c.definition()
            k += 1
        post, state, protos = [], {}, []

        def visit(c):
            state[id(c)] = 1
            for t in self.edges.get(id(c), []):
                if id(t) not in state:
                    visit(t)
                elif state[id(t)] == 1 and t not in protos:
                    protos.append(t)
            state[id(c)] = 2
            post.append(c)

        for c in self.entries:
            if id(c) not in state:
                visit(c)
        for c in self.mains.values():
            c.body, c.covers, c.g = None, {}, None
        for f in self.funcs:
            f.conds.close()
        out = []
        for (w, vals), n in self.tables.items():
            if w == "ptr":
                items = [
                    cn.binop("+", cn.ident(a), lit(d, 16).node) if d else cn.ident(a)
                    for a, d in vals
                ]
                out.append(
                    cn.decl(n, "uint8_t *const", c_ast.InitList(items), ("static",), dim=True)
                )
            else:
                items = c_ast.InitList([lit(x, w).node for x in vals])
                out.append(cn.decl(n, f"const {CTYPE[w]}", items, ("static",), dim=True))
        heads = [copy.deepcopy(c.head_decl) for c in protos]
        kept, names = fold([(c.name, defs[id(c)]) for c in post])
        cn.rename(heads, names)
        heads = [h for i, h in enumerate(heads) if cn.key(h) not in map(cn.key, heads[:i])]
        nodes = unique_helpers([x for xs in kept for x in xs])
        self.made["functions"], self.made["folded"] = len(kept), len(post) - len(kept)
        self.made["gotos"] = sum(isinstance(n, c_ast.Goto) for x in nodes for n in cn.walk(x))
        self.pieces = {x for c in post for x in c.prov.get("pieces", ())}
        self.provenance(post, names)
        counted = {
            (row["function"], row["parameter"]): row
            for c in post
            if c.name in names and c.f.private
            for row in records.rows(names[c.name], c.f.takes, c.params, self.counts)
        }
        self.prov["indices"] = [counted[k] for k in sorted(counted)]
        self.signed_words = signed_words(nodes)
        self.words = words = {} if self.compact else self.word_arrays(nodes)
        self.prov["field_reasons"] = self.field_reasons
        self.prov["signed_words"] = self.signed_words
        self.prov["shared_views"] = [
            {"base": a, "anchor": b, "name": self.dobjs[b][0]}
            for a, b in sorted(self.shared_views.items())
        ]
        nodes = out + heads + nodes
        views = {name: k for name, k, _ in self.dobjs.values()}
        self.uses = uses.of([*nodes, *self.block_c()], views)
        nodes = lookaside.access(nodes, words) if words else nodes
        volatile = {
            f"R{k}" for k, (a, n) in enumerate(self.mem.regions) if self.mem.vol[a : a + n].any()
        }
        origins = {name: a for a, (name, _, _) in self.dobjs.items()}
        nodes = lookaside.adjacent(nodes, volatile)
        nodes, self.row_names, self.row_widths = table_rows.access(
            nodes, self.strides, origins, self.holding
        )
        updates.settle(nodes, volatile, self.state_c())
        nodes = lookaside.addressed(nodes)
        self.uses.symbols |= uses.of(nodes, views).symbols
        self.mem.blocks_used = self.uses.blocks
        return nodes

    def holding(self, base, arrays):
        """The region or held span holding ``base`` whose array also holds each of ``arrays``
        (``{name: address}``), itself or in the block both lie in, else None: an address less
        ``base`` is then an offset in that array, in every state's layout that keeps the bytes
        between (:func:`state_packs` does a row's)."""
        views = {name: k for name, k, _ in self.dobjs.values()}
        places, found = set(), None
        for name in arrays:
            org, n = span_of(self.mem, views[name])
            b = self.mem.block_of(org, org + n - 1)
            places.add(("block", b) if b in self.uses.blocks else views[name])
            found = views[name] if org <= base < org + n else found
        moved = {self.mem.moves(a) for a in (base, *arrays.values())}
        return found if len(places) == len(moved) == 1 else None

    def word_arrays(self, nodes):
        """The arrays ``nodes`` join as words (:func:`lookaside.pairs`) as ``{low: high}``, each
        renamed there and wherever its name is kept for its word."""
        views = {name for name, _, _ in self.dobjs.values()}
        fields = {
            f"V{s}_f{d:02X}": (self.field_name(s, d), (int(bases[0]) + d) & 65535)
            for s, (bases, ds) in enumerate(self.state.structs)
            for d in ds
        }
        arrays = views | {name for name, _ in fields.values()}
        words = lookaside.pairs(nodes, arrays)
        kinds = {name: self.array_kind(a) for name, a in fields.values()}
        to = lookaside.names(words, kinds, arrays)
        if not to:
            return {}
        cn.rename(nodes, to | {f"{x}_ORG": f"{y}_ORG" for x, y in to.items()})
        self.field_names |= {x: to[name] for x, (name, _) in fields.items() if name in to}
        self.signed_words = [{h: to.get(x, x) for h, x in p.items()} for p in self.signed_words]
        self.dobjs = {a: (to.get(x, x), k, pcs) for a, (x, k, pcs) in self.dobjs.items()}
        for kept in (self.arrays, self.mirrored, self.whole_views):
            moved = {to.get(x, x) for x in kept}
            kept.clear()
            kept.update(moved)
        for kept in (self.view_pcs, self.view_ends, self.view_operands):
            moved = {to.get(x, x): v for x, v in kept.items()}
            kept.clear()
            kept.update(moved)
        self.mirror_made = {pc: (m, to.get(x, x)) for pc, (m, x) in self.mirror_made.items()}
        return {to[l]: to[h] for l, h in words.items()}

    def var_spans(self):
        """The held spans whose bounds-checked readers find promoted cells' variables, and
        whether any access does (:meth:`CFunc.mapped`)."""
        if not self.var_at:
            return set(), False
        found = [
            decision.target
            for c in self.mains.values()
            for o, decision in c.accesses.items()
            if c.mapped(o) and decision.target[0] != "patch"
        ]
        return {how[2] for how in found if how[0] == "checked"}, bool(found)

    def provenance(self, cfuncs, names):
        """:attr:`prov`: where each printed construct comes from in the machine code, the C
        functions by their final names, each with the sites calling it (one kept for several
        identical ones lists theirs as copies)."""
        funcs, sites = {}, {}
        prov = {"gotos": [], "reduced": [], "loops": [], "conditions": [], "switches": []}
        for c in cfuncs:
            for b in c.owned_blocks():
                for o in b.ops:
                    callee = o.prop("callee")[1:] if o.name == "func.call" else None
                    site = site_pc(o)
                    if site and callee in self.lifted:
                        sites.setdefault(callee, []).append([site, self.lifted[callee][0]])
            for site, callee in c.prov.get("calls", ()):
                if [site, self.lifted[callee][0]] not in sites.setdefault(callee, []):
                    sites[callee].append([site, self.lifted[callee][0]])
        for c in cfuncs:
            name = names.get(c.name, c.name)
            pc, copies = self.lifted[c.f.name]
            calls = sites.get(c.f.name, [])
            each = self.copy_pcs.get(c.f.name, {})
            pcs = {
                q
                for b in c.owned_blocks()
                for o in b.ops
                if o.pc is not None
                for q in each.get(o.pc, [o.pc])
                if q is not None
            }
            if name in funcs:
                funcs[name]["copies"] += [pc, *copies]
                funcs[name]["calls"] += calls
                funcs[name]["pcs"] = sorted(set(funcs[name]["pcs"]) | pcs)
                funcs[name]["pieces"] = sorted(
                    set(funcs[name]["pieces"]) | set(c.prov.get("pieces", ()))
                )
                continue
            funcs[name] = {
                "entry": pc,
                "index": bool(copies),
                "calls": calls,
                "copies": list(copies),
                "pcs": sorted(pcs),
                "pieces": list(c.prov.get("pieces", ())),
            }
            for k, v in prov.items():
                v += _copies(c.prov[k], self.copy_pcs.get(c.f.name, {}))
        self.prov = {"functions": funcs, **prov}
