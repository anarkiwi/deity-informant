"""Sequence probes and position updates on executable MLIR."""

from types import SimpleNamespace

import pytest
from llvm_irbridge import PRINT
from test_cgen import fixture_tools  # noqa: F401  pylint: disable=unused-import
from test_portable_origins import _origins
from deity_informant.cgen import mlir, portable_cursors, portable_origins

READ = """
  memref.global "private" @a : memref<256xi8>
  func.func private @read(%base:i16,%i:i16) -> i8 {
    %p=memref.get_global @a : memref<256xi8>
    %k=arith.addi %i,%base : i16
    %j=arith.index_castui %k : i16 to index
    %x=memref.load %p[%j] : memref<256xi8>
    return %x : i8
  }
  func.func @play(%other:i8) -> i8 {
    %p=memref.get_global @a : memref<256xi8>
    %lo=arith.constant 0:index
    %hi=arith.constant 1:index
    %x=memref.load %p[%lo] : memref<256xi8>
    %y=memref.load %p[%hi] : memref<256xi8>
    %reset=arith.constant 0:i8
    %end=arith.constant -1:i8
    %one=arith.constant 1:i8
    %base=arith.constant 0:i16
    %i=arith.extui %x:i8 to i16
    %r=func.call @read(%base,%i):(i16,i16)->i8 loc("tables:1")
"""


def _run(tools, body, start=READ, locations=('"tables:1"',)):
    mod = SimpleNamespace(table_accesses={1: (False, (23,))})
    return portable_cursors.report(mod, _origins(tools, start + body + "}"), set(locations))


def test_selection(tools):
    body = """
    %q=arith.cmpi ne, %end,%r:i8
    %n=arith.select %q,%x,%reset:i8
    return %n:i8
    """
    result = _run(tools, body)
    rows = result["cursors"]
    assert len(rows) == 1
    row = rows[0]
    assert row["pcs"] == [23] and row["table"] == "a" and row["recovered"]
    assert row["sentinel"] == 255 and row["reset"] == 0
    assert row["cursor"] == row["candidate"] and row["cursor"] != row["base"]
    assert result["position_reads"][0]["reason"] == "no_proven_step"
    assert _run(tools, body, locations=()) == {"cursors": [], "position_reads": []}


@pytest.mark.parametrize(
    "predicate,reason",
    [
        ("eq, %r,%end", None),
        ("eq, %r,%other", "sentinel"),
        ("eq, %masked,%end", "predicate"),
        ("ugt, %r,%end", "predicate"),
        ("ne, %r,%end", "different_position"),
        ("eq, %x,%end", "absent"),
    ],
)
def test_edge_values(tools, predicate, reason):
    body = f"""
    %masked=arith.andi %r,%one:i8
    %q=arith.cmpi {predicate}:i8
    cf.cond_br %q,^merge(%reset:i8),^merge(%x:i8)
  ^merge(%v:i8):
    return %v:i8
    """
    rows = _run(tools, body)["cursors"]
    if reason == "absent":
        assert not rows
    else:
        assert rows[0]["recovered"] is (reason is None)
        assert rows[0].get("reason") == reason


@pytest.mark.parametrize(
    "base,delta,success", [("%base", "%one", True), ("%i", "%one", False), ("%base", "%end", False)]
)
def test_next_position(tools, base, delta, success):
    body = f"""
    %next=arith.addi {delta},%x:i8
    %j=arith.extui %next:i8 to i16
    %s=func.call @read({base},%j):(i16,i16)->i8 loc("tables:2")
    return %s:i8
    """
    rows = _run(tools, body)["position_reads"]
    assert len(rows) == 1
    row = rows[0]
    assert row["recovered"] is success
    if success:
        assert row["kind"] == "advance"


POINTER = READ.replace(
    "%i=arith.extui %x:i8 to i16", '%i=func.call @join(%x,%y):(i8,i8)->i16 loc("words:2")'
)


@pytest.mark.parametrize("upper,success", [("%hi", True), ("%lo", False)])
def test_carry(tools, upper, success):
    body = f"""
    %inc=arith.constant 1:i16
    %eight=arith.constant 8:i16
    %next=arith.addi %i,%inc:i16
    %low=arith.trunci %next:i16 to i8
    %shr=arith.shrui %next,%eight:i16
    %high=arith.trunci %shr:i16 to i8
    memref.store %low,%p[%lo]:memref<256xi8>
    memref.store %high,%p[{upper}]:memref<256xi8>
    return %r:i8
    """
    rows = _run(tools, body, POINTER)["position_reads"]
    assert len(rows) == 1
    row = rows[0]
    assert row["recovered"] is success
    if success:
        assert row["kind"] == "carry"


