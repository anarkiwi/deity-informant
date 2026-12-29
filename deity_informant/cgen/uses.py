"""What the finished C names: the arrays, blocks and helpers the ``.h`` and the runtime hold."""

import re
from collections import Counter
from dataclasses import dataclass, field

from pycparser import c_ast

from . import cnodes as cn, lookaside

#: The runtime's functions the ``.c`` calls by name.
HELPERS = frozenset({"rd", "wr", "oob_rd", "oob_wr", "io_touch", "codechk"})
#: The names holding numbers: a region, held span, span's checked reader, block array, its
#: reader or index, and a block's object.
NUMBERED = re.compile(r"(R|C|rdC|B)(\d+)(r|_IX)?|(O)(\d+)_(\d+)(?:_\w+)?")
#: The symbols of the ``.h`` defined where the ``.c`` reads them or a constant placed by them.
SYMBOLS = {"CODE_": "CODE_ORG", "IMG_": "IMG_ORG"}
MACROS = frozenset({"CGEN_IX", *lookaside.MACROS})


@dataclass
class Uses:
    """The regions, span readers (``checked``), block arrays, those read through their reader
    or ``written``, block ``objects``, runtime ``helpers``, traps and ``symbols`` (``CODE``
    where a held span is named) some C names."""

    regions: set = field(default_factory=set)
    checked: set = field(default_factory=set)
    blocks: set = field(default_factory=set)
    readers: set = field(default_factory=set)
    written: set = field(default_factory=set)
    writable: set = field(default_factory=set)
    objects: set = field(default_factory=set)
    helpers: set = field(default_factory=set)
    traps: set = field(default_factory=set)
    symbols: set = field(default_factory=set)

    def name(self, name, views):
        """Count identifier ``name``; ``views`` the region or ``("held", j)`` each named view
        lies in."""
        place = views.get(name)
        if place is not None:
            name = f"C{place[1]}" if isinstance(place, tuple) else f"R{place}"
        if name in HELPERS:
            self.helpers.add(name)
        elif name in MACROS:
            self.symbols.add(name)
        elif m := NUMBERED.fullmatch(name):
            self.numbered(*m.groups())
        else:
            self.symbols.update(s for p, s in SYMBOLS.items() if name.startswith(p))

    def numbered(self, kind, k, part, obj, b, j):
        """Count the array of :data:`NUMBERED`'s groups."""
        if obj:
            self.objects.add((int(b), int(j)))
            self.blocks.add(int(b))
        elif kind == "B":
            self.blocks.add(int(k))
            {"r": self.readers, "_IX": self.written}.get(part, set()).add(int(k))
        elif part is None and kind == "R":
            self.regions.add(int(k))
        elif part is None:
            self.symbols.add("CODE")
            if kind == "rdC":
                self.checked.add(int(k))


def of(nodes, views):
    """Collect symbols and names that escape as pointers or are written.

    Subtract read-only pointer uses from all references. Explicit stores
    and address-taking keep the destination writable even when subscripted.
    """
    uses, refs = Uses(), Counter()
    for x in (x for node in nodes for x in cn.walk(node)):
        if isinstance(x, c_ast.ID):
            uses.name(x.name, views)
            refs[x.name] += 1
        elif isinstance(x, c_ast.ArrayRef) and isinstance(x.name, c_ast.ID):
            refs[x.name.name] -= 1
        elif isinstance(x, c_ast.FuncCall):
            name = getattr(x.name, "name", None)
            if name == "trap":
                uses.traps.add(int(x.args.exprs[0].value, 0))
            elif name == "CGEN_IX" and isinstance(x.args.exprs[0], c_ast.ID):
                refs[x.args.exprs[0].name] -= 1
        elif isinstance(x, c_ast.Decl) and isinstance(x.type, c_ast.ArrayDecl):
            ptr = x.type.type
            if isinstance(ptr, c_ast.PtrDecl) and "const" in ptr.type.quals and x.init:
                refs.subtract(n.name for n in x.init.exprs if isinstance(n, c_ast.ID))
        elif isinstance(x, c_ast.Assignment):
            uses.writable.update(_targets(x.lvalue))
        elif isinstance(x, c_ast.UnaryOp) and x.op in {"++", "--", "p++", "p--", "&"}:
            uses.writable.update(_targets(x.expr))
    uses.writable.update(+refs)
    return uses


def _targets(value):
    """The destination array, excluding arrays that compute its index."""
    base = value.name if isinstance(value, c_ast.ArrayRef) else value
    return (n.name for n in cn.walk(base) if isinstance(n, c_ast.ID))
