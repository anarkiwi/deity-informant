"""Exact indexed storage across repeated voices and overlapping accesses."""

from types import SimpleNamespace

import numpy as np
import pytest
from test_certified import translated, plays
from test_cgen import fixture_tools  # noqa: F401  pylint: disable=unused-import

from deity_informant.cgen import (
    mlir,
    portable,
    portable_inventory,
    portable_storage as storage,
    rendering,
)
from deity_informant.cgen.access import AccessFacts
from deity_informant.cgen.portable import Storage


@pytest.mark.parametrize("step, count", [(2, 4), (7, 3), (49, 3), (136, 3), (3, 21846), (65535, 2)])
def test_rank_arithmetic(step, count):
    """Rank every possible address from a certified lane, in its emitted integer width."""
    values = np.arange(count, dtype=np.uint16) * step
    lane = storage.lane([(int(i), int(i) + 1) for i in values])
    assert lane.step == step and lane.count == count
    values = values.astype({"i8": np.uint8, "i16": np.uint16}[lane.width()])
    ops = {"shrui": np.right_shift, "addi": np.add, "muli": np.multiply, "andi": np.bitwise_and}
    for op, n in lane.operations():
        ops[op](values, n, out=values)
    np.testing.assert_array_equal(values, np.arange(count))


def test_aliased_lanes():
    sites = {"A": [(1, 2), (5, 6)], "B": [(2, 3), (6, 7)], "C": [(5, 6), (9, 10)], "D": [(1, 2)]}
    assert storage.components(sites, True) == [
        ([(1, 2), (5, 6), (9, 10)], ["A", "C", "D"], storage.Lane(4, 3)),
        ([(2, 3), (6, 7)], ["B"], storage.Lane(4, 2)),
    ]
    assert storage.lane([(1, 2), (3, 4), (21, 22)]) is None
    assert storage.lane([(1, 2), (4, 6)]) is None


WINDOW = """
init:   ASL A
        ASL A
        ASL A
        STA page
        LDA #0
        STA ix
        RTS
play:   LDA ix
        ORA page
        TAX
read:   LDA bytes,X
        STA $C000
        INC ix
        LDA ix
        AND #3
        STA ix
        RTS
page:   .byte 0
ix:     .byte 0
bytes:  .byte 1,2,3,4,5,6,7,8,9,10,11,12
end:
"""


@pytest.mark.parametrize("splat", [False, True])
def test_immutable_windows_share_code(tools, tmp_path, splat):
    source = (
        WINDOW.replace("1,2,3,4,5,6,7,8,9,10,11,12", "3,3,3,3,5,6,7,8,9,9,9,9") if splat else WINDOW
    )
    labels, image, *units = translated(tools, source, {})
    code, _, info = units[0]
    start = labels["bytes"]
    assert {0: (start, start + 3), 1: (start + 8, start + 11)} in info["windows"].values()
    for name, origin in info["window_origins"].items():
        assert name in info["windows"] and origin in code
    assert (False, (labels["read"],)) in info["table_accesses"].values()
    assert "lookup_" not in code
    plays(tmp_path, image, labels, code, info, 12)


LANES = """
init:   STA cursor
        RTS
play:   LDX cursor
        LDY select,X
        LDA field,Y
        EOR other,Y
        STA field,Y
        LDA field+7
        STA $C000
        LDA other,Y
        STA $C001
        INX
        CPX #3
        BCC keep
        LDX #0
keep:   STX cursor
        RTS
cursor: .byte 0
select: .byte 0,7,14
field:  .byte 1
other:  .byte 2,3,4,5,6,7,8,9,10,11,12,13,14,15,16
end:
"""


def _in_place(info, low, high):
    """Whether one allocation holds every byte of ``low..high`` at its original offset."""
    return any(
        lo <= low and high <= hi and not info["strides"].get(name) and name not in info["indices"]
        for name, (lo, hi) in info["memory"].items()
    )


