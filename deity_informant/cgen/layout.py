"""Names a caller gives the program's data, put on the finished C (docs/cgen.md, *Layout names*).

:class:`Layout` answers what address each :class:`Table` names; :class:`Names` maps the names a
translation made for what lies there to them. The lift, its proofs and the header's places are
made before and read none of it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from itertools import chain, count

from pycparser import c_ast
from pycparser.c_lexer import CLexer

from . import cnodes as cn, enums, lookaside, playloop, printer, semantic, uses

_ROLES = {*playloop.REGISTERS.values(), *playloop.KINDS.values(), "array", "table"}
_ROLES |= {"latch", "row", "sweep", "counter", "flag", "cutoff", "freq", "pw"}
#: The names a translation, its header or its runtime may make themselves.
RESERVED = re.compile(
    r"(?:.*_)?[A-Z][A-Z0-9]*(?:_.*)?|[a-z]{1,2}\d+|(?:rd|wr)[BC]\d+|B\d+r|cgen_.*|.*_[tx]"
    rf"|(?:{'|'.join(sorted(_ROLES))})\d+(?:_lo|_hi)?"
    r"|.*_(?:at|less|field|state|array)\d+(?:_lo|_hi)?"
)
#: The words of C23, the header's attributes and the runtime's functions and macros.
WORDS = (
    uses.HELPERS
    | lookaside.MACROS.keys()
    | semantic.MACROS.keys()
    | {name for name, *_ in printer.RUNTIME_PROTOS}
)
WORDS.add("machine_stack")
WORDS |= set("alignas alignof bool constexpr false nullptr static_assert thread_local true".split())
WORDS |= set("aligned asm leaf may_alias noinline noreturn section typeof unused weak".split())
#: Why an array that starts in a table keeps its name where its runs read others' bytes.
MISSED = "it starts there and no run reaches the table by it"
#: The names an enumerator may not have: the header's macros and image arrays, the integer limits.
CONSTANTS = re.compile(
    r"CGEN_.*|.*_(?:ORG|LEN|INIT|IX|AT|END|BITS|OVERRUN)(?:_\d+)?|(?:[A-Z]|MEM|CODE)_.*|SID_.*"
    r"|(?:R|C|B|G|K)\d+(?:_.*)?|O\d+_\d+.*|V\d+_f.*|IMG_.*|U?INT\w*|[a-z]{1,2}\d+|cgen_.*"
)
_TOKEN = re.compile(r"\b[A-Za-z_]\w*")


@dataclass(frozen=True)
class Enum:
    """What the numbers ``values`` (``{number: name}``) of one kind, ``name``, are called: an
    effect's or a command's."""

    name: str
    values: dict = field(compare=False)
    pairs: tuple = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "pairs", tuple(sorted(self.values.items())))


@dataclass(frozen=True)
class Table:
    """``length`` bytes of one table or variable, ``stride`` apart from ``address``.

    The code may index it from up to ``before`` bytes below ``address``; ``points`` is what to
    call the data the pointers it holds lead to. Its bytes are ``values``; it is indexed by
    ``index``, number ``n`` reading the byte at ``address - before + n * stride``."""

    address: int
    length: int
    name: str
    stride: int = 1
    before: int = 0
    points: str = ""
    values: Enum | None = None
    index: Enum | None = None

    @property
    def places(self):
        """The addresses of its bytes."""
        return range(self.address, self.address + self.length * self.stride, self.stride)

    def spelled(self, k):
        """The name of what starts at element ``k``, or ``-k`` bytes below the first."""
        half = next((h for h in lookaside.HALVES if self.name.endswith(h)), "")
        at = f"_at{k}" if k > 0 else f"_less{-k}" if k else ""
        return self.name.removesuffix(half) + at + half


def _checked(t):
    """Table ``t``; ``ValueError`` where it is no table of the address space or has no name C
    and the header leave free."""
    if t.length < 1 or t.stride < 1 or t.before < 0 or t.address - t.before < 0:
        raise ValueError(f"layout table {t.name!r}: no such extent")
    if t.places[-1] > 0xFFFF:
        raise ValueError(f"layout table {t.name!r} ends past $FFFF")
    for name in (t.name, t.points) if t.points else (t.name,):
        _named(name, RESERVED)
    return t


def _named(name, reserved):
    """``ValueError`` where ``name`` is no C identifier or is one of the translation's own."""
    if not re.fullmatch(r"[A-Za-z]\w*", name, re.ASCII):
        raise ValueError(f"layout name {name!r} is no C identifier")
    lexer = CLexer(lambda *_: None)
    lexer.input(name)
    if lexer.token().type != "ID" or name in WORDS or reserved.fullmatch(name):
        raise ValueError(f"layout name {name!r} is reserved")