@pytest.mark.parametrize("boundary,success", [("%end", True), ("%one", False)])
def test_carry_trap(tools, boundary, success):
    body = f"""
    %next=arith.addi %x,%one:i8
    memref.store %next,%p[%lo]:memref<256xi8>
    %q=arith.cmpi eq,%x,{boundary}:i8
    cf.cond_br %q,^overflow,^done
  ^overflow:
    func.call @trap(%base):(i16)->()
    cf.br ^done
  ^done:
    return %r:i8
    """
    rows = _run(tools, body, POINTER)["position_reads"]
    assert len(rows) == 1
    row = rows[0]
    assert row["recovered"] is success
    if success:
        assert row["kind"] == "carry_trap"


def _reset_arm(value):
    body = f"""
    %q=arith.cmpi eq,%r,%end:i8
    cf.cond_br %q,^advance,^exit(%x:i8)
  ^advance:
    %again=arith.cmpi eq,%other,%end:i8
    cf.cond_br %again,^skip,^update
  ^skip:
    cf.br ^exit(%reset:i8)
  ^update:
    memref.store %y,%p[%lo]:memref<256xi8>
    cf.br ^exit({value}:i8)
  ^exit(%out:i8):
    return %out:i8
    """
    return body, READ


def test_packed_probe(tools):
    start = READ.split("%r=func.call", maxsplit=1)[0] + """
    %word=func.call @join(%other,%y):(i8,i8)->i16 loc("words:3")
    %addr=arith.addi %word,%i:i16
    %offset=arith.constant -512:i16
    %rel=arith.addi %addr,%offset:i16
    %trunc=arith.trunci %rel:i16 to i8
    %rank=arith.shrui %trunc,%one:i8
    %j=arith.index_castui %rank:i8 to index
    %r=memref.load %p[%j]:memref<256xi8> loc("tables:1")
    """
    body = """
    %q=arith.cmpi eq,%r,%end:i8
    %n=arith.select %q,%reset,%x:i8
    return %n:i8
    """
    assert _run(tools, body, start)["cursors"][0]["recovered"]
    assert not _run(tools, body, start.replace("%word,%i", "%word,%base"))["cursors"]


def _conditional_store(shared, cell):
    store = "memref.store %step,%p[%lo]:memref<256xi8>"
    start = READ.replace(
        "%i=arith.extui %x",
        f"""%step=arith.addi %x,%one:i8
    {store if shared else ""}
    %i=arith.extui %step""",
    )
    body = f"""
    %q=arith.cmpi eq,%r,%end:i8
    cf.cond_br %q,^resetting,^continue
  ^resetting:
    memref.store %reset,%p[{cell}]:memref<256xi8>
    cf.br ^exit
  ^continue:
    {"" if shared else store}
    cf.br ^exit
  ^exit:
    return %r:i8
    """
    return body, start


@pytest.mark.parametrize(
    "program,expected",
    [
        pytest.param(_reset_arm("%reset"), True, id="reset"),
        pytest.param(_reset_arm("%one"), False, id="conflicting-reset"),
        pytest.param(_conditional_store(False, "%lo"), True, id="conditional-store"),
        pytest.param(_conditional_store(True, "%lo"), True, id="shared-store"),
        pytest.param(_conditional_store(True, "%hi"), False, id="other-cell"),
    ],
)
def test_position_reset(tools, program, expected):
    body, start = program
    rows = _run(tools, body, start)["cursors"]
    assert bool(rows) is expected
    if expected:
        assert rows[0]["recovered"] and rows[0]["reset"] == 0


@pytest.mark.parametrize("other,ok", [(-1, True), (0, False)])
def test_singleton_sentinel(tools, other, ok):
    def state(n):
        body = READ + """
        %obj=memref.get_global @marker:memref<1xi8>
        %mark=memref.load %obj[%lo]:memref<1xi8>
        %q=arith.cmpi eq,%r,%mark:i8
        %v=arith.select %q,%reset,%x:i8
        return %v:i8
        }
        """
        text = (
            "module { memref.global constant @marker : memref<1xi8> = dense<"
            + str(n)
            + ">"
            + body
            + "}"
        )
        return {"module": tools.stream([("mlir-opt", *PRINT)], text)}

    units = [state(-1), state(other)]
    origins = portable_origins.Origins(units[0]["module"])
    report = portable_cursors.report(
        SimpleNamespace(table_accesses={}), origins, {'"tables:1"'}, modules=units
    )
    row = report["cursors"][0]
    assert row["sentinel_storage"] == {"object": "marker", "index": 0}
    assert row["recovered"] is ok
    assert row["sentinel"] == (255 if ok else None)
