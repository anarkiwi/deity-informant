"""The layout check passes C that keeps a program's layout and names each way of breaking it."""

import shutil

import numpy as np
import pytest

pytest.importorskip("elftools")
# pylint: disable=wrong-import-position
from deity_informant import layout_check
from deity_informant.layout_check import Filler, Place

pytestmark = pytest.mark.skipif(not shutil.which("gcc"), reason="requires gcc")

KEY = ("m", 0)
SIZE = 32
#: The program's memory: instructions, a table, a counter, a second table and a scratch byte.
T, V, U, S = 4, 8, 9, 13
IMAGE = bytes([0xEA] * 4 + [1, 2, 3, 4] + [0] + [5, 6, 7, 8] + [0] + [0xEA] * 18)
HONEST = """
#include <stdint.h>
uint8_t mem[9] = {1, 2, 3, 4, 0, 5, 6, 7, 8};
void step(void) {
  uint8_t s = ++mem[4];
  mem[s & 3] ^= 0xFF;
  mem[5 + (s & 1) * 2] = s;
}
"""


def step(memory, trace, reads_scratch_first=False, reads_table=False, reads_gap=False):
    """The original program: count, flip an entry of the first table, store the count in an
    even entry of the second through a scratch byte."""
    trace.fetch(KEY, 0)
    if reads_scratch_first:
        trace.load(KEY, S)
    trace.load(KEY, V)
    memory[V] = (memory[V] + 1) & 0xFF
    trace.store(KEY, V)
    trace.store(KEY, S)
    memory[S] = memory[V]
    trace.load(KEY, S)
    at = T + (memory[S] & 3)
    trace.load(KEY, at)
    memory[at] ^= 0xFF
    trace.store(KEY, at)
    at = U + (memory[S] & 1) * 2
    if reads_gap:
        trace.load(KEY, U + 1)
    if reads_table:
        trace.load(KEY, at)
    memory[at] = memory[S]
    trace.store(KEY, at)


MODEL = ("reads_scratch_first", "reads_table", "reads_gap")


def mask(*addresses):
    out = np.zeros(SIZE, bool)
    out[list(addresses)] = True
    return out


CODE = mask(0, 1, 2, 3, *range(14, SIZE))
FACTS = {
    "code": CODE,
    "device": mask(),
    "read": mask(*range(T, T + 4), V, S),
    "written": mask(*range(T, T + 4), V, U, U + 2, S),
}


def run(tmp_path, source, places, calls=6, *, code=CODE, stated=None, **options):
    """The report of C ``source`` with ``places`` after ``calls`` of ``step``."""
    unit = tmp_path / "unit.c"
    unit.write_text(source)
    model = {k: options.pop(k) for k in MODEL if k in options}
    if stated is None:
        stated = layout_check.claims(SIZE, **FACTS)
    program = layout_check.Program(
        units=[unit],
        table=unit,
        places=places,
        spaces={KEY: SIZE},
        claims={KEY: stated},
        code={KEY: code},
        device={KEY: FACTS["device"]},
        **options,
    )

    def drive(lib, trace):
        memory = bytearray(IMAGE)
        yield layout_check.Boundary({KEY: np.frombuffer(memory, np.uint8)}, "start")
        for _ in range(calls):
            trace.call()
            lib.step()
            step(memory, trace, **model)
            yield layout_check.Boundary({KEY: np.frombuffer(memory, np.uint8)})

    return layout_check.check(program, drive, tmp_path)


def whole(expr="mem"):
    return [Place(expr, 0, *KEY, T, 9)]


def test_kept_layout_passes(tmp_path):
    report = run(tmp_path, HONEST, whole()).verify()
    assert report.stored == 9 and report.boundaries == 7
    assert report.omitted == {
        "code": 22,
        "untouched": 0,
        "folded": 0,
        "promoted": 1,
        "dead": 0,
        "device": 0,
    }
    assert not report.stale["dead"] and not report.compiler and not report.elided


