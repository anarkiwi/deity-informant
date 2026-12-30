"""Per-state block layout (:mod:`deity_informant.cgen.packing`): a state's header holds the bytes
of a block it needs, packed, and places each address there."""

import re
import types

import numpy as np
import pytest

import test_certified as C
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import cnodes as cn, header, packing, regions, runtime, units


def test_parts_hold_views_objects_and_accesses():
    """A view is held whole, an object from its base to its last byte read, any other access
    byte by byte; bytes nothing needs are left out, and runs that meet are one."""
    acc = {(0x10, False): frozenset({0x2005, 0x2007}), (0x20, False): frozenset({0x2040})}
    runs, ext = packing.parts((0x2000, 0x2100), [(0x2080, 4)], {0x2004: {0x10}}, acc)
    assert runs == [(0x2004, 0x2008), (0x2040, 0x2041), (0x2080, 0x2084)]
    assert ext == {0x2004: (0x2004, 0x2008)}


def test_an_object_no_site_reaches_has_no_extent():
    """An object whose sites never run in a state takes no bytes there; a state needing nothing
    of a block still holds one byte of it."""
    runs, ext = packing.parts((0x2000, 0x2100), [], {0x2010: {0x30}}, {})
    assert ext == {0x2010: None}
    assert runs == [(0x2000, 0x2001)]


def test_accesses_outside_the_block_are_not_its_bytes():
    """Accesses elsewhere (the zero page, other arrays) need none of the block."""
    acc = {(0x10, True): frozenset({0x00FB, 0x3000}), (0x11, False): frozenset({0x2001})}
    runs, _ = packing.parts((0x2000, 0x2100), [], {}, acc)
    assert runs == [(0x2001, 0x2002)]


@pytest.mark.parametrize(
    "addr, want", [(0x2004, 0), (0x2007, 3), (0x2040, 4), (0x2083, 8), (0x2008, None)]
)
def test_place_counts_the_runs_before(addr, want):
    """An address's position is its offset in its run plus the lengths of the runs before."""
    runs = [(0x2004, 0x2008), (0x2040, 0x2041), (0x2080, 0x2084)]
    assert packing.place(runs, addr) == want


def test_block_h_packs_the_runs_and_finds_them():
    """Packed, the header holds the runs' bytes in order with their origins and positions, and
    reads through the part search; whole, by the address less the origin."""
    init = bytes(range(16))
    packed = "\n".join(
        packing.block_h(0, (0x2000, 0x2010), [(0x2002, 0x2004), (0x2008, 0x2009)], init)
    )
    assert "#define B0_LEN 3" in packed
    assert "#define CGEN_B0_LO 0x2002, 0x2008" in packed
    assert "#define CGEN_B0_POS 0, 2" in packed
    assert "#define B0_IX(a) cgen_ix0(a)" in packed
    assert "0x02, 0x03, 0x08" in packed
    whole = "\n".join(packing.block_h(0, (0x2000, 0x2010), None, init))
    assert "#define B0_LEN 16" in whole
    assert "#define B0_IX(a) ((uint16_t)((a) - B0_ORG))" in whole


def test_views_sit_at_their_packed_position():
    """A view of a packed block starts at its origin's position; one outside every run (an
    object no site reaches) at the start; of a whole block, at its distance from the origin."""
    runs = [(0x2004, 0x2008), (0x2040, 0x2041)]
    assert packing.view(0, runs, "table1", 0x2040) == "#define table1 (B0 + 4)"
    assert packing.view(0, runs, "table2", 0x2090) == "#define table2 (B0 + 0)"
    assert packing.view(0, None, "R3", 0x2040) == "#define R3 (B0 + (R3_ORG - B0_ORG))"


def test_a_typed_view_points_at_its_objects_own_bytes():
    """An object's view is a pointer to constant bytes at its place: a table the ``.c`` only
    reads, no slice of the block array holding it."""
    runs = [(0x2004, 0x2008), (0x2040, 0x2041)]
    typed = "#define table1 ((const uint8_t *)(B0 + 4))"
    assert packing.view(0, runs, "table1", 0x2040, packing.CONST) == typed
    assert packing.view(0, None, "O0_1", 0x2040, packing.CONST) == (
        "#define O0_1 ((const uint8_t *)(B0 + (O0_1_ORG - B0_ORG)))"
    )


