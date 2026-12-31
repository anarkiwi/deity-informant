"""Project execution certificates and 6502 data flow into immutable layout evidence."""

from __future__ import annotations

import collections
from types import SimpleNamespace

import deity_informant_ir as ir
import deity_informant_memory as layout_engine
import numpy as np
from deity_informant_6502.call_layout import BYTE_MAX, STACK
from deity_informant_6502.isa import REGISTER_NAMES, addressing, pointer_pair
from deity_informant_analysis import ranges
from deity_informant_analysis.flow import memory, program, semantics
from deity_informant_analysis.flow.graph import branch_target, copies, inductions
from deity_informant_evidence import banked
from deity_informant_evidence.facts import footprint
from deity_informant_memory.extents import (
    NONE,
    Declaration,
    Flow,
    Layout,
    Overrun,
    Span,
    Table,
    declaration,
)

__all__ = [
    "NONE",
    "Declaration",
    "Flow",
    "Layout",
    "Overrun",
    "Program",
    "Span",
    "Table",
    "code_ranges",
    "declaration",
    "declared",
    "executed_image",
    "layout",
    "normalize",
    "observed",
]

#: Locations that hold no data value.
NONVALUE = frozenset(REGISTER_NAMES.values()) - {"A", "X", "Y"} | {"PC"}
DERIVED = semantics.DERIVED


def executed_image(facts, images):
    """The first of the start ``images`` with each instruction that image does not hold as run,
    its byte none the ``fetches`` of ``facts`` have there, as the first image that does holds
    it."""
    mem = np.stack([np.frombuffer(bytes(m), np.uint8) for m in images])
    out = mem[0].copy()
    for pc in sorted(facts.executed & (facts.fetches or {}).keys()):
        held = np.isin(mem[:, pc], list(facts.fetches[pc]))
        if held.any() and not held[0]:
            of = mem[held.argmax()]
            at = np.arange(pc, pc + semantics.role(int(of[pc])).len) & 0xFFFF
            out[at] = of[at]
    return out.tobytes()


class Program(program.Program):
    """The certified runs of ``facts`` as ``flow.program.Program`` (their
    forms, graph and reaching definitions), its stored and code bytes footprint,
    with the song data and ``names`` naming device registers, resolved once into ``names``
    ``{address: register name}`` over the volatile ranges so the program pickles."""

    def __init__(self, facts, images, entries, volatile=(), names=None):
        # pylint: disable=too-many-arguments,too-many-positional-arguments
        mem = executed_image(facts, images)
        loaded, stored, code = footprint(facts, mem)
        flow = facts
        if facts.slots is None:
            # An empty slot map selects per-instruction access fallback.
            flow = SimpleNamespace(
                executed=facts.executed,
                edges=facts.edges,
                accesses=facts.accesses,
                fetches=facts.fetches,
                slots={},
            )
        super().__init__(flow, [mem, *images[1:]], entries, volatile, stored, code)
        self.memories[0] = bytes(images[0])
        self.f = facts
        self.bases = facts.bases or {}
        self.names = {}
        for lo, hi in self.volatile if names is not None else ():
            for a in range(lo, hi):
                got = getattr(names(a), "name", None)
                if got is not None:
                    self.names[a] = got
        self.song = loaded & ~stored & ~code

    def tag(self, addrs):
        """The device register named at every one of ``addrs``, None where they name not one."""
        if not addrs or not all(self.device(a) for a in addrs):
            return None
        got = {self.names.get(a) for a in addrs}
        return got.pop() if len(got) == 1 and None not in got else None


