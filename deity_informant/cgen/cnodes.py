"""C as pycparser ``c_ast`` nodes: builders, provenance carried on each node's ``coord``
(:class:`Prov`), structural keys, and the printer (wayward-eagle's generator) that reads the
provenance back as marker records in text order and, on request, ``#line`` directives."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, replace

from pycparser import c_ast
from pycparser.c_parser import Coord
from wayward_eagle.c import Generator, format_c, query
from wayward_eagle.c.printer import STYLE

#: Bits of each integer type the printer spells.
BITS = {"uint8_t": 8, "int8_t": 8, "uint16_t": 16, "int16_t": 16}
#: The layout of ``.c`` text carrying ``#line`` directives: each line as the generator ends it.
LINES_STYLE = (
    "{BasedOnStyle: LLVM, MaxEmptyLinesToKeep: 0, RemoveParentheses: MultipleParentheses,"
    " ColumnLimit: 0}"
)
#: The columns C text is laid out in.
COLUMNS = 80
#: A macro of literals alone, and what stands for one while the text around it is laid out.
LITERALS = re.compile(r"^(#define \w+) (0x[0-9A-F]+(?:, 0x[0-9A-F]+)+)$", re.M)
HELD = re.compile(r"^#define \w+(?: |\s*\\\n\s*)CGEN_HELD$", re.M)
#: Records whose construct ends with its node, the enclosing record resuming after it.
WRAPPED = ("check", "arm")


@dataclass(frozen=True, slots=True)
class Origin:
    """One SSA access before C rewrites, with an inclusive interval and certified targets."""

    pcs: tuple
    write: bool
    interval: tuple[int, int]
    targets: frozenset[int]
    role: str
    slot: str


@dataclass(frozen=True, slots=True)
class Column:
    """Certified addresses of an array indexed by a byte plus a constant."""

    selector: str
    offset: int
    rows: frozenset[int]
    targets: frozenset[int]

    def parallel(self, other):
        """Separate columns covering the same logical rows."""
        return self.rows == other.rows and self.targets.isdisjoint(other.targets)


@dataclass(slots=True)
class Prov(Coord):
    """A node's provenance: ``rec`` the marker record it prints (:attr:`marks.Marks.recs`),
    ``pure`` an assignment of a value with no effect, droppable when nothing reads it,
    ``edges`` a ``goto``'s machine-code edges, ``neg`` an ``if``'s condition negated,
    ``inner`` the record of the node ``rec`` was put around, ``sited`` an array's name at an
    access whose reach is recorded (:meth:`cfunc.CFunc.sited`), ``halves`` the names of the
    arrays an accessor reads or writes (:mod:`lookaside`), ``row`` the ``(base, field)`` of an
    array's name at an access to a row's field, at a pointer (None, field) (:mod:`rows`),
    ``also`` the accesses the one at an array's name makes besides its own (:mod:`updates`),
    ``called`` the named value a constant is (:class:`layout.Enum`, its value)."""

    rec: int | None = None
    pure: bool = False
    edges: list | None = None
    neg: c_ast.Node | None = None
    inner: int | None = None
    access: tuple = ((), False)
    sited: bool = False
    alias: bool = False
    halves: tuple = ()
    word_sources: tuple[str, str] | None = None
    word_kind: str = ""
    row: tuple | None = None
    also: tuple = ()
    called: tuple | None = None
    column_view: Column | None = None
    origin: Origin | None = None
    companions: tuple[Origin, ...] = ()
    rejection: str = ""
    view_id: int | None = None


def view_identity(node):
    """The pre-partition operation a planned construct implements, when captured."""
    identity = getattr(node.coord, "view_id", None)
    return {} if identity is None else {"view_id": identity}


def prov(node):
    """``node``'s :class:`Prov`, made on first use."""
    if not isinstance(node.coord, Prov):
        node.coord = Prov("", 0)
    return node.coord


