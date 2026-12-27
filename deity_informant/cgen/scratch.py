"""The bytes of a lift that live in no memory: values no function passes on through them."""

from __future__ import annotations

import numpy as np
from cloudchaymber.flow.graph import Graph
from cloudchaymber.flow.lattice import MustSet
from cloudchaymber.flow.solve import solve
from cloudchaymber.isa import OPCODES

from . import emit
from .program import code_facts
from .regions import code_bytes, pointer_pairs


def scratch_bytes(p, funcs):
    """The scratch bytes of the lifted ``funcs`` that live in no memory, with ``p``'s run
    facts: the bytes the facts hold scratch (every run stores them before it loads them, so
    no value lives across entries), whatever their address, that some load of ``funcs``
    takes and none takes across a call (:func:`stored_locally`: no value lives across one,
    so the byte is a local of each function and never an argument or a result), outside the
    code, every access of the lifted ``funcs`` that the facts have reach them taking them at a
    constant address. An access at another address reaches the
    bytes its instruction's facts give (every copy's), but for the pointer of a ``(zp),Y`` its
    constant operand names. The two cells of a word (:func:`regions.pointer_pairs`) share one
    storage: where either stays memory both do. Every other byte is state and stays memory."""
    if p.proof is None:
        return frozenset()
    paths = code_facts(p)
    keep = set(paths.scratch) & stored_locally(funcs)
    keep -= set(np.flatnonzero(code_bytes(p.image, p.starts)))
    stored = {a for (_, store), at in paths.accesses.items() if store for a in at}
    for fn in funcs:
        rows = {q: row for row in fn.get("copy_pcs", ()) for q in row if q}
        for op in emit.ops(fn):
            if op[0] not in ("LOAD", "STORE") or op[2][0][0] == "c":
                continue
            if len(op) < 5:
                return frozenset()
            for q in rows.get(op[4], (op[4],)):
                if q is not None:
                    keep -= paths.addresses([q]) - _pointer(p.image, q, fn, stored, paths)
    return frozenset(_whole_words(keep, pointer_pairs(p.image, p.starts)))


def _whole_words(keep, pairs):
    """``keep`` without each byte of a pair (``{lo: hi}``: cells an instruction uses as one
    word) whose other byte it lacks: the two cells of a word share one storage."""
    keep, grown = set(keep), True
    while grown:
        grown = False
        for lo, hi in pairs.items():
            if (lo in keep) != (hi in keep):
                keep -= {lo, hi}
                grown = True
    return keep


def stored_locally(funcs):
    """The bytes some load of lifted ``funcs`` takes at a constant address that every path
    through each function stores at a constant address before it loads one there since its
    entry or its last call of a function (callees followed) touching the byte: no value of
    such a byte enters a function or comes back from a call."""
    touched = [_touched(fn) for fn in funcs]
    grown = True
    while grown:
        grown = False
        for i, fn in enumerate(funcs):
            for op in emit.ops(fn):
                if op[0] == "CALL" and not touched[op[3]] <= touched[i]:
                    touched[i] |= touched[op[3]]
                    grown = True
    summary = {i: (set(), frozenset()) for i in range(len(funcs))}
    cut = dict(enumerate(touched))
    exposed, loaded = set(), set()
    for i, fn in enumerate(funcs):
        exposed |= _first_accesses(fn, summary, cut=cut)[0]
        loaded |= _load_bytes(emit.ops(fn))
    return loaded - exposed


def _touched(fn):
    """The bytes lifted function ``fn`` loads or stores at a constant address."""
    return _load_bytes(emit.ops(fn), ("LOAD", "STORE"))


def _bytes(op):
    """The bytes ``LOAD`` or ``STORE`` ``op`` at a constant address takes: one where it is a
    throw-away read, which has no value."""
    val = op[2][1] if op[0] == "STORE" else op[1]
    return {(op[2][0][1] + i) & 0xFFFF for i in range(1 if val is None else val[2])}


def _walk(fn, b, must, summary, cut=None):
    """``(edges, exposed, returned)`` of block ``b`` of lifted function ``fn`` entered with the
    bytes ``must`` stored: ``[(successor, stored)]``, the bytes it loads before storing, and
    the stored bytes at a return (None: none). With ``cut`` (per function index, the bytes it
    and its callees touch) a call forgets the stores of the bytes its callee touches, and its
    callee's loads are the callee's own."""
    must, exposed, ret, edges = set(must), set(), None, []
    for op in fn["blocks"][b]["ops"]:
        name = op[0]
        if name in ("LOAD", "STORE") and op[2][0][0] == "c":
            at = _bytes(op)
            if name == "LOAD":
                exposed |= at - must
            else:
                must |= at
        elif name == "CALL" and cut is not None:
            must -= cut.get(op[3], set())
        elif name == "CALL":
            callee, stored = summary.get(op[3], (set(), None))
            exposed |= callee - must
            if stored is None:
                return edges, exposed, ret
            must |= stored
        elif name in ("BRANCH", "CBRANCH"):
            edges.append((op[3], frozenset(must)))
            if name == "BRANCH":
                return edges, exposed, ret
        elif name == "BRANCHIND":
            edges += [(blk, frozenset(must)) for _, blk in fn["tables"][op[3]]]
            return edges, exposed, ret
        elif name == "RETURN":
            return edges, exposed, frozenset(must)
        elif name == "CALLOTHER" and op[3] != "codechk":
            return edges, exposed, ret
    edges.append((b + 1, frozenset(must)))
    return edges, exposed, ret


def _first_accesses(fn, summary, graph=None, cut=None):
    """``(exposed, stored)`` of lifted function ``fn``: the bytes some path loads at a
    constant address before storing there, and those every path to a return stores (None:
    no path returns), with ``summary`` the callees' (indexed as ``funcs``), or with ``cut``
    each call forgetting what its callee touches (:func:`_walk`)."""
    graph = Graph.of_ir(fn) if graph is None else graph

    def transfer(b, must):
        return _walk(fn, b, must, summary, cut)[0]

    def edge(_, to, q, must, __):
        return must if q == to else None

    IN = solve(graph, MustSet, transfer, {0: frozenset()}, refine=edge).IN
    exposed, ret = set(), None
    for b, must in IN.items():
        _, more, got = _walk(fn, b, must, summary, cut)
        exposed |= more
        if got is not None:
            ret = set(got) if ret is None else ret & got
    return exposed, ret


def _load_bytes(ops, kinds=("LOAD",)):
    """The bytes the accesses of ``kinds`` (``LOAD``, ``STORE``) at constant addresses among
    ``ops`` take."""
    out = set()
    for op in ops:
        if op[0] in kinds and op[2][0][0] == "c":
            out |= _bytes(op)
    return out


def _pointer(image, pc, fn, stored, paths):  # pylint: disable=too-many-arguments
    """The zero-page pointer bytes the ``(zp),Y`` at ``pc`` of a function no copies fold
    reads at its operand, which no store of ``stored`` patches, and nowhere as its data (the
    accesses of ``paths`` after the pointer's two); none for any other instruction or where
    ``paths`` does not tell its accesses apart."""
    if fn.get("copies") or OPCODES[image[pc]][1] != "indy" or (pc + 1) & 0xFFFF in stored:
        return set()
    slots = paths.slots or {}
    if (pc, False, 1) not in slots:
        return set()
    zp = image[(pc + 1) & 0xFFFF]
    data = slots.get((pc, False, 2), frozenset()) | paths.accesses.get((pc, True), frozenset())
    return {zp, (zp + 1) & 0xFF} - data
