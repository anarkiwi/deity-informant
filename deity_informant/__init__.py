"""deity_informant -- a 6510 whole-program lifter on deity_informant_6502's P-Code.

The ``6510`` SLEIGH module in :mod:`deity_informant.sleigh` (stock 6502 legal set + a
generated illegal ``.sinc``) makes Ghidra's disassembler *and* decompiler, and pypcode,
illegal-aware. ``lift`` and ``PcodeVM`` are deity_informant_6502's (``deity_informant_6502.isa``,
``deity_informant_6502.vm``).

Illegal-opcode semantics and cycles follow "No More Secrets - NMOS 6510
Unintended Opcodes".
"""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import PackageNotFoundError, version

try:
    _native = import_module("._native", __name__)
except ImportError:  # pragma: no cover - sdist install: no native extension
    _native = None

NATIVE = _native is not None

try:
    __version__ = version("deity-informant")
except PackageNotFoundError:  # pragma: no cover - source tree without install metadata
    __version__ = "0+unknown"

__all__ = [
    "NATIVE",
    "__version__",
]