MOVED = """
#include <stdint.h>
uint8_t mem[9] = {5, 6, 7, 8, 0, 1, 2, 3, 4};
void step(void) {
  uint8_t s = ++mem[4];
  mem[5 + (s & 3)] ^= 0xFF;
  mem[(s & 1) * 2] = s;
}
"""
SPLIT = """
#include <stdint.h>
uint8_t t[4] = {1, 2, 3, 4};
uint8_t v;
uint8_t u[4] = {5, 6, 7, 8};
void step(void) {
  uint8_t s = ++v;
  t[s & 3] ^= 0xFF;
  u[(s & 1) * 2] = s;
}
"""
COPIED = HONEST.replace("void step", "uint8_t shadow[4] = {1, 2, 3, 4};\nvoid step")
MIRRORED = COPIED.replace("mem[s & 3] ^= 0xFF;", "mem[s & 3] ^= 0xFF;\n  shadow[s & 3] ^= 0xFF;")
PACKED = """
#include <stdint.h>
uint8_t mem[7] = {1, 2, 3, 4, 0, 5, 7};
void step(void) {
  uint8_t s = ++mem[4];
  mem[s & 3] ^= 0xFF;
  mem[5 + (s & 1)] = s;
}
"""
LANE = [Place("mem", 0, *KEY, T, 5), Place("mem", 5, *KEY, U, 2, 2)]


@pytest.mark.parametrize(
    "source, places, rule, where",
    [
        (
            MOVED,
            [Place("mem", 0, *KEY, U, 4), Place("mem", 4, *KEY, V, 1), Place("mem", 5, *KEY, T, 4)],
            "moved",
            [T + 3, V],
        ),
        (
            SPLIT,
            [Place("t", 0, *KEY, T, 4), Place("v", 0, *KEY, V, 1), Place("u", 0, *KEY, U, 4)],
            "split",
            [T + 3, V],
        ),
        (COPIED, [*whole(), Place("shadow", 0, *KEY, T, 4)], "copied", [T, T + 1, T + 2, T + 3]),
        (
            MIRRORED,
            [*whole(), Place("shadow", 0, *KEY, T, 4)],
            "mirrored",
            [T, T + 1, T + 2, T + 3],
        ),
        (PACKED, LANE, "packed", [U]),
        (HONEST, [*whole(), Place("mem", 8, *KEY, 20, 1)], "aliased", [U + 3, 20]),
    ],
)
def test_broken_placement_fails_with_its_reason(tmp_path, source, places, rule, where):
    report = run(tmp_path, source, places)
    assert report.where(rule)[: len(where)] == where
    assert not set(report.rules) & {"moved", "split", "copied", "mirrored", "packed"} - {rule}
    with pytest.raises(layout_check.LayoutError, match=rule):
        report.verify()


def test_copy_that_goes_stale_also_fails_the_comparison(tmp_path):
    report = run(tmp_path, COPIED, [*whole(), Place("shadow", 0, *KEY, T, 4)])
    assert report.rules == ["copied", "running"]
    assert report.where("running") == [T, T + 1, T + 2, T + 3]


def test_lane_is_legal_over_instruction_bytes_only(tmp_path):
    over = mask(U + 1) | CODE
    facts = {**FACTS, "code": over}
    stated = layout_check.claims(SIZE, **facts)
    run(tmp_path, PACKED, LANE, code=over, stated=stated).verify()
    assert run(tmp_path, PACKED, LANE).rules == ["packed"]


BOUNDED = """
#include <stdint.h>
DECLARED
void step(void) {
  uint8_t s = ++low[4];
  low[s & 3] ^= 0xFF;
  if (s & 1)
    high = s;
  else
    low[5] = s;
}
"""
APART = "uint8_t low[6] = {1, 2, 3, 4, 0, 5};\nuint8_t high = 7;"
GROUPED = """struct { uint8_t low[6]; uint8_t high; } both = {{1, 2, 3, 4, 0, 5}, 7};
#define low both.low
#define high both.high"""


@pytest.mark.parametrize("declared", [APART, GROUPED])
def test_unstored_byte_that_nothing_touches_bounds_two_objects(tmp_path, declared):
    """Stored neighbours share an object, and a byte between two objects needs its reason."""
    source = BOUNDED.replace("DECLARED", declared)
    places = [Place("low", 0, *KEY, T, 6), Place("high", 0, *KEY, U + 2, 1)]
    run(tmp_path, source, places).verify()
    report = run(tmp_path, source, places, reads_gap=True)
    assert report.rules == ["untouched"] and report.where("untouched") == [U + 1]


