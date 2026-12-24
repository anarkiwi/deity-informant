"""The bytes ``cgen.translate(live=)`` declares hold after each call of the C what the
reference interpreter leaves in them, though no entry reads them back."""

import shutil

import pytest

import wholeprog_progs as W
from deity_informant import NATIVE, cgen, wholeprog
from deity_informant.cgen import __main__ as cli
from deity_informant.cgen import harness

pytestmark = pytest.mark.skipif(
    not NATIVE or not shutil.which("gcc") or not shutil.which("clang-format"),
    reason="needs the native extension, gcc and clang-format",
)

LEAF = """
entry:  STA $4000
        STA $20
        EOR #$FF
        STA cell
        AND #$0F
        TAX
        STA $4100,X
        INC $4200
        LDA #$00
        STA $FB
        LDA #$43
        STA $FC
        LDY #$03
loop:   TXA
        STA ($FB),Y
        STA $30,X
        DEY
        BPL loop
        JSR sub
        RTS
sub:    STX $4001
        RTS
cell:   .byte 0
end:
"""
#: Page 1 is left out: it holds return addresses, which C calls do not push.
LIVE = [(0x0000, 0x0100), (0x0200, 0x10000)]
CALLS = [0x00, 0x35, 0xFF, 0x7A]
#: ``peek``: the byte the C holds at an address, or -1 where it holds none.
PEEK = """
int peek(uint16_t a) {{
  static uint8_t *const at[] = {{CGEN_REGIONS}};
  static const uint16_t org[] = {{CGEN_REGIONS_ORG}}, len[] = {{CGEN_REGIONS_LEN}};
  switch (a) {{ {cases} }}
  for (unsigned i = 0; i < sizeof org / sizeof *org; ++i)
    if ((uint16_t)(a - org[i]) < len[i])
      return at[i][(uint16_t)(a - org[i])];
  return -1;
}}
"""


def _library(tmp_path, image, entries, **kw):
    c, h, info = cgen.translate(bytes(image), entries, [], header="t.h", **kw)
    cases = " ".join(f"case {a}: return {v};" for v, a in info["state"]["vars"].items())
    (tmp_path / "t.c").write_text(c + PEEK.format(cases=cases), encoding="utf-8")
    (tmp_path / "t.h").write_text(h, encoding="utf-8")
    return harness.build(tmp_path / "t.c", tmp_path / "t.so")


def test_live_memory_matches_the_machine(tmp_path):
    image, labels = W.assemble(LEAF)
    lib = _library(tmp_path, image, [(labels["entry"], "leaf")], live=LIVE)
    machine, stored = bytearray(image), set()
    for a in CALLS:
        assert lib.call(lib.leaf, a) < 0
        before = bytes(machine)
        wholeprog.reference_call(machine, labels["entry"], a=a, reg=harness.entry_regs(a))
        stored |= {q for lo, hi in LIVE for q in range(lo, hi) if machine[q] != before[q]}
        held = {q: lib.peek(q) for lo, hi in LIVE for q in range(lo, hi)}
        wrong = {q: v for q, v in held.items() if v != machine[q] and (v >= 0 or q in stored)}
        assert not wrong
    assert {0x20, 0x3F, 0x4000, 0x4001, 0x410F, 0x4200, 0x4303, labels["cell"]} <= stored


def test_only_live_bytes_are_kept():
    image, labels = W.assemble(LEAF)
    texts = [
        cgen.translate(bytes(image), [(labels["entry"], "leaf")], [], live=live)[0]
        for live in ((), [(0x4000, 0x4001)], LIVE)
    ]
    stores = [t.count("] = ") for t in texts]
    assert stores[0] < stores[1] == stores[0] + 1 < stores[2]


def test_live_on_the_command_line(tmp_path):
    (tmp_path / "p.bin").write_bytes(bytes.fromhex("8d004060"))
    args = [str(tmp_path / "p.bin"), "--org", "0x1000", "--entry", "0x1000:f"]
    out = [str(tmp_path / f"{k}.c") for k in ("plain", "live")]
    assert cli.main([*args, "-o", out[0]]) == 0
    assert cli.main([*args, "-o", out[1], "--live", "0x4000-0x4001"]) == 0
    plain, live = ((tmp_path / f"{k}.c").read_text() for k in ("plain", "live"))
    assert "R0[0] = a;" not in plain and "R0[0] = a;" in live


def test_live_excludes_run_facts():
    with pytest.raises(ValueError, match="live"):
        cgen.translate(bytes(0x10000), [(0x1000, "f")], [], live=LIVE, proof=object())
