"""Throw-away bus reads: lifts and both reference interpreters make the machine's."""

import pytest
from deity_informant_6502.isa import lift
from deity_informant_6502.vm import PcodeVM, run_sub

from deity_informant import NATIVE, records, wholeprog
from deity_informant.smc import banked
from deity_informant.smc.witnesses import base_image

needs_native = pytest.mark.skipif(not NATIVE, reason="needs the native extension")

ENTRY = 0x1000
R, W = False, True
#: name: (code at ENTRY, {address: code}, the banked machine's I/O accesses of a call); its I/O
#: window is $C000-$CFFF.
SNIPPETS = {
    # LDX #4; STA $C400,X
    "sta_absx": ("a2049d00c460", {}, [(0xC404, R), (0xC404, W)]),
    # LDX #$10; STA $C4F8,X: a page-crossing store reads $C408 first
    "sta_absx_cross": ("a2109df8c460", {}, [(0xC408, R), (0xC508, W)]),
    # LDX #$0D; LDA #$7F; STA $CC00,X: the register is read before the write
    "sta_absx_reg": ("a20da97f9d00cc60", {}, [(0xCC0D, R), (0xCC0D, W)]),
    # LDX #$0F; LDA $CCFE,X: a page-crossing read reads $CC0D, then $CD0D
    "lda_absx_cross_reg": ("a20fbdfecc60", {}, [(0xCC0D, R), (0xCD0D, R)]),
    # LDX #$0D; LDA $CC00,X
    "lda_absx_reg": ("a20dbd00cc60", {}, [(0xCC0D, R)]),
    # ($FB) = $CC00; LDY #$0D; LDA #$7F; STA ($FB),Y
    "sta_indy_reg": ("a90085fba9cc85fca00da97f91fb60", {}, [(0xCC0D, R), (0xCC0D, W)]),
    # ($FB) = $CCF0; LDY #$1D; LDA ($FB),Y
    "lda_indy_cross": ("a9f085fba9cc85fca01db1fb60", {}, [(0xCC0D, R), (0xCD0D, R)]),
    # LDX #1; INC $C01F,X
    "inc_absx": ("a201fe1fc060", {}, [(0xC020, R), (0xC020, R), (0xC020, W), (0xC020, W)]),
    # JSR $BFFF; $BFFF: RTS reads the byte after it
    "rts_before_io": ("20ffbf60", {0xBFFF: "60"}, [(0xC000, R)]),
    # push $CFFF; RTS reads it and continues at $D000: RTS
    "rts_pulled_io": ("a9cf48a9ff4860", {0xD000: "60"}, [(0xCFFF, R)]),
    # LDX #2; JSR $BFF6; $BFF6: DEX; BEQ +3; JMP $BFFE; RTS; $BFFE: BNE $BFF6 (taken once)
    "branch_before_io": (
        "a20220f6bf60",
        {0xBFF6: "caf0034cfebf60", 0xBFFE: "d0f6"},
        [(0xC000, R), (0xC0F6, R)],
    ),
    # ASL A, then BRK, fetched from the I/O window: the machine reads the byte after the
    # one-byte ASL first and makes no read for the BRK opcode; the BRK handler pops its frame
    "io_code_implied_brk": (
        "a90a8d00c84c00c8",
        {0x0220: "68686860"},
        [(0xC800, W), (0xC801, R), (0xC800, R), (0xC802, R)],
    ),
    # LDA #$5A; RTS written to the I/O window and called: each byte of the LDA fetched in
    # order, then the RTS's following byte before its opcode
    "io_code_fetch": (
        "a9a98d00c8a95a8d01c8a9608d02c82000c860",
        {},
        [(0xC800, W), (0xC801, W), (0xC802, W), (0xC800, R), (0xC801, R), (0xC803, R), (0xC802, R)],
    ),
}


def image(code, more):
    img = base_image()
    for addr, hexcode in {ENTRY: code, **more}.items():
        b = bytes.fromhex(hexcode)
        img[addr : addr + len(b)] = b
    return img


@needs_native
@pytest.mark.parametrize("cycles", [False, True])
@pytest.mark.parametrize("name", sorted(SNIPPETS))
def test_lift_makes_the_machines_throw_away_reads(name, cycles):
    """The banked oracle's I/O log of each call is the machine's accesses, and the lift on
    either backend checks against its records."""
    code, more, want = SNIPPETS[name]
    img = image(code, more)
    res = banked.lift_check(img, [(ENTRY, 0)] * 2, [(ENTRY, 0)], cycles=cycles)
    assert all([(a, w) for a, _v, w in rec["log"]] == want for rec in records.unpack(res.records))
    for backend in ("interp", "jit"):
        res.prog.backend = backend
        ram, reg = res.init["ram"], res.init["reg"]
        assert records.check(res.prog, ram, reg, res.records, accs=(0, 0), ret=0x7FEF) is None


