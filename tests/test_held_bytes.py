"""The bytes a translation holds (``docs/cgen.md``, *Memory*): those its accesses reach where the
code or the run facts bound them, not the whole program because one address looks unbounded."""

# pylint: disable=import-error,redefined-outer-name,unbalanced-tuple-unpacking

import re

import pytest

import test_cgen as T
import test_certified as C
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import

pytestmark = T.pytestmark

#: Bytes of the program that nothing reads.
UNREAD = (
    "        .byte "
    + ",".join(["$EA"] * 0x100)
    + "\nunread: .byte "
    + ",".join(["$EA"] * 0x600)
    + "\n"
)
#: What ``init`` copies to $3000, past the program, before the entry runs it there.
MOVE = """
init:   AND #$01
        STA song
        LDX #$00
move:   LDA from,X
        STA $3000,X
        INX
        BNE move
        LDA #$40
        STA $FB
        LDA #$30
        STA $FC
        LDA #$10
        STA $FD
        LDA #$C0
        STA $FE
        RTS
song:   .byte 0
"""
#: Three copies of a voice, each storing through its own operands, run where init put them.
COPIES = (
    MOVE
    + "play:   LDA song\n        JMP $3000\n"
    + "from:\n"
    + "".join(
        f"v{k}:     LDX song\n        LDA $30{0x80 + k:02X},X\n        STA $C00{k}\n"
        f"        CLC\n        ADC $30{0x90 + k:02X}\n        STA $30{0x90 + k:02X}\n"
        f"        STA $C01{k}\n"
        for k in range(3)
    )
    + "        RTS\n        .byte "
    + ",".join(str(k) for k in range(0x90))
    + "\n"
    + UNREAD
    + "end:\n"
)
#: What reads the pointer of the song from two tables into $FB.
POINT = """
        LDX song
        LDA ptrs,X
        STA $FB
        LDA ptrs+2,X
        STA $FC
        LDY #$00
"""
#: Reads through a pointer into bytes past the program, which only the run facts bound.
PAST = MOVE + "play:" + POINT + """
        LDA ($FB),Y
        STA $C000
        INY
        LDA ($FB),Y
        STA $C001
        RTS
ptrs:   .byte $40,$20,$30,$31
from:   .byte """ + ",".join(str(k) for k in range(0x80)) + "\n" + UNREAD + "end:\n"
#: A store through a pointer to an I/O register in one song and to memory in the other.
PORT = MOVE + "play:" + POINT + """
        LDA $3000
        ADC #$01
        STA ($FB),Y
        RTS
ptrs:   .byte $10,$00,$C0,$30
from:   .byte 7
""" + UNREAD + "end:\n"


#: Three copies of a voice run past the program, a page apart, each reading a pointer pair of the
#: operand bytes init patches per song and the byte the song's operand names.
OPERANDS = (
    """
init:   AND #$01
        STA song
        LDX #$00
move:   LDA from,X
        STA $3000,X
        LDA from+$100,X
        STA $3100,X
        LDA from+$200,X
        STA $3200,X
        INX
        BNE move
        LDA song
        ASL A
        ASL A
        ADC #$80
        STA $3001
        ADC #$01
        STA $3101
        ADC #$01
        STA $3201
        RTS
song:   .byte 0
play:   JMP $3000
from:
"""
    + "".join(
        f"v{k}:     LDA $3080\n        STA $C00{k}\n        LDA $3{k}01\n        STA $C01{k}\n"
        f"        INC $30{0x90 + k:02X}\n        LDA $30{0x90 + k:02X}\n        STA $C02{k}\n"
        + ("        RTS\n" if k == 2 else f"        JMP $3{k + 1}00\n")
        + "        .byte "
        + ",".join(str(n) for n in range(0x100 - (22 if k == 2 else 24)))
        + "\n"
        for k in range(3)
    )
    + UNREAD
    + "end:\n"
)


def arrays(h):
    """``(first, last + 1)`` of every array header ``h`` places."""
    return [
        (int(org, 16), int(org, 16) + int(n))
        for org, n in re.findall(r"#define \w+_ORG (0x\w+)\n#define \w+_LEN (\d+)", h)
    ]


@pytest.mark.parametrize(
    "src", [COPIES, OPERANDS, PAST, PORT], ids=["copies", "operands", "past", "port"]
)
def test_only_reached_bytes_are_held(prefix, tmp_path, src):
    """An instance's copies hold the hull of their own addresses, a pointer read the
    addresses its runs give it, an I/O call the memory of its address set: none holds the
    program's unread bytes."""
    labels, img, (c, _, info) = C.translated(prefix, src, {})
    for h in info["headers"].values():
        assert arrays(h)
        assert not [r for r in arrays(h) if r[0] < labels["end"] and labels["unread"] < r[1]]
    C.plays(tmp_path, img, labels, c, info, 20)


#: Cells of two records with code between and before them, stored at a base below the first and
#: read across both, so through the span held from the field before them to the second.
BELOW = """
init:   AND #$01
        CLC
        ADC #$04
        STA at
        LDA #$00
        STA idx
        RTS
play:   LDX idx
        LDA cells,X
        STA $C000
        LDA first,X
        STA $C002
        TXA
        EOR #$08
        STA idx
        INC count
        LDA count
        LDX at
        STA cells-4,X
        JMP mid
at:     .byte 0
idx:    .byte 0
count:  .byte 0
first:  .byte 9
mid:    TAY
        JMP out
cells:  .byte 1,2
out:    INY
        STY $C001
        NOP
        RTS
        .byte 3,4
end:
"""


def test_a_view_a_store_reaches_from_below_is_written(prefix, tmp_path):
    """Whichever span first names a view, it is no constant one where a store writes it from a
    base below the store's own region."""
    labels, img, (c, _, info) = C.translated(prefix, BELOW, {})
    C.plays(tmp_path, img, labels, c, info, 8)