def test_interleaved_indexed_and_direct_access(tools, tmp_path):
    labels, image, *units = translated(tools, LANES, {})
    code, _, info = units[0]
    assert _in_place(info, labels["field"], labels["other"] + 14)
    plays(tmp_path, image, labels, code, info, 20)


def test_uneven_copies_are_ranked_by_address(tools, tmp_path):
    src = LANES.replace("0,7,14", "0,7,13")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    assert _in_place(info, labels["field"], labels["field"] + 13)
    plays(tmp_path, image, labels, code, info, 20)


def test_interleaved_irregular_streams_share_their_hull():
    sites = {"a": [(1, 3), (6, 9)], "b": [(3, 6), (10, 12)]}
    assert storage.components(sites, True) == [([(1, 9), (10, 12)], ["a", "b"], None)]


def test_projection_requires_exact_members():
    lane = storage.Lane(49, 3)
    np.testing.assert_array_equal(
        lane.projection(np.array([100, 149, 198, 100]), 100), [0, 1, 2, 0]
    )
    assert lane.projection(np.array([99, 100]), 100) is None
    assert lane.projection(np.array([247]), 100) is None
    lane = storage.Lane(0, 3, (7, 11, 16))
    np.testing.assert_array_equal(lane.projection(np.array([16, 7]), 7), [2, 0])
    assert lane.projection(np.array([8]), 7) is None
    assert lane.projection(np.array([17]), 7) is None


def test_zero_fill_unread_immutable_holes(tools, tmp_path):
    src = LANES.replace("0,7,14", "0,1,14")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    start = labels["field"]
    name = next(n for n, (lo, _) in info["memory"].items() if lo == start)
    assert name not in info["padding"]  # writable aliases
    plays(tmp_path, image, labels, code, info, 20)
    src = src.replace("STA field,Y", "STA $C002")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    start = labels["field"]
    name = next(n for n, (lo, _) in info["memory"].items() if lo == start)
    assert info["padding"][name] == ((start + 3, start + 6), (start + 8, start + 13))
    plays(tmp_path, image, labels, code, info, 20)


def test_retained_call_origins(tools, tmp_path):
    src = """
init:   STA flag
        RTS
play:   LDA flag
first:  JSR push
        INC flag
second: JSR push
        RTS
push:   EOR flag
        STA $C000
        RTS
flag:   .byte 0
end:
"""
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    row = next(f for f in info["provenance"]["functions"].values() if f["entry"] == labels["push"])
    assert row["calls"] == [[labels[label], labels["push"]] for label in ("first", "second")]
    plays(tmp_path, image, labels, code, info, 4)


def test_dense_alias_selectors(tools, tmp_path):
    src = LANES.replace("0,7,14", "0,1,14")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    first = labels["other"]
    assert (first, ((first, first + 1), (first + 14, first + 14))) in info["slices"].values()
    plays(tmp_path, image, labels, code, info, 4)


def test_tail_ownership():
    """A shared tail retains its fallthrough, excluding internal back edges."""
    funcs = [
        {"pc": 0, "blocks": [{"pc": 0, "ops": []}]},
        {
            "pc": 5,
            "blocks": [{"pc": 5, "ops": []}, {"pc": 7, "ops": [["BRANCH", None, [], None, 8]]}],
        },
    ]
    mod = SimpleNamespace(sites={"f1": [1]}, paths=SimpleNamespace(edges={(3, 5), (8, 5), (1, 5)}))
    image = bytearray(16)
    image[1], image[3], image[8] = 0xEA, 0xA9, 0x4C
    prepared = SimpleNamespace(mod=mod, funcs=funcs)
    assert rendering._incoming(prepared, image, {"f1": {"entry": 5}}) == {"f1": {3}}
    image[9], image[12] = 0x20, 0x4C
    mod.paths.edges.add((12, 5))
    assert rendering._incoming(prepared, image, {"f1": {"entry": 5}}) == {"f1": {3}}
    funcs[0]["blocks"][0]["ops"].append(["CALL", None, [], 0, 9])
    assert rendering._incoming(prepared, image, {"f1": {"entry": 5}}) == {"f1": {3, 12}}


