"""Lift a song of an AY/EMUL file to C and replay its whole length against a Z80 emulator."""

import argparse
from contextlib import suppress
from pathlib import Path
from typing import NamedTuple

from deity_informant_emitc import emit
from deity_informant_z80 import Z80
from deity_informant_z80.corpus import REGISTERS
from deity_informant_z80.provider import PAIRS
from tqdm import tqdm
from z80 import Z80Machine

from deity_informant import ay
from deity_informant.portable import Program, Unlifted
from deity_informant.portable_replay import compiled

#: The return address of every call, inside the area the format fills with RET.
STOP = 4
LIMIT = 1_000_000
#: Calls interpreted to collect encodings each time the compiled program lacks one.
WINDOW = 16


class State(NamedTuple):
    memory: bytes
    registers: bytes


class Call(NamedTuple):
    """One reference call: its entry, ordered port accesses and the state it leaves."""

    entry: int
    ports: tuple
    after: State


def start(song):
    """The registers and RAM the format gives init."""
    values = {name: song.register for name in PAIRS} | {"sp": song.stack}
    return State(song.image(), REGISTERS.pack(*(values[name] for name in PAIRS)))


def enter(state):
    """Push the return address as the host's CALL does."""
    memory, registers = bytearray(state.memory), list(REGISTERS.unpack(state.registers))
    sp = PAIRS.index("sp")
    for value in STOP.to_bytes(2, "big"):
        registers[sp] = (registers[sp] - 1) % len(memory)
        memory[registers[sp]] = value
    return State(bytes(memory), REGISTERS.pack(*registers))


def reference(song, count):
    """Run init and ``count`` play calls in the emulator, with undriven port reads."""
    cpu, ports, state = Z80Machine(), [], start(song)

    def read(port):
        ports.append(("in", port, 0xFF))
        return 0xFF

    cpu.set_input_callback(read)
    cpu.set_output_callback(lambda port, value: ports.append(("out", port, value)))
    cpu.set_breakpoint(STOP)
    for entry in (song.init, *[song.play] * count):
        state = enter(state)
        cpu.memory[:] = state.memory
        for name, value in zip(PAIRS, REGISTERS.unpack(state.registers), strict=True):
            setattr(cpu, name, value)
        cpu.pc, cpu.ticks_to_stop = entry, 4 * LIMIT
        while cpu.pc != STOP:
            cpu.run()
            if cpu.halted or not cpu.ticks_to_stop:
                raise ValueError(f"call of {entry:#x} does not return")
        registers = REGISTERS.pack(*(getattr(cpu, name) for name in PAIRS))
        state = State(bytes(cpu.memory), registers)
        yield Call(entry, tuple(ports), state)
        ports.clear()


def replay(run, state, calls, **options):
    """Check ``calls`` in order from ``state``. Return how many ran before an unlifted one."""
    for n, call in enumerate(calls):
        inputs = bytes(value for kind, _, value in call.ports if kind == "in")
        try:
            got = run(*enter(state), call.entry, STOP, limit=LIMIT, inputs=inputs, **options)
        except Unlifted:
            return n
        if (got.ports, got.memory, got.registers) != (call.ports, *call.after):
            raise AssertionError(f"lift differs from the emulator in call {n} of {call.entry:#x}")
        state = call.after
    return len(calls)


def lift(song, count, *, progress=True):
    """The program whose C form, unchanged, plays init and ``count`` calls like the emulator."""
    if not song.play:
        raise ValueError("the song has no play routine to call")
    calls = list(
        tqdm(reference(song, count), "Emulate", count + 1, unit="call", disable=not progress)
    )
    states = [start(song), *(call.after for call in calls)]
    program = Program(Z80, register_bytes=REGISTERS.size, fetch_bytes=4)
    done = 0
    with tqdm(total=len(calls), desc="Lift", unit="call", disable=not progress) as tally:
        while done < len(calls):
            replay(program.run, states[done], calls[done : done + WINDOW], discover=True)
            # Code no call has run is a convenience: where it cannot be lifted it stays a trap.
            with suppress(NotImplementedError):
                program.discover(states[done].memory, tuple(program.blocks), stops=[STOP])
            with compiled(program) as runner:
                done = replay(runner.run, states[0], calls)
            tally.update(done - tally.n)
    return program, calls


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
