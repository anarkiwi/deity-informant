"""Logical views retain exact bus targets after physical packing."""

import numpy as np
from test_unused import funcs_of, parsed
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from test_portable_inventory import fixture_audit  # noqa: F401  pylint: disable=unused-import
from test_portable_storage import LANES
from deity_informant.cgen import inventory, portable_arrays
from deity_informant.cgen.portable import Storage
from deity_informant.smc.metrics import recovery

SHARED = LANES.replace("LDA other,Y", "LDA field+7,Y").replace(
    "end:", ".byte 17,18,19,20,21,22\nend:"
)


def test_sparse_indices_are_selector_relative(audit):
    labels, report = audit(LANES)
    assert recovery(report)["sparse_lookup_accesses"] == 2
    lookups = [
        row["storage"]
        for row in report["semantic"]["tables"]
        if row["storage"].get("base") == labels["other"]
    ]
    assert len(lookups) == 2
    for view in lookups:
        assert view["kind"] == "lookup"
        assert view["indices"] == [0, 7, 14]
        assert view["stride"] == 7


def test_intersecting_bases_share_a_lane(audit):
    _, report = audit(SHARED)
    shared = [
        row["storage"] for row in report["semantic"]["tables"] if row["storage"]["kind"] == "shared"
    ]
    assert len(shared) == 3, report["semantic"]["tables"]
    assert {v["offset"] for v in shared} == {0, 1}
    assert all(v["base_offsets"] == [0, 7] and v["shared_offset"] == 0 for v in shared)


def test_write_only_view(audit):
    source = LANES.replace("LDA field,Y", "LDA cursor")
    _, report = audit(source)
    assert recovery(report)["store_accesses"] == 1, report["semantic"]["tables"]


def test_incomplete_overlap_cannot_prove_sharing(audit, monkeypatch):
    refine = portable_arrays.refine

    def omit_copy(mod, rows, operations):
        access = mod.own_accesses
        pc = next(next(iter(row["pcs"])) for row in rows if row["write"])
        monkeypatch.setattr(
            mod, "own_accesses", lambda addr, store: () if addr == pc else access(addr, store)
        )
        refine(mod, rows, operations)

    monkeypatch.setattr(portable_arrays, "refine", omit_copy)
    _, report = audit(SHARED)
    assert recovery(report)["shared_accesses"] == 0


def test_folded_pointer_with_nested_displacement(prefix):
    fn = funcs_of(
        parsed(
            prefix,
            """
    func.func @probe(%k:i16,%offset:i16,%mem:memref<65536xi8>) -> i8 {
        %step=arith.constant 2:i16
        %other=arith.constant 128:i16
        %twice=arith.muli %k,%step:i16
        %next=arith.addi %k,%other:i16
        %a=arith.index_castui %twice:i16 to index
        %b=arith.index_castui %next:i16 to index
        %low=memref.load %mem[%a]:memref<65536xi8>
        %high=memref.load %mem[%b]:memref<65536xi8>
        %x=arith.extui %low:i8 to i16
        %y=arith.extui %high:i8 to i16
        %eight=arith.constant 8:i16
        %h=arith.shli %y,%eight:i16
        %word=arith.ori %h,%x:i16
        %base=arith.addi %word,%other:i16
        %addr=arith.addi %base,%offset:i16
        %idx=arith.index_castui %addr:i16 to index
        %out=memref.load %mem[%idx]:memref<65536xi8>
        return %out:i8
    }
    """,
        )
    )["probe"]
    low, high, word, read = [op for op in fn.walk() if op.name in ("memref.load", "arith.ori")]
    low.view_id, high.view_id, word.view_id = 1, 2, 3
    fn.kparam = fn.blocks[0].args[0][0]
    fn.kvals = np.arange(3)
    locations = {'"tables:1"', '"tables:2"'}
    tables = {1: {"object": "lo"}, 2: {"object": "hi"}}
    sources = inventory._logical_pair(fn, word, tables, locations)
    assert sources[0]["selector"] == fn.kparam
    row = {"object": "data", "write": False}
    inventory._table(
        fn,
        read,
        Storage("data", 0, 65535, False),
        row,
        {3: {"recovered": True, "sources": sources}},
    )
    assert row["kind"] == "table" and row["word_views"] == [3]
    assert not inventory._logical_pair(fn, word, tables, {'"tables:1"'})
    folded = {**tables, 2: {"kind": "folded", "value": 0}}
    assert not inventory._logical_pair(fn, word, folded, locations)
    fn.kparam = None
    assert not inventory._logical_pair(fn, word, tables, locations)