def test_immutable_lane_reuses_dense_backing():
    """A contained read-only lane can share the neighboring dense field's padding."""
    outer = Storage("outer", 4, 20, False)
    lane = storage.Lane(7, 3)
    inner = Storage("inner", 5, 19, False, lane)
    writable = Storage("state", 6, 20, True, lane)
    larger = Storage("larger", 7, 21, False, lane)
    assert list(storage.contained([outer, inner, writable, larger])) == [(inner, outer)]


def test_init_io_runs(tools, tmp_path):
    src = """
init:   LDX #7
loop:   STA $C000,X
        STX $C010
        DEX
        BPL loop
        LDX #5
fill:   STA $C010,X
        STA $C010,X
        DEX
        BPL fill
        RTS
play:   INC counter
        LDA counter
        STA $C020
        RTS
counter: .byte 0
end:
"""
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    for header in info["headers"].values():
        assert header.count("io_write(") < 29
    plays(tmp_path, image, labels, code, info, 4)


def test_isolated_rows_stay_in_place(tools, tmp_path):
    src = LANES.replace("0,7,14", "0,2,4").replace("field+7", "field+2")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    assert _in_place(info, labels["field"], labels["field"] + 5)
    plays(tmp_path, image, labels, code, info, 20)


def test_adjacent_rows_share_their_table(tools, tmp_path):
    src = LANES.replace("0,7,14", "0,3,6").replace("field+7", "field+3")
    src = src.replace(
        "play:   LDX cursor",
        """play:   LDX #8
loop:   LDA anchor,X
        STA $C030
        DEX
        BPL loop
        LDX cursor""",
    ).replace("field:  .byte", "anchor: .byte 1,2,3,4,5,6,7,8,9\nfield:  .byte")
    src = src.replace(
        "EOR other,Y",
        """EOR other,Y
        EOR anchor,Y
        EOR field+2,Y
        EOR field+9,Y
        STA field+11,Y""",
    ).replace("14,15,16", "14,15,16,17,18")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    for start in (labels["anchor"], labels["field"], labels["field"] + 9):
        assert _in_place(info, start, start + 8)
    plays(tmp_path, image, labels, code, info, 20)


def test_unbiased_dense_fields():
    """Require exact, fully covered instance ranks on every access."""
    src = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    dst = mlir.Op("memref.store", [], ["%v", "%m", "%j"], "", [])
    obj = Storage("field", 20, 22, True)
    slots = np.arange(3)
    vectors = {"%i": 20 + slots, "%j": 20 + slots}
    owner = SimpleNamespace(
        kparam="%instance",
        kvals=slots,
        address=lambda op: op.args[-1],
        const_of=lambda _: None,
        kvec=vectors.get,
        walk=lambda: (src, dst),
    )
    mod = SimpleNamespace(proof=True, funcs=[owner], insn=np.zeros(32, bool))
    locations = {src: obj, dst: obj}
    assert portable._fields(mod, locations, {}) == {"field": (20, 21, 22)}
    assert not portable._fields(mod, locations, {dst: "@io_write"})
    vectors["%j"] += 1
    assert not portable._fields(mod, locations, {})
    owner.kvals = slots[:2]
    vectors.update({"%i": 20 + owner.kvals, "%j": 20 + owner.kvals})
    assert not portable._fields(mod, locations, {})


