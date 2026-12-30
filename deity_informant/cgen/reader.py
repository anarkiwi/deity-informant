"""What a lift's C says, for programs that read it: call this, not the spelling of its names.

:class:`Lift` holds the ``.c`` and the ``info`` :func:`deity_informant.cgen.translate` gave (or
its JSON). Names and accessors may change between versions; what this answers does not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cached_property
from typing import NamedTuple

from pycparser.c_lexer import CLexer

from . import cursorviews, lookaside, patterns, semantic, uses, wordviews

__all__ = ["Array", "Constant", "Lift", "Move", "Word"]

#: The kinds of :data:`uses.NUMBERED` by the letters before the number.
NUMBERED = {"R": "region", "C": "held", "rdC": "reader", "B": "block", "O": "object"}
#: The field a row's accessor is followed by.
FIELD = re.compile(r"\s*->\s*f([0-9A-F]{2,})")
#: The accessor a row's field is read by as a byte.
FIELDWISE = {lookaside.ROW: lookaside.DATA}


class Array(NamedTuple):
    """A named array: its address, whether the program stores to it, what a call does to its
    first byte or the word that is a half of (``role``, "" unknown), and the ``word`` it is
    the ``half`` (``lo`` or ``hi``) of, "" where it is none's."""

    address: int
    state: bool
    role: str
    word: str
    half: str


class Word(NamedTuple):
    """The names of the arrays of a word's low and high bytes."""

    lo: str
    hi: str


class Move(NamedTuple):
    """What calls do to a state byte, the first of an array, or a word: its ``role``, the
    constants added (``steps``), the signs of other amounts (``rates``) and where those come
    from (``by``), the constants stored (``sets``), whether any other value is (``loads``) and
    where it comes from (``source``, none named for a read through a pointer), what may follow
    each constant (``after``), the SID ``registers`` it reaches. A place is ``(name, offset)``,
    the array or variable and how far into it."""

    role: str
    steps: tuple
    rates: tuple
    by: tuple
    sets: tuple
    loads: bool
    source: tuple
    after: dict
    registers: tuple


class Constant(NamedTuple):
    """An enumerator: the enumeration it is of and its value."""

    enum: str
    value: int


