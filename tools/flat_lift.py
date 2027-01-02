"""Lift the calls a reference emulator recorded into one flat program that replays them in C."""

from contextlib import suppress
from typing import NamedTuple

from tqdm import tqdm

from deity_informant.portable import Unlifted
from deity_informant.portable_replay import compiled

#: Instructions a call may take. A Vectrex frame that plays speech takes over a million.
LIMIT = 5_000_000
#: Calls interpreted to collect encodings each time the compiled program lacks one.
WINDOW = 16


class State(NamedTuple):
    memory: bytes
    registers: bytes


class Call(NamedTuple):
    """One reference call: its bounds, ordered device accesses and the state it leaves,
    whether the emulator saw it reach code that no earlier call did, and the state it starts
    from where the host replaced the one the call before left."""

    entry: int
    stop: int
    ports: tuple
    after: State
    fresh: bool = False
    before: State | None = None


def _same(state):
    return state


def _masked(registers, defined):
    return bytes(a & b for a, b in zip(registers, defined)) if defined else registers


def replay(run, state, calls, *, enter=_same, defined=None, **options):
    """Check ``calls`` in order from ``state``. Return how many ran before an unlifted one.

    ``enter`` is what the host does to the state before each call. ``defined`` masks the register
    bits the processor defines, by default all of them.
    """
    for n, call in enumerate(calls):
        inputs = bytes(value for kind, _, value in call.ports if kind == "in")
        try:
            begin = enter(call.before or state)
            got = run(*begin, call.entry, call.stop, limit=LIMIT, inputs=inputs, **options)
        except Unlifted:
            return n
        registers, expected = (_masked(state.registers, defined) for state in (got, call.after))
        if (got.ports, got.memory, registers) != (call.ports, call.after.memory, expected):
            raise AssertionError(f"lift differs from the emulator in call {n} of {call.entry:#x}")
        state = call.after
    return len(calls)


def lift(program, state, calls, *, progress=True, **options):
    """Extend ``program`` until its C form, unchanged, replays every call from ``state``.

    The options are those of :func:`replay`.
    """
    states = [state, *(call.after for call in calls)]
    stops = {call.stop for call in calls}
    for before, call in zip(states, calls):
        if call.fresh:
            replay(program.run, before, [call], discover=True, **options)
    done = 0
    with tqdm(total=len(calls), desc="Lift", unit="call", disable=not progress) as tally:
        while done < len(calls):
            window = calls[done : done + WINDOW]
            replay(program.run, states[done], window, discover=True, **options)
            # Code no call has run is a convenience: where it cannot be lifted it stays a trap.
            with suppress(NotImplementedError):
                program.discover(states[done].memory, tuple(program.blocks), stops=stops)
            with compiled(program) as runner:
                start, done = done, done + replay(runner.run, states[done], calls[done:], **options)
                if start and done == len(calls):
                    done = replay(runner.run, state, calls, **options)
            tally.update(done - tally.n)
    return program
