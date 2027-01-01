"""Compile and replay guarded MLIR with a flat register file and a scripted port bus."""

import ctypes as ct
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from deity_informant_emitc import emit

from .portable import Result, Unlifted
from .portable_mlir import address_type
from . import shared

_ADDRESSES = {"i16": ct.c_uint16, "i32": ct.c_uint32}
_BRIDGE = """
static uint8_t (*read_cb)(ADDRESS);
static void (*write_cb)(ADDRESS, uint8_t);
void bind_ports(uint8_t (*rd)(ADDRESS), void (*wr)(ADDRESS, uint8_t)) {
    read_cb = rd;
    write_cb = wr;
}
uint8_t port_read(ADDRESS port) { return read_cb(port); }
void port_write(ADDRESS port, uint8_t value) { write_cb(port, value); }
"""


class _Native:
    def __init__(self, program, lib):
        self.lib = lib
        self.memory = (ct.c_uint8 * program.size).in_dll(lib, "ram")
        self.registers = (ct.c_uint8 * program.register_bytes).in_dll(lib, "regs")
        address = _ADDRESSES[address_type(program)]
        self.read = ct.CFUNCTYPE(ct.c_uint8, address)
        self.write = ct.CFUNCTYPE(None, address, ct.c_uint8)
        lib.di_run.argtypes = address, address, ct.c_uint32
        lib.di_run.restype = ct.c_uint32
        lib.bind_ports.argtypes = self.read, self.write
        lib.bind_ports.restype = None

    def run(self, memory, registers, entry, stop, *, limit, inputs=b""):
        if self.lib is None:
            raise RuntimeError("compiled runner is closed")
        if not 0 <= entry < len(self.memory) or not 0 <= stop < len(self.memory):
            raise ValueError("invalid execution boundary")
        if not 0 <= limit < 0xFFFFFFFE:
            raise ValueError("invalid instruction limit")
        if len(memory) != len(self.memory):
            raise ValueError("wrong image size")
        ct.memmove(self.memory, bytes(memory), len(memory))
        self.registers[:] = registers
        ports = []
        values = iter(inputs)

        @self.read
        def read(port):
            value = next(values, None)
            ports.append(("in", port, value))
            return value or 0

        @self.write
        def write(port, value):
            ports.append(("out", port, value))

        self.lib.bind_ports(read, write)
        steps = self.lib.di_run(entry, stop, limit)
        if any(v is None for _, _, v in ports):
            raise ValueError("missing port input")
        if steps == 0xFFFFFFFF:
            raise TimeoutError("instruction limit")
        if steps == 0xFFFFFFFE:
            raise Unlifted("unlifted instruction")
        if next(values, None) is not None:
            raise ValueError("unused port inputs")
        return Result(stop, bytes(self.registers), bytes(self.memory), tuple(ports), steps)


@contextmanager
def compiled(program):
    """Compile the current variants to C99. Each instance owns its RAM and registers."""
    with TemporaryDirectory() as directory:
        source = Path(directory) / "program.c"
        library = source.with_suffix(".so")
        bridge = _BRIDGE.replace("ADDRESS", f"uint{address_type(program)[1:]}_t")
        source.write_text(emit(program.mlir()).source + bridge)
        with shared.library(source, library) as lib:
            runner = _Native(program, lib)
            try:
                yield runner
            finally:
                runner.lib = None
