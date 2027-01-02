"""Entry-local bytes passed through the SSA register file, including across calls."""

from __future__ import annotations

from collections import Counter, defaultdict, deque

import networkx as nx
import numpy as np
from deity_informant_analysis.flow.graph import Graph
from deity_informant_analysis.lattice import MustSet
from deity_informant_analysis.solve import solve

from . import emit
from .access import AccessFacts
from .program import code_facts
from .regions import code_bytes, pointer_pairs


def scratch_bytes(p, funcs, access=None):
    """The scratch bytes of the lifted ``funcs`` that live in no memory, with ``p``'s run
    facts: the bytes the facts hold scratch (every run stores them before it loads them, so
    no value lives across entries), whatever their address, that some load of ``funcs``
    takes at a fixed address, with no exposed read at an entry. A helper may
    consume or return such a byte in the SSA register file. For a dynamic access
    use the addresses certified for its instruction and copies, except the
    fixed pointer bytes of a zero-page indirect access. Keep both halves of
    each pointer in the same storage class."""
    if p.proof is None:
        return frozenset()
    access = access or AccessFacts(p.image, getattr(p, "opcodes", None))
    paths = code_facts(p)
    keep = set(paths.scratch)
    for lo, hi in getattr(p, "live", ()):
        keep.difference_update(range(lo, hi))
    if not keep:
        return frozenset()
    keep &= stored_on_entry(funcs, {pc for pc, _ in p.entries})
    keep -= set(np.flatnonzero(code_bytes(p.image, p.starts)))
    stored = {a for (_, store), at in paths.accesses.items() if store for a in at}
    for fn in funcs:
        rows = {q: row for row in fn.get("copy_pcs", ()) for q in row if q}
        for op in emit.ops(fn):
            if op[0] not in ("LOAD", "STORE") or op[2][0][0] == "c":
                continue
            if len(op) < 5:
                return frozenset()
            pcs = rows.get(op[4], (op[4],))
            if fn.get("copies") and op[4] not in rows:
                keep -= paths.addresses([op[4]])
            else:
                keep -= access.dynamic(paths, pcs, stored)
    pairs = access.pairs if access.pairs is not None else pointer_pairs(p.image, p.starts)
    return frozenset(_whole_words(keep, pairs))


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


def stored_on_entry(funcs, entries):
    """Bytes every entry stores before reading, including paths through helpers.

    A summary records reads exposed to the caller and stores guaranteed on
    every returning path. Initially no return is known. Discovering more
    paths can only expose more reads or weaken the must-store set.
    """
    users = [set() for _ in funcs]
    loaded = set()
    for i, fn in enumerate(funcs):
        loaded.update(_load_bytes(emit.ops(fn)))
        for op in emit.ops(fn):
            if op[0] == "CALL":
                users[op[3]].add(i)
    graphs = [Graph.of_ir(fn) for fn in funcs]
    summary = dict.fromkeys(range(len(funcs)), (frozenset(), None))
    work = deque(reversed(range(len(funcs))))
    pending = set(work)
    remaining = [len(loaded) + 1] * len(funcs)
    while work:
        i = work.popleft()
        pending.remove(i)
        new = _first_accesses(funcs[i], summary, graphs[i])
        if new != summary[i]:
            if summary[i][1] is None and new[1] is not None:
                remaining[i] += len(new[1])
            remaining[i] -= 1
            if remaining[i] < 0:
                raise RuntimeError(f"scratch summary did not settle at {funcs[i]['pc']:#06x}")
            summary[i] = new
            for caller in sorted(users[i] - pending):
                work.append(caller)
                pending.add(caller)
    for i, fn in enumerate(funcs):
        if fn["pc"] in entries or fn.get("entry"):
            loaded.difference_update(summary[i][0])
    return loaded


def _bytes(op):
    """The bytes ``LOAD`` or ``STORE`` ``op`` at a constant address takes: one where it is a
    throw-away read, which has no value."""
    val = op[2][1] if op[0] == "STORE" else op[1]
    return {(op[2][0][1] + i) & 0xFFFF for i in range(1 if val is None else val[2])}


def _walk(fn, b, must, summary):
    """``(edges, exposed, returned)`` of block ``b`` of lifted function ``fn`` entered with the
    bytes ``must`` stored: ``[(successor, stored)]``, the bytes it loads before storing, and
    the stored bytes at a return (None: none)."""
    must, exposed, ret, edges = set(must), set(), None, []
    for op in fn["blocks"][b]["ops"]:
        name = op[0]
        if name in ("LOAD", "STORE") and op[2][0][0] == "c":
            at = _bytes(op)
            if name == "LOAD":
                exposed |= at - must
            else:
                must |= at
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


def _first_accesses(fn, summary, graph):
    """``(exposed, stored)`` of lifted function ``fn``: the bytes some path loads at a
    constant address before storing there, and those every path to a return stores (None:
    no path returns), with ``summary`` the callees' (indexed as ``funcs``)."""

    def transfer(b, must):
        return _walk(fn, b, must, summary)[0]

    def edge(_, to, q, must, __):
        return must if q == to else None

    IN = solve(graph, MustSet, transfer, {0: frozenset()}, refine=edge).IN
    exposed, ret = set(), None
    for b, must in IN.items():
        _, more, got = _walk(fn, b, must, summary)
        exposed |= more
        if got is not None:
            ret = set(got) if ret is None else ret & got
    return exposed, ret


def _load_bytes(ops):
    """The bytes the loads at constant addresses among
    ``ops`` take."""
    out = set()
    for op in ops:
        if op[0] == "LOAD" and op[2][0][0] == "c":
            out |= _bytes(op)
    return out


def cyclic_scratch(funcs, candidates, pairs):
    """Scratch reaching readers through a cycle of calls from a distinct writer.

    A recursive component can carry a value through each of its edges. Keep
    storage at the entry if the cycle has more internal transfers than direct
    accesses to the byte. Pointer pairs retain their common SSA representation.
    """
    if not candidates:
        return set()
    candidates = candidates.difference(pairs, pairs.values())
    calls = nx.DiGraph()
    accesses = Counter()
    loads, stores = defaultdict(set), defaultdict(set)
    for i, fn in enumerate(funcs):
        for op in emit.ops(fn):
            if op[0] == "CALL":
                calls.add_edge(i, op[3])
            elif op[0] in ("LOAD", "STORE") and op[2][0][0] == "c":
                for a in candidates.intersection(_bytes(op)):
                    accesses[a] += 1
                    (loads if op[0] == "LOAD" else stores)[a].add(i)
    shared = set()
    for group in nx.strongly_connected_components(calls):
        if len(group) == 1:
            continue
        transfers = calls.subgraph(group).number_of_edges()
        written = [a for a, owners in stores.items() if owners & group and transfers > accesses[a]]
        if written:
            reached = nx.descendants(calls, next(iter(group))) | group
            for a in written:
                readers = loads[a] & reached
                if readers - stores[a]:
                    shared.add(a)
    return shared