def test_references_include_initializers_and_implicit_macro_operands():
    ptrs = cn.decl("ptrs", "uint8_t *", cn.inits("C2", "R3"), dim=True)
    call = cn.call("word", cn.ident("voice"), cn.ident("i"))
    left = cn.ident("left")
    cn.prov(left).sited = True
    cn.prov(call).halves = (left, cn.ident("right"))
    unsited = set()
    refs = units.references([units.part(ptrs), units.part(call)], unsited=unsited)
    assert refs == {"C2", "R3", "word", "voice", "i", "left", "right"}
    assert unsited == refs - {"left"}
    call.args.exprs[0].name = "renamed"
    assert "voice" in refs


def test_runtime_arrays_are_declared_without_invoking_the_printer():
    def forbidden(_external):
        pytest.fail("rendered during planning")

    parts = [
        units.Part((1, "/* R0 */"), units.EVERY),
        units.Part((2, forbidden), references=frozenset({"R1"})),
        units.part(cn.ident("R0_ORG")),
    ]
    refs = units.references(parts)
    mem, mod = fused_mod({}, {}, {})
    assert header.state_packs(mem, mod, refs, {})[0] == {0: [(0x2080, 0x20C0)]}
    mod.access_aliases = {"view": {"region": "R0"}}
    assert header.state_packs(mem, mod, refs, {})[0] == {0: [(0x2000, 0x2040), (0x2080, 0x20C0)]}
    assert "R0" not in refs


@pytest.mark.parametrize(
    "helpers,used,expected",
    [
        ({"rd"}, {"CODE"}, {"R1", "C0"}),
        ({"oob_rd"}, set(), {"R0", "R1"}),
        ({"wr"}, {"CODE"}, {"R0", "R1", "C0"}),
        ({"oob_wr"}, set(), {"R0", "R1"}),
        ({"codechk"}, {"CODE"}, {"C0"}),
        ({"io_touch"}, {"CODE"}, set()),
    ],
)
def test_dispatch_dependencies(helpers, used, expected):
    mem = types.SimpleNamespace(
        held=[(10, 20)],
        regions=[(14, 2), (24, 2), (34, 2)],
        holding=lambda lo, hi: 0 if 10 <= lo <= hi < 20 else None,
    )
    assert runtime.runtime_dependencies(mem, helpers, used, [0, 1]) == expected


def storage_of(packs):
    """The ``.h`` storage lines of a block holding span ``C0`` with region ``R0`` its slice,
    the block laid out as ``packs``."""
    held = regions.Memory(bytes(0x10000), np.zeros(0x10000, dtype=bool), [], (0x2000, 0x2001))
    held.held, held.blocks, held.blocks_used = [(0x2000, 0x2100)], [(0x2000, 0x2100)], {0}
    held.regions, held.packs = [(0x2080, 0x40)], packs
    return header.storage_h(held, {"CODE"}, set(), [0])


def test_a_slice_of_a_span_in_a_packed_block_sits_at_its_packed_place():
    """Packing drops the bytes between a span's reads and its slice: the slice is placed
    from the block's layout, not from the span; laid out whole, it stays the span's slice."""
    assert "#define R0 (B0 + 6)" in storage_of({0: [(0x2000, 0x2004), (0x207E, 0x20C0)]})
    assert "#define R0 (C0 + (R0_ORG - C0_ORG))" in storage_of({})


@pytest.mark.parametrize("used", [set(), {"CODE"}], ids=["span unnamed", "span named"])
def test_a_block_holds_the_code_an_index_past_its_region_finds(used):
    """The bytes of a block a held span covers are its own whether or not the ``.c`` names the
    span: another song's index may run on into them. Those of neither are zero."""
    img = bytes(a & 0xFF for a in range(0x10000))
    mem = regions.Memory(img, np.zeros(0x10000, dtype=bool), [], (0x2000, 0x2020))
    mem.regions, mem.owner[0x2011:0x2015] = [(0x2011, 4)], 0
    mem.held, mem.blocks, mem.blocks_used = [(0x2015, 0x2018)], [(0x2011, 0x201A)], {0}
    [init] = re.findall(r"#define B0_INIT (.*)", header.header_text(mem, used, {}, {}, []))
    data = [int(x, 16) for x in re.findall(r"0x(\w+)", init)]
    assert data == [0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17, 0, 0]


