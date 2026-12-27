"""What a lift's C says, for programs that read it: call this, not the spelling of its names.

:class:`Lift` holds the ``.c`` and the ``info`` :func:`deity_informant.cgen.translate` gave (or
its JSON). Names and accessors may change between versions; what this answers does not.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from typing import NamedTuple

from pycparser.c_lexer import CLexer

from . import lookaside, uses

__all__ = ["Array", "Constant", "Lift", "Word"]

#: The kinds of :data:`uses.NUMBERED` by the letters before the number.
NUMBERED = {"R": "region", "C": "held", "rdC": "reader", "B": "block", "O": "object"}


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
        moves = self.info["state_moves"]
        roles = {int(a): m["role"] for a, m in moves["cells"].items()}
        for low, m in moves.get("words", {}).items():
            roles |= {int(low): m["role"], m["high"]: m["role"]}
        halves = {a: (w, h) for w, pair in self.words.items() for h, a in zip(Word._fields, pair)}
        return {
            name: Array(
                at["address"],
                at["state"],
                roles.get(at["address"], "") if at["state"] else "",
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
        out, last = [], 0
        for start, end, name, args in _calls(text, lookaside.MACROS):
            rest = map(self._bytes, args[1:])
            made = lookaside.spelled(name, *self.words.get(args[0], args[:1] * 2), *rest)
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
