"""Words kept as two byte arrays: which arrays pair, and the accessors that read and write them."""

import pytest
import test_cgen as T
from test_certified import both, plays
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_playloop import VOICES
from awhbitahl import runfacts
from pycparser import CParser
from deity_informant import cgen
from deity_informant.cgen import cnodes as cn, lookaside

TYPES = "typedef unsigned short uint16_t; typedef unsigned char uint8_t; "


def rewritten(text, arrays):
    """The statements of ``text`` after the pass over its ``arrays``, without white space."""
    nodes = [CParser().parse(f"{TYPES}void f(void) {{{text}}}").ext[-1]]
    words = lookaside.pairs(nodes, set(arrays))
    to = lookaside.names(words)
    cn.rename(nodes, to)
    (out,) = lookaside.access(nodes, {to[l]: to[h] for l, h in words.items()})
    return ["".join(cn.Printer([]).visit(s).split()) for s in out.body.block_items]


JOIN = "x = ((uint16_t)b[i] << 8) | a[i];"
WORD = "x=word(a0,i)"


@pytest.mark.parametrize(
    "text, want",
    [
        (JOIN, [WORD]),
        (JOIN + "a[i] = x; b[i] = x >> 8;", [WORD, "word_set(a0,i,x)"]),
        (JOIN + "b[i] = x >> 8; a[i] = x;", [WORD, "word_set(a0,i,x)"]),
        (JOIN + "uint8_t h = x >> 8; a[i] = x; b[i] = h;", [WORD, "word_set(a0,i,x)"]),
        (
            JOIN + "uint8_t h = x >> 8; g(x); a[i] = x; b[i] = h;",
            [WORD, "g(x)", "word_set(a0,i,x)"],
        ),
        (
            JOIN + "uint8_t h = x >> 8; x = y; a[i] = x; b[i] = h;",
            [WORD, "uint8_th=x>>8", "x=y", "a0_lo[i]=x", "a0_hi[i]=h"],
        ),
        (JOIN + "a[i] = x; b[j] = x >> 8;", [WORD, "a0_lo[i]=x", "a0_hi[j]=x>>8"]),
        (JOIN + "a[i] = x; b[i] = y >> 8;", [WORD, "a0_lo[i]=x", "a0_hi[i]=y>>8"]),
        (JOIN + "a[i] = x; g(); b[i] = x >> 8;", [WORD, "a0_lo[i]=x", "g()", "a0_hi[i]=x>>8"]),
        ("x = ((uint16_t)b[i] << 8) | a[j];", ["x=((uint16_t)b[i]<<8)|a[j]"]),
        ("x = ((uint16_t)b[g()] << 8) | a[g()];", ["x=((uint16_t)b[g()]<<8)|a[g()]"]),
    ],
)
def test_only_the_two_halves_of_one_entry_are_a_word(text, want):
    """Halves at one index with nothing between are an access of the word; any others stay
    the byte accesses they are."""
    assert rewritten(text, "ab") == want


def test_a_high_byte_read_again_keeps_its_variable():
    """The variable a stored high byte is held in goes only where nothing else reads it."""
    text = JOIN + "uint8_t h = x >> 8; a[i] = x; b[i] = h; y = h;"
    assert rewritten(text, "ab") == [WORD, "uint8_th=x>>8", "word_set(a0,i,x)", "y=h"]


def test_an_array_with_two_partners_is_no_half():
    """An array joined with two others is a half of neither; nor is one not given."""
    text = JOIN + "y = ((uint16_t)c[i] << 8) | a[i];"
    assert not any("word" in s for s in rewritten(text, "abc"))
    assert rewritten(JOIN, "a") == ["x=((uint16_t)b[i]<<8)|a[i]"]


def test_words_take_the_name_either_half_has():
    """A register's name on either half names the word, then any role, numbered by stem."""
    got = lookaside.names({"array1": "freq_hi0", "acc0": "array2", "table1": "table2", "acc1": "x"})
    assert [got[x] for x in ("array1", "freq_hi0")] == ["freq0_lo", "freq0_hi"]
    assert [got[x] for x in ("acc0", "array2", "acc1")] == ["acc0_lo", "acc0_hi", "acc1_lo"]
    assert got["table1"] == "table0_lo"


def test_a_word_takes_no_other_arrays_name():
    """One an array keeps is passed over; one a half gives up is free."""
    words = {"table0": "table3", "table1": "table4"}
    got = lookaside.names(words, arrays={*words, *words.values(), "table2", "table5"})
    assert [got[x] for x in words] == ["table0_lo", "table1_lo"]
    got = lookaside.names({"table1": "table3"}, arrays={"table0", "table1", "table3"})
    assert got == {"table1": "table1_lo", "table3": "table1_hi"}


def test_a_field_pair_is_named_for_its_kind():
    """The state's fields take the kind given for them, not their own numbered names."""
    got = lookaside.names({"V0_f00": "V0_f01"}, {"V0_f00": "acc", "V0_f01": "array"})
    assert got == {"V0_f00": "acc0_lo", "V0_f01": "acc0_hi"}