def test_operand_storage_excludes_starts_and_gaps():
    """Opcode starts take priority. Interleaved fields contribute each selected byte once."""
    cells = np.zeros(65536, dtype=bool)
    cells[[0x1000, 0x1001, 0x1002, 0x1004, 0x1006, 0x1008, 0x100A]] = True
    op = mlir.Op("func.call", [], [], "", [])
    fn = SimpleNamespace(walk=lambda: (op,))
    mod = SimpleNamespace(
        operand_cells=rendering._operands(cells, {0x1000, 0x1003, 0x1005, 0x1007, 0x1009}),
        fields={"lane": (0x1006, 0x1008)},
        scalars={"single": 0x1004},
        funcs=[fn],
    )
    spans = {op: [(0x1000, 0x1003), (0x1001, 0x1003), (0x100B, 0x100D)]}
    assert storage.operand_counts(mod, spans, {}) == {
        "scalars": 1,
        "fields": 2,
        "unread": 1,
        "bytes": {"unknown": 2},
        "unlifted": 2,
    }
    assert cells[0x1000]


def test_patched_operand_in_a_dense_gap():
    """Only disjoint singleton operands can leave a dense stream."""
    operands = np.zeros(16, bool)
    operands[5] = True
    sites = {"stream": [(1, 4), (7, 9)], "read": [(5, 6)], "patch": [(5, 6)]}
    assert storage.components(sites, True, operands) == [
        (sites["stream"], ["stream"], None),
        (sites["read"], ["read", "patch"], None),
    ]
    dense = Storage("dense", 1, 8, True)
    load = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    assert storage.padding(dense, [load], {load: sites["stream"]}, isolated=[5]) == ((5, 5),)
    sites["stream"] = [(1, 6), (7, 9)]
    assert storage.components(sites, True, operands) == [
        (sites["stream"], ["stream", "read", "patch"], None)
    ]


def test_sparse_indexed_reach_excludes_unrelated_operands():
    load = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    fn = SimpleNamespace(
        kivs=lambda _: None, address=lambda _: "%i", byte_index=lambda _: (1, "%x")
    )
    mod = SimpleNamespace(
        proof=SimpleNamespace(slots=None),
        copy_ivs=lambda *_: [(20, (1, 7))],
        path_accesses={(20, False): {1, 3, 8}},
    )
    runs = [(1, 2), (3, 4), (7, 8)]
    assert storage.narrow(mod, fn, load, runs) == runs[:2]
    fn.byte_index = lambda _: None
    assert storage.narrow(mod, fn, load, runs) == runs
    fn.kivs = lambda _: [(1, 1), (3, 3), (7, 7)]
    fn.byte_index = lambda _: (1, "%x")
    assert storage.narrow(mod, fn, load, runs) == runs


REPEATED_FIELDS = """
init:   RTS
play:   LDX #14
loop:   INC field,X
        LDA field,X
        STA $C000
        TXA
        SEC
        SBC #7
        TAX
        BPL loop
        RTS
field:  .byte 0,0,0,0,0,0,0,1,0,0,0,0,0,0,2
end:
"""

POINTER_FIELDS = """
init:   STA cursor
        RTS
play:   LDX cursor
        LDA low,X
        STA $FD
        LDA high,X
        STA $FE
        LDY #0
        TXA
        STA ($FD),Y
        LDA $1907
        STA $C000
        INX
        CPX #3
        BCC keep
        LDX #0
keep:   STX cursor
        RTS
cursor: .byte 0
low:    .byte 0,7,14
high:   .byte 24,25,26
end:
"""


@pytest.mark.parametrize(
    "src,base,stride,frames",
    [
        pytest.param(REPEATED_FIELDS, "field", 7, 4, id="direct"),
        pytest.param(POINTER_FIELDS, 0x1800, 0x107, 12, id="paired-pointer"),
    ],
)
def test_repeated_writable_fields(tools, tmp_path, src, base, stride, frames):
    """Direct selectors and paired pointers address all members of a writable field."""
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    first = labels[base] if isinstance(base, str) else base
    assert _in_place(info, first, first + 2 * stride)
    plays(tmp_path, image, labels, code, info, frames)