def fused_mod(view_pcs, dobjs, ends, taken=None):
    """A module with one block over two regions, its runs' accesses ``taken``, the ``.c`` naming
    the first region as ``view_pcs`` has it, holding the data objects ``dobjs``, and the last
    bytes ``ends`` sites of no instruction reach; its memory."""
    mem = type(
        "Mem",
        (),
        {
            "regions": [(0x2000, 0x40), (0x2080, 0x40)],
            "held": [],
            "blocks": [(0x2000, 0x20C0)],
            "blocks_used": {0},
            "block_of": lambda self, lo, hi: 0 if 0x2000 <= lo <= hi < 0x20C0 else None,
        },
    )()
    mod = type(
        "Mod",
        (),
        {
            "whole_views": set(),
            "view_pcs": view_pcs,
            "view_ends": ends,
            "access_aliases": {},
            "view_operands": {},
            "row_names": {},
            "dobjs": dobjs,
            "ext_len": {},
            "block_objects": lambda self, b: ([], {}),
            "proof": type("Proof", (), {"accesses": taken or {}}),
        },
    )()
    return mem, mod


def test_a_site_of_no_instruction_keeps_what_it_names_to_its_last_byte():
    """A region the ``.c`` names at a site of no instruction (operations the lift fused, whose
    reads no fact places) is held from its origin to the last byte that site may reach, and so
    is a data object such a site reads; one named by its instructions' sites only to what they
    reach."""
    acc = {(0x10, False): frozenset({0x2004}), (0x11, True): frozenset({0x2090})}
    refs = frozenset({"R0", "array0"})
    for pcs, ends, want in (({0x10}, {}, 0x2005), ({0x10, None}, {"R0": 0x2010}, 0x2011)):
        mem, mod = fused_mod({"R0": pcs}, {0x2088: ("array0", 1, {0x11})}, ends)
        packs, _ = header.state_packs(mem, mod, refs, acc)
        assert packs[0][0] == (0x2000, want)
    mem, mod = fused_mod({"R0": {0x10}}, {0x2088: ("array0", 1, {0x11, None})}, {"array0": 0x20A0})
    packs, ext = header.state_packs(mem, mod, refs, acc)
    assert packs[0] == [(0x2000, 0x2005), (0x2088, 0x20A1)] and ext[0x2088] == (0x2088, 0x2091)


def test_a_state_holds_the_fixed_address_of_a_site_it_does_not_run():
    """A site other states' runs take at one address is named by it in every state, so each holds
    that byte; one they take at several is indexed, and a state that does not run it holds none."""
    acc = {(0x11, True): frozenset({0x2090})}
    for at, want in (({0x2004}, 0x2005), ({0x2004, 0x2006}, 0x2000)):
        mem, mod = fused_mod({"R0": {0x10}}, {}, {}, {(0x10, False): frozenset(at), **acc})
        packs, _ = header.state_packs(mem, mod, {"R0"}, acc)
        held = [(0x2000, want)] if want > 0x2000 else []
        assert packs[0] == [*held, (0x2090, 0x2091)]


def test_an_array_named_at_no_recorded_site_is_refused():
    """A region held as far as its recorded sites reach is refused where the ``.c`` also names it
    at another access; one held whole, one of no recorded site and one of no packed block are
    not."""
    mem, mod = fused_mod({"R0": {0x10}}, {}, {})
    mod.mem, sited = mem, cn.ident("R0")
    cn.prov(sited).sited = True

    def unsited(*bases):
        out = set()
        units.references([units.part(cn.index(b, cn.ident("v1"))) for b in bases], unsited=out)
        return out

    header.check_sited(mod, unsited(sited, "R1"))
    with pytest.raises(ValueError, match="no recorded site: R0"):
        header.check_sited(mod, unsited(sited, "R0"))
    mem.blocks_used = set()
    header.check_sited(mod, unsited("R0"))
    mem.blocks_used, mod.whole_views = {0}, {"R0"}
    header.check_sited(mod, unsited("R0"))


