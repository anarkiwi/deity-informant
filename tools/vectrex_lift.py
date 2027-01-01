"""Lift a Vectrex cartridge with its system ROM to C and replay its frames against vecx."""

import argparse
from contextlib import contextmanager
import ctypes as ct
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory

from deity_informant_6809 import FETCH_BYTES, M6809, Registers
from deity_informant_emitc import emit
import flat_lift
from flat_lift import LIMIT, Call, State
from tqdm import tqdm

from deity_informant import shared
from deity_informant.portable import Program
from deity_informant.profiles import builtin

HOST = Path(__file__).with_name("vectrex_host.c")
SOURCES = ("e6809.c", "vecx.c", "vecx_psg.c")
CART, RAM, SYSTEM = 0x0000, 0xC800, 0xE000
#: The system ROM's Wait_Recal, which a program calls once per frame, and its timer poll. A
#: frame is a call from each to the other, as a call cannot end where it starts.
FRAME, POLL = 0xF192, 0xF19E
WRITE = 0x100
#: What the host returns where the program would take an interrupt.
INTERRUPT = -2
#: H is undefined after a subtraction, where vecx and the lift differ. Only DAA reads it.
DEFINED = Registers(*[0xFFFF] * 5, 0xFF, 0xDF).pack()


@contextmanager
def machine(sources, system, cartridge):
    """A reset vecx holding the two ROMs, built from the directory of its sources."""
    if len(system) != 0x2000 or not 0 < len(cartridge) <= 0x8000:
        raise ValueError("expected an 8K system ROM and a cartridge of at most 32K")
    units = [HOST, *(Path(sources) / name for name in SOURCES)]
    flags = ("-std=gnu99", "-O2", "-w", "-shared", "-fPIC", "-DINLINE=inline", f"-I{sources}")
    with TemporaryDirectory() as directory:
        with shared.library(units, Path(directory) / "vecx.so", flags) as lib:
            (ct.c_uint8 * len(system)).in_dll(lib, "rom")[:] = system
            (ct.c_uint8 * len(cartridge)).in_dll(lib, "cart")[:] = cartridge
            if lib.host_reset():
                raise ValueError("unknown vecx register layout")
            yield lib


def _state(lib, memory):
    """The PC and state. vecx leaves bits above a register's width, so mask them."""
    values = (ct.c_uint * 10).in_dll(lib, "registers")
    x, y, u, s, pc = (value & 0xFFFF for value in values[:5])
    a, b, dp, cc = (value & 0xFF for value in values[5:9])
    memory = bytearray(memory)
    ram = bytes((ct.c_uint8 * 0x400).in_dll(lib, "vecx_ram"))
    memory[RAM : RAM + len(ram)] = ram
    return pc, State(bytes(memory), Registers(a << 8 | b, x, y, u, s, dp, cc).pack())


def reference(lib, memory, frames):
    """Yield the reset state, then the calls of the boot and each frame in the emulator."""
    accesses = (ct.c_uint32 * (1 << 20)).in_dll(lib, "accesses")
    entry, state = _state(lib, memory)
    yield state
    for stop in (FRAME, *(POLL, FRAME) * frames):
        count = lib.host_run(stop, LIMIT)
        if count == INTERRUPT:
            raise ValueError("the program takes an interrupt, which a lift does not model")
        if count < 0:
            raise ValueError(f"the program does not reach {stop:#x} from {entry:#x}")
        ports = tuple(
            ("out" if word & WRITE else "in", word >> 16, word & 0xFF) for word in accesses[:count]
        )
        pc, state = _state(lib, memory)
        yield Call(entry, stop, ports, state)
        entry = pc


def image(system, cartridge):
    """The address space at reset, with open bus between the ROMs and zero for the devices."""
    memory = bytearray(0x10000)
    memory[CART : CART + len(cartridge)] = cartridge
    memory[0x8000:0xC000] = b"\xff" * 0x4000
    memory[SYSTEM:] = system
    return bytes(memory)


def psg(ports):
    """The sound chip's ``(register, value)`` writes, from VIA port A under port B's strobes."""
    data = selected = 0
    for kind, address, value in ports:
        if kind == "in" or address & 15 not in (0, 1, 15):
            continue
        if address & 15:
            data = value
        elif value & 0x18 == 0x18:
            selected = data
        elif value & 0x18 == 0x10:
            yield selected, data


def program():
    """An empty program whose VIA accesses go to the host."""
    volatile = builtin("vectrex").spaces["memory"].volatile
    size = len(Registers().pack())
    return Program(M6809, register_bytes=size, fetch_bytes=FETCH_BYTES, volatile=volatile)


def lift(lib, memory, frames, *, progress=True):
    """The program whose C form, unchanged, boots and runs ``frames`` frames like vecx."""
    steps = reference(lib, memory, frames)
    state = next(steps)
    calls = list(tqdm(steps, "Emulate", 2 * frames + 1, unit="call", disable=not progress))
    lifted = flat_lift.lift(program(), state, calls, progress=progress, defined=DEFINED)
    return lifted, state, calls


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cartridge", type=Path)
    parser.add_argument("--system", type=Path, required=True, help="the 8K system ROM")
    parser.add_argument("--vecx", type=Path, required=True, help="directory of vecx's sources")
    parser.add_argument("--frames", type=int, default=600, help="frames after the boot")
    parser.add_argument("-o", "--output", type=Path, help="write the C here, its RAM beside it")
    args = parser.parse_args(argv)
    roms = args.system.read_bytes(), args.cartridge.read_bytes()
    with machine(args.vecx, *roms) as lib:
        lifted, state, calls = lift(lib, image(*roms), args.frames)
    if args.output:
        args.output.write_text(emit(lifted.mlir()).source)
        args.output.with_suffix(".ram").write_bytes(state.memory)
    writes = sum(1 for _ in psg(chain.from_iterable(call.ports for call in calls)))
    print(f"{len(lifted.blocks)} instructions, {args.frames} frames, {writes} sound writes")


if __name__ == "__main__":
    main()