@pytest.mark.parametrize(
    "low, high, want",
    [
        ("0", "1", "word_at(a,0)"),
        ("0x0F", "0x10", "word_at(a,0x0F)"),
        ("i", "1 + i", "word_at(a,i)"),
        ("i + 2", "3 + i", "word_at(a,i+2)"),
        ("i - 1", "i", "word_at(a,i-1)"),
        ("1", "0", None),
        ("0", "2", None),
        ("i", "1 + j", None),
        ("i", "(uint8_t)(i + 1)", None),
        ("1 - i", "2 + i", None),
        ("g()", "1 + g()", None),
    ],
)
def test_two_neighbours_low_first_are_a_word(low, high, want):
    """In either order of the join; not where the index may wrap, nor in an array kept apart."""
    for text in (
        f"((uint16_t)a[{high}] << 8) | a[{low}]",
        f"a[{low}] | ((uint16_t)a[{high}] << 8)",
    ):
        node = CParser().parse(f"{TYPES}void f(void) {{ x = {text}; }}").ext[-1]
        (out,) = lookaside.adjacent([node])
        got = "".join(cn.Printer([]).visit(out.body.block_items[0]).split())
        assert got == "x=" + (want or "".join(text.split()))
        (out,) = lookaside.adjacent([node], {"a"})
        assert "word_at" not in cn.Printer([]).visit(out)


@pytest.mark.parametrize("between, reads", [("STA $C002", 1), ("INC ptr", 2)])
def test_a_pointer_used_twice_is_read_once(prefix, tmp_path, between, reads):
    """Two loads through a pointer read it once, or again where a store between changes it."""
    src = f"""
ptr = $20
init:   LDA #lo(data)
        STA ptr
        LDA #hi(data)
        STA ptr+1
        RTS
entry:  LDY #0
        LDA (ptr),Y
        STA $C000
        {between}
        INY
        LDA (ptr),Y
        STA $C001
        INC ptr
        RTS
data:   .byte 1,2,3,4,5,6,7,8,9,10,11,12
end:
"""
    img, labels, loaded = T.assemble(src)
    c, _, _ = cgen.translate(
        img,
        [(labels["init"], "init"), (labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
    )
    body = T.body_of(c, "entry")
    assert body.count("<< 8") + body.count("word_at(") + body.count("word_join(") == reads, body


@pytest.mark.parametrize(
    "text, want",
    [
        ("x = O[(uint16_t)(p + i - O_ORG)];", "x=data_at(O,p+i)"),
        ("O[(uint16_t)(p - O_ORG)] = x;", "data_at(O,p)=x"),
        ("x = O[(uint16_t)(t[(uint16_t)(i - t_ORG)] - O_ORG)];", "x=data_at(O,data_at(t,i))"),
        ("x = O[(uint16_t)(p - t_ORG)];", None),
        ("x = O[p - O_ORG];", None),
        ("x = O[(uint8_t)(p - O_ORG)];", None),
    ],
)
def test_an_element_at_an_address_names_the_address(text, want):
    """Where the array's own origin is taken off modulo 2^16, in an address too."""
    node = CParser().parse(f"{TYPES}void f(void) {{ {text} }}").ext[-1]
    (out,) = lookaside.addressed([node])
    got = "".join(cn.Printer([]).visit(out.body.block_items[0]).split())
    assert got == (want or "".join(text.split()).rstrip(";"))


#: Each voice's word lies at the top of memory, one stored at the index play is called with.
TOPMOST = """
init:   LDX #0
        STX ix
        STX $FF7D
        STX $FF7E
        STX $FF80
        STX $FF81
        RTS
play:   TAX
        INC ix
        LDA ix
        STA $FF7D,X
        LSR A
        STA $FF80,X
        LDY #1
voice:  LDA $FF7D,Y
        CLC
        ADC by,Y
        STA $C000
        LDA $FF80,Y
        ADC #0
        STA $C001
        DEY
        BPL voice
        RTS
ix:     .byte 0
by:     .byte $11,$90
end:
"""


def test_a_renamed_half_keeps_the_name_of_its_origin(prefix, tmp_path):
    """A half stored at an address less its array's origin names the one the ``.h`` defines."""
    labels, img, *_, (c, _, info) = both(prefix, TOPMOST)
    assert "data_at(io_data_array0_lo, " in c and "data_at(io_data_array0_hi, " in c, c
    plays(tmp_path, img, labels, c, info, 40)


def test_a_sweep_replays_through_its_accessors(prefix, tmp_path):
    """The voices' sweeps read and write words, their bytes where the program has them, and
    each half's accesses are recorded at its instructions."""
    T.check(prefix, tmp_path, VOICES, T.entry_calls([0], 40), gotos=1)
    img, labels, loaded = T.assemble(VOICES)
    c, h, info = cgen.translate(
        img,
        [(labels["entry"], "entry")],
        [T.W.IO],
        loaded=loaded,
        prefix=prefix,
        proof=runfacts.certify([bytes(img)], labels["entry"], [T.W.IO]),
    )
    assert "word(sweep0, " in c and "word_set(sweep0, " in c and "<< 8" not in c
    assert {info["arrays"][f"sweep0_{x}"] for x in ("lo", "hi")} == {labels["lo"], labels["hi"]}
    for name in ("word(", "word_set(", "sweep0_lo ", "sweep0_hi "):
        assert h.count(f"#define {name}") == 1
    assert "word_at" not in c + h
    parsed = [
        x for x in info["provenance"]["constructs"] if x.get("c") in ("sweep0_lo", "sweep0_hi")
    ]
    assert {(x["c"], x["construct"]) for x in parsed} == {
        (f"sweep0_{x}", f"table-{k}") for x in ("lo", "hi") for k in ("read", "write")
    }