def test_sparse_table_requires_complete_disjoint_proof():
    """Shared irregular targets use one collision-free lookup, including direct aliases."""
    points = (10, 1024, 1026, 1028, 1030)
    runs = [(a, a + 1) for a in points]
    sites = {"read": runs, "store": [runs[1]], "other": [(60, 72)]}
    blocked = storage.components(sites, True, certified={"read": True})
    assert len(blocked) == 1 and blocked[0][2] is None
    packed, other = storage.components(sites, True, certified={"read": True, "store": False})
    actual, users, lane = packed
    assert actual == runs and users == ["read", "store"]
    assert other == ([(60, 72)], ["other"], None)
    offsets = np.array(points) - points[0]
    for action, n in lane.operations():
        {"shrui": np.right_shift, "andi": np.bitwise_and}[action](offsets, n, out=offsets)
    assert np.take(lane.lookup, offsets).tolist() == list(range(len(points)))
    sites["other"] = [(8, 10), (1031, 1040)]
    assert len(storage.components(sites, True, certified={"read": True, "store": False})) == 1


@pytest.mark.parametrize(
    "points", [(0x206, 0x1800, 0x1802, 0x1804), (0x2A08, 0x2A06, 0x207, 0x206)]
)
def test_sparse_indirect_replay(tools, tmp_path, points):
    """Exercise the same packed cells through indirect writes and indexed reads."""
    src = """
init:   STA cursor
        RTS
play:   LDX cursor
        LDA low,X
        STA $FD
        LDA high,X
        STA $FE
        LDY #0
        INC value
        LDA value
        STA ($FD),Y
        DEX
        BPL keep
        LDX #3
keep:   STX cursor
        LDA low,X
        STA $FD
        LDA high,X
        STA $FE
        LDA ($FD),Y
        STA $C000
        RTS
cursor: .byte 0
value:  .byte 0
low:    .byte LOW
high:   .byte HIGH
end:
"""
    src = src.replace("LOW", ",".join(str(a & 255) for a in points))
    src = src.replace("HIGH", ",".join(str(a >> 8) for a in points))
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    assert tuple(sorted(points)) in info["indices"].values()
    plays(tmp_path, image, labels, code, info, 12)


def test_pointer_slots_keep_data_aliases():
    """Separate pointer fetches only with complete slot evidence for an indirect read."""
    load = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    parts = {
        "%i": ("arith.addi", ["%word", "%y"]),
        "%word": ("arith.ori", ["%page", "%offset"]),
        "%page": ("arith.shli", ["%upper", "%bits"]),
        "%upper": ("arith.extui", ["%high"]),
        "%offset": ("arith.extui", ["%low"]),
    }
    fn = SimpleNamespace(
        kivs=lambda _: None,
        address=lambda _: "%i",
        const_of=lambda _: 8,
        defining=lambda v, k: (
            SimpleNamespace(args=parts[v][1]) if v in parts and parts[v][0] == k else None
        ),
    )
    slots = {(20, False, i): at for i, at in enumerate(({4}, {5}, {4, 40}, {41}))}
    mod = SimpleNamespace(
        proof=SimpleNamespace(slots=slots),
        access=AccessFacts(bytes(20) + bytes([0xB1])),
        copy_ivs=lambda *_: [(20, (1, 50))],
        path_accesses={(20, False): {4, 5, 40, 41}},
    )
    assert storage.narrow(mod, fn, load, [(1, 51)]) == [(4, 5), (40, 42)]
    del slots[20, False, 1]
    assert storage.narrow(mod, fn, load, [(1, 51)]) == [(4, 6), (40, 42)]


