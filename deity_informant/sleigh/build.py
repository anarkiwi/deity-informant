"""Build cloudchaymber's 6510 SLEIGH module with the SMC context and overlay of :mod:`.smc`.

Usage: ``deity-informant emit-sleigh [-o DIR] [--magic M] [--volatile START-END ...]`` or
``python -m deity_informant.sleigh.build`` with ``cloudchaymber.sleigh.build``'s options.
"""

from __future__ import annotations

from cloudchaymber import sleigh
from cloudchaymber.sleigh.build import volatile_range

from .smc import CONTEXT, smc_sinc

LANGDIR = sleigh.LANGDIR

__all__ = ["LANGDIR", "main", "overlay", "volatile_range"]


def overlay():
    """The SMC overlay over the module's undocumented opcodes."""
    return smc_sinc((LANGDIR / "6510_illegal.sinc").read_text())


def main(argv=None):
    return sleigh.main(argv, context=CONTEXT, overlay=overlay())


if __name__ == "__main__":
    raise SystemExit(main())