class Layout:
    """The ``tables`` of a program: :class:`Table`, or tuples of its fields."""

    def __init__(self, tables):
        self.tables = [_checked(t if isinstance(t, Table) else Table(*t)) for t in tables]
        names, places = ({getattr(t, k) for t in self.tables} for k in ("name", "address"))
        if len(names) < len(self.tables) or len(places) < len(self.tables):
            raise ValueError("two layout tables have one name or one address")
        if shared := names & {t.points for t in self.tables}:
            raise ValueError(f"layout names {sorted(shared)} are a table's and its pointers'")
        self._enumerate(names | {t.points for t in self.tables})

    def _enumerate(self, names):
        """Check the tables' enumerations; ``names`` are the tables' own."""
        self.kinds = kinds = {e for t in self.tables for e in (t.values, t.index) if e}
        called = [name for e in kinds for name in e.values.values()]
        for name in [*called, *(e.name for e in kinds)]:
            _named(name, CONSTANTS)
        if len({e.name for e in kinds}) < len(kinds):
            raise ValueError("two layout enumerations have one name")
        if len({*called}) < len(called) or not names.isdisjoint(called):
            raise ValueError("two things of the layout have one enumerator's name")
        if not {k for e in kinds for k in e.values} <= set(range(0x100)):
            raise ValueError("a layout enumeration names what is no byte")

    def locate(self, a):
        """``(table, k)``: the table starting nearest ``a`` that holds it as element ``k`` or
        may be indexed from it, ``-k`` bytes below; None where none does."""
        found = [
            (abs(a - t.address), t.address, t)
            for t in self.tables
            if a in t.places or t.address - t.before <= a < t.address
        ]
        if not found:
            return None
        *_, t = min(found, key=lambda x: x[:2])
        return t, t.places.index(a) if a >= t.address else a - t.address


