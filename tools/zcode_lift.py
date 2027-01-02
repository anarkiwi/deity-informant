"""Lift a Z-machine story to C and replay a script of input against the dezorkify machine."""

import argparse
from pathlib import Path

from deity_informant_emitc import emit
from deity_informant_ir import reference as interpreter
from deity_informant_zcode import ZMachine, reference
from deity_informant_zcode.corpus import Case, Story
import flat_lift
from flat_lift import Call, State
import numpy as np

from deity_informant.portable import Program


def record(case):
    """Each run of the story between stops for its host on the reference interpreter of the
    contract, after a check of every turn against the dezorkify machine."""
    provider, calls = ZMachine.of(case.story.version), []

    def execute(memory, registers, entry, host):
        result = interpreter.run(
            provider, memory, registers, entry, reference.HOST, limit=case.steps, inputs=host
        )
        after = State(result.memory, result.registers)
        before = State(memory, registers)
        calls.append(Call(entry, reference.HOST, result.ports, after, before=before))
        return result

    turns = list(reference.replay(case, execute))
    if turns != list(reference.run(case)):
        raise AssertionError(f"the effects of {case.name} differ from the machine")
    return calls


def lift(case, *, progress=True):
    """The program whose C form, unchanged, plays the case's script like the machine."""
    calls = record(case)
    program = Program(ZMachine.of(case.story.version), memory_bytes=len(case.image()))
    return flat_lift.lift(program, calls[0].before, calls, progress=progress), calls


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("story", type=Path)
    parser.add_argument("--script", type=Path, help="a file with a line of input for each turn")
    parser.add_argument("--keys", type=int, default=8, help="answer this many key prompts")
    parser.add_argument("--seed", type=int, default=0, help="seed of the random draws")
    parser.add_argument("-o", "--output", type=Path, help="write the C here, its RAM beside it")
    args = parser.parse_args(argv)
    data = args.story.read_bytes()
    lines = args.script.read_text(encoding="utf8").splitlines() if args.script else ()
    draws = np.random.default_rng(args.seed).integers(0, 1 << 16, 4096, dtype=np.uint16)
    case = Case(
        args.story.name,
        Story(data, {}, data[0]),
        lines=tuple(lines),
        keys=(32,) * args.keys,
        draws=tuple(map(int, draws)),
        limit=flat_lift.LIMIT,
        stack_bytes=1 << 16,
    )
    program, calls = lift(case)
    if args.output:
        args.output.write_text(emit(program.mlir()).source)
        args.output.with_suffix(".ram").write_bytes(calls[0].before.memory)
    writes = sum(kind == "out" for call in calls for kind, _, _ in call.ports)
    print(f"{case.name}: {len(program.blocks)} instructions, {len(calls)} runs, {writes} writes")


if __name__ == "__main__":
    main()
