"""Replay sensitive reads against independently drawn values in execution order."""

import numpy as np
import pytest
from deity_informant.smc.asm import assemble

from deity_informant import cgen
from deity_informant.cgen import harness, optimizer

INPUTS = [(0xC01B, 0xC01D)]
IO = [(0xC000, 0xC020)]
CALLS = 40
#: Reads round a write that starts what is read over: their order is seen.
ORDER = """
entry:  LDA $C01B
        STA $C000
        LDA #$28
        STA $C012
        LDA $C01B
        STA $C001
        LDA $C01C
        STA $C007
        RTS
end:
"""
#: A value kept to the next call, one masked and one whose sign picks a side.
KEPT = """
entry:  LDA cell
        STA $C000
        LDA $C01C
        STA cell
        LDA $C01B
        AND #$0F
        ORA #$10
        STA $C001
        LDA $C01B
        BMI on
        INC $C004
on:     RTS
cell:   .byte 0
end:
"""
#: A read whose value nothing uses, by its flags or by a byte no load reads.
UNUSED = """
entry:  LDA $C01B
        LDA #$01
        STA $C000
drop:   LDX $C01C
        STX lost
        LDA $C01B
        STA $C001
        RTS
lost:   .byte 0
end:
"""


def translated(src, *, sensitive=True):
    """Translate with optional protection of unused reads."""
    img, labels = assemble(src)
    entries = [(labels["entry"], "entry")]
    c, h, info = cgen.translate(
        img,
        entries,
        IO,
        range(*INPUTS[0]) if sensitive else (),
        translation=cgen.Translation(loaded=(labels["entry"], labels["end"])),
        output=cgen.Output(header="t.h"),
    )
    return img, labels, c, h, info


def replayed(tmp_path, made, reads=None, seed=0):
    """The calls of ``made`` (:func:`translated`) that read and write as the original does,
    each read of the original's drawn."""
    img, labels, c, h, info = made
    (tmp_path / "t.c").write_text(c, encoding="utf-8")
    (tmp_path / "t.h").write_text(h, encoding="utf-8")
    lib = harness.build(tmp_path / "t.c", tmp_path / "t.so")
    draw = iter(np.random.default_rng(seed).integers(0, 256, 1 << 12, np.uint8).tolist())
    pcs, calls = {"entry": labels["entry"]}, [("entry", 0)] * CALLS
    return harness.replay_answers(
        lib, img, pcs, calls, IO, INPUTS, lambda _: next(draw), reads=reads, status=info["status"]
    )


@pytest.mark.parametrize("src", [ORDER, KEPT, UNUSED], ids=["order", "kept", "unused"])
def test_reads_and_writes_replay_in_order(tmp_path, src):
    assert replayed(tmp_path, translated(src)) == CALLS


@pytest.mark.parametrize("wrong", ["LDA #0", "LDA $C01C", "LDA $C01B\n LDA $C01B"])
def test_a_wrong_read_fails(tmp_path, wrong):
    img, labels = assemble(ORDER)
    _, _, c, h, info = translated(ORDER.replace("LDA $C01B", wrong, 1))
    with pytest.raises(AssertionError):
        replayed(tmp_path, (img, labels, c, h, info))


#: Wrong translations of :data:`ORDER`, by its reads in order.
WRONG = {
    "constant": lambda r: ["0x00", *r[1:]],
    "other register": lambda r: [r[-1], *r[1:]],
    "swapped": lambda r: [r[-1], *r[1:-1], r[0]],
    "twice": lambda r: [f"(uint8_t)({r[0]} | {r[0]})", *r[1:]],
}


@pytest.mark.parametrize("src", [ORDER, KEPT, UNUSED], ids=["order", "kept", "unused"])
def test_optimized_reads_replay_in_order(tmp_path, src):
    made = translated(src, sensitive=False)
    assert replayed(tmp_path, made, made[-1]["reads"]) == CALLS


def test_info_names_the_reads_dropped(tmp_path):
    made = translated(UNUSED, sensitive=False)
    labels, info = made[1], made[-1]
    claim = {"claim": optimizer.READS_CLAIM}
    dropped = [labels["entry"], labels["drop"]]
    assert info["reads"] == {"dropped": dropped, "unsure": [], **claim}
    assert translated(ORDER, sensitive=False)[-1]["reads"] == {"dropped": [], "unsure": [], **claim}
    none = "\nentry:  LDA #1\n        STA $C000\n        RTS\nend:\n"
    assert translated(none, sensitive=False)[-1]["reads"] == {"dropped": [], "unsure": []}
    with pytest.raises(AssertionError):
        replayed(tmp_path, made, None)
    with pytest.raises(AssertionError, match="dropped in places"):
        replayed(tmp_path, made, {"dropped": [], "unsure": [labels["drop"]]})


@pytest.mark.parametrize("name", WRONG)
def test_edited_c_read_fails(tmp_path, name):
    img, labels, c, h, info = translated(ORDER, sensitive=False)
    head, body = c[: (at := c.index("void entry"))], c[at:]
    plain, *parts = body.split("io_read(")
    reads, rest = zip(*(part.split(")", 1) for part in parts))
    edited = WRONG[name]([f"io_read({address})" for address in reads])
    wrong = head + plain + "".join(f"{read}{text}" for read, text in zip(edited, rest, strict=True))
    assert wrong != c
    with pytest.raises(AssertionError):
        replayed(tmp_path, (img, labels, wrong, h, info), info["reads"])