def rec_of(node):
    """The marker record ``node`` prints, or None."""
    return node.coord.rec if isinstance(node, c_ast.Node) and isinstance(node.coord, Prov) else None


def marked(node, rec):
    """A shallow copy of expression ``node`` printing marker record ``rec``."""
    out = type(node).__new__(type(node))
    for k in node.__slots__[:-1]:
        setattr(out, k, getattr(node, k))
    at = node.coord
    if isinstance(at, Prov) and (
        any((at.origin, at.halves, at.word_sources, at.word_kind, at.view_id is not None))
    ):
        out.coord = replace(at, rec=rec, inner=at.rec)
    else:
        out.coord = Prov("", 0, rec=rec, inner=rec_of(node))
    return out


def spell(v, uns=False):
    """A literal's spelling: decimal below 10, else hex, ``u`` when ``uns``."""
    text = str(v) if v < 10 else f"0x{v:X}"
    return text + ("u" if uns else "")


def const(v, uns=False):
    """The integer literal ``v``."""
    return c_ast.Constant("int", spell(v, uns))


def hexes(vals, width=2):
    """``vals`` as the hex literals of an initializer list macro, ``width`` digits at least."""
    return ", ".join(f"0x{v:0{width}X}" for v in vals)


def _wrapped(m):
    """The macro line ``m`` (:data:`LITERALS`) as clang-format lays it out in 80 columns."""
    if len(m[0]) <= COLUMNS:
        return m[0]
    rows, row, items = [m[1]], " ", m[2].split(", ")
    for i, x in enumerate(items):
        last = i == len(items) - 1
        # A row but the last ends in a comma, a space and a backslash.
        if row.strip() and len(row) + 1 + len(x) + (0 if last else 3) > COLUMNS:
            rows.append(row)
            row = "     "
        row += f" {x}" if last else f" {x},"
    return "".join(f"{r:<{COLUMNS - 1}}\\\n" for r in rows) + row


def format_h(source):
    """Header text ``source`` as :func:`format_c` lays it out, its macros of literals alone
    (the bytes of a table, slow to lay out as C) laid out directly."""
    held = [_wrapped(m) for m in LITERALS.finditer(source)]
    rest = iter(held)
    return HELD.sub(lambda _: next(rest), format_c(LITERALS.sub(r"\1 CGEN_HELD", source)))


def ident(name):
    """The identifier ``name``."""
    return c_ast.ID(name)


def type_decl(ctype, declname=None):
    """The type tree of ``ctype`` (``"uint8_t"``, ``"uint8_t *"``, ``"const uint8_t *const"``)
    declaring ``declname``."""
    words = ctype.replace("*", " * ").split()
    star = words.index("*") if "*" in words else len(words)
    base = words[:star]
    quals = ["const"] if "const" in base else []
    t = c_ast.TypeDecl(
        declname, quals, None, c_ast.IdentifierType([w for w in base if w != "const"])
    )
    return c_ast.PtrDecl(words[star + 1 :], t) if star < len(words) else t


def typename(ctype):
    """The type name ``ctype`` as a cast writes it."""
    return c_ast.Typename(None, [], None, type_decl(ctype))


def cast(ctype, node):
    """``(ctype)node``."""
    return c_ast.Cast(typename(ctype), node)


def cast_type(node):
    """The integer type an integer cast ``node`` converts to, else None."""
    if not isinstance(node, c_ast.Cast) or not isinstance(node.to_type.type, c_ast.TypeDecl):
        return None
    names = node.to_type.type.type.names
    return names[0] if len(names) == 1 and names[0] in BITS else None


def local_decls(fn):
    """All declared names and the unaliased, nonvolatile automatic declarations."""
    decls = [d for d in query.walk(fn) if isinstance(d, c_ast.Decl)]
    names = Counter(d.name for d in decls)
    addressed = query.addressed(fn.body)
    own = [
        d
        for d in decls
        if names[d.name] == 1
        and d.name not in addressed
        and not d.storage
        and "volatile" not in d.quals
    ]
    return names, own


