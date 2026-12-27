"""A loop's counter keeps its value for every read, wherever its step is."""

from itertools import product

import pytest

import test_cgen as T
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

pytestmark = T.pytestmark

#: What a pass does: an access at the counter, the counter as data, kept for after the loop,
#: passed to a call, beside a second position, or an early way out that returns it.
READS = {
    "load": "LDA t,X\n STA $C000\n",
    "count": "INC t,X\n",
    "data": "TXA\n STA $C000\n",
    "store": "TXA\n STA t,X\n",
    "kept": "STX last\n LDA t,X\n STA $C000\n",
    "call": "JSR sub\n",
    "beside": "LDA t,Y\n STA $C000\n DEY\n",
    "out": "LDA t,X\n CMP #$44\n BEQ done\n STA $C000\n",
}
DATA = "sub: LDA t,X\n STA $C003\n RTS\nlast: .byte 0\nt: .byte $11,$22,$33,$44,$55,$66\nend:\n"
STEPS = {"down": ("DEX", 4, (0, 1, 2)), "up": ("INX", 0, (4, 3, 2))}


def loop(way, order, reads):
    """A loop whose step stands at ``step`` in ``order`` among ``reads`` and its test, against
    each of three constants in turn."""
    step, first, ends = STEPS[way]
    out = "entry: JSR e0\n JSR e1\n JMP e2\n"
    for n, end in enumerate(ends):
        parts = {"step": f" {step}\n", "test": f" CPX #${end:02X}\n PHP\n"}
        parts |= {f"read{i}": f" {READS[r]}" for i, r in enumerate(reads)}
        body = "".join(parts[x] for x in order).replace("done", f"done{n}")
        tail = f" PLP\n BNE loop{n}\n" if order[-1] != "test" else f" BNE loop{n}\n"
        body = body if order[-1] != "test" else body.removesuffix(" PHP\n")
        if "out" in reads:
            body, tail = body.replace(" PHP\n", ""), f" CPX #${end:02X}\n BNE loop{n}\n"
        out += f"e{n}: LDX #${first:02X}\n LDY #$03\nloop{n}:\n{body}{tail}done{n}: STX $C001\n"
        out += " LDA last\n STA $C002\n RTS\n"
    return out + DATA


@pytest.mark.parametrize("way", STEPS)
@pytest.mark.parametrize("reads", [*product(READS, repeat=1), *product(("load", "beside"), READS)])
def test_a_counter_reads_as_it_is_wherever_it_steps(prefix, tmp_path, way, reads):
    """Every order of the step, the test and the reads runs as the program does."""
    names = [f"read{i}" for i in range(len(reads))]
    for n, at in enumerate(range(len(names) + 1)):
        for tested in range(at, len(names) + 1):
            order = [*names[:at], "step", *names[at:tested], "test", *names[tested:]]
            calls = T.entry_calls([0], 3)
            where = tmp_path / f"{n}.{tested}"
            where.mkdir()
            T.check(prefix, where, loop(way, order, reads), calls)
