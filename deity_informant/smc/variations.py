"""Storage variations for synthetic play entries."""

from random import Random

from .playroutine import Case

_FIELDS = """
counter: .byte 0,1,2,3
flag: .byte 0,1,0,1
latch: .byte 3,4,5,6
sweep: .byte 1,2,3,4
temp: .byte 0
"""
_UPDATE = """
INC counter,X
LDA flag,X
EOR #1
STA flag,X
BEQ down
LDA sweep,X
CLC
ADC latch,X
JMP store
down: LDA sweep,X
SEC
SBC latch,X
store: STA sweep,X
STA $D402
LDA counter,X
STA latch,X
STA $D400
"""
_READ = """
LDA counter,X
STA $D405
LDA latch,X
STA $D406
LDA sweep,X
STA $D401
"""


_WALK = """
LDY tick
LDA ptrlo,Y
STA $FB
LDA ptrhi,Y
STA $FC
LDA ($FB),Y
EOR table,Y
STA $D403
"""
_LAST = """
table: .byte 21,34,56,89
ptrlo: .byte lo({base}),lo(table),lo({base}),lo(table)
ptrhi: .byte hi({base}),hi(table),hi({base}),hi(table)
"""


_STEP = """
init: RTS
play: INC tick
LDA tick
AND #3
STA tick
"""
_ROLES = ("counter", "flag", "latch", "sweep", "absx", "object")


def variants(seed=0):
    """Probe the same state transitions under different placement and calling conventions."""
    tick = f"tick: .byte {Random(seed).randrange(4)}\n"
    helper = "read:" + _READ + "RTS\nupdate: LDA temp\nSTA $D403\n" + _UPDATE + "RTS\n"
    start = _STEP + "STA temp\n"
    for kind in ("region", "held", "block"):
        shared = kind == "region"
        indices = ("#3", "#2", "#1", "#0") if shared else ("tick",)
        calls = "".join(f"LDX {x}\nJSR update\nJSR read\n" for x in indices)
        features = (
            ("region", "shared", "mixed") if shared else (kind, "single", "indy", "absy", "mixed")
        )
        before = start if shared else start + _WALK
        data = _FIELDS + tick
        if not shared:
            base = "play" if kind == "held" else "first"
            if kind == "block":
                data = "first: .byte 4,5,6,7\n" + data
            data += _LAST.format(base=base)
        yield Case(
            "roles_" + features[0],
            before + calls + "RTS\n" + helper + data + "end:\n",
            _ROLES + features,
            16,
        )

    gated = """
LDY tick
LDX ids,Y
TYA
AND #1
BNE skip
JSR update
skip: RTS
update:
"""
    src = start + gated + _UPDATE + "RTS\n" + _FIELDS + tick + "ids: .byte 0,1,0,1\nend:\n"
    yield Case("gated_index", src, _ROLES + ("single", "fixed"), 16)

    for indexed in (False, True):
        route = "LDA tick\nLDY tick\nLDX slots,Y\nSTA take+1,X" if indexed else "STA take+1"
        src = _STEP + f"""
JSR effect
{route}
RTS
effect: LDA tick
STA $D401
take: LDA #0
STA $D400
RTS
spill: .byte 0,0
{tick}
slots: .byte 0,5,6,0
end:
"""
        features = (
            ("object", "latch", "absx", "multi-address") if indexed else ("scalar", "fixed", "abs")
        )
        yield Case("patch_" + features[0], src, features + ("single", "write"), 16)