def is_byte(t):
    """Whether type tree ``t`` is ``uint8_t``."""
    base = t.type if isinstance(t, c_ast.TypeDecl) else None
    return isinstance(base, c_ast.IdentifierType) and base.names == ["uint8_t"]


def call(name, *args):
    """``name(args...)``."""
    return c_ast.FuncCall(ident(name), c_ast.ExprList(list(args)) if args else None)


def binop(op, a, b):
    """``a op b``."""
    return c_ast.BinaryOp(op, a, b)


def index(base, sub):
    """``base[sub]``."""
    return c_ast.ArrayRef(ident(base) if isinstance(base, str) else base, sub)


def definition(st):
    """The variable and initializer or assigned expression, if any."""
    if isinstance(st, c_ast.Decl):
        return st.name, st.init
    if isinstance(st, c_ast.Assignment) and st.op == "=" and isinstance(st.lvalue, c_ast.ID):
        return st.lvalue.name, st.rvalue
    return None, None


def assign(lvalue, rvalue, pure=False):
    """``lvalue = rvalue;`` (``pure``: droppable when nothing reads ``lvalue``)."""
    st = c_ast.Assignment("=", ident(lvalue) if isinstance(lvalue, str) else lvalue, rvalue)
    if pure:
        prov(st).pure = True
    return st


def when(cond, items):
    """``if (cond) { items }``."""
    return c_ast.If(cond, c_ast.Compound(list(items)), None)


def void(node):
    """``(void)node;``."""
    return cast("void", node)


def ret(node=None):
    """``return node;``."""
    return c_ast.Return(node)


def decl(name, ctype, init=None, storage=(), attrs=(), dim=False):
    """The declaration of ``name`` of type ``ctype``; with ``dim`` an array of it (True:
    unsized, else its size expression)."""
    t = type_decl(ctype, name)
    if dim is not False:
        t = c_ast.ArrayDecl(t, None if dim is True else dim, [])
    spec = [c_ast.AttributeSpecifier([c_ast.Attribute(a, None, None) for a in attrs])]
    return c_ast.Decl(
        name, [], None, list(storage), [], t, init, None, attributes=spec if attrs else []
    )


def function(name, ret_type, params, storage=(), attrs=()):
    """The declaration of function ``name`` returning ``ret_type`` taking ``[(name, ctype)]``."""
    ps = [decl(n, t) for n, t in params] or [typename("void")]
    d = decl(name, ret_type, storage=storage, attrs=attrs)
    d.type = c_ast.FuncDecl(c_ast.ParamList(ps), d.type)
    return d


def define(head, items, frame=None):
    """The definition of function declaration ``head`` holding statements ``items``;
    ``frame``: the records its head and its closing brace print."""
    body = c_ast.Compound(list(items))
    fd = c_ast.FuncDef(head, None, body)
    if frame:
        prov(fd).rec, prov(body).rec = frame
    return fd


def inits(*names):
    """``{a, b}`` of names (macros of initializer lists)."""
    return c_ast.InitList([ident(n) for n in names])


def key(node, names=None):
    """A structural key of ``node``: equal for equal trees whatever their provenance, each
    name renamed by ``names``."""
    if isinstance(node, list):
        return tuple(key(x, names) for x in node)
    if not isinstance(node, c_ast.Node):
        return node
    attrs = []
    for k in node.__slots__[:-2]:
        v = getattr(node, k)
        if k in ("name", "declname") and isinstance(v, str) and names:
            v = names.get(v, v)
        attrs.append(key(v, names))
    return (type(node).__name__, *attrs)


def walk(node):
    """Every node under ``node``, ``node`` first."""
    yield node
    for _, child in node.children():
        yield from walk(child)


