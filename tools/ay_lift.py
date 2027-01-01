"""Lift a song of an AY/EMUL file to C and replay its whole length against a Z80 emulator."""

import argparse
from pathlib import Path

from deity_informant_emitc import emit
from deity_informant_z80 import Z80
from deity_informant_z80.corpus import REGISTERS, STATE
from deity_informant_z80.provider import PAIRS
from deity_informant_z80.reference import Machine
import flat_lift
from flat_lift import LIMIT, Call, State
from tqdm import tqdm

from deity_informant import ay
from deity_informant.portable import Program

#: The return address of every call, inside the area the format fills with RET.
STOP = 4
#: The I register the format's player sets.
INTERRUPT_PAGE = 3


def start(song):
    """The registers and RAM the format gives init, which its player calls after DI."""
    values = {name: song.register for name in PAIRS} | {"sp": song.stack, "i": INTERRUPT_PAGE}
    return State(song.image(), REGISTERS.pack(*(values.get(name, 0) for name in STATE)))


def enter(state):
    """Push the return address as the host's CALL does."""
    memory, registers = bytearray(state.memory), list(REGISTERS.unpack(state.registers))
    sp = STATE.index("sp")
    for value in STOP.to_bytes(2, "big"):
        registers[sp] = (registers[sp] - 1) % len(memory)
        memory[registers[sp]] = value
    return State(bytes(memory), REGISTERS.pack(*registers))


def reference(song, count):
    """Run init and ``count`` play calls in the emulator, with undriven port reads."""
    cpu, ports, state = Machine(), [], start(song)

    def read(port):
        ports.append(("in", port, 0xFF))
        return 0xFF

    cpu.set_input_callback(read)
    cpu.set_output_callback(lambda port, value: ports.append(("out", port, value)))
    cpu.set_breakpoint(STOP)
    for entry in (song.init, *[song.play] * count):
        state = enter(state)
        cpu.memory[:] = state.memory
        cpu.registers, cpu.pc, cpu.ticks_to_stop = state.registers, entry, 4 * LIMIT
        while cpu.pc != STOP:
            cpu.run()
            if cpu.halted or not cpu.ticks_to_stop:
                raise ValueError(f"call of {entry:#x} does not return")
        state = State(bytes(cpu.memory), cpu.registers)
        yield Call(entry, STOP, tuple(ports), state)
        ports.clear()


def lift(song, count, *, progress=True):
    """The program whose C form, unchanged, plays init and ``count`` calls like the emulator."""
    if not song.play:
        raise ValueError("the song has no play routine to call")
    calls = list(
        tqdm(reference(song, count), "Emulate", count + 1, unit="call", disable=not progress)
    )
    program = Program(Z80, register_bytes=REGISTERS.size, fetch_bytes=4)
    return flat_lift.lift(program, start(song), calls, enter=enter, progress=progress), calls


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("--song", type=int, default=0, help="zero-based song number")
    parser.add_argument("--calls", type=int, help="play calls, by default the song's length")
    parser.add_argument("-o", "--output", type=Path, help="write the C here, its RAM beside it")
    args = parser.parse_args(argv)
    songs = ay.parse(args.file.read_bytes())
    if not 0 <= args.song < len(songs):
        parser.error(f"the file has {len(songs)} songs")
    song = songs[args.song]
    count = args.calls or song.length
    if not count:
        parser.error("the file gives no length, use --calls")
    program, calls = lift(song, count)
    if args.output:
        args.output.write_text(emit(program.mlir()).source)
        args.output.with_suffix(".ram").write_bytes(song.image())
    writes = sum(kind == "out" for call in calls for kind, _, _ in call.ports)
    print(f"{song.name}: {len(program.blocks)} instructions, {count} calls, {writes} port writes")


if __name__ == "__main__":
    main()
