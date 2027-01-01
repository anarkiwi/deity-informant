"""Portable evidence from the optimizer before any machine-specific SSA passes."""

import hashlib
import json
from dataclasses import FrozenInstanceError

import pytest

from test_unused import fixture_prefix  # noqa: F401  pylint: disable=unused-import
from deity_informant.cgen import mlir, mlirprofile

SOURCE = """module {
  memref.global "private" @M : memref<65536xi8>
  func.func private @io_write(i16, i8)
  func.func @write(%byte: i8) attributes {di.source} {
    %addr = arith.constant 42 : i16
    %index = arith.index_castui %addr : i16 to index
    %m = memref.get_global @M : memref<65536xi8>
    memref.store %byte, %m[%index] : memref<65536xi8>
    func.call @io_write(%addr, %byte) {site = 1 : i32} : (i16, i8) -> () loc("opaque")
    return
  }
}"""

GENERIC = """"builtin.module"() ({
  "func.func"() <{function_type = (i8) -> i8, sym_name = "M2"}> ({
  ^bb0(%x: i8 loc("argument")):
    %p:2 = "extra.split"(%x) : (i8) -> (i8, i8) loc("0x1234"("source"))
    "cf.br"(%p#0)[^next] : (i8) -> ()
  ^next(%i: i8):
    "func.return"(%i) : (i8) -> () loc(fused["opaque", "@M"])
  }) : () -> () loc("signature")
}) : () -> () loc("module")
"""


def test_optimizer(prefix):
    source = mlir.generic(mlir.optimize(SOURCE, prefix))
    record = mlirprofile.capture(source, mlir.parse(source)).plain()
    assert record["module"] == source
    assert record["sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert record["residues"] == {"@M": 2, "@io_write": 2, "site": 1, "di.source": 1}
    assert record["ops"]["memref.store"] == 1
    assert record["types"]["memref<65536xi8>"] == 1
    calls = [op for op in record["operations"] if op["name"] == "func.call"]
    assert [op["location"] for op in calls] == ['"opaque"']
    mlirprofile.verify(record, source)


def test_structural_ids_and_opaque_locations():
    top = mlir.parse(GENERIC)
    ids = mlirprofile.operation_ids(top)
    snap = mlirprofile.capture(GENERIC, top)
    entry, tail = top.regions[0][0].ops[0].regions[0]
    assert ids[entry.ops[0]] == "0/0.0.0/0.0.0"
    assert ids[tail.ops[0]] == "0/0.0.0/0.1.0"
    renamed = GENERIC.replace("%p", "%pair").replace("^next", "^end")
    assert list(ids.values()) == list(mlirprofile.operation_ids(mlir.parse(renamed)).values())
    entry.ops.clear()
    snap.verify()
    with pytest.raises(FrozenInstanceError):
        snap.operations[0].name = "changed"
    saved = json.loads(json.dumps(snap.plain()))
    assert saved["residues"] == {}
    assert saved["types"] == {"i8": 4}
    assert saved["dialects"] == {"builtin": 1, "func": 2, "extra": 1, "cf": 1}
    assert [x["location"] for x in saved["operations"]] == [
        '"module"',
        '"signature"',
        '"0x1234"("source")',
        '"<stdin>":5:5',
        'fused["opaque", "@M"]',
    ]
    mlirprofile.verify(saved)


def test_dialect_and_lowered_helpers():
    src = """"builtin.module"() ({
      "di.op"() {cgen.swapped, label = "@G"} : () -> ()
      "func.call"() <{callee = @__ld.M.r2_5.s}> : () -> ()
      "func.call"() <{callee = @__st.G}> : () -> ()
      "func.call"() <{callee = @M2}> : () -> ()
    }) {di.target = "6502"} : () -> ()"""
    names = ("__ld.M.r2_5.s", "__st.G", "M2")
    declared = "".join(
        f'"func.func"() <{{function_type = () -> (), sym_name = "{name}", '
        'sym_visibility = "private"}> ({}) : () -> ()\n'
        for name in names
    )
    src = src.replace("({\n", "({\n" + declared, 1)
    assert mlirprofile.capture(src).plain()["residues"] == {
        "di.op": 1,
        "cgen.swapped": 1,
        "@__ld.M.r2_5.s": 2,
        "@__st.G": 2,
        "di.target": 1,
    }


@pytest.mark.parametrize("key", ["id", "location", "types", "name", "residues"])
def test_tampered_operation(key):
    saved = mlirprofile.capture(GENERIC).plain()
    saved["operations"][1][key] = "edited"
    with pytest.raises(ValueError):
        mlirprofile.verify(saved)


def test_other_module_and_damaged_evidence():
    saved = mlirprofile.capture(GENERIC).plain()
    with pytest.raises(ValueError):
        mlirprofile.verify(saved, GENERIC.replace("argument", "changed"))
    with pytest.raises(ValueError):
        mlirprofile.capture(GENERIC.rsplit("})", 1)[0], mlir.parse(GENERIC))
    saved["dialects"]["cf"] = 0
    with pytest.raises(ValueError):
        mlirprofile.verify(saved)
    with pytest.raises(ValueError):
        mlirprofile.verify({})
    with pytest.raises(ValueError):
        mlirprofile.capture(GENERIC, mlir.parse(GENERIC.replace("extra.split", "other.op")))


@pytest.mark.parametrize(
    "src",
    [
        "",
        "not generic form",
        GENERIC + GENERIC,
        GENERIC.rsplit("})", 1)[0],
        GENERIC.replace("(i8, i8) loc", "i8 loc"),
        GENERIC.replace('"cf.br"(%p#0)', '"cf.br"()'),
    ],
)
def test_incomplete_or_inconsistent_generic_form(src):
    with pytest.raises(ValueError):
        mlirprofile.capture(src)


def test_region_metadata_survives_round_trip():
    text = GENERIC.replace(
        '}) : () -> () loc("signature")', '}) {di.note = "x, y -> z"} : () -> () loc("signature")'
    )
    top = mlir.parse(mlir.generic(mlir.parse(text)))
    fn = top.regions[0][0].ops[0]
    assert fn.prop("di.note") == "x, y -> z"
    assert fn.prop("function_type") == "(i8) -> i8"
    assert fn.where == '"signature"'
    assert top.where == '"module"'


def test_rewritten_branch_uses_current_segments():
    branch = mlir.parse(
        "func.func @f(%c: i1, %v: i8) {\n"
        '  cf.cond_br %c, ^yes(%v : i8), ^no loc("0x1234"("test"))\n'
        "^yes(%x: i8):\n  return\n^no:\n  return\n}"
    )
    branch = branch.regions[0][0].ops[0]
    assert branch.edges() == [("bb1", [1], True), ("bb2", [], False)]
    branch.props = "operandSegmentSizes = array<i32: 1, 0, 1>"
    assert branch.edges() == [("bb1", [], True), ("bb2", [1], False)]
    assert branch.loc == ((0x1234, "test"),)