@dataclass(frozen=True)
class Lift:
    """One lift: its ``.c`` text and its ``info``."""

    c: str
    info: dict = field(repr=False)

    @cached_property
    def arrays(self):
        """``{name: Array}`` of the arrays named for their data, and of the state's fields,
        an element a copy, each at its first copy's address."""
        halves = {a: (w, h) for w, pair in self.words.items() for h, a in zip(Word._fields, pair)}
        return {
            name: Array(
                at["address"],
                at["state"],
                self._rows.get(at["address"], {}).get("role", "") if at["state"] else "",
                *halves.get(name, ("", "")),
            )
            for name, at in (self.info["objects"] | self._fields).items()
        }

    @cached_property
    def _fields(self):
        cells = ((x.partition("["), int(a)) for x, a in self.info["state"]["vars"].items())
        firsts = {name: a for (name, _, at), a in cells if at == "0]"}
        return {name: {"address": a, "state": True} for name, a in firsts.items()}

    @cached_property
    def _rows(self):
        """``info["state_moves"]``'s row of each address, both halves of a word its word's."""
        moves, rows = self.info["state_moves"], {}
        for kind in ("accesses", "cells", "words", "elements"):
            for a, row in moves.get(kind, {}).items():
                rows |= dict.fromkeys((int(a), row.get("high", int(a))), row)
        return rows

    @cached_property
    def _named(self):
        named = {n: a.address for n, a in self.arrays.items() if a.state}
        named |= {w: named[pair.lo] for w, pair in self.words.items() if pair.lo in named}
        named |= {x: int(a) for x, a in self.info["state"]["vars"].items()}
        named.update(
            (name, row["address"]) for name, row in self.info.get("access_aliases", {}).items()
        )
        return named

    @cached_property
    def patterns(self):
        """Common update forms by state name, including both halves of a word."""
        found = patterns.recover(self.info["state_moves"])
        return {name: found[a] for name, a in self._named.items() if a in found}

    @cached_property
    def moves(self):
        """``{name: Move}`` of the arrays stored to, the words and the variables of the state a
        call's effect on is known."""
        out = {}
        for name, a in self._named.items():
            if row := self._rows.get(a):
                have = {k: tuple(row.get(k, ())) for k in ("steps", "rates", "sets", "regs")}
                places = {k: tuple(map(self.place, row.get(k, ()))) for k in ("by", "source")}
                after = {int(k): tuple(v) for k, v in row.get("after", {}).items()}
                regs = have.pop("regs")
                loads = row.get("loads", False)
                out[name] = Move(
                    row["role"], loads=loads, after=after, registers=regs, **have, **places
                )
        return out

    def place(self, address):
        """``(name, offset)``: the variable at ``address``, else the array that starts last at or
        before it; ``("", address)`` where none does."""
        for name, a in self.info["state"]["vars"].items():
            if int(a) == address and "[" not in name:
                return name, 0
        for name, row in self.info.get("access_aliases", {}).items():
            if not row["indexed"] and row["address"] == address:
                return name, 0
        starts = [(a.address, n) for n, a in self.arrays.items() if a.address <= address]
        at, name = max(starts, default=(0, ""))
        return name, address - at

    @cached_property
    def words(self):
        """``{name: Word}`` of the words kept as two arrays."""
        return {w: Word(*pair) for w, pair in self.info["words"].items()}

    @cached_property
    def constants(self):
        """``{name: Constant}`` of the layout's named values and of the states of each patched
        opcode, whose enumeration is its cell's name."""
        cells = self.info["state"]["opcodes"].values()
        named = {x["name"]: dict(zip(x["enum"], x["values"])) for x in cells} | self.info.get(
            "enums", {}
        )
        return {x: Constant(e, k) for e, ks in named.items() for x, k in ks.items()}

    def kind(self, name):
        """What ``name`` is: ``state`` or ``table`` (:attr:`arrays`), ``word``, ``variable`` of
        the state, ``function``, ``constant`` (:attr:`constants`), or a ``region``, ``held``
        span, its ``reader``, ``block`` or ``object`` of the image; "" for any other."""
        if name in self.arrays:
            return "state" if self.arrays[name].state else "table"
        if name in self.words:
            return "word"
        if name in self.info.get("access_aliases", {}):
            return "state" if self.info["access_aliases"][name]["indexed"] else "variable"
        if name in self.info["state"]["vars"]:
            return "variable"
        if name in self.info["provenance"]["functions"]:
            return "function"
        if name in self.constants:
            return "constant"
        if any(name in b.get("names", ()) for b in self.info.get("block_objects", {}).values()):
            return "object"
        m = uses.NUMBERED.fullmatch(name)
        return NUMBERED[m[1] or m[4]] if m else ""

    @cached_property
    def bytewise(self):
        """The ``.c`` with each word read and written as its two bytes, on the same lines."""
        return self._bytes(self.c)

    def _bytes(self, text):
        out, last, rows = [], 0, self.info.get("rows", {})
        for start, end, name, args in _calls(
            text, lookaside.MACROS.keys() | semantic.MACROS.keys() | rows.keys()
        ):
            rest = [self._bytes(x) for x in args[name not in rows :]]
            if name in rows or name == lookaside.ROW:
                part = FIELD.match(text, end)
                k, end = int(part[1], 16), part.end()
                k += rows[name]["offset"] if name in rows else 0
                rest = [f"{k} + ({x})" if k else x for x in rest]
            if name == wordviews.JOIN:
                made = wordviews.spelled(self._bytes(args[0]), *rest)
            elif name == cursorviews.NEXT:
                made = cursorviews.spelled(args[0], *rest)
            elif name in (semantic.AT, semantic.INDEXED, semantic.STATE, semantic.LOOKUP):
                made = lookaside.spelled(
                    lookaside.DATA, args[0], None, f"({rest[0]}) + ({rest[1]})"
                )
            elif name in rows:
                made = f"{rows[name]['array']}[{rest[0]}]"
            else:
                own = self.words.get(args[0], args[:1] * 2)
                made = lookaside.spelled(FIELDWISE.get(name, name), *own, *rest)
            lines = text.count("\n", start, end) - made.count("\n")
            out += text[last:start], made, "\n" * lines
            last = end
        return "".join(out) + text[last:]


def _calls(text, names):
    """``[(start, end, name, arguments)]`` of the calls in C ``text`` of ``names``, outermost
    ones, in order; directives are skipped, and the C printed has no comments."""
    lines = text.splitlines(keepends=True)
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))
    code = "".join(" " * (len(x) - 1) + "\n" if x.lstrip().startswith("#") else x for x in lines)
    lexer = CLexer(lambda *_: None)
    lexer.input(code)
    calls, name, start, depth, cuts = [], None, 0, 0, []
    while token := lexer.token():
        at = starts[token.lineno - 1] + token.column - 1
        if name and depth == 0 and token.type != "LPAREN":
            name = None
        if name is None:
            if token.value in names:
                name, start = token.value, at
        elif token.type == "LPAREN":
            depth += 1
            cuts += [at] * (depth == 1)
        elif token.type == "COMMA" and depth == 1:
            cuts.append(at)
        elif token.type == "RPAREN":
            depth -= 1
            if depth == 0:
                args = [text[a + 1 : b].strip() for a, b in zip(cuts, [*cuts[1:], at])]
                calls.append((start, at + 1, name, args))
                name, cuts = None, []
    return calls
