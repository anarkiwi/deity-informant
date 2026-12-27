"""The words the finished C keeps as bytes, read and written by one accessor.

An array read at one index as the low byte of a word and another as its high byte are the
halves ``<w>_lo`` and ``<w>_hi`` of word array ``w``: ``word(w, i)`` reads an entry and
``word_set(w, i, x)`` writes one; ``word_at(a, i)`` reads elements ``i`` and ``i + 1`` of one
array, low byte first. ``data_at(o, a)`` is the byte of array ``o`` at the program's address
``a``, and ``row_at(o, a)`` the row there (:mod:`rows`). The bytes stay where the header puts
each array.
"""

from __future__ import annotations

from collections import Counter
from itertools import count

from pycparser import c_ast
from wayward_eagle.c import query as cq
from wayward_eagle.c.ints import literal

from . import cnodes as cn

READ, WRITE, NEXT, DATA, ROW = "word", "word_set", "word_at", "data_at", "row_at"
HALVES = ("_lo", "_hi")
MACROS = {
    READ: "#define word(w, i) ((uint16_t)((uint16_t)w##_hi[i] << 8 | w##_lo[i]))",
    WRITE: "#define word_set(w, i, x) \\\n"
    "  do { uint16_t w##_x = (x); w##_lo[i] = (uint8_t)w##_x; \\\n"
    "    w##_hi[i] = (uint8_t)(w##_x >> 8); } while (0)",
    # With 16-bit pointers one load, which the compiler adds to as a word.
    NEXT: """#if UINTPTR_MAX == 0xFFFF
typedef uint16_t __attribute__((may_alias, aligned(1))) cgen_word;
#define word_at(a, i) (*(const cgen_word *)((a) + (i)))
#else
#define word_at(a, i) ((uint16_t)((a)[i] | (a)[(i) + 1] << 8))
#endif""",
    DATA: "#define data_at(o, a) (o[(uint16_t)((a) - o##_ORG)])",
    ROW: "#define row_at(o, a) \\\n"
    "  ((const struct o##_row *)((uintptr_t)(o) - o##_ORG + (uint16_t)(a)))",
}


def spelled(name, low, high, index, value=None):
    """What accessor ``name`` of the word in arrays ``low`` and ``high`` stands for, in bytes."""
    if name == READ:
        return f"(((uint16_t){high}[{index}] << 8) | {low}[{index}])"
    if name == NEXT:
        return f"(((uint16_t){high}[({index}) + 1] << 8) | {low}[{index}])"
    if name == DATA:
        return f"{low}[(uint16_t)(({index}) - {low}_ORG)]"
    return f"{low}[{index}] = {value}; {high}[{index}] = {value} >> 8"


def element(x):
    """``(array, index)`` of the element ``x`` of a named array, its index calling nothing."""
    if not isinstance(x, c_ast.ArrayRef) or not isinstance(x.name, c_ast.ID):
        return None
    calls = any(isinstance(y, (c_ast.FuncCall, c_ast.Assignment)) for y in cq.walk(x.subscript))
    return None if calls else (x.name.name, x.subscript)


def shifted(x, op):
    """What ``x`` shifts by 8 with ``op``, through a cast, or None."""
    x = x.expr if isinstance(x, c_ast.Cast) else x
    if isinstance(x, c_ast.BinaryOp) and x.op == op and cn.key(x.right) == cn.key(cn.const(8)):
        return x.left
    return None


def _offset(x):
    """``(key, k)`` of index ``x`` as an expression plus the constant ``k``."""
    if isinstance(x, c_ast.Constant) and (got := literal(x, 16)) is not None:
        return None, got[0]
    if isinstance(x, c_ast.BinaryOp) and x.op in ("+", "-"):
        (a, m), (b, n) = _offset(x.left), _offset(x.right)
        if b is None or a is None and x.op == "+":
            return (b if a is None else a), m + (n if x.op == "+" else -n)
    return cn.key(x), 0


def _follows(low, high):
    """Whether element ``high`` (:func:`element`) is the one after ``low`` of its array."""
    (a, m), (b, n) = _offset(low[1]), _offset(high[1])
    return low[0] == high[0] and a == b and n == m + 1


def _at_one(low, high):
    """Whether elements ``low`` and ``high`` are those of two arrays at one index."""
    return low[0] != high[0] and cn.key(low[1]) == cn.key(high[1])


def joined(x, how=_at_one):
    """The elements ``(low, high)`` expression ``x`` joins as a word, placed as ``how`` tells
    (:func:`_at_one`, :func:`_follows`), or None."""
    if not isinstance(x, c_ast.BinaryOp) or x.op != "|":
        return None
    for up, low in ((x.left, x.right), (x.right, x.left)):
        high = shifted(up, "<<")
        high = high.expr if isinstance(high, c_ast.Cast) else high
        low = low.expr if isinstance(low, c_ast.Cast) else low
        a, b = element(low), element(high)
        if a and b and how(a, b):
            return low, high
    return None


def pairs(nodes, arrays):
    """``{low: high}`` of the ``arrays`` that ``nodes`` join as words, each always with the
    other."""
    found = Counter()
    for x in (y for n in nodes for y in cn.walk(n)):
        if got := joined(x):
            found[tuple(e.name.name for e in got)] += 1
    used = Counter(a for pair in found for a in pair)
    return {l: h for l, h in found if used[l] == used[h] == 1 and {l, h} <= arrays}