def _classes(P, graph):  # pylint: disable=too-many-branches
    """Fill ``graph`` with the value flow of the certified runs ``P`` and type its nodes by
    the sinks they reach: device registers, address bytes, indexes, opcodes, branch offsets.
    """
    tagged = collections.defaultdict(dict)

    def tag(nodes, t, pc):
        for n in nodes:
            tagged[n].setdefault(t, pc)

    for pc, forms in P.insn.items():
        for v in forms:
            mn = v["mn"]
            form = addressing(v["op"])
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
                for register in (form.pointer_index, form.index):
                    if register is not None and (r := REGISTER_NAMES[register]) in ins:
                        tag(P.reach(pc, r), "index", pc)
                if form.indirect or form.jump_pointer:
                    for k, loc in enumerate(ptr[:2]):
                        tag(P.sources(pc, loc), "alo" if k == 0 else "ahi", pc)
                for off, loc in v["operands"].items():
                    if loc in ins:
                        tag(P.reach(pc, loc), "alo" if off == 1 else "ahi", pc)
            if semantics.role(v["op"]).ctrl[0] in ("jmp", "jmpind", "jsr"):
                for off, loc in v["operands"].items():
                    tag(P.reach(pc, loc), "alo" if off == 1 else "ahi", pc)
        for i, store, at in P.accesses(pc):
            if store and P.loc(pc, i, at) == ("s", pc, i):
                for a in at:
                    if (None, a) in P.ids:
                        graph.edge(("s", pc, i), P.ids[(None, a)])
        if pc in P.stored:
            tag(P.reach(pc, pc), "opcode", pc)
        if addressing(forms[0]["op"]).relative and pc + 1 in P.stored:
            tag(P.reach(pc, pc + 1), "branch", pc)
    return tagged


def code_ranges(P):
    """Per indexed instruction of ``P`` (a :class:`Program`) the code's index range over its
    certified graph, the bytes of its instructions no store writes its only memory."""
    if P.f.slots is None:
        return {}
    mem = P.mem
    consts = {a: mem[a] for a in P.code if a not in P.stored}
    return ranges.index_ranges(ranges.Code(P.graph.called(), memory.CodeOnly(consts, P.volatile)))


def _pointers(P):
    """The pointer bytes the ``JMP (ind)`` the runs execute read, which are no data access of
    the facts, at each operand the runs fetch."""
    out = set()
    for pc, forms in P.insn.items():
        if (
            op := next((v["op"] for v in forms if addressing(v["op"]).jump_pointer), None)
        ) is not None:
            lows, highs = (
                (P.f.fetches or {}).get(a, {P.mem[a]}) for a in ((pc + 1) & 65535, (pc + 2) & 65535)
            )
            out |= {x for h in highs for lo in lows for x in pointer_pair(op, lo, h)}
    return out


def space(machine, bank, addr, store=False):
    """Backing store of a CPU bus operand, including RAM under ROM."""
    if addr < 2:
        return "port"
    if banked.window(machine.io, bank, addr):
        return "io"
    if not store and banked.window(machine.roms, bank, addr):
        return "rom"
    return "ram"


def _mapped(facts, machine):
    for (pc, store, bank, slot, addr), pairs in sorted((facts.bank_bases or {}).items()):
        region = space(machine, bank, addr, store)
        for base, index in sorted(pairs):
            yield layout_engine.Mapped(bank, pc, store, slot, base, region, addr, index)


def _accesses(P, pc, forms, node):
    layouts = [addressing(v["op"]).slots for v in forms]
    for i, store, at in P.accesses(pc):
        loc = P.loc(pc, i, at)
        if store:
            nodes = (node(P.ids.get((pc, loc), loc)),)
        else:
            nodes = tuple(
                node(P.ids[pc, o])
                for v in forms
                if v["mn"] not in DERIVED
                for o, ins in v["defs"].items()
                if loc in ins and o not in NONVALUE and (pc, o) in P.ids
            )
        pointer = (
            not store
            and pc in P.slots
            and all(
                0 <= i < len(slots) and slots[i] in ("pointer-low", "pointer-high")
                for slots in layouts
            )
        )
        yield layout_engine.Access(i, store, tuple(sorted(at)), nodes, not pointer)


def _transfer(P, pc, op):
    lo, hi = (pc + 1) & 65535, (pc + 2) & 65535
    if addressing(op).relative and lo in P.stored:
        return layout_engine.Transfer(
            (lo,), tuple(branch_target(pc, i) for i in range(BYTE_MAX + 1))
        )
    if semantics.role(op).ctrl[0] in ("jmp", "jsr") and (lo in P.stored or hi in P.stored):
        return layout_engine.Transfer((lo, hi))
    return None


