"""The rows of interleaved tables: several bytes read at one byte offset, or from one pointer.

A table of ``k``-byte rows is read at ``table + field + offset``, every offset a multiple of
``k``. The code alone decides that (:class:`Bytes`), a byte of the program's data being any;
constants less than ``k`` apart are then fields of one row. The bytes read at several constants
from one pointer are the fields of the row it points at, whatever its length. An accessor
(:func:`access`) takes the offset or pointer the code computes, not the row's number, so it is
the address the code takes.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np
from pycparser import c_ast
from wayward_eagle.c import query as cq
from wayward_eagle.c.ints import literal

from . import cnodes as cn
from .lookaside import ROW

#: The names of arrays nothing says more of than that they are arrays.
PLAIN = re.compile(r"(?:table|array)\d+(?:_lo|_hi)?")
ANY = np.ones(0x100, dtype=bool)


class Term(NamedTuple):
    """A byte ``value`` of function ``func`` made of the one byte ``leaf``, no arithmetic's:
    ``table`` its value for each of the leaf's, None where it has none for some. Without a leaf,
    ``table`` masks its values."""

    func: object
    value: str
    leaf: str | None
    table: np.ndarray | None

    @property
    def key(self):
        """The leaf, in the module."""
        return self.func.name, self.leaf


class Bytes:
    """The values bytes take in module ``mod``, whatever its data holds: masks of 256."""

    def __init__(self, mod):
        self.mod, self.known, self.terms = mod, {}, {}
        self.stores = [
            (f, o.args[o.name == "func.call"], *f.addr_iv(o))
            for f in mod.funcs
            for o in f.walk()
            if o.name == "memref.store" or o.name == "func.call" and o.prop("callee") == "@io_write"
        ]

    def of(self, f, v):
        """The values of byte ``v`` of function ``f``: the least fixpoint of what it is computed
        from."""
        term = self._term(f, v)
        self._settle(term)
        return self._image(term)

    def _settle(self, term):
        """Find the values of the leaf of ``term`` and of all it is computed from, each again
        where one it is made of has more."""
        readers, todo = defaultdict(dict), [term]
        while todo:
            t = todo.pop()
            if t.leaf is None or t.key in self.known:
                continue
            have = self.known[t.key] = np.zeros(0x100, dtype=bool)
            for source in self._sources(t.func, t.leaf):
                if source.leaf is None:
                    have |= source.table
                else:
                    readers[source.key].setdefault(source.value, set()).add(t.key)
                    todo.append(source)
        pending = dict.fromkeys(readers)
        while pending:
            key, _ = pending.popitem()
            for value, targets in readers[key].items():
                image = self._image(self.terms[key[0], value])
                for target in targets:
                    have = self.known[target]
                    if (image & ~have).any():
                        have |= image
                        if target in readers:
                            pending[target] = None

    def _image(self, term):
        """The values of ``term`` over those known of its leaf."""
        f, v, u, table = term
        if u is None:
            return table
        at = np.flatnonzero(self.known[term.key])
        got = f.values(v, {u: at}) if table is None else table[at]
        return ANY if got is None else _mask(got)

    def _term(self, f, v):
        """The :class:`Term` of byte ``v`` of function ``f``."""
        if (f.name, v) not in self.terms:
            leaves, u, table = f.free_values(v, set()), None, ANY
            if not leaves:
                table = ANY if (got := f.values(v, {})) is None else _mask(got)
            elif len(leaves) == 1 and all(f.types.get(x) == "i8" for x in leaves):
                (u,) = leaves
                got = f.values(v, {u: np.arange(0x100)})
                table = None if got is None else np.broadcast_to(got, 0x100)
            self.terms[f.name, v] = Term(f, v, u, table)
        return self.terms[f.name, v]

    def _sources(self, f, u):
        """The :class:`Term` of each thing that gives byte ``u``, what no arithmetic makes, its
        value."""
        d, whole = f.defs.get(u), Term(f, u, None, ANY)
        if d is None:
            got = self.mod.records.sources(f, u)
            return [self._term(g, o.args[i]) for g, o, i, _ in got] or [whole]
        first = self._first(*f.addr_iv(d)) if d.name == "memref.load" else None
        if first is None:
            return [whole]
        lo, hi = f.addr_iv(d)
        by = [self._term(g, x) for g, x, a, b in self.stores if a <= hi and lo <= b]
        return [Term(f, u, None, first), *by] if by else [whole]

    def _first(self, lo, hi):
        """The values the bytes from ``lo`` to ``hi`` start with, or None where one is unknown."""
        mod, at = self.mod, slice(lo, hi + 1)
        given = np.zeros(0x10000, dtype=bool)
        given[slice(*mod.mem.loaded)] = True
        given |= mod.init_stored
        if mod.mem.vol[at].any() or not given[at].all():
            return None
        out = np.zeros(0x100, dtype=bool)
        out[mod.starts[:, at]] = True
        return out


def _mask(values):
    """The mask of the bytes ``values``."""
    out = np.zeros(0x100, dtype=bool)
    out[np.asarray(values) & 0xFF] = True
    return out


def find(mod):
    """``({id(access): (base, field)}, {base: stride})`` of the accesses of module ``mod`` to
    the fields of rows, at ``base`` plus the field and a byte offset. Bytes the program all
    writes are its state, no table's."""
    values, reads, written = Bytes(mod), defaultdict(lambda: defaultdict(list)), set()
    for f in mod.funcs:
        for o in f.walk():
            if o.name not in ("memref.load", "memref.store") or not (cw := f.byte_index(o)):
                continue
            written |= {cw[0]} if o.name == "memref.store" else set()
            at = np.flatnonzero(values.of(f, cw[1]))
            k = int(np.gcd.reduce(np.diff(at))) if len(at) > 1 else 0
            if k > 1 and not at[0] % k:
                reads[k][cw[0]].append(id(o))
    out, strides = {}, {}
    for k, by in sorted(reads.items()):
        todo = sorted(by)
        while todo:
            row = [c for c in todo if c < todo[0] + k]
            todo = todo[len(row) :]
            if len(row) < 2 or written.issuperset(row):
                continue
            if all(mod.locate(c) is None for c in row):
                strides[row[0]] = k
                out |= {x: (row[0], c - row[0]) for c in row for x in by[c]}
    return out, strides