class Names:
    """What ``layout`` calls the arrays and variables of translated module ``mod``, whose
    ``.c`` is the ``parts`` (:class:`units.Part`).

    ``to`` maps each of their names to its own or a table's, ``stems`` those of words, which an
    array may have too; ``kept`` says why the others in a table (``at``) keep theirs."""

    def __init__(self, layout, mod, parts):
        self.layout, self.mod, self.at = layout, mod, {}
        self.to, self.stems, self.kept = {}, {}, {}
        want, self.ran = {}, {} if mod.proof is None else mod.proof.accesses
        for name, addrs, pcs in self._placed():
            self.to[name] = name
            found = layout.locate(addrs[0])
            if found is None:
                continue
            t, k = found
            self.at[name] = t
            read = {a for q in pcs for st in (False, True) for a in self.ran.get((q, st), ())}
            if addrs[1:] and [*t.places[max(k, 0) :]][: len(addrs)] != addrs:
                self.kept[name] = "its elements are not the table's in order"
            elif read and read.isdisjoint(t.places):
                self.kept[name] = MISSED
            else:
                want[name] = t.spelled(k)
        taken = {x for p in parts for x in self._words(p)} | set(self.at)
        halves = {x for pair in mod.words.items() for x in pair}
        for low, high in mod.words.items():
            self._word(low, high, want, taken)
        for name in (x for x in want if x not in halves):
            self._take({name: want[name]}, taken)
        self.pointed = self._pointed(taken)
        for key, (anchor, tail) in mod.ends.items():
            name = mod.dobjs[anchor][0]
            self.to[key] = key if self.to[name] == name else self.to[name] + tail
        self.missed = {} if mod.enums is None else mod.enums.missed
        self.enums = self._called(parts, taken)
        self.to |= {x: x for named in self.enums.values() for x in named}

    def _called(self, parts, taken):
        """``{enumeration: {name: value}}`` of the named values the constants of ``parts`` are
        (:func:`cnodes.called`), but those whose name the C has."""
        nodes = [p.node for p in parts if isinstance(p.node, c_ast.Node)]
        found, out = {cn.called(x) for n in nodes for x in cn.walk(n)} - {None}, {}
        for e, k in sorted(found, key=lambda x: (x[0].name, x[1])):
            if e.values[k] in taken:
                self.missed[e, k] = "the C has the name"
            else:
                out.setdefault(e.name, {})[e.values[k]] = k
        return out

    def _placed(self):
        """``(name, addresses, pcs)`` of each scalar, field and array of the module, the last
        starting at its one address and indexed by the instructions ``pcs``."""
        st, mod = self.mod.state, self.mod
        yield from ((mod.var_name(a), [int(a)], ()) for a in st.scalars)
        for s, (bases, fields) in enumerate(st.structs):
            for d in fields:
                yield mod.field_name(s, d), [(int(b) + d) & 0xFFFF for b in bases], ()
        yield from ((name, [a], pcs) for a, (name, _, pcs) in mod.dobjs.items())

    def _take(self, names, taken, stem=()):
        """Give ``names`` (``{old: new}``), and a word its ``stem`` (``(old, new)``), where the C
        has none of them, all or none."""
        new = {*names.values(), *stem[1:]}
        if taken.isdisjoint(new):
            self.to |= names
            self.stems |= dict([stem] if stem else ())
            taken |= new
        else:
            self.kept |= dict.fromkeys(names, "the C has the name")

    def _word(self, low, high, want, taken):
        """Name the halves of a word, which its accessor finds by one stem."""
        lo, hi = lookaside.HALVES
        stem = want.get(low, "").removesuffix(lo)
        if stem and (stem + lo, stem + hi) == (want[low], want.get(high)):
            self._take({low: want[low], high: want[high]}, taken, (low.removesuffix(lo), stem))
        else:
            why = "the C joins it as half of a word the layout does not"
            self.kept |= dict.fromkeys((x for x in (low, high) if x in want), why)

    def _pointed(self, taken):
        """``{table: names}`` of the block objects the pointers of each table lead to: those whose
        every pointer is loaded from tables pointing at one thing, numbered from the second."""
        out, own = {}, {t.name for t in self.layout.tables}
        missed = {a for a, (name, _, _) in self.mod.dobjs.items() if self.kept.get(name) == MISSED}
        for b, j in sorted(self.mod.uses.objects):
            found = [
                None if a is None or a in missed else self.layout.locate(a)
                for a in self.mod.pointers_at(b, j)
            ]
            calls = {at and at[0].points for at in found}
            if len(calls) == 1 and (stem := calls.pop()):
                names = chain([stem], (f"{stem}_{n}" for n in count(2)))
                self._take({f"O{b}_{j}": next(n for n in names if n not in taken | own)}, taken)
            for t in {at[0] for at in found if at and at[0].points}:
                out.setdefault(t, []).append(f"O{b}_{j}")
        return out

    def _words(self, part):
        """The names ``part`` holds."""
        node = part.node
        if isinstance(node, tuple):
            return _TOKEN.findall(node[1](False) if callable(node[1]) else node[1])
        named = (getattr(n, k, None) for n in cn.walk(node) for k in ("name", "declname"))
        return [x for x in named if isinstance(x, str)]

    def word(self, x):
        """What the C calls identifier ``x``, one of :attr:`to` or made from the longest of them."""
        stem = x
        while stem and stem not in self.to:
            stem = stem.rpartition("_")[0]
        return self.to[stem] + x[len(stem) :] if stem else x

    def value(self, x):
        """``x`` with every name in it, at any depth, as :meth:`word` has it."""
        if isinstance(x, str):
            return _TOKEN.sub(lambda m: self.word(m[0]), x)
        if isinstance(x, dict):
            return {self.value(k): self.value(v) for k, v in x.items()}
        return type(x)(map(self.value, x)) if type(x) in (list, tuple, set) else x

    def part(self, part):
        """``part`` with its names."""
        node = part.node
        if isinstance(node, c_ast.Node):
            calls = [x for x in cn.walk(node) if isinstance(x, c_ast.FuncCall)]
            read = lookaside.READ, lookaside.WRITE
            stems = [x.args.exprs[0] for x in calls if getattr(x.name, "name", "") in read]
            stems = [(x, self.stems.get(x.name, x.name)) for x in stems]
            cn.rename([node], {x: self.word(x) for x in self._words(part)})
            for x, name in stems:
                x.name = name
            for x in cn.walk(node):
                if (got := cn.called(x)) and got[0].values[got[1]] in self.enums.get(
                    got[0].name, ()
                ):
                    x.value = got[0].values[got[1]]
            return part
        rec, text = node
        made = (lambda ext: self.value(text(ext))) if callable(text) else self.value(text)
        return part._replace(node=(rec, made))

    def info(self, info):
        """The translation's ``info`` with its names, and with :meth:`rows` as ``layout``."""
        words = {self.stems.get(w, w): self.value(pair) for w, pair in info["words"].items()}
        return self.value(info) | {"words": words, "layout": self.rows(), "enums": self.enums}

    def header(self):
        """The ``.h``'s definitions of the named values the ``.c`` has."""
        return [
            f"enum {name} {{ {', '.join(f'{x} = {k}' for x, k in named.items())} }};"
            for name, named in self.enums.items()
        ]

    def rows(self):
        """Per table the C names that start in it (``used``) and that its pointers lead to
        (``points``), those that keep theirs and why (``kept``), and ``why`` it names nothing."""
        touched = set().union(*self.ran.values()) if self.ran else None
        out = []
        for t in self.layout.tables:
            led = self.pointed.get(t, [])
            row = {
                "name": t.name,
                "address": t.address,
                "used": [self.to[x] for x, at in self.at.items() if at is t and self.to[x] != x],
                "points": [self.to[x] for x in led if x in self.to],
                "kept": {x: why for x, why in self.kept.items() if self.at[x] is t}
                | {
                    x: "not every pointer to it is of a table that leads there"
                    for x in led
                    if x not in self.to
                },
            }
            if not (row["used"] or row["points"] or row["kept"]):
                row["why"] = self._unnamed(t, touched)
            for kind in ("values", "index"):
                if e := getattr(t, kind):
                    row[kind] = self._enumerated(e)
            out.append(row)
        return out

    def _enumerated(self, e):
        """The names of enumeration ``e`` the C has, and why it has not the others."""
        used = self.enums.get(e.name, {})
        return {
            "enum": e.name,
            "used": [*used],
            "unused": {
                x: self.missed.get((e, k), enums.UNTESTED) for k, x in e.pairs if x not in used
            },
        }

    def _unnamed(self, t, touched):
        """Why table ``t`` names nothing."""
        if touched is not None and touched.isdisjoint(t.places):
            return "no run accesses it"
        mem, a = self.mod.mem, t.address
        places = ("R", mem.region(a, a)), ("C", mem.held_span(a, a))
        held = next((f"{kind}{k}" for kind, k in places if k is not None), None)
        return "the C has no byte of it" if held is None else f"the C reads it as bytes of {held}"