def test_unknown_access_respects_extent():
    """A broad address interval can be a known block or an unconstrained pointer."""
    load = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    owner = SimpleNamespace(
        walk=lambda: [load],
        addr_iv=lambda _: (0, 65535),
        kivs=lambda _: None,
        address=lambda _: "%i",
    )
    memory = SimpleNamespace(
        loaded=(256, 1536),
        written=[(1536, 1792)],
        code=np.zeros(65536, bool),
        vol=np.zeros(65536, bool),
    )
    mod = SimpleNamespace(
        funcs=[owner],
        intervals={load: [(0, 65536)]},
        mem=memory,
        extent=lambda *_: ("block", (0, 65535), [(256, 1535)]),
    )
    assert not storage.unknown_access(mod)
    mod.extent = lambda *_: ("any", (0, 65535), [])
    assert storage.unknown_access(mod)
    mod.extent = lambda *_: ("pointer", (0, 65535), [])
    mod.reach_of = lambda *_: (256, 1791)
    mod.proven_set = lambda *_: None
    assert not storage.unknown_access(mod)
    memory.vol[513] = True
    assert storage.unknown_access(mod)
    mod.proven_set = lambda *_: [260, 470]
    assert not storage.unknown_access(mod)
    mod.proven_set = lambda *_: list(range(256, 1792))
    assert storage.unknown_access(mod)
    memory.vol[513] = False
    assert not storage.unknown_access(mod)
    assert storage._pointer_span(memory, (1536, 1791), whole=True)
    assert not storage._pointer_span(memory, (1536, 1792), whole=True)


@pytest.mark.parametrize("low, high", [("0,255,14", "24,0,26"), ("14,255,0", "26,0,24")])
def test_partial_pointer_selector(tools, tmp_path, low, high):
    """A sparse selector must reach the original bytes in both start states."""
    src = POINTER_FIELDS.replace(
        "        INX",
        """        TXA
        AND #2
        TAY
        LDA partial_low,Y
        STA $FD
        LDA partial_high,Y
        STA $FE
        LDY #0
        LDA #9
        STA ($FD),Y
        LDA $1800
        STA $C000
        LDA $1A0E
        STA $C000
        INX""",
    ).replace("end:", f"partial_low: .byte {low}\npartial_high: .byte {high}\nend:")
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    assert _in_place(info, 0x1800, 0x1A0E)
    plays(tmp_path, image, labels, code, info, 12)


@pytest.mark.parametrize("targets", [[1, 7], [1, 4, 7], None])
def test_sparse_ram_crossing_device(targets):
    """Preserve holes when a pointer can only access RAM on the certified paths."""
    load = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    fn = SimpleNamespace(
        addr_iv=lambda _: (1, 7),
        kivs=lambda _: None,
        address=lambda _: "%i",
        byte_index=lambda _: None,
    )
    mod = SimpleNamespace(
        proof=SimpleNamespace(slots=None),
        mem=SimpleNamespace(io=np.arange(8) == 4),
        below=None,
        addr_set=lambda *_: None,
        reach_of=lambda *_: None,
        certified=lambda *_: targets,
        copy_ivs=lambda *_: [(20, (1, 7))],
        path_accesses={(20, False): set(targets or ())},
    )
    mixed = {}
    runs = portable._ram_bounds(mod, fn, load, mixed)
    if targets == [1, 7]:
        assert runs == [(1, 2), (7, 8)] and not mixed
    else:
        assert runs == [(1, 8)] and mixed == {load: "@io_read"}


def test_operand_instances_require_exact_address_sets():
    """A copied instruction fetch can lack separate data-bus evidence."""
    op = mlir.Op("memref.load", ["%v"], ["%m", "%i"], "", [])
    cells = np.zeros(128, bool)
    points = np.array([9, 13, 65, 107])
    cells[points] = True
    fn = SimpleNamespace(
        kparam="%instance",
        address=lambda _: "%i",
        const_of=lambda _: None,
        walk=lambda: [op],
        kvec=lambda _: points,
    )
    mod = SimpleNamespace(proof=True, funcs=[fn], operand_cells=cells, certified=lambda *_: None)
    runs = {op: [(int(a), int(a) + 1) for a in points]}
    assert storage.certified_points(mod, runs, {}) == {op: True}
    mod.storage = {op: Storage("field", 9, 107, True, storage.Lane(0, 4, tuple(points)))}
    mod.instruction_cells = cells
    fn.mod = mod
    assert portable_inventory._targets(fn, op) == tuple(points)
    fn.kvec = lambda _: points[:-1]
    assert portable_inventory._targets(fn, op) == tuple(points[:-1])
    assert not storage.certified_points(mod, runs, {})
    fn.kvec = lambda _: points
    cells[13] = False
    assert not storage.certified_points(mod, runs, {})


