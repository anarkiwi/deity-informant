"""Lift a tune of an SNDH file to C and replay its whole length against a 68000 emulator."""

import argparse
from contextlib import contextmanager
from pathlib import Path

from deity_informant_68000 import FETCH_BYTES, M68000, Registers
from deity_informant_emitc import emit
import flat_lift
from flat_lift import Call, State
from machine68k import CPUType, Machine, Register
import retrochipmap
from tqdm import tqdm

from deity_informant import sndh
from deity_informant.portable import Program

PAGE, PAGES = 0x10000, 0x100
#: The return address of every call, the handler of every exception and the tune's load address,
#: above the operating system's variables. The stack is at the end of the RAM, which has room
#: for it.
STOP, HANDLER, LOAD, STACK = 0x7F8, 0x7FA, 0x800, 0x1000
#: Where the vectors start and end.
VECTORS = 0x08, 0x400
#: The opcode that returns to the host, numbered from the first.
TRAP = 0xA000
#: The start of the ST's devices. What else lies past the RAM is not one.
((DEVICES, _),) = retrochipmap.machine("atarist").spaces["memory"].volatile
#: What a call may take, ten seconds of an 8 MHz processor.
CYCLES = 80_000_000
SELECT, DATA = 0xFF8800, 0xFF8802
#: A timer's enable and mask registers and their bit, and its control register and bits.
TIMERS = {
    "A": (0xFFFA07, 0xFFFA13, 0x20, 0xFFFA19, 0x0F),
    "B": (0xFFFA07, 0xFFFA13, 0x01, 0xFFFA1B, 0x0F),
    "C": (0xFFFA09, 0xFFFA15, 0x20, 0xFFFA1D, 0x70),
    "D": (0xFFFA09, 0xFFFA15, 0x10, 0xFFFA1D, 0x07),
}


