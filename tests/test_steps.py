"""A loop's counter keeps its value for every read, wherever its step is."""

from itertools import combinations_with_replacement, product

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


def loop(n, way, order, reads, end):
    """Entry ``e<n>``: a loop to constant ``end`` with its step, its test and its ``reads`` in
    ``order``."""
    step, first, _ = STEPS[way]
    test, back = f" CPX #${end:02X}\n", f" BNE loop{n}\n"
    parts = {"step": f" {step}\n", "test": test}
    parts |= {f"read{i}": f" {READS[r]}".replace("done", f"done{n}") for i, r in enumerate(reads)}
    if order[-1] != "test":
        if "out" in reads:
            back = test + back
        else:
            parts["test"], back = f"{test} PHP\n", f" PLP\n{back}"
    body = "".join(parts[x] for x in order)
    return (
        f"e{n}: LDX #${first:02X}\n LDY #$03\nloop{n}:\n{body}{back}done{n}: STX $C001\n"
        " LDA last\n STA $C002\n RTS\n"
    )


def orders(count):
    """Every place of the step and, after it, the test among ``count`` reads."""
    names = [f"read{i}" for i in range(count)]
    for at, test in combinations_with_replacement(range(count + 1), 2):
        yield [*names[:at], "step", *names[at:test], "test", *names[test:]]


@pytest.mark.parametrize("way", STEPS)
@pytest.mark.parametrize("reads", [*product(READS, repeat=1), *product(("load", "beside"), READS)])
def test_a_counter_reads_as_it_is_wherever_it_steps(prefix, tmp_path, way, reads):
    """Every order of the step, the test and the reads runs as the program does."""
    for end in STEPS[way][2]:
        loops = [loop(n, way, order, reads, end) for n, order in enumerate(orders(len(reads)))]
        names = [f"e{n}" for n in range(len(loops))]
        src = "".join(loops) + DATA
        T.check(prefix, tmp_path / str(end), src, [(n, 0) for n in names], entries=tuple(names))
