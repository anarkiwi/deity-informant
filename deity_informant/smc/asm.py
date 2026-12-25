"""Witness and test programs assembled by :mod:`jennings.dasm`: a label takes a colon,
statements may start in any column and ``lo(v)``/``hi(v)`` are the bytes of ``v``."""

from __future__ import annotations

import re

from jennings import dasm

__all__ = ["assemble", "lo", "hi"]

_BYTES = {"lo": "<", "hi": ">"}


def lo(v):
    return v & 0xFF


def hi(v):
    return v >> 8 & 0xFF


def assemble(src, org=0x1000):
    """``src`` assembled at ``org``: a whole memory image and the label table."""
    text = re.sub(r"\b(lo|hi)(?=\()", lambda m: _BYTES[m[1]], src.replace("\n", "\n "))
    program = dasm.assemble(" " + text, origin=org)
    img = bytearray(0x10000)
    img[program.origin : program.origin + len(program.code)] = program.code
    return img, program.labels