#: A song step per state, one on each side of the code, chooses a sample page a pointer then
#: walks over many calls; a third read is through a pointer each state's init leaves.
SAMPLED = (
    """
init:   AND #1
        STA song
        TAX
        LDA leadl,X
        STA $22
        LDA leadh,X
        STA $23
        LDA #0
        STA step
        STA live
        RTS
q0:     .byte 1,2
play:   LDY #0
        LDA ($22),Y
        STA $C002
        LDA live
        BNE walk
        INC live
        LDX song
        LDA seq,X
        STA rd+1
        LDX step
rd:     LDA q0,X
        STA $C000
        TAX
        LDA step
        EOR #1
        STA step
        LDA #0
        STA $FB
        LDA first,X
        STA $FC
        CLC
        ADC pages,X
        STA $FD
walk:   LDY #0
        LDA ($FB),Y
        STA $C001
        LDA $FB
        CLC
        ADC #64
        STA $FB
        BCC done
        INC $FC
        LDA $FC
        CMP $FD
        BNE done
        LDA #0
        STA live
done:   RTS
live:   .byte 0
song:   .byte 0
step:   .byte 0
first:  .byte 0,hi(smp),hi(smp)+1,hi(smp)+2
pages:  .byte 0,1,1,2
leadl:  .byte lo(l0),lo(l1)
leadh:  .byte hi(l0),hi(l1)
seq:    .byte lo(q0),lo(q1)
q1:     .byte 3,2
l0:     .byte 5
        .byte 9,9,9,9,9,9,9,9,9,9,9,9
l1:     .byte 6
        .org $1200
smp:
"""
    + "".join(
        f"        .byte {','.join(str((i * 7 + j) & 255) for j in range(16))}\n" for i in range(64)
    )
    + "end:\n"
)


def test_a_header_keeps_what_an_unchecked_pointer_reads(prefix, tmp_path):
    """Reads near the start of the data and, through an unchecked pointer, far past it are
    each of the object their certified addresses lie in; each state's header keeps every byte
    any of them reads at its place. Both states replay."""
    labels, img, c, info = C.objects_of(SAMPLED, prefix)
    read = set(re.findall(r"\b(?:data_at|indexed_at|object_at)\((O(\d+)_\d+),", c))
    assert len(read) == 3 and not re.search(r"\bC0[\[,]", c)
    for h in info["headers"].values():
        assert all(f"#define {o} ((const uint8_t *)(B{b} + " in h for o, b in read)
    C.plays(tmp_path, img, labels, c, info, 40)


@pytest.mark.parametrize("runs", [None, [(0x2000, 0x2010), (0x2040, 0x2080)]])
def test_an_object_reads_the_same_byte_with_its_origin_folded(runs):
    """Whole or packed, an address less the origin into the view is that address into the
    view the origin is folded into, for 16-bit pointers."""
    key, block = (0, 1), (0x2000, 0x2080)
    mem = types.SimpleNamespace(blocks=[block], blocks_used={0})
    spans = [(0x2000, 0x2010), (0x2040, 0x2080)]
    mod = types.SimpleNamespace(
        bindings={}, uses=types.SimpleNamespace(objects={key}), block_objects=lambda b: (spans, {})
    )
    packs = {} if runs is None else {0: runs}
    text = header.block_objects_h(mem, mod, packs, {("obj", *key): (0x2040, 0x2080)})
    near, far = "\n".join(text).split("#if UINTPTR_MAX == 0xFFFF\n")[1].split("#else\n")
    want = 0x9000 + (0x45 if runs is None else 0x15)
    for part in (near, far):
        d = dict(re.findall(r"#define (\w+) (.*)", part)) | {"B0": "0x9000", "B0_ORG": "0x2000"}
        at = re.sub(r"\(const uint8_t \*\)|\(uintptr_t\)", "", d["O0_1"])
        while re.search(r"[A-Z]\w*_ORG|B0", at):
            at = re.sub(r"\bB0(?:_ORG)?\b|\bO0_1_ORG\b", lambda m, d=d: d[m[0]], at)
        place = eval(at)  # pylint: disable=eval-used
        assert (place + 0x2045 - int(d["O0_1_ORG"], 0)) & 0xFFFF == want


def test_an_array_of_a_read_that_ran_at_no_known_address_is_whole():
    """Of the arrays the ``.c`` names, one is kept whole that has a site the runs took with no
    addresses known for it, by the facts or by the pointers the jumps read; not one whose
    sites did not run."""
    proof = types.SimpleNamespace(
        accesses={(0x10, False): {0x2000}, (0x11, True): {0x2001}}, ran={0x10, 0x11, 0x12, 0x13}
    )
    proof.ran = proof.ran.__contains__
    pcs = {"R0": {0x10, 0x11, None}, "R1": {0x12}, "R2": {0x10, 0x13}, "R3": {0x14}}
    mod = types.SimpleNamespace(view_pcs=pcs)
    assert header.unplaced(mod, proof, {(0x12, False): {0x2002}}) == {"R2"}