def test_successor_table_indexes_operands(tools, tmp_path):
    """An offset chain carries a sign sentinel past the last immediate byte."""
    src = """
init:   RTS
play:   LDX #0
update: INC field+1,X
        LDA field+1,X
        STA $C000
        LDA next,X
        TAX
        BPL update
field:  LDA #1
        STA $C001
        LDA #2
        STA $C002
        LDA #3
        STA $C003
        RTS
next:   .byte 5,0,0,0,0,10,0,0,0,0,255
end:
"""
    labels, image, *units = translated(tools, src, {})
    code, _, info = units[0]
    first = labels["field"] + 1
    assert (first, first + 5, first + 10) in info["state"]["fields"].values()
    assert info["state"]["smc_operands"]["unlifted"] == 0
    plays(tmp_path, image, labels, code, info, 20)


def test_offset_sources_require_immutable_values():
    """A writable or live load cannot certify the value at a later branch."""
    load = mlir.Op("memref.load", ["%next"], ["%array", "%i"], "", [])
    fn = SimpleNamespace(
        name="play",
        private=False,
        arg_src={},
        const_of=lambda _: None,
        kvec=lambda _: None,
        defining=lambda value, kind: load if value == "%next" and kind == load.name else None,
        mod=SimpleNamespace(
            live=np.zeros(2, bool),
            mem=SimpleNamespace(vol=np.zeros(2, bool)),
            starts=np.array([[7, 14], [7, 255]], dtype=np.uint8),
        ),
    )

    def sources(writable=False):
        return storage.offset_sources(
            fn, "%next", {load: [(0, 2)]}, {load: Storage("offset", 0, 1, writable)}
        )

    assert sources() == {7, 14, 255}
    assert sources(True) is None
    fn.mod.live[1] = True
    assert sources() is None
    assert storage.offset_sources(fn, "%other", {}, {}) is None


def _group(*runs, op="op"):
    return list(runs), [op], storage.lane(list(runs))


def test_flat_storage_covers_touched_tables_in_place():
    """Reach never moves a table's start, and its neighbours stay behind it."""
    table, state, other = (10, 30), (30, 33), (40, 50)
    read = _group((14, 32), op="read")
    moved = _group((30, 31), (32, 33), op="moved")
    apart = _group((41, 42), (48, 49), op="apart")
    assert storage.placed([moved, read, apart], [table, state, other]) == [
        (10, 33, [(14, 33)], ["moved", "read"], None),
        (41, 49, *apart),
    ]
    assert storage.placed([moved], [table, state]) == [(30, 33, *moved)]
    assert storage.placed([read], ()) == [(14, 32, *read)]


def test_instruction_operands_stay_with_their_code():
    dense = _group((10, 20), (24, 26), op="dense")
    operand, variable = _group((21, 22), op="operand"), _group((22, 23), op="variable")
    cells = np.zeros(64, dtype=bool)
    cells[21] = True
    assert storage.placed([operand, dense, variable], [], cells) == [
        (21, 22, *operand),
        (10, 26, [(10, 20), (22, 23), (24, 26)], ["dense", "variable"], None),
    ]