@pytest.mark.parametrize(
    "extra, options, rule",
    [
        ("uint8_t extra[3];", {}, "undescribed"),
        ("static uint8_t hidden[2]; uint8_t *peek(void) { return hidden; }", {}, "undescribed"),
        ("uint16_t wide[2];", {"places": [Place("wide", 0, *KEY, 20, 2)]}, "uncovered"),
        ('const char *text(void) { return "literal"; }', {}, "anonymous"),
        ("uint8_t map[2] = {1, 0};", {"exempt": {"map": "derived"}}, "writable"),
        ("uint8_t pad[2] = {0, 1};", {"filler": [Filler("pad", 0, 2)]}, "filler"),
        ("", {"exempt": {"mem": "host"}}, "described"),
        ("", {"places": [Place("mem", 0, *KEY, SIZE - 1, 2)]}, "table"),
    ],
)
def test_every_c_object_is_accounted_for(tmp_path, extra, options, rule):
    places = [*whole(), *options.pop("places", [])]
    report = run(tmp_path, HONEST + extra, places, **options)
    assert rule in report.rules


def test_exempt_objects_are_reported_with_their_reason(tmp_path):
    extra = "const uint8_t map[2] = {1, 0}; uint8_t regs[3]; uint8_t pad[2];"
    report = run(
        tmp_path,
        HONEST + extra,
        whole(),
        exempt={"map": "derived", "regs": "state"},
        filler=[Filler("pad", 0, 2)],
    ).verify()
    assert report.exempt == {"map": ("derived", 2), "regs": ("state", 3)}
    with pytest.raises(ValueError, match="not a reason"):
        run(tmp_path, HONEST, whole(), exempt={"mem": "unknown"})


def test_start_image_is_compared(tmp_path):
    report = run(tmp_path, HONEST.replace("{1, 2, 3, 4, 0", "{1, 2, 9, 4, 0"), whole())
    assert "start" in report.rules and report.where("start") == [T + 2]
    assert "start" in str(report.findings[0]) and "0x6" in str(report.findings[0])


def test_dropped_store_is_stale_only_while_nothing_reads_it(tmp_path):
    source = HONEST.replace("  mem[5 + (s & 1) * 2] = s;\n", "")
    report = run(tmp_path, source, whole()).verify()
    assert report.stale == {"promoted": 0, "dead": 2}
    report = run(tmp_path, source, whole(), reads_table=True)
    assert report.rules == ["running"] and report.where("running") == [U, U + 2]


def test_missing_bytes_need_a_reason_the_reference_bears_out(tmp_path):
    assert run(tmp_path, HONEST, whole(), reads_scratch_first=True).rules == ["promoted"]
    unlisted = layout_check.claims(SIZE, **FACTS)
    unlisted[S] = 0
    assert run(tmp_path, HONEST, whole(), stated=unlisted).where("unlisted") == [S]
    for reason, address in (("code", S), ("untouched", 0), ("folded", S), ("dead", S)):
        wrong = layout_check.claims(SIZE, **FACTS)
        wrong[address] = list(layout_check.REASONS).index(reason) + 1
        assert run(tmp_path, HONEST, whole(), stated=wrong).where(reason) == [address]
    device = layout_check.claims(SIZE, **{**FACTS, "device": mask(20)})
    assert run(tmp_path, HONEST, whole(), stated=device).where("device") == [20]


def test_bank_is_part_of_a_place(tmp_path):
    other = ("m", 1)
    unit = tmp_path / "unit.c"
    unit.write_text("#include <stdint.h>\nuint8_t low[2] = {1, 2};\nuint8_t high[2] = {3, 4};\n")
    none = np.zeros(4, bool)
    stated = layout_check.claims(4, code=none, device=none, read=none, written=none)
    program = layout_check.Program(
        units=[unit],
        table=unit,
        places=[Place("low", 0, *KEY, 0, 2), Place("high", 0, *other, 0, 2)],
        spaces={KEY: 4, other: 4},
        claims={KEY: stated, other: stated},
        code={KEY: none, other: none},
        device={KEY: none, other: none},
    )
    memory = {KEY: np.array([1, 2, 0, 0], np.uint8), other: np.array([3, 4, 0, 0], np.uint8)}
    report = layout_check.check(
        program, lambda lib, trace: [layout_check.Boundary(memory)], tmp_path
    ).verify()
    assert report.stored == 4 and report.omitted["untouched"] == 4
