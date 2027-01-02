"""Producer and storage proofs at the executable MLIR boundary."""

from types import SimpleNamespace

import pytest
from llvm_irbridge import PRINT

import test_certified as certified
import test_cgen as cg
from test_cgen import fixture_tools  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import inventory, mlir, planner, portable_cursors, portable_origins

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


def _origins(tools, body):
    text = "module {" + HELPERS + body + "}"
    return portable_origins.Origins(tools.stream([("mlir-opt", *PRINT)], text))


def test_recursive_substitution_and_unreachable_poison(tools):
    view = _origins(
        tools,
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


def test_helper_pair_and_conflicting_indices(tools):
    view = _origins(
        tools,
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


def test_snapshot_coverage(tools):
    with planner.capture() as records:
        certified.translated(tools, certified.WORDPTR, {})
    rows = planner.view_coverage(records[0])
    assert len(rows) == 2
    assert all(r["words"]["considered"] and not r["words"]["missing"] for r in rows)
    assert not any(r["tables"]["missing"] for r in rows)


def test_shared_index_survives_loop_carried_shift(tools):
    report = _origins(
        tools,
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


def test_patched_update_and_store_share_an_extent(tools):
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
    with planner.capture() as records:
        certified.translated(tools, source, {})
    for row in records[0]:
        sites = portable_origins.Origins(row["module"]).report()["tables"]
        assert any(v["write"] for v in sites.values())
        assert {v["object"] for v in sites.values() if v["write"]} <= {
            v["object"] for v in sites.values() if not v["write"]
        }
    assert all(not report["tables"]["missing"] for report in planner.view_coverage(records[0]))


def test_shared_index_and_selected_state_high(tools):
    words = _origins(
        tools,
        """
    memref.global "private" @low : memref<8xi8>
    memref.global "private" @high : memref<8xi8>
    func.func @play(%i:index,%j:index,%test:i1) -> i16 {
        %a=memref.get_global @low : memref<8xi8>
        %b=memref.get_global @high : memref<8xi8>
        %n=arith.constant 0:index
        %z=arith.constant 0:i8
        %x=memref.load %a[%i] : memref<8xi8>
        %y=memref.load %b[%i] : memref<8xi8>
        %other=memref.load %b[%j] : memref<8xi8>
        %s=memref.load %b[%n] : memref<8xi8>
        %page=arith.select %test,%s,%z:i8
        %v=func.call @join(%x,%y) : (i8,i8) -> i16 loc("words:1")
        %w=func.call @join(%x,%other) : (i8,i8) -> i16 loc("words:2")
        %p=func.call @join(%x,%page) : (i8,i8) -> i16 loc("words:3")
        return %p:i16
    }""",
    ).report()["words"]
    assert len(words[1]["sources"]) == 1
    assert not words[2]["sources"]
    assert not words[3]["sources"]
    assert words[3]["composition"] == "selected_high"


def test_packed_lanes_pair_only_at_the_same_rank(tools):
    """Separate base pointers may feed the same byte selector before lane conversion."""
    body = """
    memref.global "private" @lo : memref<3xi8>
    memref.global "private" @hi : memref<3xi8>
    func.func @play(%a:i8,%b:i8,%c:i8,%d:i8,%i:i8,%j:i8) -> i16 {
        %zero = arith.constant 0 : i8
        %one = arith.constant 1 : i8
        %x = arith.extui %i : i8 to i16
        %y = arith.extui %j : i8 to i16
        %lbase = func.call @join(%a,%b) : (i8,i8) -> i16 loc("words:1")
        %hbase = func.call @join(%c,%d) : (i8,i8) -> i16 loc("words:2")
        %laddr = arith.addi %lbase, %x : i16
        %haddr = arith.addi %x, %hbase : i16
        %loff = arith.constant -22 : i16
        %hoff = arith.constant -23 : i16
        %lrel = arith.addi %laddr, %loff : i16
        %hrel = arith.addi %haddr, %hoff : i16
        %lt = arith.trunci %lrel : i16 to i8
        %ht = arith.trunci %hrel : i16 to i8
        %lr = arith.shrui %lt, %one : i8
        %hr = arith.shrui %ht, %one : i8
        %lp = arith.index_castui %lr : i8 to index
        %hp = arith.index_castui %hr : i8 to index
        %ls = memref.get_global @lo : memref<3xi8>
        %hs = memref.get_global @hi : memref<3xi8>
        %l = memref.load %ls[%lp] : memref<3xi8> loc("tables:3")
        %h = memref.load %hs[%hp] : memref<3xi8> loc("tables:4")
        %v = func.call @join(%l,%h) : (i8,i8) -> i16 loc("words:5")
        return %v : i16
    }"""

    def paired(src):
        return _origins(tools, src).report()["words"][5]["sources"]

    assert paired(body)
    assert not paired(body.replace("%x, %hbase", "%y, %hbase"))
    assert not paired(body.replace("%ht, %one", "%ht, %zero"))
    assert not paired(body.replace("get_global @hi", "get_global @lo"))


FOLDED = """
  func.func private @lookup(%base:i16,%offset:i16) -> i8 {
    %v=arith.constant -2 : i8
    return %v : i8
  }
  func.func @play(%i:i16,%j:i16) -> i8 {
    %v=func.call @lookup(%i,%j) : (i16,i16) -> i8 loc("tables:3")
    return %v : i8
  }
"""


def test_folded_read_is_not_a_runtime_access(tools):
    origins = _origins(tools, FOLDED)
    load = mlir.Op("memref.load", ["%value"], ["%bytes", "%i"], "", [], pc=37, view_id=3)
    source = SimpleNamespace(name="play", walk=lambda: [load])
    obj = SimpleNamespace(name="array", writable=False)
    mod = SimpleNamespace(
        funcs=[source], proof=None, storage={load: obj}, copies_of=lambda _, pc: [pc]
    )
    locations = {'"tables:3"'}
    report = inventory._semantic(mod, origins, locations)
    assert not report["tables"]
    (row,) = report["folded_table_reads"]
    assert row["value"] == 254 and row["object"] == "array" and row["pcs"] == [37]
    assert row["recovered"] and not row["write"]
    assert not portable_cursors.report(mod, origins, locations)["position_reads"]
    obj.writable = True
    with pytest.raises(ValueError, match="immutable table read"):
        inventory._semantic(mod, origins, locations)


def test_nonconstant_helper_without_access_is_invalid(tools):
    body = FOLDED.replace("arith.constant -2 : i8", "arith.trunci %base : i16 to i8")
    with pytest.raises(ValueError, match="expected one table access in lookup"):
        _origins(tools, body).report()


def test_constant_pair_has_no_runtime_selector(tools):
    body = FOLDED.partition("func.func @play")[0] + """
      func.func @play(%base:i16) -> i16 {
        %k=arith.constant 1 : i16
        %n=arith.constant 2 : i16
        %x=func.call @lookup(%base,%k) : (i16,i16) -> i8 loc("tables:3")
        %y=func.call @lookup(%base,%n) : (i16,i16) -> i8 loc("tables:4")
        %word=func.call @join(%x,%y) : (i8,i8) -> i16 loc("words:5")
        return %word : i16
      }
    """
    word = _origins(tools, body).report()["words"][5]
    assert not word["sources"]
    assert word["low"] == word["high"] == [{"kind": "constant", "value": 254}]
