"""What the finished C names: the arrays, blocks and helpers the ``.h`` and the runtime hold."""

import re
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
MACROS = frozenset({"CGEN_IX", "CGEN_WORD", *lookaside.MACROS})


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
    """The :class:`Uses` of ``nodes``."""
    uses = Uses()
    for x in (x for node in nodes for x in cn.walk(node)):
        if isinstance(x, c_ast.ID):
            uses.name(x.name, views)
        elif isinstance(x, c_ast.FuncCall) and getattr(x.name, "name", None) == "trap":
            uses.traps.add(int(x.args.exprs[0].value, 0))
    return uses