def pointed(mod):
    """``{id(load): field}`` of the loads of module ``mod`` at several constants, each a byte,
    from one pointer. One also read at a byte the code computes is a program's, a position in it
    kept beside, and points at no row."""
    out = {}
    for f in mod.funcs:
        by, programs = defaultdict(lambda: defaultdict(list)), set()
        for o in f.walk():
            if o.name == "memref.load":
                if (at := f.base_index(o)) and f.const_of(at[1]) is None:
                    programs.add(at[0])
                k, rest = f.split(f.address(o))
                if k <= 0xFF and rest is not None and f.pointed(rest):
                    by[rest][k].append(id(o))
        for p, fields in by.items():
            if len(fields) > 1 and p not in programs:
                out |= {x: k for k, xs in fields.items() for x in xs}
    return out


def member(k):
    """The name of the byte ``k`` into a row."""
    return f"f{k:02X}"


def _less(x, k):
    """What expression ``x`` is ``k`` more than, or None where it does not say."""
    if not k:
        return x
    if isinstance(x, c_ast.BinaryOp) and x.op == "+":
        for a, b in ((x.left, x.right), (x.right, x.left)):
            if isinstance(a, c_ast.Constant) and literal(a, 16)[0] == k:
                return b
    return None


def _row(x):
    """The ``(base, field)`` of the row element ``x`` of a named array is of, or None."""
    if not isinstance(x, c_ast.ArrayRef) or not isinstance(x.name, c_ast.ID):
        return None
    return x.name.coord.row if isinstance(x.name.coord, cn.Prov) else None


@dataclass(frozen=True)
class Row:
    """The rows of ``stride`` bytes at ``base`` that ``arrays`` (``{name: address}``) are the
    fields of, all laid out in the one array region ``place`` is of."""

    base: int
    stride: int
    place: object
    arrays: dict

    def nearest(self):
        """``(array, offset)``: the last array at or before the base, else the first, and how
        far past its start the base lies."""
        at = [a for a in self.arrays.values() if a <= self.base]
        name = min(self.arrays, key=lambda n: abs(self.arrays[n] - (max(at, default=self.base))))
        return name, self.base - self.arrays[name]


def access(nodes, strides, origins, holding):
    """``(nodes, rows, widths)``: ``nodes`` with each element that is a field of a row read and
    written by the row's accessor, ``rows`` (``{name: Row}``) those at a byte offset
    and ``widths`` (``{object: bytes}``) those at a pointer into an object. ``origins`` is
    ``{array: address}``; rows with an array whose name says what it holds keep their arrays,
    as do those ``holding(base, arrays)`` finds no one place for."""
    fields = defaultdict(dict)
    for x in (x for n in nodes for x in cn.walk(n)):
        if (row := _row(x)) and row[0] is not None:
            fields[row[0]][x.name.name] = origins[x.name.name]
    places = {
        base: holding(base, arrays) if all(map(PLAIN.fullmatch, arrays)) else None
        for base, arrays in fields.items()
    }
    rows, widths = {}, {}

    def whole(x):
        if (row := _row(x)) is None or places.get(row[0], row) is None:
            return None
        base, k = row
        if base is None:
            at = _less(x.subscript.expr.left, k)
        else:
            at = _less(x.subscript, base + k - origins[x.name.name])
        if at is None:
            return None
        if base is None:
            widths[x.name.name] = max(widths.get(x.name.name, 0), k + 1)
            call = [ROW, x.name]
        else:
            call = [rows.setdefault(base, f"row{len(rows)}")]
        out = cn.call(*call, cq.replaced(at, whole))
        cn.prov(out).halves = (x.name,)
        return c_ast.StructRef(out, "->", cn.ident(member(k)))

    nodes = [cq.replaced(n, whole) for n in nodes]
    found = {name: Row(b, strides[b], places[b], fields[b]) for b, name in rows.items()}
    return nodes, found, widths


def struct(name, n):
    """The ``.h``'s row ``name`` of ``n`` bytes."""
    return f"struct {name} {{ uint8_t {', '.join(map(member, range(n)))}; }};"