def start(song, tune):
    """RAM with the file's data, and the registers that call for ``tune``."""
    memory = bytearray(-(-(LOAD + len(song.data) + STACK) // PAGE) * PAGE)
    first, end = VECTORS
    memory[first:end] = HANDLER.to_bytes(4, "big") * ((end - first) // 4)
    for number, address in enumerate((STOP, HANDLER)):
        memory[address : address + 2] = (TRAP + number).to_bytes(2, "big")
    memory[LOAD : LOAD + len(song.data)] = song.data
    registers = Registers(d=(tune, *[0] * 7), a=(*[0] * 7, len(memory)))
    return State(bytes(memory), registers.pack())


def enter(state):
    """Push the return address as the host's JSR does."""
    registers, memory = Registers.unpack(state.registers), bytearray(state.memory)
    stack = registers.a[7] - 4
    memory[stack : stack + 4] = STOP.to_bytes(4, "big")
    return State(bytes(memory), registers._replace(a=(*registers.a[:7], stack)).pack())


class _Devices:
    """Device registers that read as last written, the sound chip's by selection. ``accesses``
    has every byte access past the RAM."""

    def __init__(self, machine):
        self.machine = machine
        self.held, self.sound, self.accesses = {}, {}, []

    def _rereads(self, code):
        """Whether the instruction is one whose read before its write Musashi omits: CLR, Scc
        and MOVE from SR."""
        clears = code & 0xFF00 == 0x4200 and code & 0xC0 != 0xC0
        return clears or code & 0xFFC0 == 0x40C0 or code & 0xF0C0 == 0x50C0

    def _low_first(self, code):
        """Whether the 68000 writes a long's low word first, which Musashi does not model: all
        but MOVE and MOVEM do, and those to a predecremented address."""
        if code >> 12 == 2:
            return code >> 6 & 7 == 4
        return code & 0xFB80 != 0x4880 or code >> 3 & 7 == 4

    def read(self, address, width):
        value = 0
        for at in range(address, address + width):
            if at == SELECT:
                byte = self.sound.get(self.held.get(SELECT), 0xFF)
            else:
                byte = self.held.get(at, 0)
            self.accesses.append(("in", at, byte))
            value = value << 8 | byte
        return value

    def write(self, address, value, width):
        code = self.machine.cpu.r_reg(Register.IR)
        if self._rereads(code):
            self.read(address, width)
        cells = list(enumerate(value.to_bytes(width, "big"), address))
        if width == 4 and self._low_first(code):
            cells = cells[2:] + cells[:2]
        for at, byte in cells:
            self.accesses.append(("out", at, byte))
            self.held[at] = byte
            if at == DATA:
                self.sound[self.held.get(SELECT)] = byte

    def map(self, first):
        """Answer for every page from ``first``."""
        memory = self.machine.mem
        readers = [lambda at, n=n: self.read(at, n) for n in (1, 2, 4)]
        writers = [lambda at, value, n=n: self.write(at, value, n) for n in (1, 2, 4)]
        memory.set_special_range_read_funcs(first * PAGE, PAGES - first, *readers)
        memory.set_special_range_write_funcs(first * PAGE, PAGES - first, *writers)

    def timers(self):
        """The timers whose interrupts are on."""
        return [
            name
            for name, (enable, mask, bit, control, mode) in TIMERS.items()
            if self.held.get(enable, 0) & self.held.get(mask, 0) & bit
            and self.held.get(control, 0) & mode
        ]


@contextmanager
def _machine(size):
    """A 68000 with ``size`` bytes of RAM and a function that runs a call and says how it ended."""
    machine = Machine(CPUType.M68000, size >> 10)
    ends = [machine.create_execute_end(how) for how in ("return", "exception")]
    traps = [machine.traps.alloc(lambda _code, _pc, end=end: end) for end in ends]
    if traps != list(range(len(ends))):
        raise RuntimeError("another 68000 is in use")

    def run(state, entry):
        machine.mem.w_block(0, state.memory)
        registers = Registers.unpack(state.registers)
        machine.cpu.w_reg(Register.SR, registers.sr)
        machine.cpu.w_reg(Register.USP, registers.usp)
        for number, value in enumerate((*registers.d, *registers.a)):
            machine.cpu.w_reg(number, value)
        machine.cpu.w_reg(Register.PC, entry)
        end = machine.execute(CYCLES).result
        memory = machine.mem.r_block(0, size)
        values = [machine.cpu.r_reg(number) for number in range(16)]
        status = machine.cpu.r_reg(Register.USP), machine.cpu.r_reg(Register.SR)
        after = Registers(tuple(values[:8]), tuple(values[8:]), *status)
        return end and end.desc, State(memory, after.pack())

    try:
        yield machine, run
    finally:
        for trap in traps:
            machine.traps.free(trap)
        machine.cleanup()


def _check(devices, how, entry):
    """Refuse a call that a lift does not model."""
    if how != "return":
        raise ValueError(f"call of {entry:#x} {'takes an exception' if how else 'does not return'}")
    outside = [at for _, at, _ in devices.accesses if at < DEVICES]
    if outside:
        raise ValueError(f"the tune uses {outside[0]:#x}, which is neither RAM nor a device")
    if timers := devices.timers():
        raise ValueError(f"the tune needs the interrupts of timer {', '.join(timers)}")


def reference(state, count):
    """Yield init and ``count`` play calls from ``state`` in the emulator."""
    with _machine(len(state.memory)) as (machine, run):
        devices = _Devices(machine)
        devices.map(len(state.memory) // PAGE)
        reached = set()
        machine.cpu.set_instr_hook_callback(reached.add)
        for entry in (LOAD, *[LOAD + 8] * count):
            known = len(reached)
            how, state = run(enter(state), entry)
            _check(devices, how, entry)
            yield Call(entry, STOP, tuple(devices.accesses), state, len(reached) > known)
            devices.accesses.clear()


def program(state):
    """An empty program for ``state`` whose accesses past the RAM go to the host."""
    return Program(
        M68000,
        register_bytes=len(state.registers),
        fetch_bytes=FETCH_BYTES,
        address_bits=24,
        memory_bytes=len(state.memory),
    )


def lift(song, tune, count, *, progress=True):
    """The program whose C form, unchanged, plays init and ``count`` calls like the emulator."""
    state = start(song, tune)
    steps = reference(state, count)
    calls = list(tqdm(steps, "Emulate", count + 1, unit="call", disable=not progress))
    return flat_lift.lift(program(state), state, calls, enter=enter, progress=progress), calls


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--tune", type=int, help="tune number from 1, by default the file's")
    parser.add_argument("--calls", type=int, help="play calls, by default the tune's length")
    parser.add_argument("-o", "--output", type=Path, help="write the C here, its RAM beside it")
    args = parser.parse_args(argv)
    song = sndh.parse(args.file.read_bytes())
    tune = song.default if args.tune is None else args.tune
    if not 1 <= tune <= len(song.lengths):
        parser.error(f"the file has {len(song.lengths)} tunes")
    count = args.calls or song.lengths[tune - 1]
    if not count:
        parser.error("the file gives no length, use --calls")
    lifted, calls = lift(song, tune, count)
    if args.output:
        args.output.write_text(emit(lifted.mlir()).source)
        args.output.with_suffix(".ram").write_bytes(start(song, tune).memory)
    writes = sum(kind == "out" for call in calls for kind, _, _ in call.ports)
    print(f"{song.title}: {len(lifted.blocks)} instructions, {count} calls, {writes} device writes")


if __name__ == "__main__":
    main()