def names(words, fields=(), arrays=()):
    """``{array: name}`` of the arrays of ``words`` (:func:`pairs`), numbered by stem in
    order of their low bytes' first use, none as another of ``arrays``; ``fields``:
    ``{name: kind}`` of the state's fields."""
    out, taken = {}, set(arrays).difference(words, words.values())
    for low, high in words.items():
        kinds = [dict(fields).get(x, x.rstrip("0123456789")) for x in (low, high)]
        whole = [k[:-3] for k, h in zip(kinds, HALVES) if k.endswith(h)]
        stem = (whole or [k for k in kinds if k != "array"] or kinds)[0]
        word = next(w for w in (f"{stem}{n}" for n in count()) if w not in taken)
        taken.add(word)
        out |= {a: word + h for a, h in zip((low, high), HALVES)}
    return out


def call(name, low, high, *args):
    """The accessor ``name`` of the word whose halves are ``low`` and ``high``."""
    word = low.name.name.removesuffix(HALVES[0])
    out = cn.call(name, cn.ident(word), low.subscript, *args)
    cn.prov(out).halves = (low.name, high.name)
    return out


def adjacent(nodes, apart=()):
    """``nodes`` with each word joined of two neighbours in an array, none of ``apart``, read
    by its accessor."""

    def whole(x):
        got = joined(x, _follows)
        if got is None or got[0].name.name in apart:
            return None
        low, high = got
        out = cn.call(NEXT, low.name, cq.replaced(low.subscript, whole))
        cn.prov(out).halves = (low.name, high.name)
        return out

    return [cq.replaced(n, whole) for n in nodes]


def addressed(nodes):
    """``nodes`` with each element an address less its array's origin gives read by it."""

    def whole(x):
        if not isinstance(x, c_ast.ArrayRef) or not isinstance(x.name, c_ast.ID):
            return None
        at = x.subscript.expr if cn.cast_type(x.subscript) == "uint16_t" else None
        if not isinstance(at, c_ast.BinaryOp) or at.op != "-":
            return None
        if cn.key(at.right) != cn.key(cn.ident(f"{x.name.name}_ORG")):
            return None
        out = cn.call(DATA, x.name, cq.replaced(at.left, whole))
        cn.prov(out).halves = (x.name,)
        return out

    return [cq.replaced(n, whole) for n in nodes]


def access(nodes, words):
    """Read and write each word of ``words`` (``{low: high}``, named) in ``nodes`` by its
    accessor, in place."""

    def whole(x):
        got = joined(x)
        if got and words.get(got[0].name.name) == got[1].name.name:
            return call(READ, *got)
        return None

    for fn in (n for n in nodes if isinstance(n, c_ast.FuncDef)):
        blocks = [b for b in cn.walk(fn.body) if isinstance(b, (c_ast.Compound, c_ast.Case))]
        unread = set()
        for b in blocks + [b for b in cn.walk(fn.body) if isinstance(b, c_ast.Default)]:
            key = "block_items" if isinstance(b, c_ast.Compound) else "stmts"
            setattr(b, key, _written(getattr(b, key) or [], words, unread))
        reads = Counter(x.name for x in cn.walk(fn.body) if isinstance(x, c_ast.ID))
        for b in (b for b in cn.walk(fn.body) if isinstance(b, c_ast.Compound)):
            b.block_items = [
                s
                for s in b.block_items or ()
                if not (isinstance(s, c_ast.Decl) and s.name in unread and not reads[s.name])
            ]
    return [cq.replaced(n, whole) for n in nodes]


def _written(items, words, unread):
    """``items`` with each two assignments of one word's halves as its accessor; ``unread``
    gains the variables a high half was held in."""
    out = []
    for st in items:
        got = _halves(out, st, words) if out else None
        if got is None:
            out.append(st)
            continue
        low, high, value, held = got
        unread |= held
        out[-1] = call(WRITE, low, high, value)
    return out


def _halves(before, st, words):
    """``(low, high, value, held)`` of the word the last statement of ``before`` and ``st``
    store, ``held`` the variables its high byte is read from; or None."""
    pair = [before[-1], st]
    if not all(isinstance(s, c_ast.Assignment) and s.op == "=" for s in pair):
        return None
    at = [element(s.lvalue) for s in pair]
    if None in at or cn.key(at[0][1]) != cn.key(at[1][1]):
        return None
    if words.get(at[0][0]) != at[1][0]:
        pair, at = pair[::-1], at[::-1]
    if words.get(at[0][0]) != at[1][0]:
        return None
    low, high = pair
    value, top = low.rvalue, high.rvalue
    held = {top.name} if isinstance(top, c_ast.ID) else set()
    top = _made(before[:-1], top.name) if held else top
    same = top is not None and shifted(top, ">>")
    if not same or cn.key(same) != cn.key(value) or not isinstance(value, c_ast.ID):
        return None
    return low.lvalue, high.lvalue, value, held


def _made(items, name):
    """The value the declaration of ``name`` among ``items`` gives it, where what follows it
    neither writes it or what it is made of nor is jumped to, or None."""
    after = []
    for st in reversed(items):
        if isinstance(st, c_ast.Decl) and st.name == name:
            kept = {name} | (cq.reads(st.init) if st.init is not None else set())
            return None if any(kept & (cq.writes(x) | cq.addressed(x)) for x in after) else st.init
        if any(isinstance(x, c_ast.Label) for x in cn.walk(st)):
            return None
        after.append(st)
    return None
