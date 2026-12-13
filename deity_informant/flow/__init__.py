"""One dataflow framework for the analyses of a program and its runs (docs/flow.md).

:mod:`.semantics` compiles each opcode's roles and dependences from its P-Code; :mod:`.lattice`
holds the lattices, :mod:`.graph` the program graphs, :mod:`.solve` the fixpoint solver and
:mod:`.memory` the oracles through which run facts reach an analysis.
"""

from .graph import Graph, UnionFind
from .lattice import BYTES, NOTHING, Bits, ByteSet, Flat, Interval, Map, MustSet, Product, Stack
from .lattice import Links, Tags, Why
from .memory import CodeOnly, Facts, check
from .semantics import Role, deps, instance, role, roles
from .solve import Result, Summaries, solve

__all__ = [
    "BYTES",
    "Bits",
    "ByteSet",
    "CodeOnly",
    "Facts",
    "Flat",
    "Graph",
    "Interval",
    "Links",
    "Map",
    "MustSet",
    "NOTHING",
    "Product",
    "Result",
    "Role",
    "Stack",
    "Summaries",
    "Tags",
    "UnionFind",
    "Why",
    "check",
    "deps",
    "instance",
    "role",
    "roles",
    "solve",
]
