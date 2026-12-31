"""Translation cost (docs/cgen.md, *Translation cost*): printed copies of each instruction,
the checks and their traps, and the ``#line`` markers owning the compiled bytes."""

import shutil
import subprocess

import pytest

import wholeprog_progs as W
from test_cgen import FXSHARE, assemble, starts
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant import NATIVE, cgen
from deity_informant.cgen import harness
from deity_informant.cgen import cost, marks

pytestmark = pytest.mark.skipif(
    not NATIVE or not shutil.which("gcc") or not shutil.which("clang-format"),
    reason="needs the native extension, gcc and clang-format",
)

#: A cursor init leaves and the entry advances, read at three offsets of ``Y``.
CURSOR = """
init:   AND #$01
        ASL A
        TAX
        LDA tab,X
        STA $FB
        LDA tab+1,X
        STA $FC
        RTS
play:   LDY #$00
        LDA ($FB),Y
        STA $C000
        INY
        LDA ($FB),Y
        STA $C001
        INY
        LDA ($FB),Y
        STA $C002
        LDA $FB
        CLC
        ADC #$03
        STA $FB
        BCC done
        INC $FC
done:   RTS
tab:    .byte lo(d0),hi(d0),lo(d1),hi(d1)
d0:     .byte 1,2,3,4,5,6
d1:     .byte 7,8,9
end:
"""


#: A store through a pointer the argument names: checked against the zones and the code.
TRAPS = """
entry:  STA $FC
        LDA #$00
        STA $FB
        TAY
        STA ($FB),Y
        STA $C000
        RTS
end:
"""


def lift(prefix, src, entries=("entry",), lines=False, **kw):
    """``(c, h, info, labels)`` of ``src`` translated with ``entries``."""
    img, labels, loaded = assemble(src)
    ents, states, name = starts(img, labels, entries, kw.pop("init", None), kw.pop("accs", None))
    out = cgen.translate(
        img,
        ents,
        [W.IO],
        loaded=loaded,
        header="t.h",
        prefix=prefix,
        lines=lines,
        states=states,
        prologue=name,
        iterator=name is not None,
        **kw,
    )
    return (*out, labels)


def kinds(emission):
    """``{kind: sites}`` of :func:`cost.sites`."""
    out = {}
    for kind, pc, _ in cost.sites(emission):
        out.setdefault(kind, []).append(pc)
    return out


def test_structuring_copies_count_each_printing(prefix):
    """The report counts each emitted store at its instruction location."""
    c, _, info, labels = lift(prefix, FXSHARE)
    structure = info["structure"]
    assert structure["gotos"] == c.count("goto ")
    assert structure["functions"] == c.count("\n}\n") > 0
    copies = info["emission"]["copies"]
    dispatch = labels["dispatch"]
    locations = info["source_maps"][None].values()
    assert sum(any(f'"0x{dispatch:x}"' in loc for loc in row) for row in locations) > 1
    assert copies[dispatch] == 1
    for label in ("t1", "t2"):
        pc = labels[label]
        sites = [
            n
            for n, locs in info["source_maps"][None].items()
            if any(f'"0x{pc:x}"' in loc for loc in locs) and "io_write(" in c.splitlines()[n - 1]
        ]
        assert len(sites) == copies[pc] > 0
    assert len(kinds(info["emission"]).get("E1", [])) == sum(n - 1 for n in copies.values())


def test_each_check_past_a_traps_first_is_a_site(prefix):
    """Every check the ``.c`` makes is listed with its instruction and its trap, and each printed
    way to a trap beyond one per check is an E2 site."""
    _, _, info, _ = lift(prefix, TRAPS)
    e = info["emission"]
    assert {x["kind"] for x in e["checks"]} >= {"zone", "codechk"}
    assert all(set(x) == {"kind", "at", "trap"} for x in e["checks"])
    per = {k: max(1, sum(x["trap"] == k for x in e["checks"])) for k in e["traps"]}
    extra = sum(max(0, n - per[k]) for k, n in e["traps"].items())
    assert len(kinds(e).get("E2", [])) == extra


def test_lines_own_every_byte(prefix, tmp_path):
    """With ``lines`` every compiled byte of the ``.c`` is an original instruction's or an
    artifact's, named by its ``#line`` file; without them the ``.c`` has none."""
    c, h, info, labels = lift(prefix, CURSOR, ("init", "play"), True, init=0, accs=range(2))
    plain = lift(prefix, CURSOR, ("init", "play"), init=0, accs=range(2))[0]
    assert '#line 1 "frame"' in c and "#line" not in plain
    (tmp_path / "t.c").write_text(c)
    (tmp_path / "t.h").write_text(h)
    so = tmp_path / "t.so"
    cmd = [
        "gcc",
        *harness.CFLAGS,
        "-g",
        "-o",
        str(so),
        str(tmp_path / "t.c"),
        str(harness.HARNESS),
    ]
    subprocess.run(cmd, check=True)
    own = pytest.importorskip("csize").owners(so, "t.c")
    assert own and {f for f, _ in own} <= set(marks.FILES)
    begun = set(info["starts"])
    assert {n for f, n in own if f == "6502"} <= begun
    e = info["emission"]
    assert {n for f, n in own if f == "check"} <= set(range(1, len(e["checks"]) + 1))
    assert {n - 1 for f, n in own if f == "trap"} <= set(e["traps"])
    assert sum(b for (f, _), b in own.items() if f == "check") > 0
    assert labels["play"] in begun
