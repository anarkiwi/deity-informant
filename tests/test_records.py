"""The numbers of records passed beside their byte offsets (``cgen/records.py``)."""

import re

import pytest

import synthdev
import test_cgen as T
from deity_informant.cgen import harness

STRIDE = 7


@pytest.fixture(name="prefix", scope="module")
def fixture_prefix():
    """The command prefix running the LLVM tools; skips without them."""
    prefix = T.cgen.mlir.runner(build=True)
    if prefix is None:
        pytest.skip("needs mlir-opt or Docker")
    return prefix


#: Records apart in memory, reached through two calls by the offset a loop counts down, and
#: once by a constant one.
PASSED = """
entry:  LDX #14
next:   JSR relay
        TXA
        SEC
        SBC #7
        TAX
        BPL next
        LDX #7
relay:  INC $3000,X
        JSR rec
        RTS
rec:    LDA $3001,X
        CLC
        ADC $3000,X
        STA $3001,X
        {raw}
        RTS
end:
"""
RAW = {"offset used": "STA $C000,X", "offset unused": "STA $C000"}


@pytest.mark.parametrize("raw", RAW)
def test_a_number_goes_down_calls_beside_the_offset(prefix, tmp_path, raw):
    """Every function takes the number of the record; the offset only what still needs it."""
    c, _, info = T.check(prefix, tmp_path, PASSED.format(raw=RAW[raw]), T.entry_calls([0], 6))
    assert "/" not in c and re.search(r"V0_f01\[v\d+\] \+= ", c), c
    rows = info["provenance"]["indices"]
    assert rows and all(r["inputs"] == [0, 7, 14] and r["stride"] == STRIDE for r in rows)
    kept = raw == "offset used"
    assert {r["raw"] for r in rows} == {kept}
    calls = re.findall(r"^  +f\d+\((.*)\);", c, re.M)
    assert calls and {len(x.split(",")) for x in calls} == {1 + kept}


UNEVEN = """
entry:  LDX #0
        JSR rec
        LDX #7
        JSR rec
        LDX #{last}
rec:    INC $3000,X
        LDA $3000,X
        STA $C000,X
        RTS
end:
"""


@pytest.mark.parametrize("last, fields", [(14, True), (15, False)])
def test_only_evenly_spaced_offsets_count_records(prefix, tmp_path, last, fields):
    src = UNEVEN.format(last=last)
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls([0], 4))
    assert bool(info["provenance"]["indices"]) == fields
    assert bool(re.search(r"V0_f00\[v\d+\]", c)) == fields


VOICES = f"""
entry:  LDX #0
        JSR rec
        LDX #7
        JSR rec
        LDX #14
rec:    INC $3000,X
        LDA $3000,X
        STA ${synthdev.TONE + 4:04X},X
        STA ${synthdev.TONE + 5:04X},X
        RTS
end:
"""


@pytest.mark.parametrize("compact", [True, False])
def test_a_voices_registers_and_fields_go_by_its_number(prefix, tmp_path, compact):
    """The registers of a voice take its number and name the fields it picks."""
    img, labels, loaded = T.assemble(VOICES)
    vol = [(synthdev.TONE, synthdev.TONE + 0x100)]
    entries = [(labels["entry"], "entry")]
    kw = {"loaded": loaded, "header": "t.h", "prefix": prefix, "devices": synthdev.MODEL}
    c, h, info = T.cgen.translate(img, entries, vol, compact=compact, **kw)
    if compact:
        assert "const uint8_t cgen_stride_7[3] = {0, 7, 0xE};" in c
        assert c.count("cgen_stride_7[k]") == 2
    assert re.search(r"io_write\(TONE_V_CTRL\((v\d+)\), .*\);\n +io_write\(TONE_V_AD\(\1\)", c), c
    assert "tone_v_state0_f00[v1] = " in c and "V0_f00" not in c
    [row] = info["provenance"]["indices"]
    assert row["registers"] == ["TONE_V_AD", "TONE_V_CTRL"] and not row["raw"]
    lib = T.compiled(tmp_path, c, h)
    assert harness.replay(lib, img, {"entry": labels["entry"]}, T.entry_calls([0], 6), vol)


UNBOUNDED = """
entry:  LDX #0
        LDY #2
next:   INC $3000,X
        LDA $3000,X
        STA $C000
        TXA
        CLC
        ADC #7
        TAX
        DEY
        BPL next
        RTS
end:
"""
DOWNWARD = UNBOUNDED.replace("LDX #0", "LDX #14").replace("CLC\n        ADC", "SEC\n        SBC")
DOUBLED = """
entry:  AND #3
        ASL A
        TAX
        INC $3000,X
        LDA $3000,X
        STA $C000
        RTS
end:
"""


@pytest.mark.parametrize("src", [UNBOUNDED, DOWNWARD, DOUBLED], ids=["up", "down", "doubled"])
def test_an_offset_no_loop_bounds_or_a_shift_makes_is_not_divided(prefix, tmp_path, src):
    """A field goes by the number of an offset another counter ends, one that goes down past
    0 wrapped to the element, and of a doubled byte."""
    c, _, info = T.check(prefix, tmp_path, src, T.entry_calls(range(4), 3))
    index = r"\(uint8_t\)\(v\d+ \+ 2\)" if src is DOWNWARD else r"v\d+"
    assert re.search(rf"V0_f00\[{index}\]", c) and "/" not in c, c
    assert len(info["state"]["vars"]) == (4 if src is DOUBLED else 3)


SKIPPED = """
entry:  LDX #0
        JSR rec
        LDX #1
        JSR rec
        LDX #2
rec:    CPX #1
        BEQ out
        INC $3000,X
        LDA $3000,X
        STA $C000,X
out:    RTS
end:
"""


def test_an_index_that_skips_an_element_counts_no_records(prefix, tmp_path):
    """An access made for 0 and 2 of 0, 1 and 2 is one of an array, not of records apart."""
    c, _, _ = T.check(prefix, tmp_path, SKIPPED, T.entry_calls([0], 4))
    assert "V0_f00" not in c and "/" not in c, c