def test_table_extents_exclude_instructions():
    """Pointed bytes join across instructions, and a patched operand starts no table."""
    bases = {(1, False, 0): {(20, 1), (20, 4)}, (2, False, 0): {(20, 6)}, (3, False, 0): {(50, 0)}}
    instructions = {pc: SimpleNamespace(indirect=kind) for pc, kind in ((1, "post"), (2, "post"))}
    instructions[3] = SimpleNamespace(indirect=None)
    program = SimpleNamespace(bases=bases, insn=instructions, size=64, excluded=lambda a: a == 24)
    layout = SimpleNamespace(objects=[{"start": 8, "end": 16}], P=program)
    code = np.zeros(64, dtype=bool)
    code[8:12] = True
    assert storage.tables(SimpleNamespace(extents=layout, insn=code)) == [(12, 16), (21, 27)]
    assert storage.tables(SimpleNamespace(extents=None)) == []


STREAM = """
init:   STA song
        LDA #0
        STA place
        RTS
play:   LDX song
        LDA starts_lo,X
        STA $FB
        LDA starts_hi,X
        STA $FC
        LDY place
        LDA ($FB),Y
        CMP #$FF
        BNE note
        INY
again:  LDA ($FB),Y
        TAY
        LDA ($FB),Y
note:   STA $C000
        INY
        STY place
        RTS
song:   .byte 0
place:  .byte 0
starts_lo: .byte <one, <two
starts_hi: .byte >one, >two
one:    .byte 1,2,3,$FF,0
two:    .byte 4,5,6,7,$FF,1
end:
"""


def test_restart_bytes_belong_to_the_pointed_table(tools, tmp_path):
    """Instructions sharing a pointer share its table, the last byte of it included."""
    labels, image, *units = translated(tools, STREAM, {})
    code, _, info = units[0]
    first, end = labels["one"], labels["end"]
    homes = {(lo, hi) for lo, hi in info["memory"].values() if lo < end and hi >= first}
    assert homes == {(first, end - 1)}
    plays(tmp_path, image, labels, code, info, 20)


OVERRUN = """
init:   STA cursor
        LDA #5
        STA first
        STA last
        RTS
play:   LDX cursor
        LDY notes,X
read:   LDA table,Y
        STA $C000
        INC first
        DEC last
        INX
        CPX #4
        BCC keep
        LDX #0
keep:   STX cursor
        RTS
cursor: .byte 0
notes:  .byte 2,3,5,6
table:  .byte 11,12,13,14,15
first:  .byte 0
middle: .byte 77
last:   .byte 0
end:
"""


def test_overrun_reads_the_variables_behind_the_table(tools, tmp_path):
    """One named array holds the table and the variables a read runs into."""
    labels, image, *units = translated(tools, OVERRUN, {})
    code, _, info = units[0]
    table = labels["table"]
    name = next(n for n, (lo, hi) in info["memory"].items() if lo <= table <= hi)
    low, high = info["memory"][name]
    assert low == table and high >= labels["middle"]
    homes = [n for n, (lo, hi) in info["memory"].items() if lo <= labels["first"] <= hi]
    assert homes == [name]
    alias = next(
        line.split()[1]
        for line in code.splitlines()
        if line.startswith("#define") and line.endswith(f"(mlir_state.{name})")
    )
    assert alias.endswith(f"_{table:04x}") and f"{alias}[" in code
    assert not info["unmirrored"]
    plays(tmp_path, image, labels, code, info, 12)


def test_interleaved_fields_stay_in_their_records():
    """Fields at one stride share their records' bytes unless instructions lie between them."""
    fields = [
        ([(a, a + 1) for a in range(start, start + 21, 7)], [name], storage.Lane(7, 3))
        for start, name in ((40, "lo"), (41, "hi"))
    ]
    code = np.zeros(80, bool)
    runs = [(40, 42), (47, 49), (54, 56)]
    assert storage.placed(fields, (), code=code) == [(40, 56, runs, ["lo", "hi"], None)]
    assert storage.placed(fields, [(40, 61)], code=code) == [(40, 61, runs, ["lo", "hi"], None)]
    apart = [(40, 55, *fields[0]), (41, 56, *fields[1])]
    assert storage.placed(fields, [(40, 61)]) == apart
    code[50] = True
    assert storage.placed(fields, (), code=code) == apart