def _instruction(P, pc, forms, node):
    op = forms[0]["op"]
    form = addressing(op)
    reg = semantics.role(op).stored
    sources = {P.defs[d][0] for d in P.sources(pc, reg)} if reg else set()
    modulus = form.modulus if form.index is not None and not form.indirect else None
    defs = tuple(sorted(P.index_defs(pc))) if modulus else ()
    cyclic = any(q in P.insn and d in P.reach(q, r) for d in defs for q, r in [P.defs[d]])
    return layout_engine.Instruction(
        site=ir.Site(ir.Address("bus", pc), "flat", 0),
        length=max(v["len"] for v in forms),
        accesses=tuple(_accesses(P, pc, forms, node)),
        modulus=modulus,
        indirect=form.indirect,
        definitions=defs,
        cyclic=cyclic,
        sources=tuple(sorted(q for q in sources if isinstance(q, int))),
        immediate=(pc + 1) & 65535 if form.immediate else None,
        transfer=_transfer(P, pc, op),
    )


def _span(lo, hi):
    return ir.Span(ir.Address("bus", lo), hi - lo)


def normalize(P, code=None, machine=None):
    """Resolve one program's access slots, value graph and index evidence."""
    graph = Flow()
    tagged = _classes(P, graph)
    ids = {}

    def node(n):
        return ids.setdefault(n, len(ids))

    instructions = tuple(_instruction(P, pc, forms, node) for pc, forms in sorted(P.insn.items()))
    bases = tuple(
        layout_engine.Base(pc, store, slot, tuple(sorted(pairs)), node(("s", pc, slot)))
        for (pc, store, slot), pairs in sorted(P.bases.items())
        if pairs
    )
    groups = copies(P.graph, P.mem, [(pc, False) for pc in sorted(P.insn)])
    places = tuple(tuple(pc for pc, _ in g) for k, g in groups.items() if k == g[0])
    code = code_ranges(P) if code is None else code
    mapped = machine is not None and P.f.banks is not None
    return layout_engine.MemoryInput(
        size=65536,
        index_count=BYTE_MAX + 1,
        instructions=instructions,
        bases=bases,
        accesses=tuple(
            (pc, store, tuple(sorted(at))) for (pc, store), at in sorted(P.f.accesses.items())
        ),
        stored=tuple(sorted(P.stored)),
        code=tuple(sorted(P.code)),
        fixed=tuple(sorted(P.fixed)),
        data=tuple(np.flatnonzero(P.song).tolist()),
        pointers=tuple(sorted(_pointers(P))),
        volatile=tuple(_span(lo, hi) for lo, hi in P.volatile),
        reserved=((_span(STACK.start, STACK.stop), f"${STACK.start:04x} is the stack page"),),
        links=tuple(
            sorted(
                (node(src), node(dst))
                for src in sorted(graph.succ, key=repr)
                for dst in sorted(graph.succ[src], key=repr)
            )
        ),
        tags=tuple(
            sorted(
                (node(n), tag, pc)
                for n in sorted(tagged, key=repr)
                for tag, pc in tagged[n].items()
            )
        ),
        copies=places,
        loops=tuple(sorted(inductions(P))) if bases else (),
        indices=tuple(
            (pc, layout_engine.Range(tuple(r.values), tuple(r.why)))
            for pc, r in sorted(code.items())
        ),
        mapped=tuple(_mapped(P.f, machine)) if mapped else (),
        mapped_fetches=(tuple(sorted({a for a, _ in P.f.bank_fetches})) if mapped else ()),
        images=tuple(P.memories) if any(i.transfer for i in instructions) else (),
    )


def layout(facts, images, entries, volatile, names, code=None, *, machine=None):
    """Infer a layout and expose machine context for diagnostic callers."""
    P = Program(facts, images, entries, volatile, names)
    result = layout_engine.layout(normalize(P, code, machine))
    result.context = P
    return result


def declared(facts, images, entries, volatile, names, code, tables):
    """Check a layout against the external table declaration."""
    P = Program(facts, images, entries, volatile, names)
    result = layout_engine.declared(normalize(P, code), tables)
    result.context = P
    return result


def observed(facts, image, volatile=()):
    """Report adjacent observed data only, without inferring bounds."""
    loaded, stored, code = footprint(facts, image)
    return layout_engine.observed(
        facts.accesses,
        np.flatnonzero(code).tolist(),
        np.flatnonzero(loaded | stored).tolist(),
        ((STACK.start, STACK.stop), *volatile),
    )
