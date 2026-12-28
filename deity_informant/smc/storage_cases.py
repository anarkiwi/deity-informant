"""Program shapes that route state across machine and helper boundaries."""

from .playroutine import Case


def routing():
    """Alternate a pointer between RAM and hardware to require write dispatch."""
    for delayed in (False, True):
        first = "JSR emit" if delayed else ""
        role = "latch" if delayed else "unclassified"
        yield Case(
            "dispatch_" + role,
            f"""init: LDA #0
STA tick
STA $21
RTS
play: INC tick
LDA tick
AND #1
TAY
LDA $3500,Y
STA $D402
STA $3500,Y
LDA lows,Y
STA $FD
LDA upper,Y
STA $FE
LDA ($FD),Y
STA $D405
LDA #0
STA $FB
LDA highs,Y
STA $FC
LDY #0
LDA tick
STA ($FB),Y
LDA $3000
STA $D415
{first}
LDA tick
STA patch+1
STA temp
STA $3400
LDA $3400
STA $D403
JSR emit
JSR emit
RTS
emit: NOP
LDA temp
STA $D405
patch: LDA #0
STA $D400
RTS
tick: .byte 0
pad: .byte 0,0
highs: .byte $30,$D4
gap: .byte 0
temp: .byte 0
lows: .byte lo(play),lo(temp-1)
upper: .byte hi(play),hi(temp-1)
end:
""",
            (
                "runtime",
                "named",
                "indy",
                "zp",
                "absy",
                "indirect-or-unused",
                role,
                "region",
                "scratch",
                "fixed",
                "write",
                "no-sites",
            ),
            16,
        )


def transfers():
    """Compare values passed in RAM and patched instruction operands."""
    for kind, target, load in (
        ("region", "$3000", "LDA $3000"),
        ("scalar", "patch+1", "patch: LDA #0"),
        ("field", "patch+1,X", "patch: LDA $3000"),
    ):
        for scratch in (False, True):
            lifetime = "scratch" if scratch else "unknown"
            mode = ("absx",) if kind == "field" else ()
            first = "" if scratch else "JSR emit\nLDA tick"
            second = "JSR emit" if scratch else ""
            read = (
                ""
                if kind == "region" or (kind == "scalar" and not scratch)
                else "LDA patch+1\nSTA $D400"
            )
            yield Case(
                f"transfer_{kind}_{lifetime}",
                f"""init: RTS
play: INC tick
LDA tick
AND #1
TAX
{first}
STA {target}
JSR emit
{second}
RTS
emit: {read}
{load}
STA $D415
RTS
tick: .byte 0
end:
""",
                (kind, lifetime, "shared", "abs", "named", *mode),
                16,
            )


def indexed_patch():
    """Route an indexed store alternately to data and a helper's operand."""
    return Case(
        "indexed_patch",
        """init: RTS
play: INC tick
LDA patch+1
STA $D402
LDA tick
AND #1
TAY
LDA lows,Y
STA put+1
LDA highs,Y
STA put+2
LDA tick
AND #2
CPY #0
BEQ go
LDA #0
go: TAX
LDA tick
put: STA $3000,X
JSR emit
JSR emit
RTS
emit: LDA patch+1
STA $D405
patch: LDA #0
STA $D400
RTS
tick: .byte 0
lows: .byte lo($3000),lo(patch+1)
highs: .byte hi($3000),hi(patch+1)
end:
""",
        ("scalar", "operand", "shared", "abs", "absx", "multi-address", "read", "write"),
        16,
    )


def opcode_dispatch():
    """Pass a local across an opcode selected by an even phase.

    Even phases alternate indexed RAM and absolute device stores. The initial
    increment opcode remains in the dispatch table for the unused odd phases.
    """
    return Case(
        "opcode_dispatch",
        """init: RTS
play: INC tick
INC tick
LDA tick
STA slot
STA $D402
JMP keep
slot: .byte 0
keep: AND #3
TAY
LDA cmd,Y
STA action
LDA lows,Y
STA action+1
LDA highs,Y
STA action+2
LDA tick
AND #2
TAX
LDA tick
action: INC $3000
LDA $3000
STA $D405
LDA slot
STA $D403
RTS
tick: .byte 0
cmd: .byte $9D,$EE,$8D,$EE
lows: .byte lo($3000),0,lo($D415),0
highs: .byte hi($3000),0,hi($D415),0
end:
""",
        ("scalar", "scratch", "indirect-or-unused", "fixed", "read", "write", "abs"),
        16,
    )


def device_operand():
    """Use one byte index to alternate a store between code and a register."""
    return Case(
        "indexed_device_operand",
        """init: RTS
play: INC tick
LDA tick
AND #1
TAY
LDX offsets,Y
LDA tick
STA patch+1,X
JSR emit
JSR emit
RTS
emit: LDA patch+1
STA $D405
patch: LDA #0
STA $D400
RTS
tick: .byte 0
offsets: .byte 0,lo($D400-(patch+1))
end:
""",
        ("absx", "operand", "device"),
        16,
        origin=0xD380,
    )