def _vm_accesses(img, pc):
    """``PcodeVM``'s ``(addr, is_write)`` accesses outside the stack page in ``run_sub(pc)``."""
    log = []

    class Logged(PcodeVM):
        """Logs every byte access."""

        def _rd(self, addr, sz):
            log.append((addr & 0xFFFF, R))
            return super()._rd(addr, sz)

        def _wr(self, addr, val, sz):
            log.append((addr & 0xFFFF, W))
            super()._wr(addr, val, sz)

    vm = Logged(img)
    vm.reg[3] = 0xFD
    run_sub(vm, pc, {}, lift)
    return [e for e in log if e[0] >> 8 != 1]


@needs_native
@pytest.mark.parametrize("name", sorted(n for n in SNIPPETS if not n.startswith("io_code")))
def test_reference_interpreters_agree(name):
    code, more, _ = SNIPPETS[name]
    img = image(code, more)
    r = wholeprog.reference_call(bytearray(img), ENTRY, volatile=[(0, 0x10000)], log=True)
    assert [(a, w) for a, _v, _c, w in r["log"] if a >> 8 != 1] == _vm_accesses(img, ENTRY)


def _dummies(code):
    mem = bytearray(0x10000)
    mem[0x1000:0x1003] = bytes.fromhex(code)
    return [o[2] for o in lift(mem, 0x1000)["ops"] if o[0] == "LOAD" and o[1] is None]


def test_lifter_throw_away_reads():
    """Indexed writes always read the unfixed address, indexed reads only on a page cross."""
    assert [len(i) for i in _dummies("bd00c4")] == [2]  # LDA $C400,X: predicated
    assert [len(i) for i in _dummies("9d00c4")] == [1]  # STA $C400,X
    assert [len(i) for i in _dummies("1efec4")] == [1]  # ASL $C4FE,X
    for code in ("ad00c4", "b500", "a1fb", "8d00c4", "60"):
        assert not _dummies(code)


@pytest.mark.parametrize(
    "code,x,y,want",
    [
        ("9ef0c3", 0x35, 0x00, 0xC3F0),  # SHX $C3F0,Y: no cross
        ("9ef0c3", 0x35, 0x20, 0x0410),  # cross: high byte X & ($C3 + 1)
        ("9cf0c3", 0x20, 0x35, 0x0410),  # SHY $C3F0,X
        ("9bf0c3", 0xFF, 0x20, 0xC410),  # TAS $C3F0,Y with A & X = $FF
    ],
)
def test_sh_page_cross_address(code, x, y, want):
    """NMOS SH* on a page cross: the stored value is the address's high byte."""
    mem = bytearray(0x10000)
    mem[0x1000:0x1004] = bytes.fromhex(code + "60")
    writes = []

    class Logged(PcodeVM):
        """Logs writes."""

        def _wr(self, addr, val, sz):
            writes.append((addr, val))

    vm = Logged(mem)
    vm.reg[0], vm.reg[1], vm.reg[2], vm.reg[3] = 0xFF, x, y, 0xFD
    vm.step(0x1000, {}, lift)
    val = (vm.reg[2] if code.startswith("9c") else vm.reg[1]) & 0xC4
    assert writes == [(want, val)]


@needs_native
def test_ram_throw_away_reads_cost_nothing():
    """Indexed accesses, code and the entry's return away from volatile ranges add no ops."""
    code = "a2101df0c19df0c1fe00c1cad0f460"  # ORA/STA/INC $C1xx,X; DEX; BNE; RTS
    img = bytearray(0x10000)
    img[ENTRY : ENTRY + len(code) // 2] = bytes.fromhex(code)
    quiet = wholeprog.lift(img, [ENTRY], [(0xD000, 0xE000)])
    ops = [o for f in quiet.functions for b in f["blocks"] for o in b["ops"]]
    assert not [o for o in ops if o[0] == "LOAD" and o[1] is None]
    assert quiet.stats["ops"] == wholeprog.lift(img, [ENTRY], []).stats["ops"]


@needs_native
@pytest.mark.parametrize("base,folds", [(0xD500, True), (0xD504, False)])
def test_unfixed_address_folds_without_a_page_cross(base, folds):
    """``STA base,X`` reads the store's own address when no X can cross a page."""
    img = bytearray(0x10000)
    img[ENTRY : ENTRY + 4] = bytes([0x9D, base & 0xFF, base >> 8, 0x60])
    prog = wholeprog.lift(img, [ENTRY], [(0xD000, 0xE000)])
    ops = [o for f in prog.functions for b in f["blocks"] for o in b["ops"]]
    (dummy,) = [o for o in ops if o[0] == "LOAD" and o[1] is None]
    (store,) = [o for o in ops if o[0] == "STORE"]
    assert (dummy[2][0] == store[2][0]) == folds
