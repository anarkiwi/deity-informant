"""Producer and storage proofs at the executable MLIR boundary."""

import test_certified as certified
import test_cgen as cg
from test_cgen import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import mlir, planner, portable_origins

pytestmark = cg.pytestmark

HELPERS = """
  func.func private @join(i8,i8) -> i16
  func.func private @trap(i16)
  func.func private @rec(%arg:i8,%condition:i1) -> i8 {
    cf.cond_br %condition, ^again, ^done
  ^again:
    %r = func.call @rec(%arg,%condition) : (i8,i1) -> i8
    return %r : i8
  ^done:
    return %arg : i8
  }
"""


def _origins(prefix, body):
    text = "module {" + HELPERS + body + "}"
    return portable_origins.Origins(mlir.invoke(prefix, ["mlir-opt", *mlir.PRINT], text))


def test_recursive_substitution_and_unreachable_poison(prefix):
    view = _origins(
        prefix,
        """
  func.func @play(%condition:i1,%other:i8) -> i16 {
    %n=arith.constant 5 : i8
    %x=func.call @rec(%n,%condition) : (i8,i1) -> i8
    %y=func.call @rec(%other,%condition) : (i8,i1) -> i8
    cf.cond_br %condition, ^stop, ^done(%x:i8)
  ^stop:
    %k=arith.constant 0 : i16
    %v=ub.poison : i8
    func.call @trap(%k) : (i16) -> ()
    cf.br ^done(%v:i8)
  ^done(%value:i8):
    %a=func.call @join(%value,%x) : (i8,i8) -> i16 loc("words:1")
    %b=func.call @join(%x,%y) : (i8,i8) -> i16 loc("words:2")
    %c=func.call @join(%y,%y) : (i8,i8) -> i16 loc("words:3")
    return %a:i16
  }""",
    ).report()["words"]
    assert view[1]["composition"] == "constant_bytes"
    assert view[1]["low"] == view[1]["high"] == [{"kind": "constant", "value": 5}]
    assert view[2]["composition"] == "unknown" and view[2]["high"][0]["kind"] == "unresolved"
    assert view[3]["composition"] == "repeated"


def test_helper_pair_and_conflicting_indices(prefix):
    view = _origins(
        prefix,
        """
  memref.global "private" @a : memref<256xi8>
  func.func private @read(%base:i16,%i:i16) -> i8 {
    %p=memref.get_global @a : memref<256xi8>
    %k=arith.addi %i,%base : i16
    %j=arith.index_castui %k : i16 to index
    %x=memref.load %p[%j] : memref<256xi8>
    return %x : i8
  }
  func.func private @pair(%i:i16,%j:i16) -> (i8,i8) {
    %lo=arith.constant 3 : i16
    %hi=arith.constant 7 : i16
    %l=func.call @read(%lo,%i) : (i16,i16) -> i8 loc("tables:1")
    %h=func.call @read(%hi,%i) : (i16,i16) -> i8 loc("tables:2")
    %z=func.call @read(%hi,%j) : (i16,i16) -> i8 loc("tables:3")
    %x=func.call @join(%l,%z) : (i8,i8) -> i16 loc("words:4")
    return %l,%h : i8,i8
  }
  func.func @play(%i:i16,%j:i16) -> i16 {
    %l,%h=func.call @pair(%i,%j) : (i16,i16) -> (i8,i8)
    %x=func.call @join(%l,%h) : (i8,i8) -> i16 loc("words:5")
    return %x : i16
  }""",
    ).report()
    assert view["tables"][1] == {"object": "a", "write": False}
    assert view["words"][5]["sources"][0]["function"] == "pair"
    assert not view["words"][4]["sources"]


def test_snapshot_coverage(prefix):
    with planner.capture(boundary=True) as records:
        certified.translated(prefix, certified.WORDPTR, {"storage": "separate"})
    rows = planner.view_coverage(records[0])
    assert len(rows) == 2
    assert all(r["words"]["considered"] and not r["words"]["missing"] for r in rows)
    assert not any(r["tables"]["missing"] for r in rows)


def test_shared_index_survives_loop_carried_shift(prefix):
    report = _origins(
        prefix,
        """
    memref.global "private" @bytes : memref<32xi8>
    func.func private @helper(%a:i8,%b:i8) -> i16 {
        %result=func.call @join(%a,%b) : (i8,i8) -> i16 loc("words:6")
        return %result:i16
    }
    func.func @play(%arg:i8,%more:i1) -> i16 {
        %table=memref.get_global @bytes : memref<32xi8>
        %one=arith.constant 1 : i8
        %two=arith.constant 2 : i8
        %n=arith.constant 8 : i16
        %l=arith.addi %arg,%one : i8
        %h=arith.addi %arg,%two : i8
        %i=arith.index_castui %l : i8 to index
        %j=arith.index_castui %h : i8 to index
        %low=memref.load %table[%i] : memref<32xi8>
        %high=memref.load %table[%j] : memref<32xi8>
        %unused=func.call @helper(%low,%high) : (i8,i8) -> i16
        cf.br ^loop(%low,%high:i8,i8)
    ^loop(%a:i8,%b:i8):
        %word=func.call @join(%a,%b) : (i8,i8) -> i16 loc("words:7")
        %shift=arith.shrui %word,%n : i16
        %next=arith.shrui %shift,%n : i16
        %x=arith.trunci %shift : i16 to i8
        %y=arith.trunci %next : i16 to i8
        cf.cond_br %more,^loop(%x,%y:i8,i8),^done
    ^done:
        return %word:i16
    }""",
    ).report()["words"]
    assert len(report[7]["sources"]) == 2
    assert report[6]["sources"][0] in report[7]["sources"]
    assert report[6]["composition"] == "indexed_bytes"
    assert report[7]["composition"] == "loaded_or_updated"


def test_patched_update_and_store_share_an_extent(prefix):
    source = """
init:   STA sel
        LDA #lo(data)
        STA wr+1
        STA inc1+1
        LDA #hi(data)
        STA wr+2
        STA inc1+2
        RTS
play:   LDX sel
inc1:   INC $FFFF,X
        LDA #7
wr:     STA $FFFF,X
        INX
        TXA
        AND #1
        STA sel
        LDA data,X
        STA $C000
        RTS
data:   .byte 2,4,1
sel:    .byte 0
end:
"""
    with planner.capture(boundary=True) as records:
        certified.translated(prefix, source, {})
    views = records[0]["boundary"]["logical_storage"].values()
    assert sorted(view["kind"] for view in views) == ["state", "state", "store"]
    assert {(v["region"], v["offset"], v["length"]) for v in views} == {("R0", 0, 2)}
    for report in planner.view_coverage(records[0]):
        assert not report["storage_changes"]
        assert not report["role_changes"]
        assert not report["missing_accesses"]