def _terms(node, sign=1):
    """The ``(sign, term)`` additions of ``node``, through its casts but those to a byte, which
    wrap what they add."""
    if isinstance(node, c_ast.Cast) and cast_type(node) not in ("uint8_t", "int8_t"):
        yield from _terms(node.expr, sign)
    elif isinstance(node, c_ast.BinaryOp) and node.op in "+-":
        yield from _terms(node.left, sign)
        yield from _terms(node.right, sign if node.op == "+" else -sign)
    else:
        yield sign, node


def displaced(nodes, slack):
    """The arrays ``nodes`` index (an element or a ``CGEN_IX``) at a variable offset from a place
    more than ``slack`` below their start: a constant, or an origin ``*_ORG`` taken off an
    address."""
    out = set()
    for n in (x for node in nodes for x in walk(node)):
        if isinstance(n, c_ast.ArrayRef):
            base, sub = n.name, n.subscript
        elif isinstance(n, c_ast.FuncCall) and key(n.name) == key(ident("CGEN_IX")):
            base, sub = n.args.exprs[:2]
        else:
            continue
        at, origin, varies = 0, False, isinstance(n, c_ast.FuncCall)
        for sign, t in _terms(sub):
            if isinstance(t, c_ast.Constant):
                at += sign * int(t.value.rstrip("uUlL"), 0)
            elif isinstance(t, c_ast.ID) and t.name.endswith("_ORG"):
                origin |= sign < 0
            else:
                varies = True
        if isinstance(base, c_ast.ID) and varies and (origin or at < -slack):
            out.add(base.name)
    return out


def rename(nodes, names):
    """Rename each identifier, enumerator and declarator of ``nodes`` named in ``names``."""
    seen = set()
    for n in (x for top in nodes for x in walk(top)):
        if id(n) in seen:
            continue
        seen.add(id(n))
        if isinstance(n, (c_ast.ID, c_ast.Decl, c_ast.Enumerator)) and n.name in names:
            n.name = names[n.name]
        elif isinstance(n, c_ast.TypeDecl) and n.declname in names:
            n.declname = names[n.declname]


def called(node):
    """The named value (:attr:`Prov.called`) constant ``node`` is, or None."""
    constant = isinstance(node, c_ast.Constant) and isinstance(node.coord, Prov)
    return node.coord.called if constant else None


def agree(kept, *others):
    """Take from the constants of ``kept`` the named values that ``others``, statements of one
    :func:`key` each printed as ``kept``, do not have there."""
    for other in others:
        for a, b in zip(kept, other):
            for x, y in zip(walk(a), walk(b)):
                if called(x) != called(y):
                    prov(x).called = None


def settle(items):
    """Take their named values from the constants of ``items`` where equal tests or
    assignments have several, so that whichever of them a rewrite keeps is right."""
    alike = {}
    for n in (x for top in items for x in walk(top)):
        if isinstance(n, c_ast.Switch):
            cases = (x for x in n.stmt.block_items if isinstance(x, c_ast.Case))
            held = [(("case", key(n.cond), key(x.expr)), x.expr) for x in cases]
        elif isinstance(n, c_ast.BinaryOp):
            held = [(key(n), n.right)]
        elif isinstance(n, c_ast.Assignment):
            held = [(key(n), n.rvalue)]
        else:
            continue
        for k, x in held:
            if isinstance(x, c_ast.Constant):
                alike.setdefault(k, []).append(x)
    for xs in alike.values():
        if len({called(x) for x in xs}) > 1:
            for x in xs:
                prov(x).called = None


def substitute(node, names):
    """A copy of expression ``node`` with each identifier named in ``names`` renamed."""
    if isinstance(node, c_ast.ID):
        return ident(names.get(node.name, node.name))
    out = type(node).__new__(type(node))
    for k in node.__slots__[:-1]:
        v = getattr(node, k)
        if isinstance(v, c_ast.Node):
            v = substitute(v, names)
        elif isinstance(v, list):
            v = [substitute(x, names) if isinstance(x, c_ast.Node) else x for x in v]
        setattr(out, k, v)
    return out


def _lead(st):
    """The expression a statement's line starts with: an ``if``'s, ``while``'s or
    ``switch``'s condition, an assignment's value, an initializer, a returned value."""
    if isinstance(st, (c_ast.If, c_ast.While, c_ast.Switch)):
        return st.cond
    if isinstance(st, c_ast.Assignment):
        return st.rvalue
    if isinstance(st, c_ast.Decl):
        return st.init
    if isinstance(st, c_ast.Return):
        return st.expr
    return None


class Printer(Generator):
    """wayward-eagle's generator reading provenance back: :attr:`order` the marker records in
    text order; with ``line`` (a record's ``(number, file)``) a ``#line`` directive before
    each line naming the record in force, and around each wrapped one (:data:`WRAPPED`)."""

    def __init__(self, recs, line=None):
        super().__init__()
        self.recs, self.line, self.order, self.active, self.open = recs, line, [], None, []
        #: Each function definition's ``(start, end)`` in :attr:`order`, and each call
        #: ``(caller, position in order, callee)``.
        self.spans, self.calls, self.fn = {}, [], None
        self.accesses = {}
        #: The identifiers printed other than at a recorded access (:attr:`Prov.sited`).
        self.unsited = set()

    def directive(self, rec):
        """The ``#line`` directive of record ``rec`` on its own line, or nothing."""
        if self.line is None or rec is None:
            return ""
        n, f = self.line(rec)
        return f'\n#line {n} "{f}"\n'

    def enter(self, rec, inline=True):
        """Start record ``rec`` where it is new, the directive it needs mid-line (``inline``)."""
        if rec is None or rec == self.active or rec in self.open:
            return ""
        self.order.append(rec)
        self.active = rec
        return self.directive(rec) if inline else ""

    def _sticky(self, node):
        rec = rec_of(node)
        return rec if rec is not None and self.recs[rec][0] not in WRAPPED else None

    def visit(self, node):
        own = rec_of(node) if not isinstance(node, c_ast.Compound) else None
        recs = [own, node.coord.inner] if own is not None else []
        return self._within(node, [r for r in recs if r is not None])

    def _within(self, node, recs):
        """``node`` printed inside records ``recs``, outermost first."""
        if not recs:
            return super().visit(node)
        rec, rest = recs[0], recs[1:]
        if rec == self.active or rec in self.open:
            return self._within(node, rest)
        if self.recs[rec][0] not in WRAPPED:
            return self.enter(rec) + self._within(node, rest)
        saved = self.active
        text = self.enter(rec)
        self.open.append(rec)
        text += self._within(node, rest)
        self.open.pop()
        self.active = saved
        return text + self.directive(saved)

    def _make_indent(self):
        return self.directive(self.active).lstrip("\n") + super()._make_indent()

    def _generate_stmt(self, n, add_indent=False):
        lead = _lead(n)
        rec = self._sticky(n) if rec_of(n) is not None else self._sticky(lead)
        self.enter(rec, inline=False)
        return super()._generate_stmt(n, add_indent)

    def visit_FuncDef(self, n):  # pylint: disable=invalid-name
        """A function definition, its span of :attr:`order` recorded."""
        self.fn, start = n.decl.name, len(self.order)
        text = super().visit_FuncDef(n)
        self.spans[n.decl.name], self.fn = (start, len(self.order)), None
        return text

    def _access(self, name, spelt=None):
        """The access at identifier ``name``, which the text spells ``spelt``."""
        at = name.coord
        self.accesses.setdefault((self.fn, spelt or name.name), []).append(
            (*at.access, *at.also) if isinstance(at, Prov) else ((), False)
        )

    def visit_ID(self, n):  # pylint: disable=invalid-name
        """An identifier, noted in :attr:`unsited` where no access records it."""
        if isinstance(n.coord, Prov) and n.coord.alias:
            self._access(n)
        if not (isinstance(n.coord, Prov) and n.coord.sited):
            self.unsited.add(n.name)
        return super().visit_ID(n)

    def visit_ArrayRef(self, n):  # pylint: disable=invalid-name
        """Capture subscripts in print order, including unmarked uses of each base."""
        if isinstance(n.name, c_ast.ID):
            self._access(n.name)
        return super().visit_ArrayRef(n)

    def visit_FuncCall(self, n):  # pylint: disable=invalid-name
        """A call, recorded where :attr:`order` stands as it is printed."""
        if self.fn is not None and isinstance(n.name, c_ast.ID):
            self.calls.append((self.fn, len(self.order), n.name.name))
            if n.name.name == "io_write":
                self._access(n.name)
            for name in n.coord.halves if isinstance(n.coord, Prov) else ():
                # an accessor of an index alone names what it reads
                self._access(name, n.name.name if len(n.args.exprs) == 1 else None)
                self.visit_ID(name)
        return super().visit_FuncCall(n)

    def flow(self, pieces):
        """:attr:`order` with the records of each function of ``pieces`` (cut from another)
        moved to where its first call is printed, as the function cut from runs them."""
        at = {}
        for fn, pos, callee in self.calls:
            if callee in pieces and callee in self.spans:
                at.setdefault((fn, pos), []).append(callee)
        placed, out = set(), []

        def run(fn):
            lo, hi = self.spans[fn]
            for i in range(lo, hi + 1):
                for c in at.get((fn, i), ()):
                    if c not in placed:
                        placed.add(c)
                        run(c)
                out.extend(self.order[i : i + 1] if i < hi else ())

        starts = {lo: fn for fn, (lo, hi) in self.spans.items() if hi > lo}
        i = 0
        while i < len(self.order):
            fn = starts.get(i)
            if fn is None:
                out.append(self.order[i])
                i += 1
                continue
            if fn not in pieces:
                run(fn)
            i = self.spans[fn][1]
        for fn in sorted(pieces & set(starts.values()) - placed, key=self.spans.get):
            run(fn)
        return out

    def visit_Compound(self, n):  # pylint: disable=invalid-name
        """``{ ... }``, the closing brace printing the block's own record."""
        s = self._make_indent() + "{\n"
        self.indent_level += 2
        s += "".join(self._generate_stmt(st) for st in n.block_items or ())
        self.indent_level -= 2
        self.enter(self._sticky(n), inline=False)
        return s + self._make_indent() + "}\n"

    def visit_DoWhile(self, n):  # pylint: disable=invalid-name
        """``do { ... } while (c);``, its last line printing the condition's record."""
        s = "do\n" + self._generate_stmt(n.stmt, add_indent=True)
        self.enter(self._sticky(n.cond), inline=False)
        return (
            s + self._make_indent() + "while (" + self._visit_expr(n.cond, allow_comma=True) + ");"
        )


def render(
    parts, recs, line=None, pieces=None, accesses=None, unsited=None
):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """``(text, order)``: the formatted C of ``parts`` (``c_ast`` declarations and
    definitions, or ``(record, text)`` verbatim C printing ``record``) and the marker records
    in text order, or with ``pieces`` in the order the functions cut run them
    (:meth:`Printer.flow`); ``line``: with ``#line`` directives; ``accesses`` and ``unsited``
    take the :class:`Printer`'s."""
    gen, out = Printer(recs, line), []
    for p in parts:
        if isinstance(p, tuple):
            gen.active = None
            out.append(gen.enter(p[0]).lstrip("\n") + p[1])
        else:
            out.append(gen.visit(p).lstrip("\n") + ("" if isinstance(p, c_ast.FuncDef) else ";"))
    if accesses is not None:
        accesses.update(gen.accesses)
    if unsited is not None:
        unsited.update(gen.unsited)
    order = gen.order if pieces is None else gen.flow(frozenset(pieces))
    return format_c("\n".join(out) + "\n", STYLE if line is None else LINES_STYLE), order
